"""The dashboard: approval queue, item review and editing, calendar, scout candidates, signals, reports,
audit log, jobs, the kill switch, signed approval links, Slack interactivity and unsubscribe handling."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from marketing_agent import __version__, audit
from marketing_agent.agents.writer import CHANNEL_LABELS
from marketing_agent.app import App
from marketing_agent.clock import local_to_utc, to_local
from marketing_agent.db import AuditRow, CandidateRow, ContactRow, ItemRow, JobRunRow, ReportRow, utcnow
from marketing_agent.errors import ApprovalError, MarketingAgentError, NotFoundError
from marketing_agent.models import ActionKind, Autonomy, Content, ItemStatus, MediaRef
from marketing_agent.pipeline import JOBS, Pipeline
from marketing_agent.rendering import RenderedEmail, page_markdown_to_html, render_email
from marketing_agent.repository import (
    PAUSE_KEY,
    content_of,
    get_item,
    is_paused,
    list_items,
    report_of,
    set_setting,
    status_counts,
)
from marketing_agent.retention import fill, fill_content, spec_of
from marketing_agent.signals import summarize
from marketing_agent.web.auth import (
    LOCAL_HOSTS,
    check_csrf,
    csrf_token,
    current_user,
    require_role,
    require_user,
    verify_password,
)

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
DECIDERS = ("approver", "admin")
CANDIDATE_STATUSES = ("new", "shortlisted", "contacted", "listed", "rejected")


def create_app(app: App, pipeline: Pipeline | None = None) -> FastAPI:
    cfg = app.cfg
    pipeline = pipeline or Pipeline(app)
    web = FastAPI(
        title="marketing-agent", version=__version__, docs_url=None, redoc_url=None, openapi_url=None
    )
    web.state.app = app
    web.state.pipeline = pipeline
    web.add_middleware(
        SessionMiddleware,
        secret_key=hashlib.sha256(b"marketing-agent/session/" + cfg.project.secret_key.encode()).hexdigest(),
        session_cookie="ma_session",
        max_age=cfg.auth.session_hours * 3600,
        same_site="lax",
        https_only=cfg.project.public_base_url.startswith("https://"),
    )
    if cfg.auth.mode == "none":
        # Everyone who reaches it is an admin, so only requests addressed to localhost are answered.
        web.add_middleware(TrustedHostMiddleware, allowed_hosts=list(LOCAL_HOSTS))
    web.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["local"] = lambda dt, fmt="%a %d %b %Y, %H:%M": (
        f"{to_local(dt, app.tz):{fmt}}" if dt else "—"
    )
    templates.env.filters["markdown"] = page_markdown_to_html
    templates.env.globals["project"] = cfg.project
    templates.env.globals["version"] = __version__

    @web.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' https: data:; "
            "frame-src 'self' about:; form-action 'self'; base-uri 'none'",
        )
        return response

    @web.exception_handler(MarketingAgentError)
    async def domain_error(request: Request, exc: MarketingAgentError) -> HTMLResponse:
        status = 404 if isinstance(exc, NotFoundError) else 400
        return render(
            request, "message.html", {"title": "That did not work", "message": str(exc)}, status=status
        )

    def render(request: Request, template: str, ctx: dict[str, Any], status: int = 200) -> HTMLResponse:
        user = current_user(request)
        with app.db.session() as session:
            paused = is_paused(session, cfg.project.paused)
            counts = status_counts(session)
        base = {
            "request": request,
            "user": user,
            "csrf": csrf_token(request),
            "paused": paused,
            "nav_counts": counts,
            "auth_mode": cfg.auth.mode,
        }
        return templates.TemplateResponse(request, template, {**base, **ctx}, status_code=status)

    def back(path: str, message: str | None = None) -> RedirectResponse:
        if message:
            sep = "&" if "?" in path else "?"
            path = f"{path}{sep}msg={message}"
        return RedirectResponse(path, status_code=303)

    # ------------------------------------------------------------------ auth

    @web.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/") -> HTMLResponse:
        return render(request, "login.html", {"next": _local_path(next), "error": None})

    @web.post("/login")
    def login(
        request: Request,
        email: str = Form(...),
        password: str = Form(...),
        next: str = Form("/"),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        if cfg.auth.mode != "password":
            raise HTTPException(404)
        user = cfg.auth.user(email)
        time.sleep(0.3)  # slow down guessing
        if user is None or not verify_password(password, user.password_hash):
            return render(
                request,
                "login.html",
                {"next": _local_path(next), "error": "Wrong email or password."},
                status=401,
            )
        request.session.clear()
        request.session["user"] = user.email
        with app.db.session() as session:
            audit.record(session, user.email, "user.login", None)
        return back(_local_path(next))

    @web.post("/logout")
    def logout(request: Request, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        request.session.clear()
        return back("/login")

    # ------------------------------------------------------------------ dashboard

    @web.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, msg: str | None = None) -> HTMLResponse:
        require_user(request)
        now = app.clock.now()
        with app.db.session() as session:
            pending = list_items(session, statuses=[ItemStatus.PENDING_APPROVAL])
            attention = list_items(
                session, statuses=[ItemStatus.NEEDS_ATTENTION, ItemStatus.FAILED], newest_first=True
            )
            scheduled = [
                i
                for i in list_items(session, statuses=[ItemStatus.SCHEDULED])
                if i.scheduled_for < now + timedelta(days=14)
            ]
            preparing = list_items(session, statuses=[ItemStatus.PLANNED, ItemStatus.CHECK_FAILED])
            published = list_items(session, statuses=[ItemStatus.PUBLISHED], newest_first=True, limit=10)
            last_jobs = list(session.scalars(select(JobRunRow).order_by(JobRunRow.id.desc()).limit(6)))
        return render(
            request,
            "dashboard.html",
            {
                "pending": [summ(i) for i in pending],
                "attention": [summ(i) for i in attention],
                "scheduled": [summ(i) for i in scheduled],
                "preparing": [summ(i) for i in preparing],
                "published": [summ(i) for i in published],
                "jobs": last_jobs,
                "msg": msg,
            },
        )

    def summ(item: ItemRow) -> dict[str, Any]:
        content = content_of(item)
        report = report_of(item)
        title = ""
        if content:
            first_line = content.body.strip().splitlines()[0][:120] if content.body.strip() else ""
            title = content.subject or first_line
        return {
            "row": item,
            "title": title or (item.brief or {}).get("intent", ""),
            "intent": (item.brief or {}).get("intent", ""),
            "warnings": len(report.warnings) if report else 0,
            "errors": len(report.errors) if report else 0,
            "vetoable": item.status == ItemStatus.SCHEDULED.value
            and item.approved_by == "policy:auto_with_veto",
        }

    # ------------------------------------------------------------------ items

    def email_preview(item: ItemRow, content: Content | None) -> RenderedEmail | None:
        """The email as it lands: a campaign as sent, a retention email template with its examples
        filled in. None for anything that is not an email."""
        if content is None:
            return None
        note = ""
        if item.kind == ActionKind.RETENTION_MESSAGE.value:
            spec = spec_of(item.brief)
            if spec is None or spec.channel != "email":
                return None
            content = fill_content(content, spec)
        elif item.kind == ActionKind.EMAIL_CAMPAIGN.value:
            conf = cfg.channels.get(item.channel)
            if conf and item.audience and item.audience in conf.audiences:
                note = conf.audiences[item.audience].description
        else:
            return None
        return render_email(
            content,
            app.kb,
            language=item.language,
            unsubscribe=f"{cfg.project.public_base_url}/unsubscribe/preview",
            audience_note=note,
            brand=cfg.brand,
        )

    def template_preview(item: ItemRow, content: Content | None) -> dict[str, Any] | None:
        """A retention template as one person would see it, with the variables' examples filled in."""
        spec = spec_of(item.brief) if item.kind == ActionKind.RETENTION_MESSAGE.value else None
        if spec is None:
            return None
        return {
            "spec": spec,
            "channel": CHANNEL_LABELS.get(spec.channel, spec.channel),
            "title": fill(content.subject or "", spec) if content else "",
            "body": fill(content.body, spec) if content else "",
        }

    @web.get("/items/{item_id}", response_class=HTMLResponse)
    def item_page(request: Request, item_id: str, msg: str | None = None) -> HTMLResponse:
        user = require_user(request)
        with app.db.session() as session:
            item = get_item(session, item_id)
            history = list(
                session.scalars(select(AuditRow).where(AuditRow.item_id == item_id).order_by(AuditRow.id))
            )
        content = content_of(item)
        report = report_of(item)
        email = email_preview(item, content)
        limit = None
        if item.kind == ActionKind.SOCIAL_POST.value and item.channel in cfg.channels:
            from marketing_agent.channels.base import channel_max_length

            limit = channel_max_length(cfg, item.channel)
        local_when = to_local(item.scheduled_for, app.tz)
        return render(
            request,
            "item.html",
            {
                "item": item,
                "content": content,
                "report": report,
                "email": email,
                "sender": cfg.brand.name or app.kb.facts.program.name,
                "social_text": content.social_text()
                if content and item.kind == ActionKind.SOCIAL_POST.value
                else None,
                "limit": limit,
                "template": template_preview(item, content),
                "history": history,
                "can_decide": user.role in DECIDERS,
                "local_when_input": f"{local_when:%Y-%m-%dT%H:%M}",
                "approver": app.approvals.approver_for(item.scheduled_for),
                "vetoable": item.status == ItemStatus.SCHEDULED.value
                and item.approved_by == "policy:auto_with_veto",
                "msg": msg,
                "draft_only": item.autonomy == Autonomy.DRAFT_ONLY.value,
                "assets": app.kb.assets_for(item.channel),
            },
        )

    @web.post("/items/{item_id}/approve")
    def approve(
        request: Request, item_id: str, content_hash: str = Form(...), csrf: str = Form("")
    ) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            status = app.approvals.approve(session, item_id, user.email, content_hash)
            kind = get_item(session, item_id).kind
        if status == ItemStatus.HANDED_OFF:
            label = "Handed off; send it yourself"
        elif kind == ActionKind.RETENTION_MESSAGE.value:
            label = "Approved; it goes to the product with the next publish run"
        else:
            label = "Approved and scheduled"
        return back(f"/items/{item_id}", label)

    @web.post("/items/{item_id}/reject")
    def reject(request: Request, item_id: str, reason: str = Form(""), csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            app.approvals.reject(session, item_id, user.email, reason)
        return back(f"/items/{item_id}", "Rejected")

    @web.post("/items/{item_id}/veto")
    def veto(request: Request, item_id: str, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            app.approvals.veto(session, item_id, user.email, "stopped from the dashboard")
        return back(f"/items/{item_id}", "Stopped; it now waits for approval")

    @web.post("/items/{item_id}/cancel")
    def cancel(request: Request, item_id: str, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            app.approvals.cancel(session, item_id, user.email, "cancelled from the dashboard")
        return back(f"/items/{item_id}", "Cancelled")

    @web.post("/items/{item_id}/reschedule")
    def reschedule(request: Request, item_id: str, when: str = Form(...), csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        try:
            local = datetime.fromisoformat(when)
        except ValueError as exc:
            raise ApprovalError("could not read that date and time") from exc
        with app.db.session() as session:
            new_when = app.approvals.reschedule(session, item_id, user.email, local_to_utc(local, app.tz))
        return back(f"/items/{item_id}", f"Moved to {to_local(new_when, app.tz):%a %d %b %H:%M}")

    @web.post("/items/{item_id}/retry")
    def retry(request: Request, item_id: str, csrf: str = Form("")) -> Response:
        """Hand a retention template whose hand-off failed to the product again."""
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            if get_item(session, item_id).kind != ActionKind.RETENTION_MESSAGE.value:
                raise ApprovalError("only retention message templates are handed off again this way")
            app.approvals.reschedule(session, item_id, user.email, app.clock.now() + timedelta(seconds=5))
        return back(f"/items/{item_id}", "It goes to the product with the next publish run")

    @web.post("/items/{item_id}/edit")
    def edit(
        request: Request,
        item_id: str,
        body: str = Form(...),
        subject: str = Form(""),
        preheader: str = Form(""),
        headline: str = Form(""),
        cta_label: str = Form(""),
        footer_note: str = Form(""),
        hashtags: str = Form(""),
        recipient: str = Form(""),
        asset_ids: list[str] = Form(default=[]),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            item = get_item(session, item_id)
            session.expunge(item)
        media = []
        for asset_id in asset_ids:
            asset = app.kb.asset(asset_id)
            if asset:
                media.append(
                    MediaRef(
                        url=asset.url,
                        alt=asset.alt_for(item.language),
                        asset_id=asset.id,
                        ai_generated=asset.ai_generated,
                    )
                )
        before = content_of(item)
        cta_url = before.cta_url if before else None  # the link comes from the brief, not the form
        content = Content(
            subject=subject.strip() or None,
            preheader=preheader.strip() or None,
            headline=headline.strip() or None,
            body=body.replace("\r\n", "\n").strip(),
            cta_label=(cta_label.strip() or None) if cta_url else None,
            cta_url=cta_url,
            footer_note=footer_note.strip() or None,
            hashtags=[t.strip().lstrip("#") for t in hashtags.replace(",", " ").split() if t.strip()],
            media=media,
            recipient=recipient.strip() or None,
        )
        content = pipeline.writer.tag(item, content)

        def check(row: ItemRow, c: Content) -> Any:
            return pipeline.checker.check(row, c)

        with app.db.session() as session:
            report = app.approvals.edit(session, item_id, user.email, content, check)
        message = "Saved; checks passed" if report.passed else "Saved, but the checks found problems"
        return back(f"/items/{item_id}", message)

    @web.post("/items/{item_id}/test")
    def send_test(request: Request, item_id: str, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        pipeline.publisher.send_test(item_id, [user.email], user.email)
        return back(f"/items/{item_id}", f"Test sent to {user.email}")

    # ------------------------------------------------------------------ signed links

    def token_item(token: str) -> tuple[dict[str, Any], ItemRow]:
        data = app.approvals.read_token(token)
        with app.db.session() as session:
            item = get_item(session, str(data["i"]))
        return data, item

    @web.get("/decide/{token}", response_class=HTMLResponse)
    def decide_page(request: Request, token: str) -> HTMLResponse:
        data, item = token_item(token)
        actor = data.get("u") or (u.email if (u := current_user(request)) else None)
        if actor is None:
            return RedirectResponse(f"/login?next=/decide/{token}", status_code=303)  # type: ignore[return-value]
        content = content_of(item)
        stale = data.get("h") != item.content_hash or item.status != ItemStatus.PENDING_APPROVAL.value
        return render(
            request,
            "decide.html",
            {
                "token": token,
                "purpose": data["p"],
                "item": item,
                "content": content,
                "actor": actor,
                "stale": stale,
                "email": email_preview(item, content),
                "sender": cfg.brand.name or app.kb.facts.program.name,
                "social_text": content.social_text()
                if content and item.kind == ActionKind.SOCIAL_POST.value
                else None,
                "template": template_preview(item, content),
            },
        )

    @web.post("/decide/{token}")
    def decide(request: Request, token: str, reason: str = Form("")) -> Response:
        data, item = token_item(token)
        actor = data.get("u") or (u.email if (u := current_user(request)) else None)
        if actor is None:
            raise HTTPException(status_code=401, detail="sign in first")
        with app.db.session() as session:
            if data["p"] == "approve":
                app.approvals.approve(session, item.id, actor, str(data.get("h")))
                message = "Approved. Thank you."
            elif data["p"] == "reject":
                app.approvals.reject(session, item.id, actor, reason or "rejected via link")
                message = "Rejected."
            else:
                raise HTTPException(400)
        return render(
            request,
            "message.html",
            {"title": message, "message": "You can close this page.", "link": f"/items/{item.id}"},
        )

    # ------------------------------------------------------------------ other pages

    @web.get("/calendar", response_class=HTMLResponse)
    def calendar(request: Request) -> HTMLResponse:
        require_user(request)
        now = app.clock.now()
        statuses = [
            ItemStatus.PLANNED,
            ItemStatus.CHECK_FAILED,
            ItemStatus.PENDING_APPROVAL,
            ItemStatus.SCHEDULED,
            ItemStatus.NEEDS_ATTENTION,
            ItemStatus.PUBLISHED,
        ]
        with app.db.session() as session:
            rows = [
                i
                for i in list_items(session, statuses=statuses, limit=500)
                if now - timedelta(days=7) <= i.scheduled_for <= now + timedelta(days=45)
            ]
        days: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            days.setdefault(f"{to_local(row.scheduled_for, app.tz):%A %d %B %Y}", []).append(summ(row))
        phase = app.season.phase_at(to_local(now, app.tz).date())
        return render(request, "calendar.html", {"days": days, "phase": phase, "season": app.season})

    @web.get("/candidates", response_class=HTMLResponse)
    def candidates(request: Request, status: str = "new") -> HTMLResponse:
        require_user(request)
        with app.db.session() as session:
            stmt = select(CandidateRow).order_by(
                CandidateRow.relevance.desc(), CandidateRow.created_at.desc()
            )
            if status != "all":
                stmt = stmt.where(CandidateRow.status == status)
            rows = list(session.scalars(stmt.limit(300)))
        return render(
            request, "candidates.html", {"rows": rows, "status": status, "statuses": CANDIDATE_STATUSES}
        )

    @web.post("/candidates/{candidate_id}")
    def update_candidate(
        request: Request,
        candidate_id: str,
        status: str = Form(...),
        notes: str = Form(""),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        if status not in CANDIDATE_STATUSES:
            raise HTTPException(400)
        with app.db.session() as session:
            row = session.get(CandidateRow, candidate_id)
            if row is None:
                raise NotFoundError("candidate not found")
            row.status, row.reviewed_by = status, user.email
            if notes:
                row.notes = notes
            audit.record(
                session, user.email, "candidate.updated", None, candidate=candidate_id, status=status
            )
        return back("/candidates")

    @web.get("/signals", response_class=HTMLResponse)
    def signals(request: Request, days: int = 7) -> HTMLResponse:
        require_user(request)
        today = to_local(app.clock.now(), app.tz).date()
        with app.db.session() as session:
            data = summarize(session, end=today, days=max(1, min(days, 90)), max_dims=20)
        return render(request, "signals.html", {"data": data, "days": days})

    @web.get("/reports", response_class=HTMLResponse)
    def reports(request: Request) -> HTMLResponse:
        require_user(request)
        with app.db.session() as session:
            rows = list(session.scalars(select(ReportRow).order_by(ReportRow.created_at.desc()).limit(100)))
        return render(request, "reports.html", {"rows": rows})

    @web.get("/reports/{report_id}", response_class=HTMLResponse)
    def report(request: Request, report_id: str) -> HTMLResponse:
        require_user(request)
        with app.db.session() as session:
            row = session.get(ReportRow, report_id)
        if row is None:
            raise NotFoundError("report not found")
        return render(request, "report.html", {"report": row})

    @web.get("/audit", response_class=HTMLResponse)
    def audit_log(request: Request) -> HTMLResponse:
        require_user(request)
        with app.db.session() as session:
            rows = list(session.scalars(select(AuditRow).order_by(AuditRow.id.desc()).limit(300)))
            ok, bad = audit.verify_chain(session)
        return render(request, "audit.html", {"rows": rows, "chain_ok": ok, "bad_id": bad})

    @web.get("/jobs", response_class=HTMLResponse)
    def jobs(request: Request, msg: str | None = None) -> HTMLResponse:
        require_user(request)
        with app.db.session() as session:
            rows = list(session.scalars(select(JobRunRow).order_by(JobRunRow.id.desc()).limit(60)))
            contacts = session.scalar(select(func.count()).select_from(ContactRow)) or 0
        return render(
            request,
            "jobs.html",
            {
                "rows": rows,
                "jobs": JOBS,
                "msg": msg,
                "contacts": contacts,
                "schedule": cfg.schedule.model_dump(),
            },
        )

    @web.post("/jobs/{name}/run")
    def run_job(request: Request, name: str, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, "admin")
        if name not in JOBS:
            raise HTTPException(404)

        def _run() -> None:
            try:
                pipeline.run_job(name)
            except Exception:
                log.exception("manual job %s failed", name)

        threading.Thread(target=_run, name=f"job-{name}", daemon=True).start()
        with app.db.session() as session:
            audit.record(session, user.email, "job.started_manually", None, job=name)
        return back("/jobs", f"Started {name}")

    @web.post("/pause")
    def pause(request: Request, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            set_setting(session, PAUSE_KEY, True, actor=user.email)
            audit.record(session, user.email, "system.paused", None)
        return back("/", "Publishing paused")

    @web.post("/resume")
    def resume(request: Request, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, "admin")
        with app.db.session() as session:
            set_setting(session, PAUSE_KEY, False, actor=user.email)
            audit.record(session, user.email, "system.resumed", None)
        return back("/", "Publishing resumed")

    # ------------------------------------------------------------------ public endpoints

    @web.get("/healthz")
    def healthz() -> JSONResponse:
        with app.db.session() as session:
            paused = is_paused(session, cfg.project.paused)
        return JSONResponse({"status": "ok", "version": __version__, "paused": paused})

    @web.get("/unsubscribe/{token}", response_class=HTMLResponse)
    def unsubscribe_page(request: Request, token: str) -> HTMLResponse:
        if token == "preview":  # noqa: S105 - placeholder path, not a secret
            return render(
                request,
                "message.html",
                {"title": "Unsubscribe link preview", "message": "Recipients get their personal link here."},
            )
        return render(request, "unsubscribe.html", {"token": token, "done": False})

    @web.post("/unsubscribe/{token}", response_class=HTMLResponse)
    def unsubscribe(request: Request, token: str) -> HTMLResponse:
        with app.db.session() as session:
            row = session.scalars(select(ContactRow).where(ContactRow.unsubscribe_token == token)).first()
            if row is not None and row.unsubscribed_at is None:
                row.unsubscribed_at = utcnow()
                audit.record(
                    session,
                    "recipient",
                    "contact.unsubscribed",
                    None,
                    contact_id=row.id,
                    audience=row.audience,
                )
        return render(request, "unsubscribe.html", {"token": token, "done": True})

    @web.post("/webhooks/slack")
    async def slack_interactivity(request: Request) -> Response:
        secret = _slack_secret(cfg)
        if not secret:
            raise HTTPException(404)
        raw = await request.body()
        ts = request.headers.get("X-Slack-Request-Timestamp", "0")
        signature = request.headers.get("X-Slack-Signature", "")
        if not ts.isdigit() or abs(time.time() - int(ts)) > 300:
            raise HTTPException(401, "stale request")
        expected = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise HTTPException(401, "bad signature")
        payload = json.loads(parse_qs(raw.decode()).get("payload", ["{}"])[0])
        action = (payload.get("actions") or [{}])[0]
        slack_user = (payload.get("user") or {}).get("id", "")
        user = next((u for u in cfg.auth.users if u.slack_user_id and u.slack_user_id == slack_user), None)
        if user is None:
            return JSONResponse(
                {
                    "response_type": "ephemeral",
                    "replace_original": False,
                    "text": "Your Slack account is not linked to a dashboard user "
                    "(auth.users[].slack_user_id).",
                }
            )
        try:
            data = app.approvals.read_token(action.get("value", ""))
            with app.db.session() as session:
                if action.get("action_id") == "ma_approve" and data.get("p") == "approve":
                    app.approvals.approve(session, str(data["i"]), user.email, str(data.get("h")))
                    text = f"Approved by {user.name or user.email}."
                elif action.get("action_id") == "ma_reject" and data.get("p") == "reject":
                    app.approvals.reject(session, str(data["i"]), user.email, "rejected in Slack")
                    text = f"Rejected by {user.name or user.email}."
                else:
                    raise ApprovalError("unknown action")
        except MarketingAgentError as exc:
            return JSONResponse(
                {"response_type": "ephemeral", "replace_original": False, "text": f"Not done: {exc}"}
            )
        return JSONResponse({"replace_original": False, "text": text})

    return web


def _local_path(target: str) -> str:
    """Where to go after signing in: a path on this dashboard, never another site. Browsers read '//host'
    and '/\\host' as addresses of other sites."""
    return target if target.startswith("/") and not target.startswith(("//", "/\\")) else "/"


def _slack_secret(cfg: Any) -> str | None:
    for conf in cfg.approvals.notifiers.values():
        if conf.type == "slack" and conf.enabled and conf.settings.get("signing_secret"):
            return str(conf.settings["signing_secret"])
    return None
