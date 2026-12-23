from __future__ import annotations

import pytest

from marketing_agent.models import Content
from marketing_agent.rendering import markdown_to_text, page_markdown_to_html, render_email
from marketing_agent.text import slug
from marketing_agent.utm import add_utm, find_urls, tag_links, untag_links


def test_tag_only_own_domains_and_keep_punctuation():
    text = "Join https://example.org/register. Also https://other.com/x and https://sub.example.org/y!"
    out = tag_links(text, domains=["example.org"], source="linkedin", medium="social", campaign="c1")
    assert "https://example.org/register?utm_source=linkedin&utm_medium=social&utm_campaign=c1." in out
    assert "https://other.com/x " in out
    assert "sub.example.org/y?utm_source=linkedin" in out
    assert out.endswith("!")


def test_existing_utm_is_kept():
    url = "https://example.org/?utm_source=partner"
    assert add_utm(url, source="a", medium="b", campaign="c") == url


def test_an_address_that_people_read_stays_short():
    text = "[See how](https://example.org/a) or go to https://example.org/b"
    out = tag_links(text, domains=["example.org"], source="s", medium="m", campaign="c", behind_words=True)
    assert (
        out
        == "[See how](https://example.org/a?utm_source=s&utm_medium=m&utm_campaign=c) or go to https://example.org/b"
    )


def test_tags_come_off_again():
    text = (
        "Join https://example.org/register?ref=a. [Shop](https://example.org/shop) or https://other.com/x?b!"
    )
    tagged = tag_links(text, domains=["example.org"], source="a", medium="b", campaign="c", content="d")
    assert tagged.count("utm_content=d") == 2 and untag_links(tagged) == text


def test_markdown_links_are_found():
    assert find_urls("[Register](https://example.org/r) now") == ["https://example.org/r"]


def test_email_render_has_footer_and_escapes_html(app):
    content = Content(
        subject="Hello",
        preheader="Pre",
        body="# Title\n\n<script>alert(1)</script>\n\n[Go](https://example.org/)",
    )
    rendered = render_email(
        content, app.kb, language="de", unsubscribe="[[UNSUB_LINK_DE]]", audience_note="Lehrkräfte"
    )
    assert "<script>" not in rendered.html
    assert "&lt;script&gt;" in rendered.html
    assert 'href="[[UNSUB_LINK_DE]]"' in rendered.html
    assert "Abmelden" in rendered.html and "Impressum" in rendered.html
    assert "https://example.org/imprint" in rendered.text
    assert "Go (https://example.org/)" in rendered.text
    assert rendered.with_unsubscribe("[[UNSUB_LINK_DE]]", "https://x/u").html.count("https://x/u") == 1


def test_markdown_to_text():
    assert markdown_to_text("**Bold** and *it* and `code`\n\n## Head") == "Bold and it and code\n\nHead"


def test_social_text_appends_missing_hashtags():
    c = Content(body="Hello #STEM", hashtags=["STEM", "AI"])
    assert c.social_text() == "Hello #STEM\n\n#AI"


def test_pages_render_tables_but_no_html_of_a_model():
    table = "| Source | Registrations |\n| --- | ---: |\n| newsletter | 5 |\n"
    page = page_markdown_to_html(table)
    assert "<table>" in page and "<td>newsletter</td>" in page
    assert "<script>" not in page_markdown_to_html("<script>alert(1)</script>")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Türchen noch offen", "turchen-noch-offen"),
        ("Straße, Ærø, Łódź", "strasse-aero-lodz"),
        ("Привет", "item"),  # nothing left to spell in ASCII: the fallback stands in
        ("am 2. Tag nach Türchen-Öffnung (beim nächsten Besuch)", "am-2-tag-nach-turchen-offnung-beim"),
    ],
)
def test_slugs_keep_accented_words_readable_and_cut_at_a_word(value, expected):
    assert slug(value, max_len=40) == expected


def test_ids_that_must_start_with_a_letter_get_the_fallback_in_front():
    assert slug("1. Woche", sep="_", fallback="value", letter_first=True) == "value_1_woche"
    assert slug("", fallback="program", letter_first=True) == "program"
