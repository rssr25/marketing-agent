from __future__ import annotations

import hashlib
import hmac
import json

import pytest

from marketing_agent.channels.base import build_channel
from marketing_agent.channels.social.bluesky import build_facets
from marketing_agent.channels.social.linkedin import to_little_text
from marketing_agent.errors import PermanentAdapterError
from marketing_agent.models import MediaRef
from marketing_agent.rendering import SocialPost

IMG = "https://example.org/a.png"


def channel(app, type_: str, settings: dict):
    app.cfg.channels["sx"] = app.cfg.channels["linkedin"].model_copy(
        update={"type": type_, "settings": settings}
    )
    return build_channel(app.cfg, "sx", app.adapter_ctx)


def test_postiz_post_with_image(app, respx_mock):
    respx_mock.get(IMG).respond(200, content=b"png", headers={"content-type": "image/png"})
    upload = respx_mock.post("https://api.postiz.com/public/v1/upload").respond(
        json={"id": "u1", "path": "https://up/x.png"}
    )
    posts = respx_mock.post("https://api.postiz.com/public/v1/posts").respond(
        json=[{"postId": "p9", "integration": "i1"}]
    )
    ch = channel(app, "postiz", {"api_key": "key", "integration_id": "i1", "provider": "linkedin"})
    result = ch.publish(
        SocialPost(text="Hello", language="de", media=[MediaRef(url=IMG, alt="Alt")]), item_id="x"
    )
    assert result.external_id == "p9"
    assert upload.calls[0].request.headers["authorization"] == "key"
    body = json.loads(posts.calls[0].request.content)
    post = body["posts"][0]
    assert body["type"] == "now" and post["integration"] == {"id": "i1"}
    assert post["value"][0] == {
        "content": "Hello",
        "image": [{"id": "u1", "path": "https://up/x.png", "alt": "Alt"}],
    }
    assert post["settings"] == {"__type": "linkedin"}


def test_postiz_check(app, respx_mock):
    respx_mock.get("https://api.postiz.com/public/v1/integrations").respond(
        json=[{"id": "i1", "disabled": True}]
    )
    ch = channel(app, "postiz", {"api_key": "key", "integration_id": "i1", "provider": "x"})
    assert "disabled" in ch.check()[0]


def test_linkedin_little_text():
    assert (
        to_little_text("AI (KI) for #schools & [all]") == "AI \\(KI\\) for {hashtag|\\#|schools} & \\[all\\]"
    )


def test_linkedin_post(app, respx_mock):
    route = respx_mock.post("https://api.linkedin.com/rest/posts").respond(
        201, headers={"x-restli-id": "urn:li:share:123"}
    )
    ch = channel(app, "linkedin", {"access_token": "t", "author_urn": "urn:li:organization:5"})
    result = ch.publish(SocialPost(text="Hi #ai", language="de"), item_id="x")
    req = route.calls[0].request
    assert req.headers["linkedin-version"] == "202609" and req.headers["x-restli-protocol-version"] == "2.0.0"
    body = json.loads(req.content)
    assert body["author"] == "urn:li:organization:5" and body["commentary"] == "Hi {hashtag|\\#|ai}"
    assert result.url == "https://www.linkedin.com/feed/update/urn:li:share:123/"


def test_linkedin_rejects_bad_urn(app):
    with pytest.raises(PermanentAdapterError):
        channel(app, "linkedin", {"access_token": "t", "author_urn": "12345"})


def test_bluesky_facets_use_utf8_bytes():
    text = "Grüße https://example.org/x #KI"
    facets = build_facets(text)
    link = next(f for f in facets if f["features"][0]["$type"].endswith("#link"))
    start = len("Grüße ".encode())
    assert link["index"] == {"byteStart": start, "byteEnd": start + len(b"https://example.org/x")}
    tag = next(f for f in facets if f["features"][0]["$type"].endswith("#tag"))
    assert tag["features"][0]["tag"] == "KI"


def test_bluesky_post(app, respx_mock):
    respx_mock.post("https://bsky.social/xrpc/com.atproto.server.createSession").respond(
        json={"accessJwt": "jwt", "did": "did:plc:abc"}
    )
    create = respx_mock.post("https://bsky.social/xrpc/com.atproto.repo.createRecord").respond(
        json={"uri": "at://did:plc:abc/app.bsky.feed.post/3k", "cid": "c"}
    )
    ch = channel(app, "bluesky", {"identifier": "lab.bsky.social", "app_password": "p"})
    result = ch.publish(SocialPost(text="Hello https://example.org", language="en"), item_id="x")
    body = json.loads(create.calls[0].request.content)
    assert body["repo"] == "did:plc:abc" and body["record"]["langs"] == ["en"]
    assert create.calls[0].request.headers["authorization"] == "Bearer jwt"
    assert result.url == "https://bsky.app/profile/lab.bsky.social/post/3k"


def test_bluesky_length_limit(app):
    ch = channel(app, "bluesky", {"identifier": "a", "app_password": "p"})
    with pytest.raises(PermanentAdapterError):
        ch.publish(SocialPost(text="x" * 301, language="en"), item_id="x")


def test_mastodon_idempotency(app, respx_mock):
    route = respx_mock.post("https://social.example/api/v1/statuses").respond(
        json={"id": "1", "url": "https://s/1"}
    )
    ch = channel(app, "mastodon", {"base_url": "https://social.example", "access_token": "t"})
    result = ch.publish(SocialPost(text="Hi", language="de"), item_id="item-1")
    assert route.calls[0].request.headers["idempotency-key"] == "item-1"
    assert json.loads(route.calls[0].request.content)["language"] == "de"
    assert result.url == "https://s/1"


def test_instagram_single_image(app, respx_mock):
    base = "https://graph.facebook.com/v23.0"
    media = respx_mock.post(f"{base}/99/media").respond(json={"id": "c1"})
    respx_mock.get(f"{base}/c1").respond(json={"status_code": "FINISHED"})
    publish = respx_mock.post(f"{base}/99/media_publish").respond(json={"id": "m1"})
    ch = channel(app, "instagram", {"access_token": "t", "ig_user_id": "99"})
    post = SocialPost(text="Caption", language="de", media=[MediaRef(url=IMG, alt="A", ai_generated=True)])
    assert ch.publish(post, item_id="x").external_id == "m1"
    sent = media.calls[0].request.content.decode()
    assert "is_ai_generated=true" in sent and "caption=Caption" in sent
    assert "creation_id=c1" in publish.calls[0].request.content.decode()


def test_instagram_requires_image(app):
    ch = channel(app, "instagram", {"access_token": "t", "ig_user_id": "99"})
    with pytest.raises(PermanentAdapterError, match="image"):
        ch.publish(SocialPost(text="x", language="de"), item_id="x")


def test_webhook_signature(app, respx_mock):
    route = respx_mock.post("https://hooks.example/post").respond(json={"id": "h1"})
    ch = channel(app, "webhook", {"url": "https://hooks.example/post", "secret": "s3"})
    assert ch.publish(SocialPost(text="Hi", language="en"), item_id="i").external_id == "h1"
    req = route.calls[0].request
    expected = "sha256=" + hmac.new(b"s3", req.content, hashlib.sha256).hexdigest()
    assert req.headers["x-marketing-agent-signature"] == expected
