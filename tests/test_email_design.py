"""Emails ready to send: the layout, the brand and the call to action."""

from __future__ import annotations

import hashlib
import json

import pytest
from pydantic import ValidationError

from marketing_agent.config import BrandConfig
from marketing_agent.languages import FOOTER_KEYS
from marketing_agent.models import Content
from marketing_agent.rendering import EmailLook, contrast, render_email


def email(**fields: str) -> Content:
    return Content(
        subject="Your trial ends Friday", preheader="Keep your stats", body="Hello.\n\nMore.", **fields
    )


def test_an_email_has_a_headline_a_button_and_the_footer(app):
    rendered = render_email(
        email(headline="Keep your stats", cta_label="Choose your plan", cta_url="https://example.org/plans"),
        app.kb,
        language="en",
        unsubscribe="{{ unsubscribe_url }}",
        brand=BrandConfig(color="#0f766e", name="Acme"),
    )
    html = rendered.html
    assert ">Keep your stats</h1>" in html
    assert 'href="https://example.org/plans"' in html and ">Choose your plan</a>" in html
    assert "v:roundrect" in html  # the button also shows in Outlook
    assert "#0f766e" in html and ">Acme</span>" in html  # the brand colour, the name where no logo is set
    assert '<p style="margin: 0 0 16px;' in html  # inline styles: some mail clients drop style blocks
    assert 'href="{{ unsubscribe_url }}"' in html and "Keep your stats" in html.split("<body")[1][:600]
    assert rendered.text.startswith("Keep your stats\n\nHello.")
    assert "Choose your plan: https://example.org/plans" in rendered.text


def test_the_footer_speaks_the_readers_language_in_your_words(app):
    def foot(language: str, **footer: dict[str, str]) -> str:
        brand = BrandConfig(footer=footer)
        return render_email(email(), app.kb, language=language, unsubscribe="u", brand=brand).text

    assert "Cancelar subscri\u00e7\u00e3o: u" in foot("pt-BR")
    assert "Abmelden: u" in foot("de") and "Impressum: https://example.org/imprint" in foot("de")
    assert "Tsch\u00fcss: u" in foot("de-AT", de={"unsubscribe": "Tsch\u00fcss"})
    icelandic = dict.fromkeys(FOOTER_KEYS, "x") | {"unsubscribe": "Afskr\u00e1"}
    assert "Afskr\u00e1: u" in foot("is", **{"is": icelandic})


@pytest.mark.parametrize(
    ("footer", "said"),
    [
        ({"de": {"goodbye": "x"}}, r"footer.de has \['goodbye'\]; it can set \['unsubscribe'"),
        ({"is": {"unsubscribe": "x"}}, "footer.is also needs .*this language is not built in"),
    ],
)
def test_footer_words_that_nobody_could_use_are_refused(footer, said):
    with pytest.raises(ValidationError, match=said):
        BrandConfig(footer=footer)


def test_without_a_link_there_is_no_button(app):
    html = render_email(email(cta_label="Go"), app.kb, language="en", unsubscribe="u").html
    assert "v:roundrect" not in html and ">Go</a>" not in html


@pytest.mark.parametrize(("colour", "text"), [("#1d4ed8", "#ffffff"), ("#facc15", "#111827")])
def test_the_button_text_stays_readable_on_any_brand_colour(colour, text):
    look = EmailLook.of(BrandConfig(color=colour), "P")
    assert look.button_text == text and contrast(colour, text) >= 4.5


def test_a_light_brand_colour_does_not_colour_the_links():
    look = EmailLook.of(BrandConfig(color="#facc15"), "P")
    assert look.link_color == look.text_color


def test_the_logo_and_right_to_left_languages(app):
    brand = BrandConfig(logo_url="https://example.org/logo.png", name="Acme")
    html = render_email(email(), app.kb, language="ar", unsubscribe="u", brand=brand).html
    assert '<img src="https://example.org/logo.png"' in html and 'alt="Acme"' in html and 'dir="rtl"' in html


def test_brand_settings_are_checked():
    assert BrandConfig(color="#ABC").color == "#aabbcc"
    for bad in ({"color": "blue"}, {"logo_url": "http://example.org/logo.png"}, {"font": "x;}"}):
        with pytest.raises(ValueError):
            BrandConfig(**bad)


def test_content_approved_before_the_email_fields_keeps_its_hash():
    before = {"subject": "S", "preheader": None, "body": "B", "hashtags": [], "media": [], "recipient": None}
    expected = hashlib.sha256(json.dumps(before, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    assert Content(subject="S", body="B").canonical_hash() == expected
    assert Content(subject="S", body="B", cta_label="Go").canonical_hash() != expected
