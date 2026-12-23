"""Command-line interface: ``marketing-agent --help``."""

from __future__ import annotations

import csv
import getpass
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from sqlalchemy import select

from marketing_agent import __version__, audit
from marketing_agent.errors import MarketingAgentError

app = typer.Typer(
    no_args_is_help=True, add_completion=False, help="Self-hosted marketing agents with human approval."
)
items_app = typer.Typer(no_args_is_help=True, help="Inspect and decide on items.")
db_app = typer.Typer(no_args_is_help=True, help="Database maintenance.")
contacts_app = typer.Typer(no_args_is_help=True, help="Contacts for the SMTP email channel.")
app.add_typer(items_app, name="items")
app.add_typer(db_app, name="db")
app.add_typer(contacts_app, name="contacts")

EXAMPLES = Path(__file__).parent / "examples"


class _JSONFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def _setup_logging(verbose: bool) -> None:
    handler = logging.StreamHandler()
    if os.environ.get("MA_LOG_JSON"):
        handler.setFormatter(_JSONFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
        )
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=[handler], force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logging.getLogger("alembic").setLevel(logging.WARNING)


def _show_version(value: bool) -> None:
    # Eager, so it runs while the arguments are parsed, before a missing command is an error.
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def _root(
    ctx: typer.Context,
    config: Annotated[
        Path, typer.Option("--config", "-c", envvar="MA_CONFIG", help="Path to config.yaml")
    ] = Path("config.yaml"),
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging")] = False,
    version: Annotated[
        bool,
        typer.Option("--version", help="Show the version and exit", is_eager=True, callback=_show_version),
    ] = False,
) -> None:
    _setup_logging(verbose)
    ctx.obj = {"config": config}


def _app(ctx: typer.Context) -> Any:
    from marketing_agent.app import App
    from marketing_agent.config import load_config

    config = Path(ctx.obj["config"])
    try:
        cfg = load_config(config)
        instance = App(cfg)
    except MarketingAgentError as exc:
        typer.secho(f"error: {exc}", fg="red", err=True)
        raise typer.Exit(2) from exc
    return instance


def _fail(exc: Exception) -> None:
    typer.secho(f"error: {exc}", fg="red", err=True)
    raise typer.Exit(1) from exc


# --------------------------------------------------------------------------- setup


@app.command()
def init(
    directory: Annotated[Path, typer.Argument(help="Where to create the project")] = Path("."),
    example: Annotated[str, typer.Option(help="quickstart or ki-adventskalender")] = "quickstart",
    force: Annotated[bool, typer.Option(help="Overwrite existing files")] = False,
) -> None:
    """Create a config, knowledge base and season plan from an example."""
    source = EXAMPLES / example
    if not source.is_dir():
        _fail(
            ValueError(
                f"unknown example {example!r}; choose from {', '.join(p.name for p in EXAMPLES.iterdir())}"
            )
        )
    directory.mkdir(parents=True, exist_ok=True)
    for path in source.rglob("*"):
        if path.is_dir() or "__pycache__" in path.parts:
            continue
        target = directory / path.relative_to(source)
        if target.exists() and not force:
            typer.echo(f"skip   {target} (exists)")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        typer.echo(f"create {target}")
    env_file = directory / ".env"
    if not env_file.exists():
        import secrets

        env_file.write_text(f"MA_SECRET_KEY={secrets.token_urlsafe(32)}\n", encoding="utf-8")
        typer.echo(f"create {env_file} (with a fresh MA_SECRET_KEY)")
    typer.echo(
        f"\nNext: edit {directory / 'config.yaml'} and {directory / 'knowledge'}, then run\n"
        f"  marketing-agent -c {directory / 'config.yaml'} doctor\n"
        f"  marketing-agent -c {directory / 'config.yaml'} db upgrade"
    )


@app.command()
def onboard(
    directory: Annotated[Path, typer.Argument(help="The project folder to set up")] = Path("."),
    host: Annotated[str, typer.Option(help="Only localhost addresses are allowed")] = "127.0.0.1",
    port: Annotated[int, typer.Option(envvar="MA_PORT")] = 8765,
    browser: Annotated[bool, typer.Option(help="Open the interview in your browser")] = True,
    scheduler: Annotated[bool, typer.Option(help="Run scheduled jobs once the team has started")] = True,
) -> None:
    """Set up a project through an interview in the browser, then start its team and dashboard there."""
    import threading
    import webbrowser

    import uvicorn

    from marketing_agent.serving import FrontDoor
    from marketing_agent.web.auth import LOCAL_ADDRESSES

    if host not in LOCAL_ADDRESSES:
        _fail(ValueError("onboarding has no sign-in, so it only listens on localhost"))
    directory.mkdir(parents=True, exist_ok=True)
    url = f"http://{'[::1]' if host == '::1' else host}:{port}"
    door = FrontDoor(directory, base_url=url, scheduler=scheduler)
    server = uvicorn.Server(uvicorn.Config(door, host=host, port=port, log_level="warning"))

    def open_browser() -> None:
        while not (server.started or server.should_exit):
            time.sleep(0.05)
        if server.started:
            webbrowser.open(url)

    typer.echo(f"The interview is at {url}. Leave this window open; Ctrl+C stops it, and nothing is lost.")
    if browser:
        threading.Thread(target=open_browser, daemon=True).start()
    try:
        server.run()
    finally:
        door.close()


@app.command()
def doctor(
    ctx: typer.Context,
    online: Annotated[
        bool, typer.Option(help="Also test credentials against every provider, and the logo")
    ] = False,
) -> None:
    """Validate configuration, knowledge base, season plan and adapters."""
    from marketing_agent.channels.base import build_channel
    from marketing_agent.notify import build_notifiers
    from marketing_agent.pictures import MAILS, problem_with
    from marketing_agent.search import build_search
    from marketing_agent.signals import build_sources

    instance = _app(ctx)
    cfg = instance.cfg
    problems: list[str] = []
    typer.echo(f"config      ok  ({ctx.obj['config']})")
    typer.echo(
        f"knowledge   ok  ({len(instance.kb.facts.links)} links, {len(instance.kb.facts.dates)} dates, "
        f"{len(instance.kb.assets)} assets)"
    )
    typer.echo(
        f"season      ok  ({instance.season.campaign}: {len(instance.season.phases)} phases, "
        f"{len(instance.season.moments)} moments, {len(instance.season.triggers)} triggers)"
    )
    active = instance.retention.active()
    typer.echo(
        f"retention   ok  ({len(active)} active program(s)"
        + (f", templates go to {instance.retention.hand_off}" if active else "")
        + ")"
    )
    typer.echo(f"skills      ok  ({', '.join(s.name for s in instance.skills) or 'none'})")
    for name in cfg.enabled_channels():
        try:
            channel = build_channel(cfg, name, instance.adapter_ctx)
            found = channel.check() if online else []
            typer.echo(f"channel     {'ok ' if not found else 'ERR'} {name} ({cfg.channels[name].type})")
            problems += [f"channel {name}: {p}" for p in found]
        except MarketingAgentError as exc:
            problems.append(f"channel {name}: {exc}")
            typer.echo(f"channel     ERR {name}")
    try:
        notifiers = build_notifiers(cfg, instance.adapter_ctx)
        typer.echo(
            "notifiers   ok  ("
            + (", ".join(n.name for n in notifiers) or "none: approvals only in the dashboard")
            + ")"
        )
        sources = build_sources(cfg)
        typer.echo(f"signals     ok  ({', '.join(s.name for s in sources) or 'none'})")
        search = build_search(cfg)
        typer.echo(f"search      ok  ({type(search).__name__ if search else 'none'})")
    except MarketingAgentError as exc:
        problems.append(str(exc))
    for name, provider in instance.llm.all().items():
        found = provider.check() if online else []
        typer.echo(f"llm         {'ok ' if not found else 'ERR'} {name} ({cfg.llm.providers[name].type})")
        problems += [f"llm {name}: {p}" for p in found]
    if online and cfg.brand.logo_url:  # at the top of every email
        problem = problem_with(cfg.brand.logo_url, MAILS)
        typer.echo(f"logo        {'ERR' if problem else 'ok '}")
        problems += [f"logo: {problem}"] if problem else []
    if cfg.auth.mode == "none":
        typer.secho("warning: auth.mode is 'none'; only run the dashboard on localhost", fg="yellow")
    if problems:
        typer.secho("\nproblems:", fg="red")
        for p in problems:
            typer.secho(f"  - {p}", fg="red")
        raise typer.Exit(1)
    typer.secho(
        "\nall checks passed" + ("" if online else " (run with --online to test credentials and the logo)"),
        fg="green",
    )


@db_app.command("upgrade")
def db_upgrade(ctx: typer.Context) -> None:
    """Create or migrate the database schema."""
    instance = _app(ctx)
    instance.db.upgrade()
    typer.echo("database is up to date")


@app.command("hash-password")
def hash_password_cmd() -> None:
    """Hash a password for auth.users[].password_hash."""
    from marketing_agent.web.auth import hash_password

    password = getpass.getpass("Password: ")
    if len(password) < 10:
        _fail(ValueError("use at least 10 characters"))
    if getpass.getpass("Again: ") != password:
        _fail(ValueError("passwords do not match"))
    typer.echo(hash_password(password))


# --------------------------------------------------------------------------- running


@app.command()
def run(
    ctx: typer.Context,
    job: Annotated[str, typer.Argument(help="signals, plan, prepare, publish, analyst, scout or cycle")],
) -> None:
    """Run one job now (for cron, systemd timers or by hand)."""
    from marketing_agent.pipeline import Pipeline

    instance = _app(ctx)
    pipeline = Pipeline(instance)
    try:
        result = pipeline.cycle() if job == "cycle" else pipeline.run_job(job)
    except (MarketingAgentError, ValueError) as exc:
        _fail(exc)
    typer.echo(json.dumps(result, indent=2, default=str))


@app.command()
def serve(
    ctx: typer.Context,
    host: Annotated[str, typer.Option(envvar="MA_HOST")] = "127.0.0.1",
    port: Annotated[int, typer.Option(envvar="MA_PORT")] = 8765,
    scheduler: Annotated[bool, typer.Option(help="Run scheduled jobs in this process")] = True,
) -> None:
    """Run the dashboard (and, by default, the job scheduler)."""
    import uvicorn

    from marketing_agent.serving import Dashboard
    from marketing_agent.web.auth import LOCAL_ADDRESSES

    instance = _app(ctx)
    if instance.cfg.auth.mode == "none" and host not in LOCAL_ADDRESSES:
        _fail(ValueError("auth.mode 'none' is only allowed when binding to localhost"))
    dashboard = Dashboard(instance, scheduler=scheduler)
    dashboard.start()
    try:
        uvicorn.run(
            dashboard.web,
            host=host,
            port=port,
            proxy_headers=True,
            forwarded_allow_ips="*",
            log_level="info",
        )
    finally:
        dashboard.close()


@app.command()
def pause(ctx: typer.Context, actor: Annotated[str, typer.Option("--as")] = "cli") -> None:
    """Kill switch: stop all publishing immediately."""
    from marketing_agent.repository import PAUSE_KEY, set_setting

    instance = _app(ctx)
    with instance.db.session() as session:
        set_setting(session, PAUSE_KEY, True, actor=actor)
        audit.record(session, actor, "system.paused", None)
    typer.secho("publishing paused", fg="yellow")


@app.command()
def resume(ctx: typer.Context, actor: Annotated[str, typer.Option("--as")] = "cli") -> None:
    """Resume publishing after a pause."""
    from marketing_agent.repository import PAUSE_KEY, set_setting

    instance = _app(ctx)
    with instance.db.session() as session:
        set_setting(session, PAUSE_KEY, False, actor=actor)
        audit.record(session, actor, "system.resumed", None)
    typer.secho("publishing resumed", fg="green")


# --------------------------------------------------------------------------- items


@items_app.command("list")
def items_list(
    ctx: typer.Context,
    status: Annotated[list[str] | None, typer.Option(help="Filter by status (repeatable)")] = None,
    limit: int = 50,
) -> None:
    from marketing_agent.clock import to_local
    from marketing_agent.models import ItemStatus
    from marketing_agent.repository import content_of, list_items

    instance = _app(ctx)
    statuses = [ItemStatus(s) for s in status] if status else None
    with instance.db.session() as session:
        rows = list_items(session, statuses=statuses, limit=limit)
    for row in rows:
        content = content_of(row)
        title = (
            (content.subject or content.body.splitlines()[0])
            if content and content.body
            else row.brief.get("intent", "")
        )
        typer.echo(
            f"{row.id[:8]}  {to_local(row.scheduled_for, instance.tz):%Y-%m-%d %H:%M}  {row.status:<17} "
            f"{row.channel:<14} {title[:60]}"
        )


@items_app.command("show")
def items_show(ctx: typer.Context, item_id: str) -> None:
    from marketing_agent.repository import find_item

    instance = _app(ctx)
    with instance.db.session() as session:
        try:
            row = find_item(session, item_id)
        except MarketingAgentError as exc:
            _fail(exc)
        data = {c.name: getattr(row, c.name) for c in row.__table__.columns}
    typer.echo(json.dumps(data, indent=2, default=str, ensure_ascii=False))


@app.command()
def approve(
    ctx: typer.Context,
    item_id: str,
    actor: Annotated[str, typer.Option("--as", help="Your email as listed in auth.users")],
) -> None:
    """Approve an item that waits for approval (by id or unique id prefix)."""
    from marketing_agent.repository import find_item

    instance = _app(ctx)
    try:
        with instance.db.session() as session:
            row = find_item(session, item_id)
            status = instance.approvals.approve(session, row.id, actor.lower(), row.content_hash or "")
    except MarketingAgentError as exc:
        _fail(exc)
    typer.secho(f"{row.id[:8]}: {status.value}", fg="green")


@app.command()
def reject(
    ctx: typer.Context,
    item_id: str,
    actor: Annotated[str, typer.Option("--as", help="Your email as listed in auth.users")],
    reason: str = "",
) -> None:
    """Reject an item."""
    from marketing_agent.repository import find_item

    instance = _app(ctx)
    try:
        with instance.db.session() as session:
            row = find_item(session, item_id)
            instance.approvals.reject(session, row.id, actor.lower(), reason)
    except MarketingAgentError as exc:
        _fail(exc)
    typer.secho(f"{row.id[:8]}: rejected", fg="yellow")


# --------------------------------------------------------------------------- contacts


@contacts_app.command("import")
def contacts_import(
    ctx: typer.Context,
    csv_file: Path,
    audience: Annotated[str, typer.Option(help="Audience key in the SMTP channel's audiences")],
    consent_source: Annotated[str, typer.Option(help="Where consent was given, e.g. 'newsletter form 2027'")],
    email_column: str = "email",
    name_column: str = "name",
    language_column: str = "language",
    consent_column: Annotated[
        str, typer.Option(help="Column with the consent timestamp (ISO 8601)")
    ] = "consent_at",
) -> None:
    """Import consenting contacts. Rows without a consent timestamp are skipped, never imported."""
    from marketing_agent.db import ContactRow

    instance = _app(ctx)
    added = updated = skipped = 0
    with csv_file.open(encoding="utf-8-sig", newline="") as fh, instance.db.session() as session:
        for row in csv.DictReader(fh):
            email = (row.get(email_column) or "").strip().lower()
            consent_raw = (row.get(consent_column) or "").strip()
            if not email or "@" not in email or not consent_raw:
                skipped += 1
                continue
            try:
                consent_at = datetime.fromisoformat(consent_raw.replace("Z", "+00:00"))
            except ValueError:
                skipped += 1
                continue
            existing = session.scalars(
                select(ContactRow).where(ContactRow.email == email, ContactRow.audience == audience)
            ).first()
            if existing:
                if existing.unsubscribed_at is None:
                    existing.consent_at, existing.consent_source = consent_at, consent_source
                    updated += 1
                else:
                    skipped += 1  # never resubscribe someone who unsubscribed
                continue
            session.add(
                ContactRow(
                    email=email,
                    name=(row.get(name_column) or "").strip(),
                    audience=audience,
                    language=(row.get(language_column) or None),
                    consent_at=consent_at,
                    consent_source=consent_source,
                )
            )
            added += 1
        audit.record(
            session,
            "cli",
            "contacts.imported",
            None,
            audience=audience,
            added=added,
            updated=updated,
            skipped=skipped,
            source=consent_source,
        )
    typer.echo(f"added {added}, updated {updated}, skipped {skipped} (no consent, invalid, or unsubscribed)")


@app.command("audit-verify")
def audit_verify(ctx: typer.Context) -> None:
    """Check that the audit log has not been tampered with."""
    instance = _app(ctx)
    with instance.db.session() as session:
        ok, bad = audit.verify_chain(session)
    if not ok:
        typer.secho(f"audit log integrity check FAILED at entry {bad}", fg="red")
        raise typer.Exit(1)
    typer.secho("audit log intact", fg="green")


# --------------------------------------------------------------------------- demo


@app.command()
def demo(keep: Annotated[bool, typer.Option(help="Keep the demo folder afterwards")] = False) -> None:
    """Run a full offline cycle on the quickstart example: plan, write, check, approve, publish to files."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from marketing_agent.app import App
    from marketing_agent.clock import FixedClock
    from marketing_agent.config import load_config
    from marketing_agent.models import ItemStatus
    from marketing_agent.pipeline import Pipeline
    from marketing_agent.repository import list_items
    from marketing_agent.web.auth import LOCAL_USER

    folder = Path(tempfile.mkdtemp(prefix="marketing-agent-demo-"))
    shutil.copytree(EXAMPLES / "quickstart", folder, dirs_exist_ok=True)
    if len(os.environ.get("MA_SECRET_KEY", "")) < 16:
        os.environ["MA_SECRET_KEY"] = "demo-secret-key-not-for-production"  # noqa: S105 - demo only
    try:
        cfg = load_config(folder / "config.yaml")
    except MarketingAgentError as exc:
        _fail(exc)
    # Pretend it is the next weekday at 10:00, so quiet hours and weekend rules do not get in the way.
    local = datetime.now(ZoneInfo(cfg.project.timezone)) + timedelta(days=1)
    while local.weekday() >= 5:
        local += timedelta(days=1)
    clock = FixedClock(local.replace(hour=10, minute=0, second=0, microsecond=0))
    instance = App(cfg, clock=clock)
    instance.db.upgrade()
    pipeline = Pipeline(instance)
    typer.echo(f"demo project: {folder}\n")
    typer.echo("1. plan    " + json.dumps(pipeline.run_job("plan")))
    typer.echo("2. prepare " + json.dumps(pipeline.run_job("prepare")))
    approver = cfg.auth.users[0].email if cfg.auth.users else LOCAL_USER.email
    with instance.db.session() as session:
        pending = list_items(session, statuses=[ItemStatus.PENDING_APPROVAL])
        for item in pending:
            item.scheduled_for = clock.now()
        session.flush()
        for item in pending:
            instance.approvals.approve(session, item.id, approver, item.content_hash or "")
    typer.echo(f"3. approve {len(pending)} item(s) as {approver}")
    typer.echo("4. publish " + json.dumps(pipeline.run_job("publish")))
    outbox = cfg.data_dir / "outbox"
    for path in sorted(outbox.glob("*")) if outbox.exists() else []:
        typer.echo(f"   wrote {path}")
    instance.close()
    if not keep:
        shutil.rmtree(folder, ignore_errors=True)
    else:
        typer.echo(f"\nkept {folder}; try: marketing-agent -c {folder / 'config.yaml'} serve")


def main() -> None:
    try:
        app()
    except KeyboardInterrupt:  # pragma: no cover
        sys.exit(130)


if __name__ == "__main__":  # pragma: no cover
    main()
