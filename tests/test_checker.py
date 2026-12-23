from __future__ import annotations

import json
from datetime import date

import httpx
import pytest

from marketing_agent.agents.checker import Checker
from marketing_agent.channels.base import channel_max_length, channel_network
from marketing_agent.knowledge import Asset
from marketing_agent.models import ActionKind, Content, MediaRef, Severity
from marketing_agent.repository import get_item
from marketing_agent.season import Moment
from tests.conftest import add_item


def objection(quote: str, severity: str = "error", **fields: str) -> dict[str, str]:
    """What the model review says about some words of a draft."""
    said = {"code": "unsupported_claim", "why": "No fact says so.", "message": "Your facts hold no prize."}
    return {"quote": quote, "severity": severity, **said, **fields}


def reviewer(*replies: list[dict[str, str]]) -> dict:
    """Settings in which the model review answers with these objections, one list per draft."""
    responses = {"checker": [json.dumps({"issues": found}) for found in replies]}
    return {"llm": {"providers": {"offline": {"type": "fake", "options": {"responses": responses}}}}}


def codes(report) -> set[str]:
    return {i.code for i in report.issues}


def check(app, content: Content, **kw):
    item_id = add_item(app, content=content, **kw)
    with app.db.session() as session:
        item = get_item(session, item_id)
    return Checker(app).check(item, content, use_llm=False, verify_links=False)


def test_clean_post_passes(app):
    report = check(app, Content(body="Write your first invoice: https://example.org/signup?utm_source=x"))
    assert report.passed, report.issues


def test_unknown_link_is_an_error(app):
    report = check(app, Content(body="See https://evil.example.com/page"))
    assert "unknown_link" in codes(report)
    assert not report.passed


def test_placeholder_is_an_error(app):
    assert "placeholder" in codes(check(app, Content(body="Join us on [insert date] TODO")))


def test_everything_in_spanish_is_no_placeholder(app):
    assert "placeholder" not in codes(check(app, Content(body="Para quienes ya lo tienen todo.")))
    assert "placeholder" in codes(check(app, Content(body="Ver la agenda: TODO")))


def test_a_date_beside_the_wrong_weekday_is_an_error(app):
    app.kb.facts.dates["fair"] = date(2027, 6, 5)
    report = check(app, Content(body="See you on Sunday, 5 June 2027."))
    (issue,) = [i for i in report.errors if i.code == "wrong_weekday"]
    assert issue.message == ("It says 'Sunday, 5 June 2027', but 5 June 2027 is a Saturday.")
    assert issue.fixable
    assert check(app, Content(body="See you on Saturday, 5 June 2027.")).passed


def test_a_date_that_reads_two_ways_counts_as_known_when_one_of_them_is(app):
    app.kb.facts.dates["fair"] = date(2027, 6, 5)
    for phrase in ("05/06/2027", "06/05/2027"):
        assert "unknown_date" not in codes(check(app, Content(body=f"See you on {phrase}.")))
    assert "unknown_date" in codes(check(app, Content(body="See you on 07/05/2027.")))


def test_unknown_date_is_an_error(app):
    report = check(app, Content(body="Registration closes on 15 March 2027."))
    assert "unknown_date" in codes(report)
    known = check(app, Content(body="Registration opened on 1 November 2026."))
    assert "unknown_date" not in codes(known)


def test_publish_date_is_allowed(app):
    assert "unknown_date" not in codes(check(app, Content(body="Today, 2 March, we start.")))


def test_too_long_for_channel(app):
    report = check(app, Content(body="x" * 301), channel="bluesky")
    assert "too_long" in codes(report)


def test_personal_email_in_social_post(app):
    report = check(app, Content(body="Write to jane.doe@gmail.com or hello@example.org"))
    messages = [i.message for i in report.issues if i.code == "personal_data"]
    assert len(messages) == 1 and "jane.doe" in messages[0]


def test_banned_phrase_warning(app):
    report = check(app, Content(body="This game-changer will unlock the power of science"))
    banned = [i for i in report.issues if i.code == "banned_phrase"]
    assert banned and all(i.severity == Severity.WARNING for i in banned)


@pytest.mark.parametrize(
    ("timezone", "language", "needed"),
    [
        ("Europe/Berlin", "en", True),
        ("America/New_York", "de", True),
        ("America/New_York", "en", False),
        ("Asia/Tokyo", "pt-BR", False),
    ],
)
def test_an_imprint_is_needed_only_where_the_law_asks_for_it(make_app, timezone, language, needed):
    app = make_app({"project": {"timezone": timezone, "languages": ["en", "de", "pt-BR"]}})
    app.kb.facts.organization.imprint_url = None
    report = check(
        app,
        Content(subject="Hello", body="Hello"),
        kind=ActionKind.EMAIL_CAMPAIGN,
        channel="newsletter",
        audience="customers",
        language=language,
    )
    assert ("footer_facts" in codes(report)) is needed


def test_an_email_in_a_language_without_footer_words_is_held_back(make_app):
    app = make_app({"project": {"languages": ["en", "de", "is"]}})
    email = {"kind": ActionKind.EMAIL_CAMPAIGN, "channel": "newsletter", "audience": "customers"}
    report = check(app, Content(subject="Halló", body="Halló"), language="is", **email)
    (problem,) = [i for i in report.errors if i.code == "footer_language"]
    assert "no words in Icelandic yet. Add them under brand.footer.is" in problem.message
    assert not problem.fixable


def test_email_needs_subject_and_footer_facts(make_app):
    app = make_app()
    report = check(
        app, Content(body="Hello"), kind=ActionKind.EMAIL_CAMPAIGN, channel="newsletter", audience="customers"
    )
    assert "subject_missing" in codes(report)
    app.kb.facts.organization.imprint_url = None
    report = check(
        app,
        Content(subject="Hi", body="Hello"),
        kind=ActionKind.EMAIL_CAMPAIGN,
        channel="newsletter",
        audience="customers",
    )
    assert "footer_facts" in codes(report)


def test_dates_of_the_plan_and_of_the_knowledge_texts_are_known(app):
    body = "Come on 4 May 2031. https://example.org/"
    assert "unknown_date" in codes(check(app, Content(body=body)))
    app.season.moments.append(
        Moment(id="fair", date=date(2031, 5, 4), title="Fair", brief="Meet us.", channels=["linkedin"])
    )
    assert "unknown_date" not in codes(check(app, Content(body=body)))  # the plan a person approved names it
    app.season.moments.clear()
    app.kb.faq += "\nWhen is the fair? On 4 May 2031.\n"
    assert "unknown_date" not in codes(check(app, Content(body=body)))


def test_problems_are_said_in_plain_words(app):
    body = "Win on 3 May 2031: https://elsewhere.example/ " + "x" * 3000
    report = check(app, Content(body=body))
    said = {i.code: i.message for i in report.errors}
    assert said["too_long"] == "The post has 3,046 characters; LinkedIn takes 3,000."
    assert said["unknown_date"] == (
        "It says '3 May 2031', a date that is neither in your facts nor in your plan."
    )
    assert said["unknown_link"] == (
        "It links to https://elsewhere.example/, which is neither in your facts nor on a site you allow."
    )


def test_media_rules(app):
    report = check(
        app, Content(body="Look", media=[MediaRef(url="http://example.org/a.png", asset_id="nope")])
    )
    assert {"unknown_asset", "media_url", "alt_text"} <= codes(report)


def test_an_email_takes_only_pictures_that_mail_programs_show(app):
    pictures = [
        Asset(id="drawing", url="https://example.org/drawing.svg", alt="A drawing"),
        Asset(id="photo", url="https://example.org/photo.JPG?w=600", alt="A photo"),
    ]
    app.kb.assets.extend(pictures)
    for picture, refused in zip(pictures, (True, False), strict=True):
        content = Content(subject="News", body="Look", media=[picture.media("en")])
        email = {"kind": ActionKind.EMAIL_CAMPAIGN, "channel": "newsletter", "audience": "customers"}
        assert ("wrong_picture" in codes(check(app, content, **email))) == refused


def review(app, body: str):
    item_id = add_item(app)
    with app.db.session() as session:
        item = get_item(session, item_id)
    return Checker(app).check(item, Content(body=body), verify_links=False)


def test_what_the_model_objects_to_is_a_doubt_and_blocks_nothing(make_app):
    report = review(make_app(reviewer([objection("Win a laptop")])), "Win a laptop! https://example.org/")
    assert [i.message for i in report.doubts] == ["Your facts hold no prize."]
    assert not report.passed and not report.blocking and report.needs_a_reader


def test_what_a_rule_finds_blocks(app):
    report = review(app, "See https://evil.example.com/page")
    assert [i.code for i in report.blocking] == ["unknown_link"] and not report.doubts


@pytest.mark.parametrize(
    ("quote", "severity"),
    [
        ("“Win a laptop”", Severity.ERROR),  # quotation marks and capitals do not matter
        ("win a laptop … example", Severity.ERROR),  # nor does what the quote leaves out
        ("Win a car", Severity.WARNING),  # the draft says no such thing
        ("", Severity.WARNING),
    ],
)
def test_an_objection_has_to_quote_the_draft(make_app, quote: str, severity: Severity):
    report = review(make_app(reviewer([objection(quote)])), "Win a laptop! https://example.org/")
    assert [i.severity for i in report.issues if i.source == "llm"] == [severity]


def test_the_review_reads_links_without_the_tags_we_put_on_them(make_app):
    app = make_app(reviewer([]))
    review(app, "Join https://example.org/register?utm_source=linkedin&utm_medium=social&utm_campaign=x.")
    [call] = [call for call in app.llm.for_role("checker").calls if call["role"] == "checker"]
    assert call["context"]["draft"]["body"] == "Join https://example.org/register."


def test_the_review_may_change_its_mind_and_does_not_think_aloud(make_app):
    talk = "The facts name no laptop. " * 40
    found = [objection("Win", "none", message=""), objection("a laptop", message=talk)]
    report = review(make_app(reviewer(found)), "Win a laptop! https://example.org/")
    (doubt,) = report.doubts
    assert doubt.message.startswith("The facts name no laptop. ") and doubt.message.endswith("laptop.")
    assert len(doubt.message) <= 320


def test_an_objection_without_a_message_says_why(make_app):
    report = review(make_app(reviewer([objection("Win", message="")])), "Win a laptop! https://example.org/")
    assert [i.message for i in report.doubts] == ["No fact says so."]


@pytest.mark.parametrize("gap", ["[X]", "[N]", "[…]", "[...]", "[ ]", "[__]", "[insert date]"])
def test_a_gap_is_unfinished_text(app, gap: str):
    assert "placeholder" in codes(check(app, Content(body=f"Already {gap} people write invoices.")))


def test_a_label_in_brackets_is_no_gap(app):
    assert "placeholder" not in codes(check(app, Content(body="[Werbung] Write your first invoice.")))


@pytest.mark.parametrize(
    ("text", "given_away"),
    [
        ("2,300 people read our news.", ["2,300"]),
        ("2.300 Menschen lesen uns.", ["2.300"]),  # the same number as another language writes it
        ("2000 people read our news.", []),  # it could be a year
        ("60 % never write an invoice.", ["60 %"]),
        ("We want 500 invoices a month.", []),  # the facts say 500 too
        ("Meet us on 15.10. at 18.30 in 2027.", []),
        ("Three of ten people come back.", []),
    ],
)
def test_a_number_only_the_team_knows_stays_with_the_team(app, text: str, given_away: list[str]):
    app.kb.facts.facts.append("One account holds up to 500 invoices.")
    app.kb.internal["business"] = (
        "2300 readers, 60% never write an invoice, 500 a month is the goal, since 2000, from 18.30 on 15.10."
    )
    issues = [i for i in check(app, Content(body=text)).issues if i.code == "internal_number"]
    assert [i.message.split(". ")[0] for i in issues] == [f"It says {number}" for number in given_away]


def test_link_verification(app, respx_mock):
    respx_mock.head("https://example.org/gone").respond(404)
    respx_mock.head("https://example.org/ok").respond(200)
    item_id = add_item(app)
    with app.db.session() as session:
        item = get_item(session, item_id)
    report = Checker(app).check(
        item,
        Content(body="https://example.org/gone https://example.org/ok"),
        use_llm=False,
        verify_links=True,
    )
    broken = [i for i in report.issues if i.code == "broken_link"]
    assert len(broken) == 1 and "gone" in broken[0].message


def test_a_page_that_does_not_open_right_now_is_no_mistake_in_the_text(app, respx_mock):
    links = {
        "https://example.org/off": httpx.ConnectError("no route"),
        "https://example.org/slow": httpx.ReadTimeout("slow"),
    }
    for url, failure in links.items():
        respx_mock.head(url).mock(side_effect=failure)
    with app.db.session() as session:
        item = get_item(session, add_item(app))
    report = Checker(app).check(item, Content(body=" ".join(links)), use_llm=False, verify_links=True)
    assert not report.blocking and [i.message for i in report.warnings if i.code == "link_unverified"] == [
        "Nothing answers at https://example.org/off. Is the address right?",
        "https://example.org/slow takes too long to answer. Try again later.",
    ]


def test_messages_that_differ_in_their_tags_share_one_look_at_the_page(app, respx_mock):
    page = respx_mock.head("https://example.org/new").respond(404)
    checker = Checker(app)
    with app.db.session() as session:
        item = get_item(session, add_item(app))
    for n in range(3):
        link = f"https://example.org/new?utm_source=linkedin&utm_content={n}"
        report = checker.check(item, Content(body=link), use_llm=False, verify_links=True)
        assert [i.message for i in report.blocking] == [
            "This link does not work (HTTP 404): https://example.org/new"
        ]
    assert page.call_count == 1


def test_a_link_that_was_put_right_is_opened_again(app, clock, respx_mock):
    page = respx_mock.head("https://example.org/new")
    checker, content = Checker(app), Content(body="https://example.org/new")
    with app.db.session() as session:
        item = get_item(session, add_item(app))

    def broken() -> bool:
        report = checker.check(item, content, use_llm=False, verify_links=True)
        return any(i.code == "broken_link" for i in report.issues)

    page.respond(404)
    assert broken()
    page.respond(200)
    assert broken() and page.call_count == 1  # the messages of one run share what it saw
    clock.advance(minutes=2)
    assert not broken()


INSTAGRAM_CARRIERS = [
    ("instagram", {"access_token": "t", "ig_user_id": "1"}),
    ("postiz", {"api_key": "k", "integration_id": "i", "provider": "instagram"}),
    ("postiz", {"api_key": "k", "integration_id": "i", "provider": "instagram-standalone"}),
    ("console", {"network": "instagram"}),
    ("webhook", {"url": "https://hooks.example.org/post", "network": "Instagram"}),
]
OTHER_NETWORKS = [
    ("linkedin", {"access_token": "t", "author_urn": "urn:li:organization:1"}),
    ("postiz", {"api_key": "k", "integration_id": "i", "provider": "linkedin-page"}),
    ("console", {"network": "linkedin"}),
    ("console", {}),
    ("webhook", {"url": "https://hooks.example.org/post"}),
]


def social(make_app, type_: str, settings: dict):
    return make_app(
        {"channels": {"social": {"kind": "social", "type": type_, "language": "en", "settings": settings}}}
    )


@pytest.mark.parametrize(("type_", "settings"), INSTAGRAM_CARRIERS)
def test_instagram_needs_an_image_whichever_adapter_carries_it(make_app, type_, settings):
    app = social(make_app, type_, settings)
    assert channel_network(app.cfg, "social") == "instagram"
    assert channel_max_length(app.cfg, "social") == 2200
    report = check(app, Content(body="Door 1 is open"), channel="social")
    (issue,) = [i for i in report.issues if i.code == "media_required"]
    assert issue.message == ("Instagram takes no post without a picture.")
    assert not issue.fixable  # no rewrite can add an image the library does not have

    image = MediaRef(url="https://example.org/door-1.png", alt="Door 1")
    assert "media_required" not in codes(
        check(app, Content(body="Door 1 is open", media=[image]), channel="social")
    )


@pytest.mark.parametrize(("type_", "settings"), OTHER_NETWORKS)
def test_other_networks_need_no_image(make_app, type_, settings):
    app = social(make_app, type_, settings)
    assert channel_network(app.cfg, "social") != "instagram"
    assert "media_required" not in codes(check(app, Content(body="Door 1 is open"), channel="social"))


def test_a_link_nobody_can_tap_is_an_error(make_app):
    app = social(make_app, "console", {"network": "instagram"})
    image = MediaRef(url="https://example.org/door-1.jpg", alt="Door 1")
    report = check(app, Content(body="See https://example.org/signup", media=[image]), channel="social")
    (issue,) = report.errors
    assert issue.code == "dead_link"
    assert issue.message == (
        "Nobody can tap a link in a post on Instagram. Take https://example.org/signup out and send people "
        "to the link in your profile."
    )
    assert check(app, Content(body="Link in bio", media=[image]), channel="social").passed


def test_a_missing_image_is_rewritten_when_the_library_has_one(make_app):
    app = social(make_app, "console", {"network": "instagram"})
    app.kb.assets.append(Asset(id="door-1", url="https://example.org/door-1.jpg", alt="Door 1"))
    report = check(app, Content(body="Door 1 is open"), channel="social")
    (issue,) = [i for i in report.issues if i.code == "media_required"]
    assert issue.message == "Instagram takes no post without a picture."
    assert issue.fixable


def test_length_limit_and_network_come_from_the_settings(make_app):
    app = make_app(
        {
            "channels": {
                "sky": {"kind": "social", "type": "console", "settings": {"network": "bluesky"}},
                "own": {
                    "kind": "social",
                    "type": "console",
                    "settings": {"network": "bluesky", "max_length": 250},
                },
                "toot": {"kind": "social", "type": "mastodon", "settings": {"base_url": "https://m.example"}},
                "plain": {"kind": "social", "type": "console", "settings": {}},
            }
        }
    )
    assert [channel_max_length(app.cfg, n) for n in ("sky", "own", "toot", "plain")] == [300, 250, 500, 3000]
    assert [channel_network(app.cfg, n) for n in ("sky", "toot", "plain")] == ["bluesky", "mastodon", None]
    assert (
        channel_network(app.cfg, "newsletter") is None and channel_max_length(app.cfg, "newsletter") is None
    )


def test_the_writer_is_told_the_network_not_the_adapter(make_app, monkeypatch):
    import marketing_agent.agents.writer as writer_module

    app = social(make_app, "console", {"network": "instagram"})
    seen: list[str] = []
    original = writer_module.complete_json

    def spy(provider, *, user, **kwargs):
        seen.append(user)
        return original(provider, user=user, **kwargs)

    monkeypatch.setattr(writer_module, "complete_json", spy)
    item_id = add_item(app, channel="social")
    with app.db.session() as session:
        writer_module.Writer(app).draft(get_item(session, item_id))
    assert '"network": "instagram"' in seen[0]
