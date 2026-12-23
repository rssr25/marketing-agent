"""The guided interview in the browser: ``marketing-agent onboard <folder>``.

It runs on localhost only, for one person setting up a project, before any config exists. Requests must
name a localhost host (so that a web page cannot reach it through DNS rebinding), and every form carries a
CSRF token.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import UploadFile
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from marketing_agent import __version__
from marketing_agent.errors import MarketingAgentError, OnboardingError, ReplyCutOff
from marketing_agent.llm import LLMProvider
from marketing_agent.onboarding.agent import KEY_VARIABLES, Onboarder, build_onboarding_provider
from marketing_agent.onboarding.models import Answer, ModelChoice, OnboardingState, SourceRecord
from marketing_agent.onboarding.project import create_project, existing, render_project
from marketing_agent.onboarding.sources import (
    DOCUMENT_TYPES,
    SourceText,
    read_document,
    read_repository,
    read_website,
)
from marketing_agent.onboarding.store import OnboardingStore, env_values, set_env_values
from marketing_agent.rendering import page_markdown_to_html
from marketing_agent.web.auth import LOCAL_HOSTS, check_csrf, csrf_token

HERE = Path(__file__).resolve().parent.parent / "web"
STEPS = [
    ("model", "Model"),
    ("sources", "Sources"),
    ("interview", "Interview"),
    ("brand", "Brand kit"),
    ("plan", "Plan"),
    ("retention", "Retention"),
    ("review", "Review"),
]
BRAND_TYPES = (".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".pdf", ".ttf", ".otf", ".woff", ".woff2")
BRAND_TEXT_TYPES = (".pdf", ".docx", ".md", ".txt")
MAX_UPLOAD_BYTES = 25_000_000
MAX_BRAND_NOTES = 8_000
_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}){1,2}$")

ProviderFactory = Callable[[ModelChoice, str | None], LLMProvider]


def problem(exc: MarketingAgentError) -> str:
    """The error as the page shows it, with the way out when a reply hit the limit."""
    if isinstance(exc, ReplyCutOff):
        return (
            f"{exc}. Raise 'Longest reply' in the model step and try again; everything you entered is kept."
        )
    return str(exc)


def create_onboarding_app(
    root: Path,
    *,
    provider_factory: ProviderFactory | None = None,
    http_client: httpx.Client | None = None,
    today: Callable[[], date] = date.today,
    allowed_hosts: tuple[str, ...] = LOCAL_HOSTS,
) -> FastAPI:
    store = OnboardingStore(root)
    factory = provider_factory or build_onboarding_provider
    web = FastAPI(title="marketing-agent onboarding", docs_url=None, redoc_url=None, openapi_url=None)
    web.add_middleware(
        SessionMiddleware,
        secret_key=secrets.token_hex(32),
        session_cookie="ma_onboarding",
        same_site="strict",
    )
    web.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    web.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["markdown"] = page_markdown_to_html
    templates.env.globals["version"] = __version__
    providers: dict[str, LLMProvider] = {}

    @web.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; form-action 'self'; "
            "base-uri 'none'",
        )
        return response

    def render(request: Request, template: str, ctx: dict[str, Any], status: int = 200) -> HTMLResponse:
        state = ctx.get("state") or store.load()
        base = {
            "request": request,
            "csrf": csrf_token(request),
            "steps": STEPS,
            "current": state.step(),
            "folder": str(store.root),
            "state": state,
            "error": None,
        }
        return templates.TemplateResponse(
            request, f"onboarding/{template}", {**base, **ctx}, status_code=status
        )

    @web.exception_handler(MarketingAgentError)
    async def domain_error(request: Request, exc: MarketingAgentError) -> HTMLResponse:
        return render(request, "message.html", {"title": "That did not work", "message": str(exc)}, 400)

    def onboarder(state: OnboardingState) -> Onboarder:
        if state.model is None:
            raise OnboardingError("choose a model first")
        key = env_values(store.env_file).get(state.model.key_variable) if state.model.key_variable else None
        cache_key = f"{state.model.model_dump_json()}|{key or ''}"
        if cache_key not in providers:
            providers.clear()
            providers[cache_key] = factory(state.model, key)
        return Onboarder(providers[cache_key], today=today())

    def go(step: str) -> RedirectResponse:
        return RedirectResponse(f"/{step}", status_code=303)

    async def read_upload(upload: UploadFile) -> bytes:
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise OnboardingError(f"{upload.filename}: larger than {MAX_UPLOAD_BYTES // 1_000_000} MB")
        return data

    @web.get("/")
    def home() -> Response:
        return go(store.load().step())

    # ------------------------------------------------------------------ 1. model

    @web.get("/model", response_class=HTMLResponse)
    def model_form(request: Request) -> HTMLResponse:
        state = store.load()
        has_key = {p: bool(env_values(store.env_file).get(v)) for p, v in KEY_VARIABLES.items()}
        return render(request, "model.html", {"state": state, "has_key": has_key})

    @web.post("/model")
    def model_save(
        request: Request,
        provider: str = Form(...),
        model: str = Form(""),
        base_url: str = Form(""),
        api_key: str = Form(""),
        max_tokens: int = Form(24_000, ge=1_000, le=200_000),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        if provider not in ("openrouter", "anthropic", "openai_compatible", "offline"):
            raise HTTPException(400, "unknown provider")
        state = store.load()
        key_variable = KEY_VARIABLES.get(provider, "")
        api_key = api_key.strip()
        if (
            provider == "openai_compatible"
            and not api_key
            and not env_values(store.env_file).get(key_variable)
        ):
            key_variable = ""
        choice = ModelChoice(
            provider=provider,  # type: ignore[arg-type]
            model=model.strip(),
            base_url=base_url.strip() if provider == "openai_compatible" else "",
            key_variable=key_variable,
            max_tokens=max_tokens,
        )
        has_key = {p: bool(env_values(store.env_file).get(v)) for p, v in KEY_VARIABLES.items()}
        try:
            if api_key:
                set_env_values(store.env_file, {key_variable: api_key})
                has_key[provider] = True
            stored_key = env_values(store.env_file).get(key_variable) if key_variable else None
            candidate = factory(choice, stored_key)
            problems = candidate.check()
        except MarketingAgentError as exc:
            problems = [str(exc)]
        if problems:
            return render(
                request,
                "model.html",
                {"state": state, "has_key": has_key, "choice": choice, "error": "; ".join(problems)},
                status=400,
            )
        state.model = choice
        store.save(state)
        return go(state.step())

    # ------------------------------------------------------------------ 2. sources

    @web.get("/sources", response_class=HTMLResponse)
    def sources_form(request: Request) -> HTMLResponse:
        return render(request, "sources.html", {"document_types": ", ".join(DOCUMENT_TYPES)})

    @web.post("/sources")
    async def sources_read(request: Request) -> Response:
        form = await request.form()
        check_csrf(request, str(form.get("csrf", "")))
        state = store.load()
        if state.model is None:
            return go("model")
        state.description = str(form.get("description", "")).strip()
        state.website = str(form.get("website", "")).strip()
        state.repository = str(form.get("repository", "")).strip()
        removed = {str(v) for v in form.getlist("remove")}
        state.documents = [d for d in state.documents if d not in removed]
        try:
            for upload in form.getlist("documents"):
                if isinstance(upload, str) or not upload.filename:
                    continue
                data = await read_upload(upload)
                read_document(upload.filename, data)  # refuse what cannot be read before keeping it
                name = store.save_upload(store.uploads, upload.filename, data)
                if name not in state.documents:
                    state.documents.append(name)
            store.save(state)
            texts, skipped = _read_sources(state, store, http_client)
            profile = onboarder(state).draft_profile(texts)
        except MarketingAgentError as exc:
            store.save(state)
            return render(
                request,
                "sources.html",
                {"state": state, "document_types": ", ".join(DOCUMENT_TYPES), "error": problem(exc)},
                status=400,
            )
        store.save_sources(texts)
        state.sources = [
            SourceRecord(kind=t.kind, ref=t.ref, title=t.title, chars=len(t.text)) for t in texts
        ]
        state.skipped = skipped
        state.profile = profile
        state.answers = []
        state.interview_done = False
        state.plan = None
        state.plan_feedback = []
        state.retention = None
        state.retention_feedback = []
        store.save(state)
        return go("interview")

    # ------------------------------------------------------------------ 3. interview

    @web.get("/interview", response_class=HTMLResponse)
    def interview(request: Request) -> Response:
        state = store.load()
        if state.profile is None:
            return go(state.step())
        question = state.profile.open_questions[0] if state.profile.open_questions else None
        return render(request, "interview.html", {"state": state, "question": question})

    @web.post("/interview")
    def interview_answer(
        request: Request,
        action: str = Form(...),
        question_id: str = Form(""),
        question: str = Form(""),
        answer: str = Form(""),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        state = store.load()
        if state.profile is None:
            return go(state.step())
        if action == "done" and not answer.strip():
            state.interview_done = True
            store.save(state)
            return go(state.step())
        if action in ("note", "done"):
            if not answer.strip():
                return go("interview")
            entry = Answer(
                question_id=f"note_{len(state.answers) + 1}",
                question="A correction or addition from the team",
                answer=answer.strip(),
            )
        elif action in ("answer", "skip"):
            known = {q.id: q.question for q in state.profile.open_questions}
            if question_id not in known:
                return go("interview")
            skipped = action == "skip" or not answer.strip()
            entry = Answer(
                question_id=question_id,
                question=known[question_id],
                answer="" if skipped else answer.strip(),
                skipped=skipped,
            )
        else:
            raise HTTPException(400, "unknown action")
        answers = [*state.answers, entry]
        try:
            state.profile = onboarder(state).apply_answer(state.profile, answers)
        except MarketingAgentError as exc:
            current = next((q for q in state.profile.open_questions if q.id == question_id), None)
            return render(
                request,
                "interview.html",
                {"state": state, "question": current, "draft": answer, "error": problem(exc)},
                status=400,
            )
        state.answers = answers
        state.plan = None
        state.retention = None
        state.interview_done = state.interview_done or action == "done"
        store.save(state)
        return go("interview" if action != "done" else state.step())

    # ------------------------------------------------------------------ 4. brand kit

    @web.get("/brand", response_class=HTMLResponse)
    def brand_form(request: Request) -> HTMLResponse:
        return render(request, "brand.html", {"brand_types": ", ".join(BRAND_TYPES)})

    @web.post("/brand")
    async def brand_save(request: Request) -> Response:
        form = await request.form()
        check_csrf(request, str(form.get("csrf", "")))
        state = store.load()
        if form.get("action") == "none":
            state.brand.provided = False
            store.save(state)
            return go(state.step())
        colors = [c.strip() for c in re.split(r"[,\s]+", str(form.get("colors", ""))) if c.strip()]
        fonts = [f.strip() for f in str(form.get("fonts", "")).split(",") if f.strip()]
        notes = str(form.get("notes", "")).strip()
        logo_url = str(form.get("logo_url", "")).strip()
        try:
            bad = [c for c in colors if not _COLOR.match(c)]
            if bad:
                raise OnboardingError(f"colours must be hex codes like #1a2b3c: {', '.join(bad)}")
            if logo_url and not logo_url.startswith("https://"):
                raise OnboardingError("the logo for emails needs an https address that mail clients can load")
            files = list(state.brand.files)
            for upload in form.getlist("files"):
                if isinstance(upload, str) or not upload.filename:
                    continue
                suffix = Path(upload.filename).suffix.lower()
                if suffix not in BRAND_TYPES + BRAND_TEXT_TYPES:
                    raise OnboardingError(
                        f"{upload.filename}: use {', '.join(BRAND_TYPES)} or a guidelines document"
                    )
                data = await read_upload(upload)
                if suffix in BRAND_TEXT_TYPES:
                    try:
                        guide = read_document(upload.filename, data)
                    except OnboardingError:
                        if suffix != ".pdf":
                            raise
                        guide = None  # a logo or artwork as PDF: kept as a file, it has no text to read
                    if guide is not None:
                        notes = f"{notes}\n\n{guide.text}".strip()[:MAX_BRAND_NOTES]
                name = store.save_upload(store.brand, upload.filename, data)
                if name not in files:
                    files.append(name)
        except MarketingAgentError as exc:
            return render(
                request, "brand.html", {"brand_types": ", ".join(BRAND_TYPES), "error": str(exc)}, 400
            )
        if not (colors or fonts or notes or files or logo_url):
            return render(
                request,
                "brand.html",
                {
                    "brand_types": ", ".join(BRAND_TYPES),
                    "error": "add something from the kit, or choose 'No kit'",
                },
                400,
            )
        state.brand.provided = True
        state.brand.colors, state.brand.fonts, state.brand.files, state.brand.notes = (
            colors,
            fonts,
            files,
            notes,
        )
        state.brand.logo_url = logo_url
        state.plan = None
        store.save(state)
        return go(state.step())

    # ------------------------------------------------------------------ 5. plan

    @web.get("/plan", response_class=HTMLResponse)
    def plan_page(request: Request) -> Response:
        state = store.load()
        if state.profile is None or state.brand.provided is None:
            return go(state.step())
        return render(request, "plan.html", {"state": state})

    @web.post("/plan")
    def plan_draft(request: Request, feedback: str = Form(""), csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        state = store.load()
        if state.profile is None:
            return go(state.step())
        feedback = feedback.strip()
        try:
            state.plan = onboarder(state).draft_plan(
                state.profile,
                brand=state.brand,
                answers=state.answers,
                feedback=feedback,
                previous=state.plan if feedback else None,
            )
        except MarketingAgentError as exc:
            return render(request, "plan.html", {"state": state, "error": problem(exc)}, status=400)
        if feedback:
            state.plan_feedback.append(feedback)
        store.save(state)
        return go("plan")

    # ------------------------------------------------------------------ 6. retention

    @web.get("/retention", response_class=HTMLResponse)
    def retention_page(request: Request) -> Response:
        state = store.load()
        if state.profile is None or state.plan is None:
            return go(state.step())
        return render(request, "retention.html", {"state": state})

    @web.post("/retention")
    def retention_draft(request: Request, feedback: str = Form(""), csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        state = store.load()
        if state.profile is None or state.plan is None:
            return go(state.step())
        feedback = feedback.strip()
        try:
            state.retention = onboarder(state).draft_retention(
                state.profile,
                answers=state.answers,
                feedback=feedback,
                previous=state.retention if feedback else None,
            )
        except MarketingAgentError as exc:
            return render(request, "retention.html", {"state": state, "error": problem(exc)}, status=400)
        if feedback:
            state.retention_feedback.append(feedback)
        store.save(state)
        return go("retention")

    # ------------------------------------------------------------------ 7. review and create

    @web.get("/review", response_class=HTMLResponse)
    def review(request: Request) -> Response:
        state = store.load()
        if state.plan is None or state.retention is None:
            return go(state.step())
        try:
            draft = render_project(state, store, today=today())
        except MarketingAgentError as exc:
            return render(
                request, "message.html", {"title": "The draft is not ready", "message": str(exc)}, 400
            )
        return render(
            request, "review.html", {"state": state, "draft": draft, "conflicts": existing(draft, store.root)}
        )

    @web.post("/create")
    def create(request: Request, overwrite: str = Form(""), csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        state = store.load()
        try:
            state.created = create_project(state, store, today=today(), overwrite=overwrite == "yes")
        except MarketingAgentError as exc:
            draft = render_project(state, store, today=today()) if state.plan and state.retention else None
            ctx = {"state": state, "draft": draft, "conflicts": existing(draft, store.root) if draft else []}
            return render(request, "review.html", {**ctx, "error": str(exc)}, status=400)
        store.save(state)
        return go("done")

    @web.get("/done", response_class=HTMLResponse)
    def done(request: Request) -> Response:
        state = store.load()
        if not state.created:
            return go(state.step())
        return render(request, "done.html", {"state": state, "config": store.root / "config.yaml"})

    return web


def _read_sources(
    state: OnboardingState, store: OnboardingStore, client: httpx.Client | None
) -> tuple[list[SourceText], list[str]]:
    texts: list[SourceText] = []
    skipped: list[str] = []
    if state.description:
        texts.append(SourceText("description", "your description", state.description))
    for name in state.documents:
        path = store.uploads / name
        if path.is_file():
            texts.append(read_document(name, path.read_bytes()))
    if state.website:
        result = read_website(state.website, client=client)
        texts += result.texts
        skipped += result.skipped
    if state.repository:
        result = read_repository(state.repository, store.workdir)
        texts += result.texts
        skipped += result.skipped
    if not texts:
        raise OnboardingError("describe the product, or give its website, its repository or a document")
    return texts, skipped
