"""Read what a product says about itself: its website, its code repository and its documents.

Everything read here is untrusted text. It reaches the onboarding model only as reference data, and the
onboarding agent has no adapters: it cannot post, send or change anything. Nothing read from a repository is
ever run.

What is read goes to the model provider, so records about people stay out: repository folders that usually
hold data (exports, dumps, backups) are not entered, and a repository file or document that holds more than
a few email addresses is left out or refused as data about people.
"""

from __future__ import annotations

import heapq
import html
import io
import os
import re
import shutil
import subprocess
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import unquote, urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from marketing_agent.errors import OnboardingError
from marketing_agent.http import make_client, unreachable
from marketing_agent.languages import LANGUAGES, base
from marketing_agent.onboarding.look import find_look
from marketing_agent.onboarding.models import FoundLook
from marketing_agent.text import fold

SourceKind = Literal["description", "website", "repository", "document"]

ROBOTS_AGENT = "marketing-agent"
MAX_PAGES = 12
MAX_PAGE_BYTES = 2_000_000
MAX_STYLESHEET_BYTES = 1_500_000
MAX_TEXT_CHARS = 15_000
MAX_DOCUMENT_CHARS = 40_000
MAX_REPO_CHARS = 150_000
# No kind of file takes the room of the others: a project's notes for developers can fill all of it.
MAX_KIND_CHARS = 30_000
# The same text in more languages than this says nothing new.
MAX_LANGUAGES = 2
MAX_CODE_CHARS = 30_000
MAX_CODE_FILE_CHARS = 8_000
MAX_FILE_BYTES = 1_000_000
MAX_DOCUMENT_BYTES = 25_000_000
MAX_PDF_PAGES = 200
DOCUMENT_TYPES = (".pdf", ".docx", ".md", ".markdown", ".txt", ".rst", ".html", ".htm")
# A contact address or a few maintainers are fine; more addresses than this make a text data about people.
MAX_EMAIL_ADDRESSES = 5
_EMAIL = re.compile(r"[\w.%+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")
# logo@2x.png names an image, not an address.
_IMAGE_NAME = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|avif)$", re.IGNORECASE)


@dataclass
class SourceText:
    kind: SourceKind
    ref: str
    text: str
    title: str = ""


@dataclass
class ReadResult:
    texts: list[SourceText] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    look: FoundLook = field(default_factory=FoundLook)


# Hears about each text as it is read, so that a person can follow.
Tell = Callable[[str], None]


def _quiet(_line: str) -> None:
    return


def email_addresses(text: str) -> int:
    """How many different email addresses ``text`` holds."""
    return len({m.lower() for m in _EMAIL.findall(text) if not _IMAGE_NAME.search(m)})


def _about_people(name: str, text: str) -> str | None:
    """Why ``text`` must not go to the model, or None when it may."""
    count = email_addresses(text)
    if count > MAX_EMAIL_ADDRESSES:
        return f"{name}: holds {count} email addresses, so it looks like data about people"
    return None


def clip(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... {len(text) - limit} more characters not read]"


# --------------------------------------------------------------------------- HTML


_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe", "canvas", "object"}
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "figcaption", "footer",
    "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
    "section", "table", "td", "th", "tr", "ul",
}  # fmt: skip


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self.title = ""
        self.description = ""
        self.language = ""
        self.scripts = 0
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            self.scripts += 1
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        values = {k: v or "" for k, v in attrs}
        if tag == "html":
            self.language = _language(values.get("lang", "").strip().lower())
        elif tag == "title":
            self._in_title = True
        elif tag == "a" and values.get("href"):
            self.links.append(values["href"])
        elif tag == "meta":
            name = (values.get("name") or values.get("property") or "").lower()
            if name in ("description", "og:description") and not self.description:
                self.description = values.get("content", "").strip()
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if tag == "title":
            self._in_title = False
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_title:
            self.title += data
        else:
            self.parts.append(data)

    def text(self) -> str:
        lines = [re.sub(r"[ \t\r\f\v\xa0]+", " ", line).strip() for line in "".join(self.parts).split("\n")]
        out: list[str] = []
        for line in lines:
            if line or (out and out[-1]):
                out.append(line)
        return "\n".join(out).strip()


# A page with less visible text than this that runs scripts is taken to build its content in the browser.
SCRIPTED_PAGE_CHARS = 300


@dataclass
class Page:
    title: str
    text: str
    links: list[str]
    scripted: bool = False  # the content is built by JavaScript; only the description could be read
    language: str = ""  # the one the page names, as two letters


def html_to_text(markup: str) -> Page:
    parser = _TextExtractor()
    parser.feed(markup)
    parser.close()
    body = parser.text()
    scripted = parser.scripts > 0 and len(body) < SCRIPTED_PAGE_CHARS
    if parser.description and parser.description not in body:
        body = f"{parser.description}\n\n{body}".strip()
    return Page(
        title=re.sub(r"\s+", " ", parser.title).strip(),
        text=body,
        links=parser.links,
        scripted=scripted,
        language=parser.language,
    )


# --------------------------------------------------------------------------- website


# What pages are called that say what a product is, for whom, at what price, how it works and who is behind
# it, whatever the product: the first letters of a word in the last part of the address.
_TELLING = (
    "about", "ueber", "uber", "propos", "acerca", "nosotros", "quien", "chi", "over", "sobre", "hakkimizda",
    "product", "produkt", "produit", "prodott", "service", "leistung", "angebot", "solution", "loesung",
    "feature", "funktion", "fonction", "funcion", "funzion", "functie", "how", "works", "tour",
    "pric", "preis", "prix", "tarif", "precio", "prezz", "prijs", "preco", "cennik", "fiyat", "plans",
    "faq", "help", "hilfe", "aide", "ayuda", "aiuto", "question", "fragen",
    "customer", "kunden", "client", "testimonial", "referen", "stories", "cases", "team", "partner",
    "contact", "kontakt", "contatt", "contacto", "press", "prensa", "media", "brand", "donat", "spenden",
)  # fmt: skip
# The pages whose addresses an email footer needs, wherever on the site they are.
_LEGAL = (
    "imprint", "impressum", "legal", "mentions", "privacy", "datenschutz", "confidential", "privacidad",
)  # fmt: skip
# Pages that tell little about the product, by any part of the address.
_LITTLE = {
    "blog", "news", "post", "posts", "tag", "tags", "category", "categories", "kategorie", "archive",
    "archiv", "author", "page", "career", "careers", "karriere", "job", "jobs", "login", "signin", "logout",
    "account", "konto", "cart", "warenkorb", "basket", "checkout", "kasse", "wishlist", "terms", "agb",
    "cookie", "cookies", "changelog", "release", "releases", "status", "search", "suche", "feed",
}  # fmt: skip
_SKIP_SUFFIXES = {
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".avif", ".ico", ".zip", ".gz", ".mp4", ".webm",
    ".mp3", ".wav", ".css", ".js", ".mjs", ".map", ".xml", ".json", ".rss", ".woff", ".woff2", ".ttf",
    ".docx", ".xlsx", ".pptx",
}  # fmt: skip


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def _parts(url: str) -> list[str]:
    return [part for part in fold(unquote(urlsplit(url).path)).split("/") if part]


def _language(part: str) -> str:
    """The language a part of an address stands for: "de" and "de-at" are German, "shop" is none."""
    code = re.fullmatch(r"([a-z]{2})(?:[-_][a-z]{2,4})?", part)
    return code[1] if code and code[1] in LANGUAGES else ""


def reading_rank(url: str, start: str, language: str = "") -> int:
    """How late to read a page of the site that ``start`` belongs to; the lowest comes first.

    First come the pages that say what the product is, then the others near the start page, then deeper ones.
    A start page in a folder is about one of several things on that site, so pages outside the folder come
    later. Last are pages that tell little, such as the blog, and those in another language than
    ``language``, the one of the start page.
    """
    home, here = _parts(start), _parts(url)
    if home and "." in home[-1]:  # index.html stands for its folder
        home.pop()
    words = [set(re.split(r"[^a-z0-9]+", part)) for part in here]
    last = words[-1] if words else set()
    if any(word.startswith(_LEGAL) for word in last):
        return 1
    inside = here[: len(home)] == home
    below = here[len(home) :] if inside else here
    own = next(filter(None, map(_language, home)), language)
    spoken = next(filter(None, map(_language, here)), "")
    if spoken and spoken == own:
        below = [part for part in below if _language(part) != spoken]
    rank = min(max(len(below) - 1, 0), 2)
    if not any(word.startswith(_TELLING) for word in last):
        rank += 1
    if not inside:
        rank += 4
    if urlsplit(url).query or any(part & _LITTLE for part in words[-len(below) :] if below):
        rank += 10
    if spoken and spoken != own:
        rank += 20
    return rank


def _normalize(url: str) -> str:
    url, _ = urldefrag(url.strip())
    parts = urlsplit(url)
    return parts._replace(path=parts.path or "/").geturl()


def _robots(client: httpx.Client, url: str) -> RobotFileParser | None:
    parts = urlsplit(url)
    try:
        response = client.get(f"{parts.scheme}://{parts.netloc}/robots.txt")
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    parser = RobotFileParser()
    parser.parse(response.text.splitlines())
    return parser


def _fetch_html(client: httpx.Client, url: str, host: str | None) -> tuple[str, str]:
    """Fetch one page and return (final URL, markup). ``host`` limits where redirects may lead."""
    current = url
    for _ in range(5):
        try:
            with client.stream("GET", current, headers={"Accept": "text/html,application/xhtml+xml"}) as resp:
                if resp.is_redirect:
                    target = urljoin(current, resp.headers.get("location", ""))
                    if not target.startswith(("https://", "http://")):
                        raise OnboardingError(f"{current} leads to {target!r}, which is not a web page")
                    if host is not None and _host(target) != host:
                        raise OnboardingError(f"{current} leads to another website ({target})")
                    current = _normalize(target)
                    continue
                if resp.status_code >= 400:
                    raise OnboardingError(_refused(current, resp.status_code))
                content_type = resp.headers.get("content-type", "")
                if "html" not in content_type.lower():
                    raise OnboardingError(
                        f"{current} is not a web page but {content_type or 'something else'}"
                    )
                body = bytearray()
                for chunk in resp.iter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_PAGE_BYTES:
                        break
                raw = bytes(body[:MAX_PAGE_BYTES])
                try:
                    return current, raw.decode(resp.charset_encoding or "utf-8", errors="replace")
                except LookupError:
                    return current, raw.decode("utf-8", errors="replace")
        except httpx.HTTPError as exc:
            raise OnboardingError(unreachable(current, exc)) from exc
    raise OnboardingError(f"{url} leads from one address to the next without an end")


def _refused(url: str, status: int) -> str:
    if status in (404, 410):
        return f"there is no page at {url}"
    if status in (401, 403, 429):
        return (
            f"{url} does not let me read it (HTTP {status}). Save its pages as PDF and add them as documents"
        )
    return f"{url} answers with an error (HTTP {status}). Try again later"


def _fetch_stylesheet(
    client: httpx.Client, url: str, host: str, robots: RobotFileParser | None
) -> str | None:
    """A stylesheet the start page links to: from the same site, or by https from the host that serves it."""
    target = _host(url)
    public = "." in target and not re.fullmatch(r"[\d.]+|.*:.*", target)
    if target != host and not (url.startswith("https://") and public):
        return None
    if target == host and robots is not None and not robots.can_fetch(ROBOTS_AGENT, url):
        return None
    try:
        with client.stream("GET", url, headers={"Accept": "text/css"}) as resp:
            if resp.status_code != 200 or "css" not in resp.headers.get("content-type", "").lower():
                return None
            body = bytearray()
            for chunk in resp.iter_bytes():
                body.extend(chunk)
                if len(body) > MAX_STYLESHEET_BYTES:
                    break
            return bytes(body[:MAX_STYLESHEET_BYTES]).decode("utf-8", errors="replace")
    except httpx.HTTPError:
        return None  # the look is a first guess: it does without this file


def read_website(
    url: str, *, client: httpx.Client | None = None, max_pages: int = MAX_PAGES, tell: Tell = _quiet
) -> ReadResult:
    """Read the start page and up to ``max_pages - 1`` pages of the same site, those that tell most about the
    product first (:func:`reading_rank`), and how the start page looks.

    robots.txt is respected. The start page may redirect to another host (http to https, a www prefix); the
    pages after it must stay on the host the start page ended up on.
    """
    start = _normalize(url)
    if not start.startswith(("https://", "http://")) or not urlsplit(start).hostname:
        raise OnboardingError(f"the website must be an http(s) address, not {url!r}")
    own_client = client is None
    http = client or make_client(timeout=20.0)
    result = ReadResult()
    try:
        robots = _robots(http, start)
        if robots is not None and not robots.can_fetch(ROBOTS_AGENT, start):
            raise OnboardingError(
                f"the robots.txt of {urlsplit(start).netloc} asks crawlers not to read {start}; "
                "save the important pages as PDF or HTML and upload them as documents instead"
            )
        final, markup = _fetch_html(http, start, None)
        fetched = 1
        host = _host(final)
        result.look = find_look(markup, final, lambda css: _fetch_stylesheet(http, css, host, robots))
        seen = {start, final}
        waiting: list[tuple[int, int, str]] = []  # how late to read it, when it was found, its address
        language = ""
        page_url: str | None = final
        while page_url is not None:
            page = html_to_text(markup)
            language = language or page.language
            if page.text:
                result.texts.append(SourceText("website", page_url, clip(page.text), page.title))
                tell(page.title or page_url)
            if page.scripted:
                result.skipped.append(
                    f"{page_url}: the page builds its content with JavaScript, so "
                    + ("only its description could be read" if page.text else "no text could be read")
                    + "; the repository or a document will tell more"
                )
            elif not page.text:
                result.skipped.append(f"{page_url}: no readable text")
            for href in page.links:
                link = _normalize(urljoin(page_url, href))
                if link in seen or not link.startswith(("https://", "http://")) or _host(link) != host:
                    continue
                if PurePosixPath(urlsplit(link).path).suffix.lower() in _SKIP_SUFFIXES:
                    continue
                seen.add(link)
                heapq.heappush(waiting, (reading_rank(link, final, language), len(seen), link))
            page_url = None
            while waiting and fetched < max_pages:
                *_, candidate = heapq.heappop(waiting)
                if robots is not None and not robots.can_fetch(ROBOTS_AGENT, candidate):
                    result.skipped.append(f"{candidate}: robots.txt asks crawlers to stay away")
                    continue
                fetched += 1
                try:
                    page_url, markup = _fetch_html(http, candidate, host)
                except OnboardingError as exc:
                    result.skipped.append(str(exc))
                    continue
                seen.add(page_url)
                break
        if waiting:
            result.skipped.append(f"{len(waiting)} more pages of {host} not read (limit {max_pages})")
    finally:
        if own_client:
            http.close()
    return result


# --------------------------------------------------------------------------- repository


_REMOTE = re.compile(r"^(https://|ssh://|file://|git@[\w.-]+:)")
_SKIP_DIRS = {
    "node_modules", "dist", "build", "vendor", "venv", "env", "__pycache__", "coverage", "target", "out",
    "bower_components", "site-packages", "tmp", "temp", "logs", "test", "tests", "__tests__", "e2e",
    "test-results", "playwright-report",
}  # fmt: skip
# Folders that are left alone, and why. Records are data about people. How software is run and checked says
# little about the product and a lot about where it is weak. Old or unfinished things would be told as true.
_LEFT_ALONE = {
    **dict.fromkeys(
        ("data", "database", "databases", "db", "dump", "dumps", "export", "exports", "backup", "backups",
         "seed", "seeds", "fixtures", "uploads"),
        "usually holds data",
    ),
    **dict.fromkeys(("private", "internal", "confidential", "secret", "secrets"), "is not meant for others"),
    **dict.fromkeys(
        ("deploy", "deployment", "deployments", "infra", "infrastructure", "ops", "devops", "terraform",
         "ansible", "helm", "k8s", "kubernetes", "runbook", "runbooks", "security", "audit", "audits",
         "incidents", "postmortems"),
        "is about running the software",
    ),
    **dict.fromkeys(
        ("archive", "archived", "old", "legacy", "deprecated", "draft", "drafts"),
        "holds old or unfinished things",
    ),
}  # fmt: skip
_DOC_DIRS = {"docs", "doc", "documentation", "wiki", "handbook", "guide", "guides"}
_DOC_SUFFIXES = {".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc"}
_I18N_DIRS = {"locales", "locale", "i18n", "lang", "langs", "translations", "messages"}
_I18N_SUFFIXES = {".json", ".yaml", ".yml", ".po", ".properties", ".arb", ".ftl"}
_META_FILES = {"package.json", "pyproject.toml", "composer.json", "cargo.toml", "setup.cfg", "manifest.json"}
_MARKUP_SUFFIXES = {".html", ".htm", ".vue", ".svelte"}
_MODEL_DIRS = {"models", "model", "entities", "entity", "schema", "schemas"}
_MODEL_FILES = {"models.py", "schema.prisma", "schema.sql", "schema.graphql", "schema.rb", "models.ts"}
_CODE_SUFFIXES = {
    ".py",
    ".ts",
    ".js",
    ".prisma",
    ".sql",
    ".rb",
    ".go",
    ".java",
    ".kt",
    ".php",
    ".cs",
    ".graphql",
}
_BORING = {
    "license",
    "licence",
    "copying",
    "code_of_conduct",
    "contributing",
    "security",
    "notice",
    "authors",
    "robots",
    "ofl",
}
# A review of its weak spots is not about the product, wherever it lies: docs/reviews/security-review.md.
_INNER_WORDS = {
    "security", "vulnerability", "vulnerabilities", "pentest", "audit", "incident", "postmortem", "runbook",
}  # fmt: skip


_LANGUAGE_CODE = re.compile(r"[a-z]{2}(?:[-_][a-z]{2,4})?", re.IGNORECASE)


def _tier(rel: PurePosixPath) -> int | None:
    """Reading order for a repository file, or None to leave it out. Lower tiers are read first."""
    name = rel.name.lower()
    stem = name.split(".", 1)[0]
    suffix = rel.suffix.lower()
    dirs = {part.lower() for part in rel.parts[:-1]}
    if stem == "readme":
        return 0 if len(rel.parts) == 1 else 3
    if stem in _BORING or _INNER_WORDS & set(re.split(r"[^a-z]+", stem)):
        return None
    if suffix in _I18N_SUFFIXES and dirs & _I18N_DIRS:
        return 1
    if suffix in _DOC_SUFFIXES:
        return 2 if dirs & _DOC_DIRS else 4
    if name in _META_FILES and len(rel.parts) <= 2:
        return 3
    if suffix in _MARKUP_SUFFIXES:
        return 5
    if name in _MODEL_FILES or suffix == ".prisma" or (suffix in _CODE_SUFFIXES and dirs & _MODEL_DIRS):
        return 6
    return None


def _walk(root: Path, left_alone: list[str]) -> Iterator[Path]:
    """Files under ``root``. The folders of ``_LEFT_ALONE`` are not entered; ``left_alone`` hears of them."""
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        kept = []
        for name in sorted(dirnames):
            if name.startswith(".") or name.lower() in _SKIP_DIRS:
                continue
            if reason := _LEFT_ALONE.get(name.lower()):
                folder = (Path(current) / name).relative_to(root).as_posix()
                left_alone.append(f"{folder}/: a folder that {reason}, so it was not read")
                continue
            kept.append(name)
        dirnames[:] = kept
        for filename in sorted(filenames):
            path = Path(current) / filename
            if not path.is_symlink():
                yield path


def _without_language(rel: str) -> tuple[str, str]:
    """What a path is in every language, and its own: ("locales/*/app.json", "de") for locales/de/app.json."""
    parts, language = re.split(r"([/.])", rel), ""
    for i, part in enumerate(parts):
        if _LANGUAGE_CODE.fullmatch(part) and base(part) in LANGUAGES:
            parts[i], language = "*", base(part)
    return "".join(parts), language


def _read_tree(root: Path, tell: Tell) -> ReadResult:
    ranked: list[tuple[int, int, str, bool, str, Path]] = []
    result = ReadResult()
    for path in _walk(root, result.skipped):
        rel = PurePosixPath(path.relative_to(root).as_posix())
        tier = _tier(rel)
        if tier is not None:
            text, language = _without_language(rel.as_posix())
            ranked.append((tier, len(rel.parts), text, language != "en", rel.as_posix(), path))
    ranked.sort(key=lambda entry: entry[:5])
    used: Counter[int] = Counter()
    languages: Counter[str] = Counter()
    not_read = 0
    for tier, _depth, in_any_language, _foreign, rel_path, path in ranked:
        is_code = tier == 6
        if languages[in_any_language] >= MAX_LANGUAGES and in_any_language != rel_path:
            continue
        if used.total() >= MAX_REPO_CHARS or used[tier] >= (MAX_CODE_CHARS if is_code else MAX_KIND_CHARS):
            not_read += 1
            continue
        if path.stat().st_size > MAX_FILE_BYTES:
            result.skipped.append(f"{rel_path}: larger than {MAX_FILE_BYTES // 1_000_000} MB")
            continue
        raw = path.read_bytes()
        if b"\0" in raw[:8192]:
            continue
        text = raw.decode("utf-8", errors="replace")
        title = ""
        if tier == 5:
            page = html_to_text(text)
            text, title = page.text, page.title
        text = text.strip()
        if not text:
            continue
        reason = _about_people(rel_path, text)
        if reason:
            result.skipped.append(f"{reason}; not read")
            continue
        text = clip(text, MAX_CODE_FILE_CHARS if is_code else MAX_TEXT_CHARS)
        result.texts.append(SourceText("repository", rel_path, text, title))
        tell(rel_path)
        used[tier] += len(text)
        languages[in_any_language] += 1
    if not_read:
        result.skipped.append(f"{not_read} more files of the repository not read (size budget)")
    if not result.texts:
        result.skipped.append(f"{root.name}: no README, docs, translations or page templates found")
    return result


def _clone(url: str, target: Path) -> Path:
    if urlsplit(url).password:
        raise OnboardingError(
            "do not put a password or token in the repository URL; git uses your credential helper or SSH key"
        )
    git = shutil.which("git")
    if git is None:
        raise OnboardingError(
            "reading a repository by URL needs git; install it or give a local folder instead"
        )
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    command = [
        git, "-c", "protocol.ext.allow=never", "-c", "core.symlinks=false",
        "clone", "--depth", "1", "--quiet", "--", url, str(target),
    ]  # fmt: skip
    try:
        # A fixed argument list, no shell; "--" keeps the URL from being read as an option.
        subprocess.run(  # noqa: S603
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired as exc:
        raise OnboardingError(f"cloning {url} took longer than 5 minutes") from exc
    except subprocess.CalledProcessError as exc:
        lines = (exc.stderr or "").strip().splitlines()
        raise OnboardingError(f"could not clone {url}: {lines[-1] if lines else 'git failed'}") from exc
    return target


def read_repository(location: str, workdir: Path, *, tell: Tell = _quiet) -> ReadResult:
    """Read a local folder, or clone a git URL (https://, ssh://, git@host:path, file://) into ``workdir``.

    The README is read first, then what users read (translations), docs, package metadata, other texts, page
    templates and data models, up to a size budget for each kind and for all of them. Symbolic links are never
    followed.
    """
    location = location.strip()
    if _REMOTE.match(location):
        tell(f"Fetching {location}")
        root = _clone(location, workdir / "repository")
    else:
        root = Path(location).expanduser()
        if not root.is_dir():
            raise OnboardingError(
                f"repository {location!r} is neither a folder nor a git URL (https://, ssh://, git@host:path)"
            )
    return _read_tree(root.resolve(), tell)


# --------------------------------------------------------------------------- documents


_DOCX_TOKEN = re.compile(r"<w:t(?:\s[^>]*)?>([^<]*)</w:t>|<w:tab/>|<w:br/>")


def _docx_text(name: str, data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > 50_000_000:
                raise OnboardingError(f"{name}: the document text is too large to read")
            xml = archive.read(info).decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise OnboardingError(f"{name}: not a valid DOCX file") from exc
    paragraphs = []
    for chunk in xml.split("</w:p>"):
        parts = []
        for match in _DOCX_TOKEN.finditer(chunk):
            tag = match.group(0)
            parts.append("\t" if tag == "<w:tab/>" else "\n" if tag == "<w:br/>" else match.group(1))
        paragraphs.append(html.unescape("".join(parts)).strip())
    return "\n".join(p for p in paragraphs if p)


def _pdf_text(name: str, data: bytes) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise OnboardingError(f"{name}: the PDF is password protected")
        pages = [page.extract_text() or "" for page in reader.pages[:MAX_PDF_PAGES]]
        extra = len(reader.pages) - MAX_PDF_PAGES
    except OnboardingError:
        raise
    except Exception as exc:  # pypdf raises many kinds of errors on damaged files
        raise OnboardingError(f"{name}: could not read the PDF ({exc.__class__.__name__}: {exc})") from exc
    text = "\n\n".join(p.strip() for p in pages if p.strip())
    if extra > 0:
        text += f"\n[... {extra} more pages not read]"
    return text


def read_document(name: str, data: bytes) -> SourceText:
    suffix = PurePosixPath(name).suffix.lower()
    if suffix not in DOCUMENT_TYPES:
        raise OnboardingError(f"{name}: unsupported type; upload PDF, DOCX, Markdown, HTML or plain text")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise OnboardingError(f"{name}: larger than {MAX_DOCUMENT_BYTES // 1_000_000} MB")
    title = ""
    if suffix == ".pdf":
        text = _pdf_text(name, data)
    elif suffix == ".docx":
        text = _docx_text(name, data)
    elif suffix in (".html", ".htm"):
        page = html_to_text(data.decode("utf-8", errors="replace"))
        text, title = page.text, page.title
    else:
        text = data.decode("utf-8", errors="replace")
    if not text.strip():
        raise OnboardingError(f"{name}: no readable text (a scanned PDF needs text recognition first)")
    reason = _about_people(name, text)
    if reason:
        raise OnboardingError(f"{reason}; take the addresses out before uploading it")
    return SourceText("document", name, clip(text.strip(), MAX_DOCUMENT_CHARS), title)
