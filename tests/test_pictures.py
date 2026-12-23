"""Pictures: what an address opens, what a place takes, the library, and the message that needs one."""

from __future__ import annotations

import html
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from marketing_agent.agents.writer import Writer
from marketing_agent.errors import ConfigError
from marketing_agent.knowledge import Asset, assets_in
from marketing_agent.models import ActionKind, CheckReport, Content, ItemStatus, MediaRef
from marketing_agent.pictures import (
    MAILS,
    NETWORK_LIMITS,
    NoPicture,
    PictureFile,
    add_picture,
    free_from,
    library_for,
    limits_for,
    look_at,
    offered,
    refusal,
)
from marketing_agent.pipeline import Pipeline
from marketing_agent.repository import get_item
from marketing_agent.web.app import create_app
from tests.conftest import T0, add_item
from tests.onboarding_data import csrf_of

BOWL = "https://shop.example/img/Blue%20Bowl_2.JPG?v=3"
KEPT = "# Our pictures. Ask Jo before you add one.\n"
OLD = '- id: blue-bowl-2\n  url: https://shop.example/old.png  # the old glaze\n  alt: {en: "A bowl"}\n'


def jpeg(width: int, height: int) -> bytes:
    """The start of a JPEG with metadata before its size, as cameras write it."""
    metadata = b"\xff\xe1" + (4098).to_bytes(2, "big") + bytes(4096)
    size = height.to_bytes(2, "big") + width.to_bytes(2, "big")
    return b"\xff\xd8" + metadata + b"\xff\xc0\x00\x11\x08" + size + b"\x03" + bytes(64)


@pytest.mark.parametrize(
    ("served", "found"),
    [
        (httpx.Response(200, content=jpeg(1080, 1350)), PictureFile("jpeg", 4176, 1080, 1350)),
        # What the file is counts, not what the server calls it.
        (
            httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=b"\x89PNG1234"),
            PictureFile("png", 8),
        ),
        (
            httpx.Response(200, headers={"Content-Type": "image/svg+xml"}, content=b"<svg/>"),
            PictureFile("svg", 6),
        ),
    ],
)
def test_what_an_address_opens(respx_mock, served: httpx.Response, found: PictureFile):
    respx_mock.get(BOWL).mock(return_value=served)
    assert look_at(BOWL) == found


@pytest.mark.parametrize(
    ("url", "served", "said"),
    [
        ("http://shop.example/bowl.png", None, "has to start with https://"),
        ("https://shop.example:bowl", None, "This is not an address"),
        (
            "https://shop.example/bowl",
            httpx.Response(200, html="<h1>Bowl</h1>"),
            "opens a page, not a picture",
        ),
        ("https://shop.example/bowl.png", httpx.Response(404), "does not open .HTTP 404."),
    ],
)
def test_an_address_that_opens_no_picture(respx_mock, url: str, served, said: str):
    if served:
        respx_mock.get(url).mock(return_value=served)
    with pytest.raises(NoPicture, match=said):
        look_at(url)


@pytest.mark.parametrize(
    ("picture", "place", "said"),
    [
        (PictureFile("png"), "instagram", "Instagram takes no PNG pictures. Save it as JPG"),
        (
            PictureFile("jpeg", 9_000_000),
            "instagram",
            "the picture has 9.0 MB, and Instagram takes at most 8. ",
        ),
        (
            PictureFile("jpeg", 1, 3000, 4000),
            "instagram",
            "too tall for Instagram, at 3000 by 4000. Cut it to 4:5",
        ),
        (
            PictureFile("jpeg", 1, 2000, 1000),
            "instagram",
            "too wide for Instagram, at 2000 by 1000. Cut it to 1.91:1",
        ),
        (PictureFile("jpeg", 1, 1080, 1350), "instagram", None),
        (PictureFile(""), "instagram", None),  # nothing says what it is
        (PictureFile("webp"), "linkedin", "LinkedIn takes no WebP pictures. Save it as JPG, PNG or GIF"),
        (PictureFile("png", 2_100_000), "bluesky", "the picture has 2.1 MB, and Bluesky takes at most 2. "),
        (PictureFile("svg"), "", "many mail programs show no SVG pictures. Save it as PNG, JPG or GIF"),
        (PictureFile("png", 9_000_000), "", None),
    ],
)
def test_what_a_place_does_not_take(picture: PictureFile, place: str, said: str | None):
    problem = refusal(picture, NETWORK_LIMITS.get(place, MAILS))
    assert (problem is None) if said is None else (problem and said in problem)


@pytest.mark.parametrize(
    ("before", "asset_id"),
    [
        (None, "blue-bowl-2"),  # there was no library yet
        (KEPT + "[]\n", "blue-bowl-2"),
        (KEPT + OLD, "blue-bowl-2-2"),  # the name is taken
        (KEPT + "assets:\n" + "".join(f"  {line}\n" for line in OLD.splitlines()), "blue-bowl-2-2"),
    ],
)
def test_a_picture_joins_the_library_below_what_stands_there(tmp_path: Path, before, asset_id: str):
    path = tmp_path / "assets.yaml"
    if before is not None:
        path.write_text(before)
    assert add_picture(tmp_path, BOWL, "Eine blaue Schüssel: groß", "de") == asset_id
    text = path.read_text(encoding="utf-8")
    assert text.startswith((before or "# Pictures your team may use.").removesuffix("[]\n"))
    new = assets_in(text, path)[-1]
    assert (new.id, new.url, new.alt) == (asset_id, BOWL, {"de": "Eine blaue Schüssel: groß"})
    assert add_picture(tmp_path, BOWL, "The same again", "en") == asset_id  # it is there already
    assert path.read_text(encoding="utf-8") == text


def test_a_library_it_cannot_add_to_stays_as_it_is(tmp_path: Path):
    path = tmp_path / "assets.yaml"
    path.write_text("[{id: bowl, url: https://shop.example/bowl.png}]\n")
    with pytest.raises(ConfigError, match="Add it there by hand"):
        add_picture(tmp_path, BOWL, "A bowl", "en")
    assert path.read_text() == "[{id: bowl, url: https://shop.example/bowl.png}]\n"


# --------------------------------------------------------------------------- a post that lacks its picture


@pytest.fixture
def app(make_app):
    insta = {"kind": "social", "type": "console", "language": "en", "settings": {"network": "instagram"}}
    return make_app({"channels": {"insta": insta}})


@pytest.fixture
def client(app):
    return TestClient(create_app(app), base_url="http://localhost", follow_redirects=False)


def without_a_picture(app) -> str:
    """A post as the writer leaves it when it finds no picture that fits, and what the model said about it."""
    content = Content(body="Four ways to start", picture_idea="A bowl on a wooden table")
    item_id = add_item(
        app, channel="insta", status=ItemStatus.NEEDS_ATTENTION, when=T0 + timedelta(days=1), content=content
    )
    with app.db.session() as session:
        row = get_item(session, item_id)
        report = Pipeline(app).checker.check(row, content, use_llm=False).model_dump(mode="json")
        said = {"code": "unclear", "severity": "warning", "source": "llm", "message": "Start with what?"}
        row.check_report = report | {"issues": [*report["issues"], said]}
    return item_id


def stored(app, item_id: str):
    with app.db.session() as session:
        row = get_item(session, item_id)
        session.expunge(row)
    return row


def press(client: TestClient, item_id: str, action: str, **fields: str) -> str:
    token = csrf_of(client.get(f"/items/{item_id}").text)
    assert client.post(f"/items/{item_id}/{action}", data={"csrf": token, **fields}).status_code == 303
    return html.unescape(client.get(f"/items/{item_id}").text)


def test_a_post_that_lacks_a_picture_asks_for_one(app, client, respx_mock):
    served = respx_mock.get(BOWL).mock(return_value=httpx.Response(200, content=jpeg(3000, 4000)))
    first = without_a_picture(app)
    page = client.get(f"/items/{first}").text
    assert (
        "This Instagram post needs a picture" in page and "1 message needs a picture" in client.get("/").text
    )
    assert "<b>Instagram takes no post without a picture.</b>" in page
    assert "The address of a picture for it" in page and "Ask for a change" in page
    assert "Give the picture's address, and say in a few words what it shows" in press(
        client, first, "picture", url=BOWL
    )
    page = press(client, first, "picture", url=BOWL, alt="A blue bowl")
    assert "The picture is too tall for Instagram, at 3000 by 4000. Cut it to 4:5" in page
    assert app.kb.asset("blue-bowl-2") is None  # what does not fit does not join the library

    served.mock(return_value=httpx.Response(200, content=jpeg(1080, 1080)))
    page = press(client, first, "picture", url=BOWL, alt="A blue bowl", ai_generated="true")
    assert "The picture is in. It needs your OK." in page and f'src="{BOWL}"' in page
    assert "added a picture: A blue bowl" in page and "gave it a picture" in page
    row = stored(app, first)
    assert row.status == ItemStatus.PENDING_APPROVAL.value
    assert row.content["media"] == [
        {"url": BOWL, "alt": "A blue bowl", "asset_id": "blue-bowl-2", "ai_generated": True}
    ]
    report = CheckReport.model_validate(row.check_report)
    assert report.passed and [i.code for i in report.warnings] == ["unclear"]  # what the model said stays

    second = without_a_picture(app)  # from now on there is one to choose
    page = client.get(f"/items/{second}").text
    assert "Which picture?" in page and 'value="blue-bowl-2"' in page and "Another picture" in page
    assert "The picture is in. It needs your OK." in press(client, second, "picture", asset_id="blue-bowl-2")


def test_a_picture_listed_by_hand_can_be_chosen_at_once(app, client):
    item_id = without_a_picture(app)
    library = app.cfg.knowledge_dir / "assets.yaml"
    library.write_text("- {id: vase, url: https://shop.example/vase.jpg, alt: A vase}\n")
    assert 'value="vase"' in client.get(f"/items/{item_id}").text
    library.write_text("- {id: vase, url: ")  # half saved: the page shows what was read before
    assert 'value="vase"' in client.get(f"/items/{item_id}").text


def test_a_person_posts_it_with_a_picture_of_their_own(app, client):
    item_id = without_a_picture(app)
    said = stored(app, item_id).content_hash
    assert "read it again" in press(client, item_id, "take", content_hash="an older text")
    page = press(client, item_id, "take", content_hash=said)
    assert "It is yours to post now. The text is ready to copy." in page and "is yours to post<" in page
    assert "It could show this: A bowl on a wooden table" in page
    row = stored(app, item_id)
    assert (row.status, row.approved_hash, row.published_at) == (ItemStatus.HANDED_OFF.value, said, T0)

    assert "It is back." in press(client, item_id, "withdraw")  # they did not post it after all
    row = stored(app, item_id)
    assert (row.status, row.approved_hash, row.published_at) == (ItemStatus.NEEDS_ATTENTION.value, None, None)


def test_a_post_that_waits_is_shown_by_its_picture(app, client):
    post = Content(body="Hot off the wheel", media=[MediaRef(url=BOWL, alt="A bowl")])
    for days in (1, 2):
        add_item(app, channel="insta", content=post, when=T0 + timedelta(days=days))
    first, _, others = client.get("/").text.partition("Then this one")
    assert f'<img src="{BOWL}" alt="A bowl">' in first and f'<img src="{BOWL}" alt="">' in others


def test_only_a_post_that_lacks_nothing_else_can_be_taken(app, client):
    whole = add_item(app, channel="insta", content=Content(body="Hello"))
    assert "so you cannot take it over" in press(
        client, whole, "take", content_hash=stored(app, whole).content_hash
    )
    assert stored(app, whole).status == ItemStatus.PENDING_APPROVAL.value


# --------------------------------------------------------------------------- pictures in the check


def test_the_check_opens_every_picture(app, respx_mock):
    pictures = {
        "https://shop.example/gone.jpg": (httpx.Response(410), "This picture does not open (HTTP 410)"),
        "https://shop.example/tall.jpg": (
            httpx.Response(200, content=jpeg(900, 1600)),
            "tall.jpg: the picture",
        ),
        "https://shop.example/fine.jpg": (httpx.Response(200, content=jpeg(1000, 1000)), ""),
    }
    checker = Pipeline(app).checker
    for url, (served, said) in pictures.items():
        respx_mock.get(url).mock(return_value=served)
        post = Content(body="Four ways to start", media=[MediaRef(url=url, alt="A bowl")])
        row = stored(app, add_item(app, channel="insta", content=post))
        errors = [i.message for i in checker.check(row, post, use_llm=False, verify_links=True).errors]
        assert (len(errors) == 1 and said in errors[0]) if said else errors == []


def test_a_story_may_be_upright(make_app):
    def shape(**settings: str) -> object:
        keys = {"access_token": "t", "ig_user_id": "1"}
        channel = {"kind": "social", "type": "instagram", "settings": keys | settings}
        return limits_for(make_app({"channels": {"insta": channel}}).cfg, "social_post", "insta").shape

    assert shape() == ("4:5", "1.91:1")
    assert shape(media_type="STORIES") is None


def test_a_picture_rests_before_the_same_people_see_it_again(app):
    kiln = Asset(id="kiln", url="https://example.org/kiln.jpg", alt="Our kiln")
    bowl = Asset(id="bowl", url="https://example.org/bowl.jpg", alt="A bowl")
    app.kb.assets[:] = [kiln, bowl]
    day = app.clock.now() + timedelta(days=20)

    def seen(picture: Asset, days: int, **where) -> str:
        content = Content(body="Look", media=[picture.media("en")])
        return add_item(
            app, content=content, when=day + timedelta(days=days), **{"channel": "insta", **where}
        )

    this = seen(kiln, 0)  # its own picture is no reason to take another one
    assert [a.id for a in offered(app, stored(app, this))] == ["kiln", "bowl"]
    seen(bowl, -14)
    seen(bowl, 2, channel="linkedin")
    seen(bowl, 2, status=ItemStatus.REJECTED)
    assert [a.id for a in offered(app, stored(app, this))] == ["kiln", "bowl"]
    assert free_from(app, "insta", "en")["bowl"] == day.date()
    seen(bowl, 13)  # it waits for an OK, and is planned already
    assert [a.id for a in offered(app, stored(app, this))] == ["kiln"]
    assert [a.id for a in library_for(app, "social_post", "insta")] == ["kiln", "bowl"]


def test_the_writer_keeps_the_picture_of_the_draft_it_changes(app):
    kiln = Asset(id="kiln", url="https://example.org/kiln.jpg", alt="Our kiln")
    app.kb.assets[:] = [kiln]
    draft = Content(body="Hot", media=[kiln.media("en")])
    add_item(app, channel="insta", content=draft, when=app.clock.now())
    this = stored(app, add_item(app, channel="insta", content=draft, when=app.clock.now()))
    writer, model = Writer(app), app.llm.for_role("writer")
    writer.draft(this)
    writer.draft(this, previous=draft)
    told = [[a["id"] for a in call["context"]["available_assets"]] for call in model.calls[-2:]]
    assert told == [[], ["kiln"]]


def test_only_pictures_that_a_place_takes_are_offered(app):
    app.kb.assets[:] = [
        Asset(id="drawing", url="https://example.org/drawing.svg", alt="A drawing"),
        Asset(id="screen", url="https://example.org/screen.PNG?w=600", alt="A screen"),
        Asset(id="photo", url="https://example.org/photo.JPG?w=600", alt="A photo"),
        Asset(id="other", url="https://example.org/photo/7", alt="A photo", channels=["bluesky"]),
    ]

    def offered(channel: str, kind: ActionKind = ActionKind.SOCIAL_POST) -> list[str]:
        return [a.id for a in library_for(app, kind, channel)]

    assert offered("insta") == ["photo"]
    assert offered("linkedin") == ["screen", "photo"]
    assert offered("bluesky") == ["drawing", "screen", "photo", "other"]
    assert offered("newsletter", ActionKind.EMAIL_CAMPAIGN) == ["screen", "photo"]
