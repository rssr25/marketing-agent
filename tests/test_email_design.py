"""Emails ready to send: the layout, the brand and the call to action."""

from __future__ import annotations

import hashlib
import json

import pytest
from pydantic import ValidationError

from marketing_agent.config import BrandConfig
from marketing_agent.languages import FOOTER_KEYS
from marketing_agent.models import Content, MediaRef
from marketing_agent.rendering import EmailLook, contrast, render_email
from marketing_agent.rendering.body import Block, email_blocks, markdown_to_text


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


def drawn(markdown: str) -> list[Block]:
    return email_blocks(markdown, EmailLook.of(BrandConfig(), "P"))


def test_a_numbered_list_becomes_steps():
    (steps,) = drawn(
        "1. **Open the sample.** It has your name.\n2. **Change it:** the client, the price\n3. Send it."
    )
    assert steps.kind == "steps"
    assert [(row.number, row.label, row.text) for row in steps.rows[:2]] == [
        (1, "Open the sample", "It has your name."),
        (2, "Change it", "The client, the price"),  # it stands on its own line, so it starts like one
    ]
    assert steps.rows[2].label == "" and "Send it." in steps.rows[2].text
    (rest,) = drawn("4. Four\n5. Five")
    assert [row.number for row in rest.rows] == [4, 5]


def test_points_with_labels_become_details_or_highlights():
    (details,) = drawn("- **When:** 5 October, 10:00\n- **Where** \u2013 [online](https://example.org/x)")
    assert details.kind == "details"
    assert [row.label for row in details.rows] == ["When", "Where"]
    assert (
        details.rows[0].text == "5 October, 10:00" and 'href="https://example.org/x"' in details.rows[1].text
    )
    long = "It shows each attempt, the error it ended in and when the next one starts, so nobody reads logs."
    (highlights,) = drawn(f"- **A timeline.** {long}\n- **Less memory:** only the next hour")
    assert highlights.kind == "highlights" and highlights.rows[0].text == long
    assert highlights.rows[1].text == "Only the next hour"


@pytest.mark.parametrize(
    "markdown",
    [
        "- one\n- two",
        "- **Five invoices** a month are free\n- **Unlimited** ones cost 9 euros",  # the start of a sentence
        "- **When:** Friday\n- bring a friend",  # only some points have a label
        "- **Bold**\n- **Bolder**",
    ],
)
def test_other_lists_stay_lists(markdown):
    (block,) = drawn(markdown)
    assert block.kind == "text" and block.html.startswith("<ul") and block.html.count("<li") == 2
    assert block.html.count("<strong>") == markdown.count("**") / 2


def test_a_quote_becomes_a_box_and_its_number_stands_large():
    (box,) = drawn("> Only until Friday.")
    assert box.kind == "box" and "Only until Friday." in box.html
    (figure,) = drawn("> **40%** less waste than last year")
    assert figure.kind == "figure"
    assert (figure.rows[0].label, figure.rows[0].text) == ("40%", "less waste than last year")
    assert [b.kind for b in drawn("> **Good to know:** it is free")] == ["box"]
    assert [b.kind for b in drawn("> **40%** less\n>\n> And more.")] == ["box"]


def test_code_keeps_its_lines_in_the_email_and_its_plain_text():
    code = "def job():\n    return __name__ < 2"
    markdown = f"Copy **this**:\n\n```python\n{code}\n```\n\nDone."
    text, block, done = drawn(markdown)
    assert (text.kind, block.kind, done.kind) == ("text", "code", "text")
    assert block.html == "def job():<br>&nbsp;&nbsp;&nbsp;&nbsp;return __name__ &lt; 2"
    assert markdown_to_text(markdown) == f"Copy this:\n\n{code}\n\nDone."


def test_the_blocks_reach_the_email_and_its_plain_text(app):
    body = "Hi,\n\n1. **Open it.** Now.\n\n- **When:** Friday\n\n> **9 euros** a month\n\n<b>no</b>"
    sent = render_email(
        Content(
            subject="S",
            body=body,
            sign_off="Warm regards\nThe team",
            cta_label="Go",
            cta_url="https://x.org/",
        ),
        app.kb,
        language="en",
        unsubscribe="u",
        brand=BrandConfig(color="#0f766e"),
    )
    html = sent.html
    assert ">1</td>" in html and 'class="label"' in html and ">9 euros</span>" in html
    assert "&lt;b&gt;no" in html and "<b>no" not in html  # HTML from a model stays text
    assert "Warm regards<br />" in html and html.index(">Go</a>") < html.index("Warm regards")
    assert "> " not in sent.text and "9 euros a month" in sent.text and "1. Open it. Now." in sent.text
    assert "Go: https://x.org/\n\nWarm regards\nThe team\n\n--" in sent.text


@pytest.mark.parametrize("background", ["#f3f4f6", "#111827", "#7c3aed", "#ffffff"])
def test_the_footer_reads_on_any_background(background):
    look = EmailLook.of(BrandConfig(background=background, text_color="#111827", color="#111827"), "P")
    assert contrast(look.muted, background) >= 4.5 and contrast(look.color_on_background, background) >= 3


def test_a_white_brand_colour_does_not_vanish():
    assert EmailLook.of(BrandConfig(color="#ffffff"), "P").color == "#1f2937"


def test_a_picture_stands_at_the_top(app):
    picture = MediaRef(url="https://example.org/a.png", alt="A bowl")
    html = render_email(
        Content(subject="S", headline="Bowls", body="B", media=[picture]),
        app.kb,
        language="en",
        unsubscribe="u",
    ).html
    assert html.index('<img src="https://example.org/a.png"') < html.index(">Bowls</h1>")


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
