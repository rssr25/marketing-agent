"""The interview in the browser, from the first page to the start of the team."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from html import unescape
from pathlib import Path
from typing import Any

import pytest
import respx
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from marketing_agent.app import App
from marketing_agent.config import LLMProviderConfig, load_config
from marketing_agent.db import ItemRow
from marketing_agent.errors import LLMError, ReplyCutOff
from marketing_agent.llm.claude_code import Account
from marketing_agent.llm.fake import FakeProvider
from marketing_agent.onboarding.models import (
    Answer,
    BrandKit,
    FoundLook,
    ModelChoice,
    OnboardingState,
    Question,
)
from marketing_agent.onboarding.project import llm_block, render_project
from marketing_agent.onboarding.store import OnboardingStore, env_values
from marketing_agent.onboarding.web import _address, create_onboarding_app
from marketing_agent.pipeline import Pipeline
from tests.onboarding_data import TODAY, csrf_of, make_state

OFFLINE = ModelChoice(provider="offline")
PNG = b"\x89PNG\r\n"


class Browser:
    """One person's browser: it follows the interview and sends its forms."""

    def __init__(self, root: Path, state: OnboardingState | None = None, **options: Any) -> None:
        self.store = OnboardingStore(root)
        if state is not None:
            self.store.save(state)
        self.provider = FakeProvider("fake", LLMProviderConfig(type="fake"))
        options = {
            "provider_factory": lambda choice, key: self.provider,
            "claude_code": Account,  # not on this computer
            "patience": 10.0,
            **options,
        }
        self.web = create_onboarding_app(root, today=lambda: TODAY, **options)
        self.client = TestClient(self.web, base_url="http://127.0.0.1", follow_redirects=False)
        self.token = csrf_of(self.client.get("/product?change=1").text)

    @property
    def state(self) -> OnboardingState:
        return self.store.load()

    def see(self, path: str, status: int = 200) -> str:
        response = self.client.get(path)
        assert response.status_code == status, response.headers.get("location", response.text)
        return unescape(response.text)

    def goes_to(self, path: str = "/") -> str:
        response = self.client.get(path)
        assert response.status_code == 303
        return str(response.headers["location"])

    def send(self, path: str, status: int = 303, files: Any = None, **fields: Any) -> str:
        """Send a form. After a redirect: the page the interview is at now; otherwise the page itself."""
        response = self.client.post(path, data={"csrf": self.token, **fields}, files=files)
        assert response.status_code == status, unescape(response.text)
        return self.goes_to() if status == 303 else unescape(response.text)


@pytest.fixture
def browser(tmp_path: Path) -> Callable[..., Browser]:
    return lambda state=None, **options: Browser(tmp_path / "proj", state, **options)


def planned(**changes: Any) -> OnboardingState:
    """Both plans are drafted, and nobody has agreed yet."""
    return make_state().model_copy(update={"model": OFFLINE, "understood": True, **changes})


def asked(*ids: str, **changes: Any) -> OnboardingState:
    """The sources are read, and these questions are open."""
    state = planned(plan=None, retention=None, interview_done=False, brand=BrandKit(), **changes)
    assert state.profile is not None
    state.profile.open_questions = [Question(id=i, question=f"What about {i}?", why=f"For {i}") for i in ids]
    return state


# --------------------------------------------------------------------------- the whole way


def test_the_way_from_the_first_page_to_a_team_that_plans(browser, clock):
    b = browser()
    assert b.goes_to() == "/product"
    assert (
        b.send(
            "/product",
            description="Lantern is a light for bikes. It charges while you ride.",
            files={"documents": ("brief.md", b"# Brief\nCommuters buy it in autumn.", "text/markdown")},
        )
        == "/model"
    )
    assert b.send("/model", provider="offline") == "/questions"
    page = b.see("/questions")
    assert "So this is Lantern" in page and "Go on to 4 questions" in page
    assert b.send("/questions", action="understood", answer="We also sell to shops.") == "/questions"

    page = b.see("/questions")
    assert "Question 1 of 4" in page and "What do you want to achieve" in page
    b.send("/questions", action="answer", question_id="goal", answer="500 orders a month")
    b.send("/questions", action="skip", question_id="dates")
    assert "Question 3 of 4" in b.see("/questions")
    b.send("/questions", action="answer", question_id="data", answer="Orders per day")
    assert "What did I not ask that I should know?" in b.see("/questions")
    closed = {"question_id": "anything_else", "answer": "We are closed in August"}
    assert b.send("/questions", action="answer", **closed) == "/look"
    assert "How do you look?" in b.see("/look")
    look = {"color": "other", "other_color": "#C2410C", "font": "Inter"}
    foot = {"foot": "yes", "sender_name": "Lantern Ltd", "sender_address": "1 High Street\r\n Bath BA1 "}
    assert b.send("/look", **look, **foot) == "/plan"

    page = b.see("/plan")
    assert "First the people who need it" in page and "Introducing Lantern" in page
    assert "every single message still needs an OK: up to 4 a week." in page
    assert "At most one email every 2 weeks" in page and "an email every 2 weeks" in page
    assert "1 email a week" not in page
    assert "--brand: #c2410c" in page  # from here on in the product's own colour
    b.send("/plan", action="change", wish="Nothing in summer")
    assert "“Nothing in summer”" in b.see("/plan")
    assert b.send("/plan", action="agree") == "/keep"
    page = b.see("/keep")
    assert "One email that helps with the first task" in page and "A weekly digest" in page
    assert "10% of these people get nothing" in page
    assert "Which page should its button open?" in page
    page_of_task = {"program": "First task", "leads_to": "lantern.example/tasks"}
    assert b.send("/keep", action="agree", **page_of_task) == "/start"
    page = b.see("/start")
    assert "Your team can start" in page and "Access to your account on LinkedIn" in page
    assert "legal notice (imprint) page, privacy page, contact email" in page
    assert '<a href="/look">Fill it in now</a>' in page
    assert b.send("/start", action="write") == "/start"
    assert f"marketing-agent -c {b.store.root / 'config.yaml'} serve" in b.see("/start")

    state = b.state
    assert [(a.question_id, a.answer, a.skipped) for a in state.answers] == [
        ("note_1", "We also sell to shops.", False),
        ("goal", "500 orders a month", False),
        ("dates", "", True),
        ("data", "Orders per day", False),
        ("anything_else", "We are closed in August", False),
    ]
    assert {s.ref for s in state.sources} == {"your description", "brief.md"}
    assert state.plan_feedback == ["Nothing in summer"]

    instance = App(load_config(b.store.root / "config.yaml"), clock=clock)
    instance.db.create_all()
    try:
        assert instance.cfg.brand.color == "#c2410c"
        assert instance.kb.facts.organization.address == "1 High Street\nBath BA1"
        assert instance.kb.facts.links["first_task"] == "https://lantern.example/tasks"
        assert instance.retention.programs[0].cta_link == "first_task"
        Pipeline(instance).planner.run()
        with instance.db.session() as session:
            rows = list(session.scalars(select(ItemRow).where(ItemRow.dedupe_key.like("moment:%"))))
        assert rows and rows[0].brief["reason"] == "The first post sets what people remember."
    finally:
        instance.close()


# --------------------------------------------------------------------------- while the team works


def test_language_and_time_show_before_anything_is_planned(browser, monkeypatch):
    monkeypatch.setattr("marketing_agent.onboarding.web.computer_timezone", lambda: "America/Lima")
    b = browser()
    b.send("/product", description="Lantern is a light for bikes.")
    b.send("/model", provider="offline")
    page = b.see("/questions")
    assert "What goes out is in English. All times are those of Berlin." in page  # the sources name it
    with b.web.state.worker.change() as state:
        state.profile.timezone, state.profile.languages = "", ["es", "en"]
    assert b.state.known().timezone == "America/Lima"  # nobody said where the team is
    page = b.see("/questions")
    assert "in Spanish and English. All times are those of Lima, as on this computer." in page


def test_a_page_waits_only_for_what_it_shows(browser):
    b = browser(planned(plan=None, retention=None), patience=0.0)
    reached, go = threading.Event(), {"plan": threading.Event(), "retention": threading.Event()}
    ask = b.provider.complete

    def hold(**request: Any) -> Any:
        role = request["system"].split("\n", 1)[0].removeprefix("ROLE: onboarding_")
        reached.set()
        assert role not in go or go[role].wait(10)
        return ask(**request)

    b.provider.complete = hold
    assert "Where were we?" in b.see("/plan")  # opening a page starts nothing
    assert "The program was stopped" in b.see("/plan") and not reached.is_set()
    b.send("/again", page="plan")
    assert reached.wait(10)

    page = b.see("/plan")
    assert "Drafting your next twelve months" in page and 'data-wait="/pulse?page=plan"' in page
    pulse = b.client.get("/pulse?page=plan").json()
    assert (pulse["ready"], pulse["working"], pulse["first"]) == (False, True, "")
    pulse = b.client.get("/pulse?page=keep").json()
    assert (pulse["title"], pulse["first"]) == ("Working out how people stay", "First I finish the plan.")
    assert "Meanwhile I am drafting your plan." in b.see("/look")

    go["plan"].set()
    for _ in range(200):
        if (pulse := b.client.get("/pulse?page=plan").json())["ready"]:
            break
        threading.Event().wait(0.01)
    assert pulse["ready"] and pulse["working"]  # the plan is there while the team goes on with the next thing
    assert "Is this the plan?" in b.see("/plan")
    assert b.client.get("/pulse?page=keep").json()["ready"] is False
    go["retention"].set()
    b.send("/again")
    b.web.state.worker._idle.wait(10)
    assert b.client.get("/pulse?page=look").json()["meanwhile"] == "Your plan is ready to look at."
    assert "Shall we do it like this?" in b.see("/keep")


def test_a_failure_shows_on_its_page_with_a_way_on(browser):
    b = browser(planned(plan=None, retention=None))

    def refuse(**request: Any) -> Any:
        raise LLMError("fake: HTTP 402", status=402)

    ask, b.provider.complete = b.provider.complete, refuse
    b.send("/again", page="plan")
    page = b.see("/plan")
    assert "That did not work" in page and "has no credit left" in page
    assert "Change the language model or its settings" in page
    b.provider.complete = ask
    b.send("/again", page="plan")
    assert "Is this the plan?" in b.see("/plan")


def test_a_change_that_fails_keeps_the_plan_there_was(browser):
    b = browser(planned())

    def cut_off(**request: Any) -> Any:
        raise ReplyCutOff("onboarding: the reply was cut off at the limit of 24000 tokens")

    b.provider.complete = cut_off
    b.send("/plan", action="change", wish="Less in summer")
    page = b.see("/plan")
    assert "I could not change it." in page and "Raise 'Longest reply'" in page
    assert "Teachers first: they bring whole classes." in page
    assert b.send("/plan", action="agree") == "/keep"  # agreeing to the old one withdraws the wish
    assert b.state.plan_wish == ""


# --------------------------------------------------------------------------- 1. the product


def test_what_cannot_be_read_is_said_above_the_form(browser):
    b = browser(OnboardingState(model=OFFLINE))
    page = b.send("/product", 400)
    assert "Tell me about it in your own words, or give me something to read." in page
    page = b.send(
        "/product", 400, files={"documents": ("sheet.xlsx", b"x", "text/plain")}, description="A lamp"
    )
    assert "unsupported" in page and "A lamp</textarea>" in page

    with respx.mock:
        respx.get("https://gone.example/robots.txt").respond(404)
        respx.get("https://gone.example/").respond(404)
        assert b.send("/product", website="gone.example", description="A lamp") == "/product"
    page = b.see("/product")
    assert "There is no page at https://gone.example/." in page
    assert 'value="https://gone.example"' in page  # it stays in the field, to put it right
    assert b.send("/product", website="", description="Lantern shines.") == "/questions"


def test_reading_again_can_be_called_off(browser):
    state = planned(description="Lantern shines.", plan_agreed=True)
    b = browser(state)
    assert "Read it again" in b.see("/product")
    with respx.mock:
        respx.get("https://gone.example/robots.txt").respond(404)
        respx.get("https://gone.example/").respond(500)
        assert b.send("/product", website="gone.example", description="Lantern shines.") == "/product"
    assert "Go on with what I knew before" in b.see("/product")
    assert b.send("/product", action="keep") == "/keep"
    assert b.state.profile.name == "KI Calendar" and b.state.plan is not None


def test_one_bad_file_does_not_lose_the_good_ones(browser):
    b = browser(planned(brand=BrandKit()))
    good, bad = ("a.md", b"# A\nHello.", "text/markdown"), ("b.xlsx", b"x", "text/plain")
    last = ("c.md", b"# C\nHello.", "text/markdown")
    page = b.send("/product", 400, files=[("documents", f) for f in (good, bad, last)])
    assert "b.xlsx" in page.split("<form", 1)[0].split('role="alert"')[1].lower()
    assert b.state.documents == ["a.md", "c.md"] and not b.state.read_again

    logo, song = ("logo.png", PNG, "image/png"), ("song.mp3", b"x", "audio/mpeg")
    page = b.send("/look", 400, color="blue", notes="Warm.", files=[("files", f) for f in (song, logo)])
    assert "Blue is not a colour" in page and "Song.mp3 is neither" in page
    assert "logo.png: leave it out" in page and b.state.brand.provided is None
    b.send("/look", color="#17324d", notes="Warm.")  # the browser does not send the files again
    assert b.state.brand.files == ["logo.png"]


def test_a_document_can_be_taken_out_again(browser):
    b = browser(planned(description="Lantern shines."))
    b.send(
        "/product", description="x", files={"documents": ("brief.md", b"# Brief\nHello.", "text/markdown")}
    )
    assert b.state.documents == ["brief.md"] and "brief.md: leave it out" in b.see("/product?change=1")
    b.send("/product", description="x", remove="brief.md")
    assert b.state.documents == []


# --------------------------------------------------------------------------- the language model


def test_the_key_goes_to_the_env_file_only_once_it_works(browser):
    keys: list[str | None] = []
    problems = ["the service does not accept the key"]

    class Service(FakeProvider):
        def check(self) -> list[str]:
            return problems

    def factory(choice: ModelChoice, key: str | None) -> FakeProvider:
        keys.append(key)
        return Service("test", LLMProviderConfig(type="fake"))

    b = browser(provider_factory=factory)
    form = {"provider": "openrouter", "openrouter_model": "vendor/model", "max_tokens": "32000"}
    page = b.send("/model", 400, **form, openrouter_key="sk-or-123")
    assert "The service does not accept the key." in page and "sk-or-123" not in page
    assert not b.store.env_file.exists() and b.state.model is None

    problems.clear()
    assert "keep the one you gave" in b.see("/model")
    b.send("/model", **form)  # the key field was left empty: the typed one still counts
    assert keys == ["sk-or-123", "sk-or-123"]
    assert env_values(b.store.env_file) == {"OPENROUTER_API_KEY": "sk-or-123"}
    assert "sk-or-123" not in (b.store.dir / "state.json").read_text()
    assert b.state.model.max_tokens == 32_000 and 'value="32000"' in b.see("/model")
    assert "Thinks with model." in b.see("/model")


@respx.mock
def test_without_a_model_in_mind_the_service_is_asked(browser):
    listed = respx.get("https://models.example.org/v1/models")
    listed.respond(json={"data": [{"id": "small"}, {"id": "large"}]})
    b = browser()
    form = {"provider": "openai_compatible", "openai_compatible_url": "models.example.org/v1"}
    page = b.send("/model", 200, **form)
    assert "Now choose one of the 2 models it offers" in page and "<option>large</option>" in page
    assert b.state.model is None
    b.send("/model", **form, openai_compatible_model="large")
    assert (b.state.model.model, b.state.model.key_variable) == ("large", "")  # a server without a key

    listed.respond(json={"data": [{"id": "only"}]})
    b.send("/model", **form)
    assert b.state.model.model == "only"
    listed.respond(json={"data": []})
    assert "Give the name of one." in b.send("/model", 400, **form)


@pytest.mark.parametrize(
    ("typed", "address"),
    [
        ("example.org/v1", "https://example.org/v1"),
        ("http://example.org", "http://example.org"),
        ("localhost:11434/v1", "http://localhost:11434/v1"),
        ("127.0.0.1:1234", "http://127.0.0.1:1234"),
        ("[::1]:8000/v1", "http://[::1]:8000/v1"),
        ("localhost-tools.example", "https://localhost-tools.example"),
        ("  ", ""),
    ],
)
def test_addresses_as_people_type_them(typed: str, address: str):
    assert _address(typed) == address


def test_what_is_no_address_is_said_where_it_was_typed(browser):
    b = browser(planned(brand=BrandKit()))
    for typed in ("https://[lantern", "our website"):
        assert "is not a web address, such as example.org." in b.send("/product", 400, website=typed)
        assert "What are we marketing?" in b.see("/product")  # the page still opens
        form = {"provider": "openai_compatible", "openai_compatible_url": typed}
        assert "is not a web address" in b.send("/model", 400, **form)
        assert "starts with https://." in b.send("/look", 400, logo="other", other_logo=typed)


def test_claude_code_needs_no_key(browser):
    b = browser(claude_code=lambda: Account(True, True, "team", "me@example.org"))
    page = b.see("/model")
    assert 'value="claude_code" checked' in page and "Signed in with a Team plan." in page
    assert "me@example.org" not in page
    b.send("/model", provider="claude_code", claude_code_model="sonnet")
    assert llm_block(b.state.model) == {"type": "claude_code", "model": "sonnet", "timeout_seconds": 600}
    page = b.see("/model")
    assert "Thinks with Claude Code (Sonnet)." in page and '<option value="sonnet" selected>' in page


def test_claude_code_says_what_is_missing(browser):
    page = browser().see("/model")
    assert 'value="openrouter" checked' in page and "It is not on this computer. <a" in page
    page = browser(claude_code=lambda: Account(installed=True)).see("/model")
    assert 'value="openrouter" checked' in page and "Nobody is signed in there yet." in page


def test_a_service_that_needs_a_key_says_so(browser):
    b = browser(provider_factory=None)
    page = b.send("/model", 400, provider="openrouter", openrouter_model="vendor/model")
    assert "needs an API key" in page and b.state.model is None
    assert "there is no such service" in b.send("/model", 400, provider="elsewhere").lower()


# --------------------------------------------------------------------------- 2. the questions


def test_answers_can_be_changed_until_they_are_worked_in(browser):
    b = browser(asked("price", "season"))
    b.send("/questions", action="answer", question_id="price", answer="20 euros")
    page = b.see("/questions")
    assert "What about season?" in page and '/questions?at=price">What about price?' in page
    page = b.see("/questions?at=price")
    assert "Question 1 of 2" in page and "20 euros</textarea>" in page
    b.send("/questions", action="answer", question_id="price", answer="25 euros")
    assert [a.answer for a in b.state.answers] == ["25 euros"]


def test_enough_keeps_what_was_typed_and_skips_the_rest(browser):
    b = browser(asked("price", "season", "shops"))
    assert b.send("/questions", action="enough", question_id="price", answer="20 euros") == "/look"
    state = b.state
    assert [(a.question_id, a.answer, a.skipped) for a in state.answers] == [
        ("price", "20 euros", False),
        ("season", "", True),
        ("shops", "", True),
    ]
    assert state.enough and state.answers[0].worked_in and state.plan is not None


def test_answers_that_raise_questions_say_so_on_the_next_page(browser):
    b = browser(asked("price"))
    more = b.state.profile
    more.open_questions = [Question(id="vat", question="With tax?")]
    b.provider._queue["onboarding_answers"] = [more.model_dump_json()]
    b.send("/questions", action="answer", question_id="price", answer="20 euros")
    assert "From what you told me I have 1 more question." in b.see("/look")
    page = b.see("/questions")
    assert "With tax?" in page and "Question 1 of 1, from what you told me" in page


def test_a_later_correction_changes_both_plans(browser):
    b = browser(planned(plan_agreed=True, retention_agreed=True))
    page = b.see("/questions")
    assert "What I know about KI Calendar" in page and "Add it and change the plan" in page
    assert b.send("/questions", action="add", answer="We moved to Mainz.") == "/plan"
    state = b.state
    assert [(a.question_id, a.worked_in) for a in state.answers] == [("note_1", True)]
    assert "We moved to Mainz." in state.plan_feedback[0] and "keep the rest" in state.plan_feedback[0]
    assert "We moved to Mainz." in state.retention_feedback[0]
    assert "We moved to Mainz." in b.see("/questions")


# --------------------------------------------------------------------------- 3. the look


def test_the_look_starts_from_the_website_and_shows_each_choice(browser):
    found = FoundLook(colors=["#E4572E", "#17324d"], fonts=["Inter"], logos=["https://x.example/logo.png"])
    b = browser(planned(brand=BrandKit(), found=found))
    page = b.see("/look")
    assert "Is this how you look?" in page and "--brand: #e4572e" in page.lower()
    assert 'value="#e4572e" checked' in page and 'value="https://x.example/logo.png" checked' in page

    preview = b.send("/look/preview", 200, color="#17324d", logo="", font="Lora")
    assert "--brand: #17324d" in preview and "Lora" in preview and "logo.png" not in preview
    assert b.state.brand.provided is None  # a preview decides nothing
    b.send("/look", color="#17324d", logo="https://x.example/logo.png", font="Inter")
    brand = b.state.brand
    assert (brand.provided, brand.colors) == (True, ["#17324d", "#E4572E"])  # the others stay known
    assert (brand.logo_url, brand.fonts) == ("https://x.example/logo.png", ["Inter"])
    assert "This is how you look" in b.see("/look")


def test_what_cannot_be_used_stays_in_the_field(browser):
    b = browser(planned(brand=BrandKit()))
    page = b.send("/look", 400, logo="other", other_logo="x.example/logo.svg", notes="No exclamation marks")
    assert (
        "Many mail programs show no SVG pictures. Save it as PNG, JPG or GIF." in page
        and 'value="https://x.example/logo.svg"' in page
    )
    assert "No exclamation marks</textarea>" in page
    assert "starts with https://." in b.send("/look", 400, logo="other", other_logo="http://x.example/a.png")
    assert "not a colour" in b.send("/look", 400, color="blue")
    assert "not the name of one font" in b.send("/look", 400, font="Inter, Arial")
    assert "not the name of one font" in b.send("/look/preview", 400, font="Inter, Arial")
    assert b.state.brand.provided is None


def test_the_foot_of_every_email_is_filled_in_beside_it(browser):
    b = browser(planned(brand=BrandKit()))
    page = b.see("/look")
    assert 'name="sender_name" value="Lab"' in page  # what was read is there to be corrected
    assert 'value="https://calendar.example/privacy"' in page and 'name="sender_imprint"' in page
    foot = {"foot": "yes", "sender_name": "Lab Ltd", "sender_address": "1 High Street\nExampletown 12345"}
    preview = b.send("/look/preview", 200, **foot)
    assert "Lab Ltd" in preview and "Exampletown 12345" in preview
    assert "calendar.example/privacy" not in preview  # the field was emptied
    assert b.state.sender == {}  # a preview decides nothing

    page = b.send("/look", 400, **foot, sender_email="lab at example.org")
    assert "Lab at example.org is not an email address." in page
    assert 'value="lab at example.org"' in page and "Exampletown 12345</textarea>" in page
    assert "is not a web address" in b.send("/look", 400, **foot, sender_privacy="our page")
    b.send("/look", **foot, sender_email="lab@example.org", sender_privacy="calendar.example/privacy")
    assert b.state.sender == {
        "name": "Lab Ltd",
        "address": "1 High Street\nExampletown 12345",
        "contact_email": "lab@example.org",
        "privacy_url": "https://calendar.example/privacy",
        "imprint_url": "",
    }
    b.send("/look", color="#17324d")  # a form without these fields changes none of them
    assert b.state.sender["name"] == "Lab Ltd"


def test_a_brand_guide_is_read_and_its_files_kept(browser):
    b = browser(planned(brand=BrandKit()))
    files = [
        ("files", ("guide.md", b"Use the logo on white only.", "text/markdown")),
        ("files", ("logo.png", PNG, "image/png")),
    ]
    b.send("/look", notes="Warm, never loud.", files=files)
    brand = b.state.brand
    assert brand.provided and brand.files == ["guide.md", "logo.png"]
    assert brand.notes == "Warm, never loud.\n\nUse the logo on white only."
    b.send("/look", remove="logo.png", notes="Warm.")
    assert b.state.brand.files == ["guide.md"]
    page = b.send("/look", 400, files={"files": ("song.mp3", b"x", "audio/mpeg")})
    assert "Song.mp3 is neither a picture, a font nor a document I can read." in page


def test_nothing_given_is_a_choice_too(browser):
    b = browser(planned(brand=BrandKit()))
    assert "How do you look?" in b.see("/look")
    assert b.send("/look") == "/plan"
    assert b.state.brand.provided is False


# --------------------------------------------------------------------------- 4. to 6.


def test_the_plan_is_shown_as_people_talk_about_it(browser):
    b = browser(planned())
    page = b.see("/plan")
    assert "Your next twelve months" in page  # a plan without a headline of its own
    assert "Teachers first: they bring whole classes." in page and "Door 1 is open" in page
    assert "Teachers browse it. " in page and "Target: 500 classes." in page
    assert "<b>Press</b> (drafted for you, sent by one of you)" in page
    assert "What I had to leave out" in page and "tiktok" in page
    page = b.see("/keep")
    assert "Class progress" in page and "Email from your product, to Teachers" in page
    assert "Everyone gets it, so its effect cannot be shown" in page
    assert "The product has to change." in page and "streak" in page  # in what was left out


def test_a_button_that_leads_nowhere_yet_is_asked_about(browser):
    b = browser(planned(plan_agreed=True))
    page = b.see("/keep")
    assert page.count("Which page should its button open?") == 1  # the other program's page is known
    page = b.send("/keep", 400, action="agree", program="Door still open", leads_to="the doors")
    assert "the doors is not a web address" in page.lower() and not b.state.retention_agreed
    b.send("/keep", action="agree", program="Door still open", leads_to="calendar.example/doors")
    state = b.state
    assert state.links == {"door_still_open": "https://calendar.example/doors"}
    assert "Which page should its button open?" not in b.see("/keep")
    programs = yaml.safe_load(render_project(state, b.store, today=TODAY).files["retention.yaml"])["programs"]
    assert {p["name"]: p["cta_link"] for p in programs}["Door still open"] == "door_still_open"


def test_a_product_that_should_send_nothing_is_told_so(browser):
    state = planned(plan_agreed=True)
    state.retention.programs = []
    page = browser(state).see("/keep")
    assert "No messages for now" in page and "Your product should not send messages yet." in page
    assert "you say OK, your product sends them" not in page


def test_files_that_are_there_are_replaced_only_when_asked(browser):
    b = browser(planned(plan_agreed=True, retention_agreed=True))
    (b.store.root / "config.yaml").write_text("mine")
    assert "Replace the 1 file that is there already: config.yaml" in b.see("/start")
    assert "config.yaml" in b.send("/start", 400, action="write")
    assert (b.store.root / "config.yaml").read_text() == "mine" and b.state.created == []
    b.send("/start", action="write", overwrite="yes")
    assert "Your team is set up" in b.see("/start") and "config.yaml" in b.state.created


def test_the_dashboard_takes_over_when_there_is_one(browser):
    opened: list[bool] = []
    b = browser(planned(plan_agreed=True, retention_agreed=True), open_dashboard=opened.append)
    b.send("/start", action="write")
    assert opened == [True]  # the team starts to work at once
    assert "Open the dashboard" in b.see("/start") and "marketing-agent -c" not in b.see("/start")
    b.send("/start", action="open")
    assert opened == [True, False]


def test_pages_that_are_not_ready_lead_to_the_one_that_is(browser):
    b = browser()
    for path in ("/questions", "/look", "/plan", "/keep", "/start"):
        assert b.goes_to(path) == "/product"
    page = b.see("/product")
    assert 'href="/plan"' not in page and "<b>Plan</b>" in page
    b = browser(asked("price"))
    assert b.goes_to("/plan") == "/questions" and b.goes_to("/start") == "/questions"
    assert 'href="/look"' in b.see("/questions") and 'href="/plan"' not in b.see("/questions")


# --------------------------------------------------------------------------- who may ask


def test_it_answers_only_localhost_and_checks_every_form(tmp_path: Path):
    app = create_onboarding_app(tmp_path / "proj")
    assert TestClient(app, base_url="http://attacker.example").get("/product").status_code == 400
    assert TestClient(app, base_url="http://[::1]:8765").get("/product").status_code == 200
    client = TestClient(app, base_url="http://127.0.0.1")
    forms = {r.path: r for r in app.routes if "POST" in getattr(r, "methods", ())}  # type: ignore[attr-defined]
    assert len(forms) == 9
    for path in forms:
        fields = {"provider": "offline", "action": "agree", "csrf": "forged"}
        assert client.post(path, data=fields).status_code == 400, path
    assert not (tmp_path / "proj/.onboarding").exists()


def test_two_interviews_side_by_side_keep_their_own_sessions(tmp_path: Path):
    def cookie(name: str) -> str:
        client = TestClient(create_onboarding_app(tmp_path / name), base_url="http://127.0.0.1")
        match = re.match(r"(\w+)=", client.get("/product").headers["set-cookie"])
        assert match
        return match[1]

    assert cookie("one") != cookie("two")


def test_a_stored_state_that_cannot_be_read_is_said(tmp_path: Path):
    store = OnboardingStore(tmp_path / "proj")
    store.save(OnboardingState())
    (store.dir / "state.json").write_text("{")
    client = TestClient(create_onboarding_app(store.root), base_url="http://127.0.0.1")
    page = client.get("/product")
    assert page.status_code == 400 and "Cannot read" in page.text and "state.json" in page.text


def test_an_answer_with_markup_stays_text(browser):
    b = browser(asked("price", "season"))
    b.send("/questions", action="answer", question_id="price", answer="<script>alert(1)</script>")
    raw = b.client.get("/questions").text
    assert "<script>alert" not in raw and "&lt;script&gt;alert" in raw


def test_answers_to_unknown_questions_are_ignored(browser):
    b = browser(asked("price"))
    b.send("/questions", action="answer", question_id="nonsense", answer="x")
    assert b.state.answers == []
    worked_in = Answer(question_id="price", question="What about price?", answer="20", worked_in=True)
    b.store.save(b.state.model_copy(update={"answers": [worked_in]}))
    b.send("/questions", action="answer", question_id="price", answer="30")
    assert b.state.answers[0].answer == "20"
