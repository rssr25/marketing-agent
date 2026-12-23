"""What a website shows of a brand, and the email that shows a look while it is chosen."""

from __future__ import annotations

import pytest
import respx

from marketing_agent.config import BrandConfig
from marketing_agent.onboarding.look import _colour, brand_settings, find_look, sample_email
from marketing_agent.onboarding.models import BrandKit, FoundLook, Organization, ProductProfile
from marketing_agent.onboarding.sources import read_website

URL = "https://www.lantern.example/"


def look(markup: str, css: str = "") -> FoundLook:
    page = f"<html><head><style>{css}</style></head><body>{markup}</body></html>"
    return find_look(page, URL, lambda _: None)


@pytest.mark.parametrize(
    ("value", "colour"),
    [
        ("#E4572E", "#e4572e"),
        ("1px solid #abc", "#aabbcc"),
        ("#e4572eff", "#e4572e"),
        ("#e4572e80", None),  # half transparent: not a colour of its own
        ("rgb(228, 87, 46)", "#e4572e"),
        ("rgb(228 87 46 / 50%)", None),
        ("rgba(228, 87, 46, 1)", "#e4572e"),
        ("hsl(221 83% 53%)", "#2463eb"),
        ("221 83% 53%", "#2463eb"),  # as design systems store it
        ("228 87 46", "#e4572e"),
        ("oklch(0.6279 0.2577 29.23)", "#ff0000"),
        ("oklch(62.79% 0.2577 29.23)", "#ff0000"),
        ("transparent", None),
        ("inherit", None),
    ],
)
def test_colours_are_read_in_every_notation(value: str, colour: str | None):
    assert _colour(value) == colour


def test_the_brand_colour_counts_more_than_what_is_only_used_often():
    css = """
      :root { --primary: 24 80% 44%; --danger: #dc2626; --gray-500: #6b7280; }
      .btn { background: hsl(var(--primary)); color: #fff } .btn-danger { background: #dc2626 }
      a { color: #17324d } p { color: #222 } .x { color: #1da1f2 }
    """
    assert look("", css).colors == ["#ca5e16", "#17324d"]


def test_dark_mode_and_libraries_do_not_speak_for_the_brand():
    css = """
      :root { --brand: #0f766e } .dark { --brand: #facc15 }
      :root { --swiper-theme-color: #007aff; --brand-color: var(--brand) }
      .swiper-button { color: var(--swiper-theme-color) }
    """
    assert look("", css).colors == ["#0f766e"]


def test_a_theme_colour_and_a_styled_button_count_too():
    page = '<a class="cta" style="background-color:#7c3aed">Go</a>'
    assert look(page).colors == ["#7c3aed"]
    markup = (
        '<head><meta name="theme-color" content="#0f766e">'
        '<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#facc15"></head>'
    )
    assert find_look(markup, URL, lambda _: None).colors == ["#0f766e"]


def test_fonts_are_those_of_the_whole_page_and_not_of_every_computer():
    css = """
      body { font-family: "Inter Variable", Helvetica, sans-serif } h1 { font-family: Lora, serif }
      .icon { font-family: "Font Awesome 6" } code { font-family: "JetBrains Mono" }
    """
    assert look("", css).fonts == ["Inter", "Lora"]
    assert look("", "body { font-family: Arial, sans-serif }").fonts == []
    linked = '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Source+Sans+3:wght@400">'
    assert find_look(linked, URL, lambda _: None).fonts == ["Source Sans 3"]


def test_a_logo_is_the_products_own_and_one_that_mails_can_show():
    found = look(
        '<header><img src="/img/logo.png" alt="Lantern"></header>'
        '<img src="/customers/acme-logo.png"><img src="/img/lantern-logo-small.jpg">'
    )
    assert found.logos == [f"{URL}img/logo.png", f"{URL}img/lantern-logo-small.jpg"] and found.notes == []

    icon = '<link rel="apple-touch-icon" sizes="180x180" href="/touch.png">'
    found = look(f'{icon}<nav><img src="/logo.svg"></nav>')
    assert found.logos == [f"{URL}touch.png"]
    assert "is an SVG, which mail programs do not show" in found.notes[0]


@respx.mock
def test_the_website_reader_brings_the_look_along():
    respx.get(f"{URL}robots.txt").respond(200, text="User-agent: *\nDisallow: /private\n")
    respx.get(URL).respond(
        200,
        html='<link rel="stylesheet" href="/main.css"><link rel="stylesheet" href="/private/x.css">'
        '<link rel="stylesheet" href="https://cdn.example/theme.css">'
        '<link rel="stylesheet" href="http://10.0.0.1/inside.css">'
        '<link rel="stylesheet" href="/gone.css"><p>Lights for bikes.</p>',
    )
    css = {"content-type": "text/css"}
    respx.get(f"{URL}main.css").respond(200, headers=css, text="body { font-family: Lora }")
    respx.get("https://cdn.example/theme.css").respond(200, headers=css, text=":root { --brand: #0f766e }")
    respx.get(f"{URL}gone.css").respond(404)
    heard: list[str] = []
    result = read_website(URL, tell=heard.append)
    assert (result.look.colors, result.look.fonts) == (["#0f766e"], ["Lora"])
    assert result.skipped == [] and any("lantern.example" in line for line in heard)
    asked = {str(call.request.url) for call in respx.calls}
    assert f"{URL}private/x.css" not in asked and "http://10.0.0.1/inside.css" not in asked


def test_the_chosen_look_becomes_the_projects_brand():
    kit = BrandKit(
        provided=True,
        colors=["#e4572e", "#17324d"],
        fonts=["Inter, Arial", "Lora"],
        logo_url="https://x.example/l.png",
    )
    settings = brand_settings(kit, "Lantern")
    assert settings == {
        "name": "Lantern",
        "logo_url": "https://x.example/l.png",
        "color": "#e4572e",
        "font": "Lora",  # the first that is the name of one font
    }
    assert BrandConfig(**settings).color == "#e4572e"
    assert brand_settings(BrandKit(), "Lantern") == {"name": "Lantern"}


def test_the_look_is_shown_on_an_email_with_the_products_own_words():
    profile = ProductProfile(
        name="Lantern",
        one_liner="A bike light that charges while you ride",
        description="Lantern sits on the hub. It needs no battery. It shines for years. It costs 49 euros.",
        claims=["No battery", "Made to be repaired"],
        organization=Organization(name="Lantern GmbH", website=URL),
    )
    email = sample_email(profile, BrandKit(colors=["#c2410c"], fonts=["Lora"]))
    assert email.subject == "A bike light that charges while you ride"
    assert "#c2410c" in email.html and "Lora" in email.html and "Made to be repaired" in email.html
    assert "It shines for years." in email.html and "49 euros" not in email.html  # an email, not the page
    assert "lantern.example" in email.html

    bare = sample_email(ProductProfile(), BrandKit())  # before anything is known
    assert "Your product" in bare.html
