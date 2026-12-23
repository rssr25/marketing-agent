from __future__ import annotations

import io
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from marketing_agent.errors import OnboardingError
from marketing_agent.onboarding.sources import (
    email_addresses,
    html_to_text,
    read_document,
    read_repository,
    read_website,
)

HOME = """<html><head><title>Home</title><meta name="description" content="A tool for classes."></head>
<body><nav><a href="/private/x">p</a> <a href="/blog/1">Blog</a> <a href="/about">About</a>
<a href="https://other.example/">other</a> <a href="/logo.png">logo</a> <a href="/faq#top">FAQ</a></nav>
<script>var secret = 1;</script><style>p {}</style><p>Welcome to the tool.</p></body></html>"""


def test_html_to_text_keeps_visible_text_title_and_links():
    page = html_to_text(HOME)
    assert page.title == "Home"
    assert page.text.startswith("A tool for classes.")
    assert "Welcome to the tool." in page.text
    assert "secret" not in page.text and "p {}" not in page.text
    assert "/about" in page.links


APP_SHELL = """<html><head><title>Calendar</title><meta name="description" content="24 doors about AI.">
<script type="module" src="/assets/index-1a2b.js"></script></head><body><div id="app"></div></body></html>"""


def test_a_page_built_by_javascript_is_recognised():
    page = html_to_text(APP_SHELL)
    assert page.scripted and page.text == "24 doors about AI."
    assert not html_to_text(HOME.replace("Welcome to the tool.", "Welcome. " * 60)).scripted
    assert not html_to_text("<p>Short page without scripts.</p>").scripted


@respx.mock
def test_website_says_when_it_could_read_only_the_description():
    respx.get("https://example.org/robots.txt").respond(404)
    respx.get("https://example.org/").respond(200, html=APP_SHELL)
    result = read_website("https://example.org/")
    assert [t.text for t in result.texts] == ["24 doors about AI."]
    assert result.skipped == [
        "https://example.org/: the page builds its content with JavaScript, so only its description could be "
        "read; the repository or a document will tell more"
    ]


@respx.mock
def test_website_reads_about_and_faq_pages_first_and_stays_on_the_site():
    respx.get("https://example.org/robots.txt").respond(200, text="User-agent: *\nDisallow: /private\n")
    respx.get("https://example.org/").respond(200, html=HOME)
    respx.get("https://example.org/about").respond(200, html="<title>About</title><p>We are a team.</p>")
    respx.get("https://example.org/faq").respond(200, html="<p>Questions and answers.</p>")
    respx.get("https://example.org/blog/1").respond(200, html="<p>A blog post.</p>")

    result = read_website("https://example.org", max_pages=3)
    assert [t.ref for t in result.texts] == [
        "https://example.org/",
        "https://example.org/about",
        "https://example.org/faq",
    ]
    assert result.texts[1].title == "About"
    assert any("2 more pages" in s for s in result.skipped)

    result = read_website("https://example.org")
    assert [t.ref for t in result.texts][-1] == "https://example.org/blog/1"
    assert any("/private/x: robots.txt" in s for s in result.skipped)


@respx.mock
@pytest.mark.parametrize(
    ("start", "links", "read"),
    [
        (  # a shop: what it is before single products, the blog last
            "/",
            "/blog/how-we-price /products/red-bag /collections/all /visit /pages/about-us /pricing",
            "/pricing /visit /pages/about-us /products/red-bag /collections/all /blog/how-we-price",
        ),
        (  # one project on the site of a larger organisation: its own pages before the organisation's
            "/projects/lamp/",
            "/about /news /projects/lamp/parts/list /projects/lamp/faq /imprint /projects",
            "/projects/lamp/faq /imprint /projects/lamp/parts/list /about /projects /news",
        ),
        (  # the same page in another language says nothing new
            "/",
            "/de/preise /de /en/pricing /menu.html /en/blog",
            "/en/pricing /menu.html /en/blog /de/preise /de",
        ),
    ],
    ids=["shop", "folder", "languages"],
)
def test_website_reads_what_tells_most_first(start: str, links: str, read: str):
    respx.get("https://example.org/robots.txt").respond(404)
    menu = "".join(f'<a href="{link}">x</a>' for link in links.split())
    respx.get(f"https://example.org{start}").respond(200, html=f'<html lang="en-GB"><p>Hi</p>{menu}</html>')
    respx.get(url__regex=r"https://example\.org/.+").respond(200, html="<p>A page.</p>")
    result = read_website(f"https://example.org{start}")
    assert [t.ref.removeprefix("https://example.org") for t in result.texts] == [start, *read.split()]


@respx.mock
def test_website_follows_the_start_redirect_but_no_redirect_off_the_site():
    respx.get("http://example.org/robots.txt").respond(404)
    respx.get("http://example.org/").respond(301, headers={"location": "https://www.example.org/"})
    respx.get("https://www.example.org/").respond(
        200, html='<p>Home</p><a href="/about">About</a><a href="/data">Data</a>'
    )
    respx.get("https://www.example.org/about").respond(
        302, headers={"location": "https://elsewhere.example/"}
    )
    respx.get("https://www.example.org/data").respond(200, json={"not": "html"})

    result = read_website("http://example.org/")
    assert [t.ref for t in result.texts] == ["https://www.example.org/"]
    assert result.skipped == [
        "https://www.example.org/about leads to another website (https://elsewhere.example/)",
        "https://www.example.org/data is not a web page but application/json",
    ]


@respx.mock
@pytest.mark.parametrize(
    ("answer", "said"),
    [
        ({"status_code": 404}, "there is no page at https://example.org/"),
        ({"status_code": 403}, "does not let me read it (HTTP 403). Save its pages as PDF"),
        ({"status_code": 500}, "answers with an error (HTTP 500). Try again later"),
        ({"status_code": 302, "headers": {"location": "/"}}, "leads from one address to the next"),
        ({"status_code": 302, "headers": {"location": "app://open"}}, "which is not a web page"),
        ({"side_effect": httpx.ConnectError("refused")}, "Is the address right?"),
        ({"side_effect": httpx.ReadTimeout("slow")}, "takes too long to answer"),
        ({"side_effect": httpx.ConnectError("CERTIFICATE_VERIFY_FAILED")}, "its certificate is not valid"),
        ({"side_effect": httpx.RemoteProtocolError("odd")}, "(RemoteProtocolError)"),
    ],
)
def test_a_website_that_cannot_be_read_says_why_in_plain_words(answer: dict[str, Any], said: str):
    respx.get("https://example.org/robots.txt").respond(404)
    page = respx.get("https://example.org/")
    if "side_effect" in answer:
        page.mock(side_effect=answer["side_effect"])
    else:
        page.respond(**answer)
    with pytest.raises(OnboardingError) as refused:
        read_website("https://example.org/")
    assert said in str(refused.value)


@respx.mock
def test_each_page_is_told_as_it_is_read():
    respx.get("https://example.org/robots.txt").respond(404)
    respx.get("https://example.org/").respond(
        200, html='<title>Home</title><p>Hi</p><a href="/about">About</a>'
    )
    respx.get("https://example.org/about").respond(200, html="<title>About us</title><p>We are a team.</p>")
    heard: list[str] = []
    read_website("https://example.org/", tell=heard.append)
    assert len(heard) == 2 and "About us" in heard[1]


@respx.mock
def test_website_refuses_when_robots_txt_excludes_the_start_page():
    respx.get("https://example.org/robots.txt").respond(200, text="User-agent: *\nDisallow: /\n")
    with pytest.raises(OnboardingError, match=r"robots\.txt"):
        read_website("https://example.org/")


def test_website_needs_an_http_address():
    with pytest.raises(OnboardingError, match="http"):
        read_website("ftp://example.org/")


def test_repository_reads_what_users_read_first_and_never_follows_links(tmp_path: Path):
    repo = tmp_path / "repo"
    for folder in ("docs", "src/locales", "src/models", "node_modules/pkg", ".git", "templates"):
        (repo / folder).mkdir(parents=True)
    (repo / "README.md").write_text("# Calendar\nA free advent calendar.")
    (repo / "docs/guide.md").write_text("How classes join.")
    (repo / "docs/blob.md").write_bytes(b"\0\1binary")
    (repo / "src/locales/de.json").write_text('{"door": "Türchen"}')
    (repo / "src/models/progress.py").write_text("class Progress:\n    badges: list[str]")
    (repo / "src/app.py").write_text("print('not read')")
    (repo / "node_modules/pkg/README.md").write_text("vendored")
    (repo / ".git/HEAD").write_text("ref: refs/heads/main")
    (repo / "LICENSE").write_text("MIT")
    (repo / "templates/index.html").write_text("<title>Start</title><p>Open a door</p><script>x()</script>")
    secret = tmp_path / "secret.md"
    secret.write_text("TOKEN")
    (repo / "docs/linked.md").symlink_to(secret)

    result = read_repository(str(repo), tmp_path / "work")
    assert [t.ref for t in result.texts] == [
        "README.md",
        "src/locales/de.json",
        "docs/guide.md",
        "templates/index.html",
        "src/models/progress.py",
    ]
    assert result.texts[3].text == "Open a door" and result.texts[3].title == "Start"
    assert not any("TOKEN" in t.text or "vendored" in t.text for t in result.texts)


PEOPLE = "\n".join(f"pupil{n}@school.example, class 7b" for n in range(6))


def test_email_addresses_counts_different_addresses_and_not_image_names():
    text = "Write to Team@Example.org or team@example.org; logo@2x.png, icon@3x.webp; git@github.com:org/x"
    assert email_addresses(text) == 2


def test_repository_leaves_out_data_folders_and_files_about_people(tmp_path: Path):
    repo = tmp_path / "repo"
    for folder in ("docs", "exports", "src/db", "data/notes"):
        (repo / folder).mkdir(parents=True)
    (repo / "README.md").write_text("# Calendar\nQuestions? Write to team@calendar.example.")
    (repo / "docs/participants.md").write_text(PEOPLE)
    (repo / "exports/registrations.txt").write_text("one row")
    (repo / "src/db/README.md").write_text("how the tables work")
    (repo / "data/notes/plan.md").write_text("notes")

    result = read_repository(str(repo), tmp_path / "work")
    assert [t.ref for t in result.texts] == ["README.md"]
    assert "team@calendar.example" in result.texts[0].text
    assert result.skipped == [
        "data/: a folder that usually holds data, so it was not read",
        "exports/: a folder that usually holds data, so it was not read",
        "src/db/: a folder that usually holds data, so it was not read",
        "docs/participants.md: holds 6 email addresses, so it looks like data about people; not read",
    ]


def test_repository_leaves_out_what_is_not_meant_for_others(tmp_path: Path):
    inner = ("docs/private/launch.md", "docs/runbooks/servers.md", "deploy/README.md", "archive/tour.html")
    boring = ("docs/reviews/security-review-2026.md", "SECURITY.md", "backend/tests/README.md", "robots.txt")
    for name in ("README.md", "docs/guide.md", *inner, *boring):
        (tmp_path / "repo" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "repo" / name).write_text(f"This is {name}")

    result = read_repository(str(tmp_path / "repo"), tmp_path / "work")
    assert [t.ref for t in result.texts] == ["README.md", "docs/guide.md"]
    assert result.skipped == [
        "archive/: a folder that holds old or unfinished things, so it was not read",
        "deploy/: a folder that is about running the software, so it was not read",
        "docs/private/: a folder that is not meant for others, so it was not read",
        "docs/runbooks/: a folder that is about running the software, so it was not read",
    ]


def test_repository_no_kind_of_text_takes_the_room_of_the_others(tmp_path: Path):
    long = "What developers need to know. " * 600
    texts = {f"docs/{n}.md": long for n in range(5)}
    for code in ("ar", "de", "en", "pt-BR"):
        texts[f"locales/{code}/app.json"] = f'{{"hello": "{code}"}}'
        texts[f"content/tour.{code}.md"] = f"In {code}"
    for name, text in texts.items():
        (tmp_path / "repo" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "repo" / name).write_text(text)

    result = read_repository(str(tmp_path / "repo"), tmp_path / "work")
    assert [t.ref for t in result.texts] == [
        "locales/en/app.json",  # what users read, in English and one more language
        "locales/ar/app.json",
        "docs/0.md",
        "docs/1.md",
        "content/tour.en.md",
        "content/tour.ar.md",
    ]
    assert result.skipped == ["3 more files of the repository not read (size budget)"]


def test_a_document_about_people_is_refused():
    contact = "Contact: team@calendar.example"
    assert read_document("flyer.md", contact.encode()).text == contact
    with pytest.raises(OnboardingError, match="holds 6 email addresses"):
        read_document("class-list.txt", PEOPLE.encode())


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_repository_clones_a_git_url(tmp_path: Path):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "README.md").write_text("Cloned readme")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    for args in (["init", "-q"], ["add", "README.md"], ["commit", "-q", "-m", "init"]):
        subprocess.run([*git, *args], cwd=origin, check=True, capture_output=True)  # noqa: S603 - fixed args
    result = read_repository(origin.as_uri(), tmp_path / "work")
    assert [(t.ref, t.text) for t in result.texts] == [("README.md", "Cloned readme")]


def test_repository_refuses_credentials_in_the_url_and_unknown_folders(tmp_path: Path):
    with pytest.raises(OnboardingError, match="token"):
        read_repository("https://user:secret@example.org/repo.git", tmp_path)
    with pytest.raises(OnboardingError, match="neither a folder"):
        read_repository(str(tmp_path / "missing"), tmp_path)


def _docx(xml: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", xml)
    return buffer.getvalue()


def _pdf(text: str) -> bytes:
    content = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Resources << /Font << /F1 5 0 R >> >> "
        b"/Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def test_documents_of_each_type_are_read():
    assert read_document("brief.md", b"# Brief\nTeachers register.").text == "# Brief\nTeachers register."
    html = read_document("page.html", b"<title>Flyer</title><p>Join us</p>")
    assert (html.title, html.text) == ("Flyer", "Join us")
    docx = _docx(
        '<w:document xmlns:w="w"><w:body><w:p><w:r><w:t>First paragraph</w:t></w:r></w:p>'
        '<w:p><w:r><w:t xml:space="preserve">Second </w:t></w:r><w:r><w:t>one &amp; more</w:t></w:r>'
        "<w:r><w:tab/></w:r></w:p><w:tbl/></w:body></w:document>"
    )
    assert read_document("concept.docx", docx).text == "First paragraph\nSecond one & more"
    assert "Hello PDF" in read_document("press.pdf", _pdf("Hello PDF")).text


def test_documents_that_cannot_be_read_are_refused():
    with pytest.raises(OnboardingError, match="unsupported"):
        read_document("sheet.xlsx", b"x")
    with pytest.raises(OnboardingError, match="no readable text"):
        read_document("empty.md", b"  \n")
    with pytest.raises(OnboardingError, match="not a valid DOCX"):
        read_document("broken.docx", b"not a zip")
    with pytest.raises(OnboardingError, match="could not read the PDF"):
        read_document("broken.pdf", b"%PDF-1.4 garbage")
