"""The dashboard. Four pages, each the answer to one question: Today (what goes out, and does it need me?),
Plan (what are we working towards?), Results (what did it bring?) and Team (who does what, and when?). Around
them: one message with everything about it, places to reach, the log, signed approval links, Slack
interactivity and unsubscribe handling."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy import func, select
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from marketing_agent import __version__, audit
from marketing_agent.app import App
from marketing_agent.clock import local_to_utc, to_local
from marketing_agent.db import AuditRow, CandidateRow, ContactRow, ItemRow, JobRunRow, ReportRow, utcnow
from marketing_agent.errors import ApprovalError, ConfigError, MarketingAgentError, NotFoundError
from marketing_agent.measurement import metric_name
from marketing_agent.models import (
    TROUBLE_STATUSES,
    WAITING_FOR_DRAFT,
    ActionKind,
    CheckReport,
    Content,
    ItemStatus,
)
from marketing_agent.pictures import library_for, limits_for, problem_with
from marketing_agent.pipeline import JOBS, Pipeline
from marketing_agent.rendering import EmailLook, footer_text, letter_to_html, page_markdown_to_html
from marketing_agent.repository import (
    PAUSE_KEY,
    content_of,
    get_item,
    is_paused,
    set_setting,
    status_counts,
)
from marketing_agent.utm import strip_utm
from marketing_agent.web import words
from marketing_agent.web.auth import (
    LOCAL_HOSTS,
    check_csrf,
    csrf_token,
    current_user,
    require_role,
    require_user,
    verify_password,
)
from marketing_agent.web.views import Views

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
STATIC = HERE / "static"
DECIDERS = ("approver", "admin")
CANDIDATE_STATUSES = {
    "new": "New",
    "shortlisted": "Worth a try",
    "contacted": "Contacted",
    "listed": "We are there",
    "rejected": "Not for us",
}
ROOMS = (
    ("today", "Today", "/"),
    ("plan", "Plan", "/plan"),
    ("results", "Results", "/results"),
    ("team", "Team", "/team"),
)
NO_SUCH_PAGE = {
    "title": "There is no such page",
    "message": "The address may be old, or what it showed was removed.",
}
PERIODS = (7, 28, 90)
PILE = 4  # how many waiting messages Today shows as pictures behind the one in front
EDITABLE = {
    ItemStatus.PENDING_APPROVAL.value,
    ItemStatus.NEEDS_ATTENTION.value,
    ItemStatus.CHECK_FAILED.value,
    ItemStatus.SCHEDULED.value,
}


class Draft:
    """The edit form: what a person may change about a message."""

    def __init__(
        self,
        body: str = Form(...),
        subject: str = Form(""),
        preheader: str = Form(""),
        headline: str = Form(""),
        cta_label: str = Form(""),
        sign_off: str = Form(""),
        footer_note: str = Form(""),
        hashtags: str = Form(""),
        recipient: str = Form(""),
        asset_ids: list[str] = Form(default=[]),
    ) -> None:
        self.body = body
        self.subject = subject
        self.preheader = preheader
        self.headline = headline
        self.cta_label = cta_label
        self.sign_off = sign_off
        self.footer_note = footer_note
        self.hashtags = hashtags
        self.recipient = recipient
        self.asset_ids = asset_ids


def page_templates() -> Jinja2Templates:
    """The templates, with what the dashboard's pages and the interview's share."""
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters.update(
        markdown=page_markdown_to_html,
        letter=letter_to_html,
        post=post_html,
        plain=words.plain,
        sentence=words.sentence,
        full=words.full,
    )
    templates.env.globals.update(words=words, assets_stamp=assets_stamp())
    return templates


def create_app(app: App, pipeline: Pipeline | None = None, *, on_timer: bool = True) -> FastAPI:
    """``on_timer``: whether the jobs run on their schedule in this process; the Team page tells people."""
    cfg = app.cfg
    pipeline = pipeline or Pipeline(app)
    views = Views(app, on_timer=on_timer)

    def files_as_they_are() -> None:
        """What someone changed in the project's files shows on the next page, not only after the next job."""
        try:
            app.refresh()
        except ConfigError:  # the next job stops at it and says so on the Team page
            log.debug("a changed file cannot be used yet", exc_info=True)

    web = FastAPI(
        title="marketing-agent",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(files_as_they_are)],
    )
    web.state.app = app
    web.state.pipeline = pipeline
    # Browsers send a host's cookies to all its ports, so two projects open side by side need two names.
    project_id = hashlib.sha256(f"{cfg.project.name}|{cfg.base_dir}".encode()).hexdigest()[:8]
    web.add_middleware(
        SessionMiddleware,
        secret_key=hashlib.sha256(b"marketing-agent/session/" + cfg.project.secret_key.encode()).hexdigest(),
        session_cookie=f"ma_session_{project_id}",
        max_age=cfg.auth.session_hours * 3600,
        same_site="lax",
        https_only=cfg.project.public_base_url.startswith("https://"),
    )
    if cfg.auth.mode == "none":
        # Everyone who reaches it is an admin, so only requests addressed to localhost are answered.
        web.add_middleware(TrustedHostMiddleware, allowed_hosts=list(LOCAL_HOSTS))
    web.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
    templates = page_templates()
    templates.env.filters["local"] = lambda dt, fmt="%a %d %b %Y, %H:%M": (
        f"{to_local(dt, app.tz):{fmt}}" if dt else "—"
    )
    templates.env.filters["metric"] = metric_name
    templates.env.globals.update(
        project=cfg.project,
        version=__version__,
        look=EmailLook.of(cfg.brand, app.kb.facts.product.name),
        rooms=ROOMS,
        cfg=cfg,
        place=lambda channel: words.place(cfg, channel),
    )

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
    async def domain_error(request: Request, exc: MarketingAgentError) -> Response:
        item_id = request.path_params.get("item_id")
        if isinstance(exc, NotFoundError):
            return render(request, "message.html", NO_SUCH_PAGE, status=404)
        if request.method == "POST" and item_id:
            return back(request, f"/items/{item_id}", words.sentence(str(exc)), error=True)
        return render(
            request, "message.html", {"title": "That did not work", "message": str(exc)}, status=400
        )

    @web.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        """A browser gets a page that says what to do; everything else gets the reason as JSON."""
        if exc.headers and "Location" in exc.headers:
            return RedirectResponse(exc.headers["Location"], status_code=exc.status_code)
        if "text/html" not in request.headers.get("accept", ""):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        title, message = {
            400: ("That did not work", f"{words.sentence(exc.detail)}. Nothing was changed."),
            403: ("Only approvers can do this", "You may look at everything. An admin can let you decide."),
        }.get(exc.status_code, ("That did not work", str(exc.detail)))
        ctx = NO_SUCH_PAGE if exc.status_code == 404 else {"title": title, "message": message}
        return render(request, "message.html", ctx, status=exc.status_code)

    def render(request: Request, template: str, ctx: dict[str, Any], status: int = 200) -> HTMLResponse:
        user = current_user(request)
        with app.db.session() as session:
            paused = is_paused(session, cfg.project.paused)
            counts = status_counts(session)
        base = {
            "at": request.scope.get("root_path", ""),
            "user": user,
            "can_decide": user is not None and user.role in DECIDERS,
            "is_admin": user is not None and user.role == "admin",
            "csrf": csrf_token(request),
            "paused": paused,
            "waiting": sum(counts.get(s.value, 0) for s in (ItemStatus.PENDING_APPROVAL, *TROUBLE_STATUSES)),
            "auth_mode": cfg.auth.mode,
            "flash": request.session.pop("flash", None),
            "room": None,
        }
        return templates.TemplateResponse(request, template, {**base, **ctx}, status_code=status)

    def back(
        request: Request,
        path: str,
        message: str = "",
        *,
        error: bool = False,
        undo: tuple[str, str] | None = None,
    ) -> RedirectResponse:
        """Go to a page and say there what happened. ``undo`` is the address and label of a button that takes
        it back."""
        if message:
            text = words.sentence(message[:600])
            request.session["flash"] = {"text": text, "error": error, "undo": undo}
        return RedirectResponse(f"{request.scope.get('root_path', '')}{path}", status_code=303)

    # ------------------------------------------------------------------ signing in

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
        return back(request, _local_path(next))

    @web.post("/logout")
    def logout(request: Request, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        request.session.clear()
        return back(request, "/login")

    # ------------------------------------------------------------------ today

    @web.get("/", response_class=HTMLResponse)
    def today(request: Request, show: str = "") -> HTMLResponse:
        user = require_user(request)
        with app.db.session() as session:
            desk = views.desk(session)
            front = next((i for i in desk if i.id == show), desk[0] if desk else None)
            others = [i for i in desk if i is not front]
            road = views.road(session)
            standing = views.standing(session)
            sent = views.sent(session)
            title, under = views.statement(session, desk, may_decide=user.role in DECIDERS)
            ctx = {
                "room": "today",
                "title": title,
                "under": under,
                "r": views.review(session, front) if front else None,
                "others": [views.review(session, i) for i in others[:PILE]],
                "more": [views.card(i) for i in others[PILE:]],
                "road": road,
                "columns": views.road_columns(road),
                "standing": standing,
                "sent": sent,
                "let_go": views.let_go(session),
                "anything_out": bool(standing or sent or any(d.cards for d in road)),
                "working": views.working(session),
                "stamp": _digest(views.stamp(session)),
            }
        return render(request, "today.html", ctx)

    @web.get("/pulse")
    def pulse(request: Request) -> JSONResponse:
        """Open pages ask this now and then, to say when something new has arrived."""
        require_user(request)
        with app.db.session() as session:
            return JSONResponse({"stamp": _digest(views.stamp(session)), "working": views.working(session)})

    @web.post("/work")
    def work(request: Request, csrf: str = Form("")) -> Response:
        """Plan and write now, instead of waiting for the next time on the schedule."""
        check_csrf(request, csrf)
        user = require_role(request, "admin")
        start_jobs(user.email, ["plan", "prepare"])
        return back(request, "/")

    def start_jobs(actor: str, names: list[str]) -> None:
        with app.db.session() as session:
            before = session.scalar(select(func.max(JobRunRow.id))) or 0
            for name in names:
                audit.record(session, actor, "job.started_manually", None, job=name)

        def _run() -> None:
            for name in names:
                try:
                    pipeline.run_job(name)
                except Exception:
                    log.exception("manual job %s failed", name)
                    return

        threading.Thread(target=_run, name=f"job-{names[0]}", daemon=True).start()
        # Give the run a moment to record itself, so that the next page already says the team is at work.
        for _ in range(30):
            with app.db.session() as session:
                if (session.scalar(select(func.max(JobRunRow.id))) or 0) > before:
                    return
            time.sleep(0.05)

    web.state.start_jobs = start_jobs

    # ------------------------------------------------------------------ one message

    @web.get("/items/{item_id}", response_class=HTMLResponse)
    def item_page(request: Request, item_id: str, edit: bool = False) -> HTMLResponse:
        user = require_user(request)
        with app.db.session() as session:
            item = get_item(session, item_id)
            log_rows = session.scalars(
                select(AuditRow).where(AuditRow.item_id == item_id).order_by(AuditRow.id)
            )
            review = views.review(session, item)
            ctx = {
                "r": review,
                "says": views.says(item, review.card, may_decide=user.role in DECIDERS),
                "log": [views.entry(row) for row in log_rows],
                "approver": app.approvals.approver_for(item.scheduled_for),
            }
            if review.card.tone == "writing":  # follow it until the text is there
                ctx |= {"stamp": _digest(views.stamp(session)), "working": review.at_work, "follow": True}
        editable = item.status in EDITABLE and item.content is not None and user.role in DECIDERS
        return render(
            request,
            "item.html",
            {
                **ctx,
                "editable": editable,
                "editing": edit and editable,
                "assets": library_for(app, item.kind, item.channel)
                if item.kind in (ActionKind.SOCIAL_POST.value, ActionKind.EMAIL_CAMPAIGN.value)
                else [],
            },
        )

    @web.post("/items/{item_id}/approve")
    def approve(
        request: Request,
        item_id: str,
        content_hash: str = Form(...),
        when: str = Form(""),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            if when:  # its planned time has passed, so the OK comes with a new one
                app.approvals.reschedule(session, item_id, user.email, _local_time(when))
            status = app.approvals.approve(session, item_id, user.email, content_hash)
            card = views.card(get_item(session, item_id))
        if status == ItemStatus.HANDED_OFF:
            return back(request, f"/items/{item_id}", "It is yours to send now. The text is ready to copy.")
        return back(
            request,
            "/",
            f"OK. \u201c{card.title}\u201d {card.state}.",
            undo=(f"/items/{item_id}/withdraw", "Take the OK back"),
        )

    @web.post("/items/{item_id}/reject")
    def reject(request: Request, item_id: str, reason: str = Form(""), csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            app.approvals.reject(session, item_id, user.email, reason.strip())
            title = views.card(get_item(session, item_id)).title
        return back(
            request,
            "/",
            f"\u201c{title}\u201d will not go out."
            + (" The planner takes your reason into account." if reason.strip() else ""),
            undo=(f"/items/{item_id}/restore", "Bring it back"),
        )

    @web.post("/items/{item_id}/withdraw")
    def withdraw(request: Request, item_id: str, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            taken = get_item(session, item_id).status == ItemStatus.HANDED_OFF.value
            app.approvals.withdraw(session, item_id, user.email)
        done = "It is back." if taken else "Stopped. It does not go out until someone says OK to it."
        return back(request, f"/items/{item_id}", done)

    @web.post("/items/{item_id}/restore")
    def restore(request: Request, item_id: str, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            app.approvals.restore(session, item_id, user.email)
        return back(request, f"/items/{item_id}", "It is back.")

    @web.post("/items/{item_id}/reschedule")
    def reschedule(request: Request, item_id: str, when: str = Form(...), csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            before = get_item(session, item_id).scheduled_for
            after = app.approvals.reschedule(session, item_id, user.email, _local_time(when))
        told = f"Moved to {views.moment(after)}."
        if to_local(before, app.tz).date() != to_local(after, app.tz).date():
            told += f" It was written for {before.astimezone(app.tz):%A}: do its words still fit?"
        return back(request, f"/items/{item_id}", told)

    def _local_time(value: str) -> datetime:
        try:
            return local_to_utc(datetime.fromisoformat(value), app.tz)
        except ValueError as exc:
            raise ApprovalError("could not read that date and time") from exc

    @web.post("/items/{item_id}/retry")
    def retry(request: Request, item_id: str, csrf: str = Form("")) -> Response:
        """Hand a retention template whose hand-off failed to the product again."""
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            if get_item(session, item_id).kind != ActionKind.RETENTION_MESSAGE.value:
                raise ApprovalError("only messages your product sends are handed over again this way")
            app.approvals.reschedule(session, item_id, user.email, app.clock.now() + timedelta(seconds=5))
        return back(request, f"/items/{item_id}", "It goes to your product with the next send.")

    def edited(item: ItemRow, draft: Draft) -> Content:
        """The form as content. What a person cannot change there, such as where the button leads, stays."""
        chosen = (app.kb.asset(asset_id) for asset_id in draft.asset_ids)
        before = content_of(item)
        cta_url = before.cta_url if before else None  # the link comes from the brief, not the form
        return Content(
            subject=draft.subject.strip() or None,
            preheader=draft.preheader.strip() or None,
            headline=draft.headline.strip() or None,
            body=draft.body.replace("\r\n", "\n").strip(),
            cta_label=(draft.cta_label.strip() or None) if cta_url else None,
            cta_url=cta_url,
            sign_off=draft.sign_off.replace("\r\n", "\n").strip() or None,
            footer_note=draft.footer_note.strip() or None,
            hashtags=[t.strip().lstrip("#") for t in draft.hashtags.replace(",", " ").split() if t.strip()],
            media=[asset.media(item.language) for asset in chosen if asset],
            recipient=draft.recipient.strip() or None,
            picture_idea=before.picture_idea if before else None,
        )

    @web.post("/items/{item_id}/edit")
    def edit(
        request: Request, item_id: str, draft: Annotated[Draft, Depends()], csrf: str = Form("")
    ) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            item = get_item(session, item_id)
            session.expunge(item)
        content = pipeline.writer.tag(item, edited(item, draft))

        def check(row: ItemRow, c: Content) -> Any:
            return pipeline.checker.check(row, c)

        with app.db.session() as session:
            report = app.approvals.edit(session, item_id, user.email, content, check)
        return checked(request, item_id, report, "Saved.")

    def checked(request: Request, item_id: str, report: CheckReport, done: str) -> Response:
        """Back to a message that was checked again: what was done, and how it stands now."""
        if report.blocking:
            still = f"{done} Something still keeps it from going out."
            return back(request, f"/items/{item_id}", still, error=True)
        rest = "The checker objects to something; you decide." if report.doubts else "It needs your OK."
        return back(request, f"/items/{item_id}", f"{done} {rest}")

    @web.post("/items/{item_id}/picture")
    def picture(
        request: Request,
        item_id: str,
        asset_id: str = Form(""),
        url: str = Form(""),
        alt: str = Form(""),
        ai_generated: bool = Form(False),
        csrf: str = Form(""),
    ) -> Response:
        """Give a message its picture: one from the library, or one on the web, which joins the library."""
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            item = get_item(session, item_id)
            session.expunge(item)
        content = content_of(item)
        if content is None:
            raise ApprovalError("it has no text yet that a picture could go with")
        asset = app.kb.asset(asset_id)
        if asset is None:
            url, alt = url.strip(), " ".join(alt.split())[:300]
            if not url or not alt:
                raise ApprovalError("give the picture's address, and say in a few words what it shows")
            if problem := problem_with(url, limits_for(app.cfg, item.kind, item.channel)):
                raise ApprovalError(problem)
            asset = app.add_picture(url, alt, item.language, ai_generated=ai_generated)
            with app.db.session() as session:
                audit.record(session, user.email, "picture.added", item_id, reason=alt)
        content = content.model_copy(update={"media": [asset.media(item.language)]})
        with app.db.session() as session:
            report = app.approvals.edit(
                session,
                item_id,
                user.email,
                content,
                pipeline.checker.check_picture,
                action="item.picture_chosen",
            )
        return checked(request, item_id, report, "The picture is in.")

    @web.post("/items/{item_id}/take")
    def take(request: Request, item_id: str, content_hash: str = Form(...), csrf: str = Form("")) -> Response:
        """Give a post that lacks only its picture to the person, who posts it with one of their own."""
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            app.approvals.take(session, item_id, user.email, content_hash)
        return back(request, f"/items/{item_id}", "It is yours to post now. The text is ready to copy.")

    @web.post("/items/{item_id}/preview", response_class=HTMLResponse)
    def preview(
        request: Request, item_id: str, draft: Annotated[Draft, Depends()], csrf: str = Form("")
    ) -> HTMLResponse:
        """The message as its reader would see it with the text in the form, which nothing saves."""
        check_csrf(request, csrf)
        require_role(request, *DECIDERS)
        with app.db.session() as session:
            item = get_item(session, item_id)
            ctx = {"card": views.card(item), "pic": views.picture(item, edited(item, draft))}
        return templates.TemplateResponse(request, "_reader.html", ctx)

    @web.post("/items/{item_id}/ask")
    def ask(request: Request, item_id: str, wish: str = Form(""), csrf: str = Form("")) -> Response:
        """Let the writer redo the draft the way a person asked for."""
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            app.approvals.ask_for_change(session, item_id, user.email, wish[:2000])
        write_now(item_id)
        return back(request, f"/items/{item_id}")

    @web.post("/items/{item_id}/write")
    def write(request: Request, item_id: str, csrf: str = Form("")) -> Response:
        """Write one message now, instead of waiting for the writer's next turn."""
        check_csrf(request, csrf)
        require_role(request, *DECIDERS)
        with app.db.session() as session:
            status = ItemStatus(get_item(session, item_id).status)
        if status in WAITING_FOR_DRAFT:
            write_now(item_id)
        return back(request, f"/items/{item_id}")

    def write_now(item_id: str) -> None:
        def _write() -> None:
            try:
                pipeline.prepare_one(item_id)
            except MarketingAgentError as exc:  # it stays with the writer, who tries again on schedule
                log.warning("writing %s failed: %s", item_id, exc)
                pipeline.record_error(item_id, str(exc))
            finally:
                views.writing.discard(item_id)

        if item_id in views.writing:
            return
        views.writing.add(item_id)
        writer = threading.Thread(target=_write, name=f"write-{item_id[:8]}", daemon=True)
        writer.start()
        writer.join(timeout=1.5)  # a quick model is done by now, and the next page shows the new text

    @web.post("/items/{item_id}/remember")
    def remember(request: Request, item_id: str, fact: str = Form(""), csrf: str = Form("")) -> Response:
        """The checker doubted something that is true: keep it with the facts and check the message again."""
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        fact = " ".join(fact.split())[:500]
        if not fact:
            raise ApprovalError("say in one sentence what is true")
        app.remember(fact)
        with app.db.session() as session:
            audit.record(session, user.email, "knowledge.added", item_id, reason=fact)
        with app.db.session() as session:
            report = app.approvals.recheck(session, item_id, user.email, pipeline.check)
        return checked(request, item_id, report, "Remembered.")

    @web.post("/items/{item_id}/test")
    def send_test(request: Request, item_id: str, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        pipeline.publisher.send_test(item_id, [user.email], user.email)
        return back(request, f"/items/{item_id}", f"A test is on its way to {user.email}.")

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
            return back(request, f"/login?next=/decide/{token}")  # type: ignore[return-value]
        with app.db.session() as session:
            review = views.review(session, item)
        return render(
            request,
            "decide.html",
            {
                "token": token,
                "purpose": data["p"],
                "r": review,
                "actor": words.actor(cfg, actor),
                "stale": data.get("h") != item.content_hash
                or item.status != ItemStatus.PENDING_APPROVAL.value,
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
                message = "Thank you, it has your OK."
            elif data["p"] == "reject":
                app.approvals.reject(session, item.id, actor, reason or "rejected via link")
                message = "It will not go out."
            else:
                raise HTTPException(400)
        return render(
            request,
            "message.html",
            {"title": message, "message": "You can close this page.", "link": f"/items/{item.id}"},
        )

    # ------------------------------------------------------------------ plan, results, team

    @web.get("/plan", response_class=HTMLResponse)
    def plan(request: Request) -> HTMLResponse:
        require_user(request)
        with app.db.session() as session:
            title, under = views.headline()
            ctx = {
                "room": "plan",
                "title": title,
                "under": under,
                "year": views.year(),
                "ahead": views.ahead(session),
                "programs": views.programs(session),
                "working": views.working(session),
                "stamp": _digest(views.stamp(session)),
                "places": views.new_places(session),
            }
        return render(request, "plan.html", ctx)

    @web.get("/results", response_class=HTMLResponse)
    def results_page(request: Request, days: int = 7) -> HTMLResponse:
        require_user(request)
        days = days if days in PERIODS else PERIODS[0]
        with app.db.session() as session:
            ctx = views.results(session, days)
        return render(request, "results.html", {"room": "results", "days": days, "periods": PERIODS, **ctx})

    @web.get("/reports/{report_id}", response_class=HTMLResponse)
    def report(request: Request, report_id: str) -> HTMLResponse:
        require_user(request)
        with app.db.session() as session:
            row = session.get(ReportRow, report_id)
        if row is None:
            raise NotFoundError("report not found")
        return render(request, "report.html", {"room": "results", "report": row})

    @web.get("/team", response_class=HTMLResponse)
    def team(request: Request) -> HTMLResponse:
        require_user(request)
        with app.db.session() as session:
            ctx = {
                "room": "team",
                "members": views.team(session),
                "working": views.working(session),
                "stamp": _digest(views.stamp(session)),
                "contacts": session.scalar(select(func.count()).select_from(ContactRow)) or 0,
                "places": views.new_places(session),
            }
        return render(
            request,
            "team.html",
            {**ctx, "on_timer": on_timer, "connections": views.connections(), "needs": views.next_steps()},
        )

    @web.post("/jobs/{name}/run")
    def run_job(request: Request, name: str, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, "admin")
        if name not in JOBS:
            raise HTTPException(404)
        start_jobs(user.email, [name])
        return back(request, "/team")

    @web.get("/log", response_class=HTMLResponse)
    def audit_log(request: Request) -> HTMLResponse:
        require_user(request)
        with app.db.session() as session:
            rows = session.scalars(select(AuditRow).order_by(AuditRow.id.desc()).limit(300))
            entries = views.log(session, rows)
            ok, bad = audit.verify_chain(session)
        return render(
            request, "log.html", {"room": "team", "entries": entries, "chain_ok": ok, "bad_id": bad}
        )

    @web.get("/places", response_class=HTMLResponse)
    def places(request: Request, status: str = "new") -> HTMLResponse:
        require_user(request)
        with app.db.session() as session:
            stmt = select(CandidateRow).order_by(
                CandidateRow.relevance.desc(), CandidateRow.created_at.desc()
            )
            if status in CANDIDATE_STATUSES:
                stmt = stmt.where(CandidateRow.status == status)
            rows = list(session.scalars(stmt.limit(300)))
        return render(
            request,
            "places.html",
            {"room": "plan", "rows": rows, "status": status, "statuses": CANDIDATE_STATUSES},
        )

    @web.post("/places/{candidate_id}")
    def update_place(
        request: Request,
        candidate_id: str,
        status: str = Form(...),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        if status not in CANDIDATE_STATUSES:
            raise HTTPException(400)
        with app.db.session() as session:
            row = session.get(CandidateRow, candidate_id)
            if row is None:
                raise NotFoundError("this place is not on the list")
            before, name = row.status, row.name
            row.status, row.reviewed_by = status, user.email
            audit.record(
                session, user.email, "candidate.updated", None, candidate=candidate_id, status=status
            )
        return back(request, f"/places?status={before}", f"{name}: {CANDIDATE_STATUSES[status].lower()}.")

    @web.post("/pause")
    def pause(request: Request, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, *DECIDERS)
        with app.db.session() as session:
            set_setting(session, PAUSE_KEY, True, actor=user.email)
            audit.record(session, user.email, "system.paused", None)
        return back(request, "/")

    @web.post("/resume")
    def resume(request: Request, csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        user = require_role(request, "admin")
        with app.db.session() as session:
            set_setting(session, PAUSE_KEY, False, actor=user.email)
            audit.record(session, user.email, "system.resumed", None)
        return back(request, "/", "Messages go out again.")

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
        return goodbye(request, token, done=False)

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
        return goodbye(request, token, done=True)

    def goodbye(request: Request, token: str, *, done: bool) -> HTMLResponse:
        """The one page recipients see: in their language, without anything of the dashboard around it."""
        with app.db.session() as session:
            row = session.scalars(select(ContactRow).where(ContactRow.unsubscribe_token == token)).first()
            language = (row.language if row else None) or cfg.project.languages[0]
        nobody = {"user": None, "can_decide": False, "is_admin": False}
        ctx = {"token": token, "done": done, "language": language, "t": footer_text(language, cfg.brand)}
        return render(request, "unsubscribe.html", {**ctx, **nobody})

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
                    text = f"{user.name or user.email} said OK."
                elif action.get("action_id") == "ma_reject" and data.get("p") == "reject":
                    app.approvals.reject(session, str(data["i"]), user.email, "rejected in Slack")
                    text = f"{user.name or user.email} said no. It will not go out."
                else:
                    raise ApprovalError("unknown action")
        except MarketingAgentError as exc:
            return JSONResponse(
                {"response_type": "ephemeral", "replace_original": False, "text": f"Not done: {exc}"}
            )
        return JSONResponse({"replace_original": False, "text": text})

    return web


_URL = re.compile(r"https?://[^\s<>\"']+")
_HASHTAG = re.compile(r"(?<![\w&/])#(\w+)")


def post_html(text: str) -> Markup:
    """A post the way networks show it: links shortened to what people read, hashtags marked. The link opens
    without its UTM tags, so looking at a preview does not count as a visit from the post."""

    def plain(part: str) -> str:
        return _HASHTAG.sub(r'<span class="tag">#\1</span>', str(escape(part)))

    out, last = [], 0
    for match in _URL.finditer(text):
        url = match.group().rstrip(".,;:!?)")
        parts = urlsplit(url)
        label = (parts.hostname or "").removeprefix("www.") + parts.path.rstrip("/")
        label = label if len(label) <= 42 else f"{label[:41]}…"
        out.append(plain(text[last : match.start()]))
        out.append(
            str(
                Markup('<a href="{}" title="{}" target="_blank" rel="noopener noreferrer">{}</a>').format(
                    strip_utm(url), url, label
                )
            )
        )
        last = match.start() + len(url)
    out.append(plain(text[last:]))
    return Markup("".join(out))  # noqa: S704 - every part is escaped above


def assets_stamp() -> str:
    """Changes with the stylesheet and the script, so browsers never mix an old one with a new page."""
    return _digest("".join((STATIC / name).read_text(encoding="utf-8") for name in ("style.css", "app.js")))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _local_path(target: str) -> str:
    """Where to go after signing in: a path on this dashboard, never another site. Browsers read '//host'
    and '/\\host' as addresses of other sites."""
    return target if target.startswith("/") and not target.startswith(("//", "/\\")) else "/"


def _slack_secret(cfg: Any) -> str | None:
    for conf in cfg.approvals.notifiers.values():
        if conf.type == "slack" and conf.enabled and conf.settings.get("signing_secret"):
            return str(conf.settings["signing_secret"])
    return None
