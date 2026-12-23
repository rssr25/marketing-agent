"""The guided interview in the browser: ``marketing-agent onboard <folder>``.

Six pages, in the order a new head of marketing would go: what the product is, the questions that leaves, how
it looks, the plan, how people stay, and the start. The team works in the background
(:mod:`marketing_agent.onboarding.work`) while the person goes on, so a page only waits when there is nothing
left to ask meanwhile.

It listens on localhost only, for one person, before any config exists. Requests must name a localhost host
(so that a web page cannot reach it through DNS rebinding), and every form carries a CSRF token.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from marketing_agent.clock import computer_timezone
from marketing_agent.config import BrandConfig
from marketing_agent.errors import MarketingAgentError, OnboardingError
from marketing_agent.languages import language_name
from marketing_agent.llm import LLMProvider
from marketing_agent.llm.anthropic import DEFAULT_MODEL as CLAUDE
from marketing_agent.onboarding.agent import (
    KEY_VARIABLES,
    Onboarder,
    build_onboarding_provider,
    models_to_choose,
    slug,
    unique,
)
from marketing_agent.onboarding.look import brand_settings, sample_email
from marketing_agent.onboarding.models import (
    Answer,
    BrandKit,
    FoundLook,
    Job,
    ModelChoice,
    OnboardingState,
    Step,
)
from marketing_agent.onboarding.project import (
    DEFAULT_BASE_URL,
    create_project,
    existing,
    needs_imprint,
    render_project,
    settle_plan,
    settle_programs,
)
from marketing_agent.onboarding.sources import DOCUMENT_TYPES, read_document
from marketing_agent.onboarding.store import OnboardingStore, env_values, set_env_values
from marketing_agent.onboarding.work import Worker
from marketing_agent.pictures import MAILS, PictureFile, kind_of, refusal
from marketing_agent.rendering import EmailLook, page_markdown_to_html
from marketing_agent.retention import BUTTON_CHANNELS
from marketing_agent.season import SeasonPlan
from marketing_agent.web import words
from marketing_agent.web.app import HERE, STATIC, assets_stamp, post_html
from marketing_agent.web.auth import LOCAL_ADDRESSES, LOCAL_HOSTS, check_csrf, csrf_token
from marketing_agent.web.skyline import skyline
from marketing_agent.web.views import Picture

PAGES: tuple[tuple[Step, str], ...] = (
    ("product", "Product"),
    ("questions", "Questions"),
    ("look", "Look"),
    ("plan", "Plan"),
    ("keep", "Keeping people"),
    ("start", "Start"),
)
TEAM = "Your marketing team"
INK = "#15171c"  # the interview has no colour of its own; it takes on the product's
BRAND_TYPES = (".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".pdf", ".ttf", ".otf", ".woff", ".woff2")
BRAND_TEXT_TYPES = (".pdf", ".docx", ".md", ".txt")
MAX_UPLOAD_BYTES = 25_000_000
MAX_BRAND_NOTES = 8_000
PATIENCE = 1.2  # seconds a page waits for quick work, so that it does not show a progress page for a moment
ADDITION = "A correction or addition from the team"
_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}){1,2}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# What a page waits for, and its headline: when that is made for the first time, and when it changes.
_WAITS_FOR: dict[str, Job] = {"plan": "plan", "keep": "retention"}  # the others: for the sources to be read
_WAITING: dict[Job, tuple[str, str]] = {
    "read": ("Getting to know {what}", "Reading {what} again"),
    "plan": ("Drafting your next twelve months", "Changing the plan"),
    "retention": ("Working out how people stay", "Changing how people stay"),
}
# What the team finishes before that.
_FIRST: dict[Job, str] = {
    "read": "First I read what you gave me.",
    "answers": "First I work in what you told me.",
    "plan": "First I finish the plan.",
    "retention": "First I finish working out how people stay.",
}
_MEANWHILE: dict[Job, str] = {
    "read": "Meanwhile I am reading.",
    "answers": "Meanwhile I am working in what you told me.",
    "plan": "Meanwhile I am drafting your plan.",
    "retention": "Meanwhile I am working out how people stay.",
}

# What the team needs from people, by what it is good for.
_NEEDS = (
    ("Before anything can go out", ("access", "legal", "people")),
    ("To see what works", ("data",)),
    ("To make it better", ("content",)),
)

ProviderFactory = Callable[[ModelChoice, str | None], LLMProvider]


class ModelForm:
    """The model page: the fields of the service that was picked count."""

    def __init__(
        self,
        provider: str = Form(...),
        openrouter_key: str = Form(""),
        openrouter_model: str = Form(""),
        anthropic_key: str = Form(""),
        anthropic_model: str = Form(""),
        openai_compatible_url: str = Form(""),
        openai_compatible_key: str = Form(""),
        openai_compatible_model: str = Form(""),
        max_tokens: int = Form(24_000, ge=1_000, le=200_000),
    ) -> None:
        if provider not in ("offline", *KEY_VARIABLES):
            raise HTTPException(400, "there is no such service")
        fields = {
            "openrouter": (openrouter_key, openrouter_model),
            "anthropic": (anthropic_key, anthropic_model),
            "openai_compatible": (openai_compatible_key, openai_compatible_model),
        }
        key, model = fields.get(provider, ("", ""))
        self.key = key.strip()
        self.choice = ModelChoice(
            provider=provider,  # type: ignore[arg-type]
            model=model.strip(),
            base_url=_address(openai_compatible_url) if provider == "openai_compatible" else "",
            key_variable=KEY_VARIABLES.get(provider, ""),
            max_tokens=max_tokens,
        )


class LookForm:
    """The look page. ``color`` and ``logo`` hold one of the offered values, or "other" for the field next to
    them. ``foot`` says that the form had the fields for the foot of the emails, which may be left empty."""

    def __init__(
        self,
        color: str = Form(""),
        other_color: str = Form(""),
        logo: str = Form(""),
        other_logo: str = Form(""),
        font: str = Form(""),
        notes: str = Form(""),
        remove: list[str] = Form(default=[]),
        foot: bool = Form(False),
        sender_name: str = Form(""),
        sender_address: str = Form(""),
        sender_email: str = Form(""),
        sender_privacy: str = Form(""),
        sender_imprint: str = Form(""),
    ) -> None:
        self.color = (other_color if color == "other" else color).strip().lower()
        self.logo = _address(other_logo) if logo == "other" else logo.strip()
        self.font = " ".join(font.split())
        self.notes = notes.strip()
        self.remove = set(remove)
        lines = (" ".join(line.split()) for line in sender_address.splitlines())
        self.sender = (
            {
                "name": " ".join(sender_name.split()),
                "address": "\n".join(line for line in lines if line),
                "contact_email": sender_email.strip(),
                "privacy_url": _address(sender_privacy),
                "imprint_url": _address(sender_imprint),
            }
            if foot
            else {}
        )

    def problem(self) -> str:
        """Why these choices cannot be used, or nothing."""
        if self.color and not _COLOR.match(self.color):
            return f"{self.color} is not a colour. Use a code like #1a2b3c"
        if self.logo and not (self.logo.startswith("https://") and _host(self.logo)):
            return "The logo needs an address that starts with https://"
        if self.logo and (refused := refusal(PictureFile(kind_of(self.logo)), MAILS)):
            return words.sentence(refused)
        if self.font and not re.fullmatch(r"[\w .\-]+", self.font):
            return f"{self.font} is not the name of one font, such as Inter or Source Sans 3"
        email = self.sender.get("contact_email")
        if email and not _EMAIL.match(email):
            return f"{email} is not an email address"
        for page in (self.sender.get("privacy_url"), self.sender.get("imprint_url")):
            if page and not _host(page):
                return _not_an_address(page)
        return ""

    def kit(self, before: BrandKit) -> BrandKit:
        """The brand kit, with what was known of the brand (``before``) behind the choices made now."""
        others = [c for c in before.colors if c.lower() != self.color]
        fonts = [f for f in before.fonts if f.lower() != self.font.lower()]
        return BrandKit(
            colors=[self.color, *others] if self.color else [],
            fonts=[self.font, *fonts] if self.font else [],
            files=[f for f in before.files if f not in self.remove],
            notes=self.notes,
            logo_url=self.logo,
        )


def create_onboarding_app(
    root: Path,
    *,
    provider_factory: ProviderFactory | None = None,
    http_client: httpx.Client | None = None,
    today: Callable[[], date] = date.today,
    allowed_hosts: tuple[str, ...] = LOCAL_HOSTS,
    patience: float = PATIENCE,
    base_url: str = DEFAULT_BASE_URL,
    open_dashboard: Callable[[bool], None] | None = None,
) -> FastAPI:
    """``open_dashboard`` lets the project's dashboard take over at this address; it is told whether the team
    should start to work at once. Without it the last page says which command starts the team."""
    store = OnboardingStore(root)
    factory = provider_factory or build_onboarding_provider
    providers: dict[str, LLMProvider] = {}
    typed_keys: dict[str, str] = {}  # by variable; one is saved once the service has taken it

    def onboarder(state: OnboardingState) -> Onboarder:
        if state.model is None:
            raise OnboardingError("choose a language model first")
        key = env_values(store.env_file).get(state.model.key_variable) if state.model.key_variable else None
        cache_key = f"{state.model.model_dump_json()}|{key or ''}"
        if cache_key not in providers:
            providers.clear()
            providers[cache_key] = factory(state.model, key)
        return Onboarder(providers[cache_key], today=today())

    worker = Worker(store, onboarder, http_client=http_client)
    web = FastAPI(title="marketing-agent onboarding", docs_url=None, redoc_url=None, openapi_url=None)
    web.state.worker = worker
    # Browsers send a host's cookies to all its ports, so two interviews open side by side need two names.
    folder_id = hashlib.sha256(str(store.root).encode()).hexdigest()[:8]
    web.add_middleware(
        SessionMiddleware,
        secret_key=secrets.token_hex(32),
        session_cookie=f"ma_onboarding_{folder_id}",
        same_site="strict",
    )
    web.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    web.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["markdown"] = page_markdown_to_html
    templates.env.filters["plain"] = words.plain
    templates.env.filters["post"] = post_html
    templates.env.filters["sentence"] = words.sentence
    templates.env.filters["full"] = words.full
    templates.env.globals.update(pages=PAGES, words=words, assets_stamp=assets_stamp())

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

    def render(
        request: Request,
        template: str,
        state: OnboardingState,
        status: int = 200,
        *,
        kit: BrandKit | None = None,
        **ctx: Any,
    ) -> HTMLResponse:
        """``kit``: the look to show the page in, when it is not the chosen one."""
        base = {
            "at": "",
            "csrf": csrf_token(request),
            "state": state,
            "look": _frame(state, kit),
            "open_pages": _open_pages(state),
            "mind": _mind(state),
            "meanwhile": meanwhile(state, ctx.get("page")),
            "working": worker.now is not None,
            "page": None,
            "kit": kit,
        }
        return templates.TemplateResponse(
            request, f"onboarding/{template}", {**base, **ctx}, status_code=status
        )

    def go(page: str = "") -> RedirectResponse:
        """To a page, or to whatever needs the person next."""
        return RedirectResponse(f"/{page}", status_code=303)

    def failed(request: Request, title: str, message: str, status: int) -> HTMLResponse:
        try:
            state = store.load()
        except OnboardingError:  # the stored state cannot be read: say so, instead of failing over it again
            state = OnboardingState()
        return render(request, "message.html", state, status, title=title, message=words.full(message))

    @web.exception_handler(MarketingAgentError)
    async def domain_error(request: Request, exc: MarketingAgentError) -> HTMLResponse:
        return failed(request, "That did not work", str(exc), 400)

    @web.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if exc.status_code == 404:
            return failed(request, "There is no such page", "The address may be old.", 404)
        return failed(request, "That did not work", str(exc.detail), exc.status_code)

    # ------------------------------------------------------------------ while the team works

    def meanwhile(state: OnboardingState, page: str | None) -> str:
        """What goes on behind the page the person is on."""
        if now := worker.now:
            return _MEANWHILE[now.job]
        if page != "questions" and state.rounds and (more := len(state.to_ask())):
            return f"From what you told me I have {words.count(more, 'more question')}."
        if page != "plan" and _done(state, "plan") and not state.plan_agreed:
            return "Your plan is ready to look at."
        return ""

    def waiting(state: OnboardingState, page: str) -> dict[str, Any]:
        """What the page that waits says, at first and each time it asks again."""
        now, job = worker.now, _WAITS_FOR.get(page, "read")
        made = {"read": state.profile, "plan": state.plan, "retention": state.retention}
        name = state.profile.name if state.profile else ""
        what = _host(state.website).removeprefix("www.") or name or "your product"
        return {
            "title": _WAITING[job][made[job] is not None].format(what=what),
            "first": _FIRST[now.job] if now and now.job != job else "",
            "lines": list(now.lines) if now else [],
        }

    def at_work(request: Request, state: OnboardingState, page: str) -> HTMLResponse:
        """Shown in place of a page whose content the team is still making, or could not make."""
        return render(
            request,
            "wait.html",
            state,
            page=page,
            now=worker.now,
            expect=_expect(state, _WAITS_FOR.get(page, "read")),
            seconds=worker.seconds(),
            problem=worker.problem,
            **waiting(state, page),
        )

    @web.get("/")
    def home() -> Response:
        return go(store.load().step())

    @web.get("/pulse")
    def pulse(page: str = "") -> JSONResponse:
        """A page asks this while the team works: has it done what the page needs, and what is it doing?"""
        state, working = store.load(), worker.now is not None
        return JSONResponse(
            {
                "ready": not working or _done(state, page),
                "working": working,
                "meanwhile": meanwhile(state, page),
                **waiting(state, page),
            }
        )

    @web.post("/again")
    def again(request: Request, page: str = Form(""), csrf: str = Form("")) -> Response:
        """Go on after an interruption or an error."""
        check_csrf(request, csrf)
        worker.go_on(patience=patience)
        return go(page if page in dict(PAGES) else "")

    # ------------------------------------------------------------------ 1. the product

    def product_form(
        request: Request, state: OnboardingState, problem: str = "", status: int = 200
    ) -> HTMLResponse:
        return render(
            request,
            "product.html",
            state,
            status,
            page="product",
            problem=words.full(problem),
            document_types=DOCUMENT_TYPES,
        )

    @web.get("/product", response_class=HTMLResponse)
    def product_page(request: Request, change: bool = False) -> HTMLResponse:
        state = store.load()
        reading = state.todo() == "read"
        if reading and worker.now and not change:
            return at_work(request, state, "product")
        problem = worker.problem.message if reading and worker.problem else ""
        return product_form(request, state, problem)

    @web.post("/product")
    def product_save(
        request: Request,
        action: str = Form("read"),
        description: str = Form(""),
        website: str = Form(""),
        repository: str = Form(""),
        remove: list[str] = Form(default=[]),
        documents: list[UploadFile] = File(default=[]),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        if action == "keep":  # the sources could not be read again: go on with what was known
            with worker.change() as state:
                state.read_again = False
            worker.go_on(patience=patience)
            return go()
        with worker.change() as state:
            state.description = description.strip()
            state.website = _address(website)
            state.repository = repository.strip()
            state.documents = [d for d in state.documents if d not in remove]
            state.timezone = state.timezone or computer_timezone()
            problem = _each(documents, lambda upload: _keep_document(store, state, upload))
            if not problem and state.website and not _host(state.website):
                problem = _not_an_address(state.website)
            if not problem and not state.has_sources():
                problem = "Tell me about it in your own words, or give me something to read."
            if not problem:
                state.read_again = state.profile is not None
        if problem:
            return product_form(request, state, problem, status=400)
        worker.go_on(patience=patience)
        return go()

    # ------------------------------------------------------------------ the language model, when first needed

    def model_form(
        request: Request,
        state: OnboardingState,
        choice: ModelChoice | None = None,
        status: int = 200,
        *,
        problem: str = "",
        offered: list[str] | None = None,
    ) -> HTMLResponse:
        saved = env_values(store.env_file)
        return render(
            request,
            "model.html",
            state,
            status,
            page="model",
            choice=choice or state.model,
            has_key={p: bool(typed_keys.get(v) or saved.get(v)) for p, v in KEY_VARIABLES.items()},
            claude=CLAUDE,
            problem=words.full(problem),
            offered=offered or [],
        )

    @web.get("/model", response_class=HTMLResponse)
    def model_page(request: Request) -> HTMLResponse:
        return model_form(request, store.load())

    @web.post("/model")
    def model_save(request: Request, form: Annotated[ModelForm, Depends()], csrf: str = Form("")) -> Response:
        check_csrf(request, csrf)
        choice, state = form.choice, store.load()
        variable = choice.key_variable
        if form.key:
            typed_keys[variable] = form.key
        key = typed_keys.get(variable) or env_values(store.env_file).get(variable)
        if choice.provider == "openai_compatible" and not key:
            choice.key_variable = ""  # a server of one's own often has none
        try:
            if choice.base_url and not _host(choice.base_url):
                raise OnboardingError(_not_an_address(choice.base_url))
            if choice.provider != "offline" and not choice.model:
                offered = models_to_choose(choice, key)
                if not offered:
                    raise OnboardingError("the service does not list its models. Give the name of one")
                if len(offered) > 1:
                    return model_form(request, state, choice, offered=offered)
                choice.model = offered[0]
            problem = "; ".join(factory(choice, key).check())
        except MarketingAgentError as exc:
            problem = str(exc)
        if problem:
            return model_form(request, state, choice, 400, problem=problem)
        if variable in typed_keys:
            set_env_values(store.env_file, {variable: typed_keys.pop(variable)})
        with worker.change() as state:
            state.model = choice
        worker.go_on(patience=patience)
        return go()

    # ------------------------------------------------------------------ 2. the questions

    def known_form(request: Request, state: OnboardingState, **ctx: Any) -> HTMLResponse:
        """What the team understood so far; ``told`` is there once the questions are answered."""
        profile = state.known()
        return render(
            request,
            "known.html",
            state,
            page="questions",
            languages=words.join([language_name(code) for code in profile.languages]),
            town=profile.timezone.rpartition("/")[2].replace("_", " "),
            **ctx,
        )

    @web.get("/questions", response_class=HTMLResponse)
    def questions_page(request: Request, at: str = "") -> Response:
        state = store.load()
        if state.profile is None:
            return at_work(request, state, "questions") if worker.now else go(state.step())
        if not state.understood:
            return known_form(request, state)
        # Answers can be changed until the team has worked them in.
        given = {a.question_id: a for a in state.answers if not a.worked_in}
        known = {q.id: q for q in state.profile.open_questions}
        open_questions = state.to_ask()
        question = known.get(at) if at in given else next(iter(open_questions), None)
        if question is None:
            return known_form(request, state, told=_told(state))
        round_ = [q for q in state.profile.open_questions if q.id in given or q in open_questions]
        return render(
            request,
            "question.html",
            state,
            page="questions",
            question=question,
            number=round_.index(question) + 1,
            total=len(round_),
            draft=given[question.id].answer if question.id in given else "",
            before=[(q, given[q.id]) for q in round_ if q.id in given and q is not question],
        )

    @web.post("/questions")
    def questions_answer(
        request: Request,
        action: str = Form(...),
        question_id: str = Form(""),
        answer: str = Form(""),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        text = answer.strip()
        with worker.change() as state:
            if state.profile is None:
                return go()
            if action == "understood":
                state.understood = True
                if text:
                    _add(state, text)
            elif action in ("answer", "skip"):
                _settle(state, question_id, text if action == "answer" else "")
            elif action == "enough":
                for question in state.to_ask():
                    _settle(state, question.id, text if question.id == question_id else "")
                state.enough = True
            elif action == "add":
                if text:
                    _add(state, text)
            else:
                raise HTTPException(400, "this form does not know that button")
            state.interview_done = not state.to_ask()
        worker.go_on(patience=patience)
        return go()

    # ------------------------------------------------------------------ 3. the look

    def look_form(
        request: Request,
        state: OnboardingState,
        *,
        typed: BrandKit | None = None,
        sender: dict[str, str] | None = None,
        problem: str = "",
    ) -> HTMLResponse:
        """``typed`` and ``sender``: what cannot be used as it is. It stays in the fields; the email keeps the
        last look."""
        kit, profile = _known_look(state), state.known()
        return render(
            request,
            "look.html",
            state,
            400 if problem else 200,
            page="look",
            kit=kit,
            chosen=typed or kit,
            problem=words.full(problem),
            colors=list(dict.fromkeys(c.lower() for c in kit.colors)),
            logos=list(dict.fromkeys(logo for logo in [kit.logo_url, *state.found.logos] if logo)),
            brand_types=dict.fromkeys(BRAND_TYPES + BRAND_TEXT_TYPES),
            foot=profile.organization.model_copy(update=sender or {}),
            imprint=needs_imprint(profile) or profile.organization.imprint_url,
            sample=_sample(state, kit),
        )

    @web.get("/look", response_class=HTMLResponse)
    def look_page(request: Request) -> Response:
        state = store.load()
        if state.profile is None:
            return at_work(request, state, "look") if worker.now else go(state.step())
        return look_form(request, state)

    @web.post("/look/preview", response_class=HTMLResponse)
    def look_preview(
        request: Request, form: Annotated[LookForm, Depends()], csrf: str = Form("")
    ) -> HTMLResponse:
        check_csrf(request, csrf)
        if problem := form.problem():
            raise OnboardingError(problem)
        state = store.load()
        state.sender |= form.sender
        kit = form.kit(_known_look(state))
        return render(request, "_sample.html", state, kit=kit, sample=_sample(state, kit))

    @web.post("/look")
    def look_save(
        request: Request,
        form: Annotated[LookForm, Depends()],
        files: list[UploadFile] = File(default=[]),
        csrf: str = Form(""),
    ) -> Response:
        check_csrf(request, csrf)
        state = store.load()
        if state.profile is None:
            return go()
        kit = form.kit(_known_look(state))
        refused = _each(files, lambda upload: _keep_brand_file(store, kit, upload))
        if problem := " ".join(p for p in (words.full(form.problem()), refused) if p):
            with worker.change() as latest:  # a browser does not send files a second time
                latest.brand.files = kit.files
            return look_form(request, state, typed=kit, sender=form.sender, problem=problem)
        kit.provided = bool(kit.colors or kit.fonts or kit.logo_url or kit.files or kit.notes)
        with worker.change() as latest:
            latest.brand = kit
            latest.sender |= form.sender
        worker.go_on(patience=patience)
        return go()

    # ------------------------------------------------------------------ 4. the plan

    @web.get("/plan", response_class=HTMLResponse)
    def plan_page(request: Request) -> Response:
        state = store.load()
        if state.profile is None or not state.interview_done:
            return go(state.step())
        if state.plan is None or (state.plan_wish and worker.now):
            return at_work(request, state, "plan")
        settled = settle_plan(state.plan, state.known())
        season = SeasonPlan.model_validate(settled.season)
        by_hand, apart = settled.channels.by_hand(), settled.channels.days_apart
        audiences = {a.key: a.name for a in state.profile.audiences}
        channels = [
            {
                "name": settled.channels.called(name),
                "by_hand": c.kind not in ("social", "email") or name in by_hand,
                "to": words.join([audiences.get(key, key) for key in c.audiences]),
                "why": c.why,
                "cadence": words.sentence(words.rhythm(apart[name])) if name in apart else c.cadence,
            }
            for c in state.plan.channels
            for name in [settled.channels.names.get(c.name, c.name)]
        ]
        return render(
            request,
            "plan.html",
            state,
            page="plan",
            plan=state.plan,
            year=skyline(season, today(), settled.channels.called, lists=apart, caps=settled.channels.caps()),
            channels=channels,
            a_week=max((sum(phase.weekly_budget.values()) for phase in season.phases), default=0),
            notes=settled.notes,
            problem=worker.problem if state.plan_wish else None,
        )

    @web.post("/plan")
    def plan_decide(
        request: Request, action: str = Form(...), wish: str = Form(""), csrf: str = Form("")
    ) -> Response:
        check_csrf(request, csrf)
        with worker.change() as state:
            if state.plan is None:
                return go()
            if action == "agree":
                state.plan_wish, state.plan_agreed = "", True
            elif wish.strip():
                state.plan_wish, state.plan_agreed = wish.strip(), False
        worker.go_on(patience=patience)
        return go() if action == "agree" else go("plan")

    # ------------------------------------------------------------------ 5. keeping people

    @web.get("/keep", response_class=HTMLResponse)
    def keep_page(request: Request) -> Response:
        state = store.load()
        if state.profile is None or not state.interview_done:
            return go(state.step())
        if state.retention is None or (state.retention_wish and worker.now):
            return at_work(request, state, "keep")
        return keep_form(request, state)

    def keep_form(request: Request, state: OnboardingState, *, problem: str = "") -> HTMLResponse:
        assert state.profile is not None and state.retention is not None
        programs, notes = settle_programs(state.retention, state.known())
        audiences = {a.key: a.name for a in state.profile.audiences}
        return render(
            request,
            "keep.html",
            state,
            400 if problem else 200,
            page="keep",
            refused=words.full(problem),
            strategy=state.retention,
            programs=[
                {
                    "p": p,
                    "what": words.PRODUCT_MESSAGES[p.channel],
                    "to": audiences[p.audience],
                    "events": words.join([words.plain(e) for e in p.events]),
                    "fills_in": words.join([words.plain(v.name) for v in p.variables]),
                    "no_button": not p.link and p.channel in BUTTON_CHANNELS,
                }
                for p in programs
            ],
            stages=[(audiences.get(s.audience, s.audience), s) for s in state.retention.stages],
            notes=notes,
            problem=worker.problem if state.retention_wish else None,
        )

    @web.post("/keep")
    def keep_decide(
        request: Request,
        action: str = Form(...),
        wish: str = Form(""),
        program: list[str] = Form(default=[]),
        leads_to: list[str] = Form(default=[]),
        csrf: str = Form(""),
    ) -> Response:
        """``leads_to``: for each ``program`` without a button, the page its button is to open."""
        check_csrf(request, csrf)
        pages = {name: _address(page) for name, page in zip(program, leads_to, strict=False) if page.strip()}
        if wrong := next((page for page in pages.values() if not _host(page)), ""):
            state = store.load()
            return keep_form(request, state, problem=_not_an_address(wrong)) if state.retention else go()
        with worker.change() as state:
            if state.retention is None:
                return go()
            if action == "agree":
                _lead(state, pages)
                state.retention_wish, state.retention_agreed = "", True
            elif wish.strip():
                state.retention_wish, state.retention_agreed = wish.strip(), False
        worker.go_on(patience=patience)
        return go() if action == "agree" else go("keep")

    # ------------------------------------------------------------------ 6. the start

    def start_form(
        request: Request, state: OnboardingState, problem: str = "", status: int = 200
    ) -> HTMLResponse:
        draft = render_project(state, store, today=today(), base_url=base_url)
        needs = [item for item in draft.checklist if not item.done]
        return render(
            request,
            "start.html",
            state,
            status,
            page="start",
            problem=words.full(problem),
            needs=[
                (title, [n for n in needs if n.impact == "high" and n.category in categories])
                for title, categories in _NEEDS
            ],
            later=[n for n in needs if n.impact != "high"],
            files=draft.paths(),
            conflicts=existing(draft, store.root),
            notes=draft.notes,
            folder=str(store.root),
            command=None if open_dashboard else f"marketing-agent -c {store.root / 'config.yaml'} serve",
        )

    @web.get("/start", response_class=HTMLResponse)
    def start_page(request: Request) -> Response:
        state = store.load()
        if state.step() != "start":
            return go(state.step())
        return start_form(request, state)

    @web.post("/start")
    def start(
        request: Request, action: str = Form("write"), overwrite: str = Form(""), csrf: str = Form("")
    ) -> Response:
        check_csrf(request, csrf)
        state = store.load()
        if state.step() != "start":
            return go()
        try:
            if action == "write" or not state.created:
                with worker.change() as state:
                    state.created = create_project(
                        state, store, today=today(), overwrite=overwrite == "yes", base_url=base_url
                    )
            if open_dashboard:
                open_dashboard(action == "write")
        except MarketingAgentError as exc:
            return start_form(request, state, str(exc), status=400)
        return go()  # from here on the dashboard answers, or this page with the command that starts it

    return web


# --------------------------------------------------------------------------- what the pages show


def _done(state: OnboardingState, page: str) -> bool:
    """Whether the team has made what this page shows."""
    if page == "plan":
        return state.plan is not None and not state.plan_wish
    if page == "keep":
        return state.retention is not None and not state.retention_wish
    return state.profile is not None and not state.read_again


def _expect(state: OnboardingState, job: Job) -> str:
    """How long this will take, from how long it, or something like it, took before."""
    if seconds := state.took.get(job):
        return f"That took {words.span(timedelta(seconds=seconds))} last time."
    if state.took:
        longest = words.span(timedelta(seconds=max(state.took.values())))
        return f"The step before took {longest}. This one can take as long."
    return "That takes a few minutes: one to ten, depending on the model."


def _open_pages(state: OnboardingState) -> set[str]:
    """The pages there is something to see on."""
    pages = {"product"}
    if state.profile:
        pages |= {"questions", "look"}
        if state.interview_done:
            pages |= {"plan", "keep"}
        if state.step() == "start":
            pages.add("start")
    return pages


def _frame(state: OnboardingState, kit: BrandKit | None) -> EmailLook:
    """The page's own look: black until the product's look is known, then in its colour."""
    name = (state.profile.name if state.profile else "") or TEAM
    if kit is None and state.brand.provided is None:
        return EmailLook.of(BrandConfig(name=name, color=INK), name)
    return EmailLook.of(BrandConfig(**brand_settings(kit or state.brand, name)), name)


def _mind(state: OnboardingState) -> str:
    """The model the team thinks with, by the short name people use."""
    if state.model is None:
        return ""
    return "placeholders" if state.model.provider == "offline" else state.model.model.rsplit("/", 1)[-1]


def _known_look(state: OnboardingState) -> BrandKit:
    """What the person chose, or a first suggestion from the website."""
    if state.brand.provided is not None:
        return state.brand
    found: FoundLook = state.found
    return BrandKit(
        colors=found.colors, fonts=found.fonts, logo_url=next(iter(found.logos), ""), files=state.brand.files
    )


def _sample(state: OnboardingState, kit: BrandKit) -> Picture:
    """The product's own words as an email in this look."""
    profile = state.known()
    sender = profile.organization.name or profile.name or "You"
    return Picture("email", sender, email=sample_email(profile, kit))


def _told(state: OnboardingState) -> list[Answer]:
    return [a for a in state.answers if not a.skipped]


# --------------------------------------------------------------------------- what the forms change


def _address(text: str) -> str:
    """What people type as an address: ``example.org`` becomes ``https://example.org``, and a server on this
    computer ``http://localhost:11434``."""
    text = text.strip()
    if not text or "://" in text:
        return text
    return f"{'http' if _host(f'//{text}') in LOCAL_ADDRESSES else 'https'}://{text}"


def _host(address: str) -> str:
    """The computer an address names, or nothing when it is not an address."""
    try:
        host = urlsplit(address).hostname or ""
    except ValueError:  # such as https://[example
        return ""
    return "" if re.search(r"[\s<>\"']", host) else host


def _not_an_address(text: str) -> str:
    return f"{text} is not a web address, such as example.org"


def _settle(state: OnboardingState, question_id: str, answer: str) -> None:
    """Record an answer, or with an empty one that the question was skipped. What is worked in stays."""
    question = next((q for q in state.profile.open_questions if q.id == question_id), None)  # type: ignore[union-attr]
    if question is None:
        return
    entry = Answer(question_id=question.id, question=question.question, answer=answer, skipped=not answer)
    for index, before in enumerate(state.answers):
        if before.question_id == question_id:
            if not before.worked_in:
                state.answers[index] = entry
            return
    state.answers.append(entry)


def _lead(state: OnboardingState, pages: dict[str, str]) -> None:
    """Give these programs' buttons the pages they are to open."""
    taken = set(state.known().links)
    for program in state.retention.programs if state.retention else []:
        if page := pages.get(program.name):
            program.link = unique(slug(program.name, fallback="page"), taken)
            state.links[program.link] = page


def _add(state: OnboardingState, text: str) -> None:
    """A correction or addition. What was drafted already is changed for it, not drafted anew."""
    n = 1 + sum(a.question_id.startswith("note_") for a in state.answers)
    state.answers.append(Answer(question_id=f"note_{n}", question=ADDITION, answer=text))
    wish = f"The team corrected or added something: {text}\nChange what this affects and keep the rest."
    if state.plan is not None:
        state.plan_wish, state.plan_agreed = f"{state.plan_wish}\n\n{wish}".strip(), False
    if state.retention is not None:
        state.retention_wish, state.retention_agreed = f"{state.retention_wish}\n\n{wish}".strip(), False


def _each(uploads: list[UploadFile], keep: Callable[[UploadFile], None]) -> str:
    """Keep every file that can be used. Returns why the others cannot, or nothing."""
    refused = []
    for upload in uploads:
        if upload.filename:
            try:
                keep(upload)
            except MarketingAgentError as exc:
                refused.append(words.full(str(exc)))
    return " ".join(refused)


def _keep_document(store: OnboardingStore, state: OnboardingState, upload: UploadFile) -> None:
    filename, data = upload.filename or "", _read_upload(upload)
    read_document(filename, data)  # refuse what cannot be read before keeping it
    name = store.save_upload(store.uploads, filename, data)
    if name not in state.documents:
        state.documents.append(name)


def _read_upload(upload: UploadFile) -> bytes:
    data = upload.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise OnboardingError(f"{upload.filename} is larger than {MAX_UPLOAD_BYTES // 1_000_000} MB")
    return data


def _keep_brand_file(store: OnboardingStore, kit: BrandKit, upload: UploadFile) -> None:
    """Keep a file of the brand kit; the text of guidelines joins the notes."""
    filename = upload.filename or ""
    suffix = Path(filename).suffix.lower()
    if suffix not in BRAND_TYPES + BRAND_TEXT_TYPES:
        raise OnboardingError(f"{filename} is neither a picture, a font nor a document I can read.")
    data = _read_upload(upload)
    if suffix in BRAND_TEXT_TYPES:
        try:
            guide = read_document(filename, data)
        except OnboardingError:
            if suffix != ".pdf":
                raise
            guide = None  # a logo or artwork as PDF: kept as a file, it has no text to read
        if guide is not None:
            kit.notes = f"{kit.notes}\n\n{guide.text}".strip()[:MAX_BRAND_NOTES]
    name = store.save_upload(store.brand, filename, data)
    if name not in kit.files:
        kit.files.append(name)
