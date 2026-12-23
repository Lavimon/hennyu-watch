#!/usr/bin/env python3
"""Watch university admission pages and build a status page from what changed.

Usage:
    python monitor.py               check every target, update state.json and _site/
    python monitor.py --dry-run     same, but leave state.json alone
    python monitor.py --target uec  check one target only (repeatable)

Open _site/index.html to see the result. On GitHub, the workflow publishes _site/
to GitHub Pages.

    python monitor.py --test-email  send a test email and stop

Exit codes: 0 = ok, 1 = every page failed, 2 = configuration problem,
3 = the email about the changes could not be sent.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import logging
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from bs4.element import NavigableString, PreformattedString, Tag
from requests.adapters import HTTPAdapter
from requests.utils import requote_uri
from urllib3.util.retry import Retry

import notify
from guidelines import read_web_page

log = logging.getLogger("monitor")

ROOT = Path(__file__).resolve().parent
JST = timezone(timedelta(hours=9), "JST")  # fixed offset: no tzdata needed on Windows
STATE_VERSION = 1

DEFAULT_SETTINGS = {
    "keywords": ["3年次編入学", "募集要項", "出願期間", "国費"],
    "user_agent": None,
    "connect_timeout_seconds": 10,
    "read_timeout_seconds": 30,
    "retries": 3,
    "delay_between_requests_seconds": 2,
    "ignore_line_patterns": [],
    "subscribe_url": "",
    "site_name": "",
    "page_title": "Transfer exams",
    "intake_label": "",
    "author": "",
    "intake_keywords": [],
    "intake_ignore_patterns": [],
    "intake_year": None,
    "stale_after_hours": 14,
}

HISTORY_LIMIT = 200  # changes kept for the page
DIFF_LIMIT = 60  # lines kept per change
KEEPALIVE_DAYS = 30
MAX_PDF_BYTES = 40_000_000
READER_VERSION = 8  # raise this to read every guideline again after improving the reader


class ConfigError(Exception):
    """targets.json, state.json or page.html is unusable."""


class PageError(Exception):
    """A page could not be read in a way we can trust."""


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def build_session(settings: dict) -> requests.Session:
    repo = os.environ.get("GITHUB_REPOSITORY")
    contact = f"; +https://github.com/{repo}" if repo else ""
    user_agent = settings["user_agent"] or (
        f"Mozilla/5.0 (compatible; TransferAdmissionMonitor/1.0{contact})"
    )
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ja,en;q=0.7",
            "Cache-Control": "no-cache",
        }
    )
    retry = Retry(
        total=settings["retries"],
        backoff_factor=2,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "HEAD"),
        # A long Retry-After would hang the job. The next run is 6 hours away.
        respect_retry_after_header=False,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def timeouts(settings: dict) -> tuple[float, float]:
    return settings["connect_timeout_seconds"], settings["read_timeout_seconds"]


def fetch_page(session: requests.Session, url: str, settings: dict) -> tuple[BeautifulSoup, str]:
    """Return the parsed page and its final URL, or raise PageError."""
    try:
        response = session.get(url, timeout=timeouts(settings))
    except requests.RequestException as exc:
        raise PageError(f"{type(exc).__name__}: {str(exc)[:200]}") from exc
    if response.status_code != 200:
        raise PageError(f"HTTP {response.status_code}")

    content_type = response.headers.get("Content-Type", "")
    if content_type and "html" not in content_type.lower():
        raise PageError(f"expected HTML, got {content_type}")

    # Moved pages are often redirected to the home page with status 200.
    if urlsplit(response.url).path.strip("/") == "" and urlsplit(url).path.strip("/") != "":
        raise PageError(f"redirected to the site's home page ({response.url})")

    # Pass bytes, not response.text: some of these servers send no charset, and
    # requests would then decode Japanese as ISO-8859-1. BeautifulSoup reads the
    # <meta charset> tag instead.
    declared = re.search(r"charset=[\"']?([\w-]+)", content_type, re.I)
    soup = BeautifulSoup(
        response.content, "html.parser", from_encoding=declared.group(1) if declared else None
    )

    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    if re.search(r"見つかりません|not found|\b404\b|メンテナンス中", title, re.I):
        raise PageError(f"the page looks like an error page (title: {title[:80]})")
    return soup, response.url


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------

SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "iframe", "head"}
BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "body", "caption", "dd", "details", "div",
    "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4",
    "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section", "summary",
    "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
}  # fmt: skip
FALLBACK_SELECTORS = (
    "main", "[role=main]", "#main", "#content", "#contents", "#main-content",
    ".main-content", ".entry-content", "article",
)  # fmt: skip
PAGE_CHROME = "nav, header, footer, aside, [role=navigation], .breadcrumb, .breadcrumbs"
MIN_TEXT_LENGTH = 15


def normalize(text: str) -> str:
    """Unify full/half width forms, drop invisible characters, collapse spaces."""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[​-‏⁠﻿­]", "", text)
    return re.sub(r"\s+", " ", text).strip()


def find_content(soup: BeautifulSoup, target: dict) -> tuple[list[Tag], str]:
    """Return the elements to watch and how they were found."""
    for selector in target.get("selectors", []):
        found = [el for el in soup.select(selector) if normalize(el.get_text())]
        if found:
            ids = {id(el) for el in found}
            # A selector can match nested elements; keep only the outermost.
            return [el for el in found if not any(id(p) in ids for p in el.parents)], "selector"

    for element in soup.select(PAGE_CHROME):
        element.extract()
    for selector in FALLBACK_SELECTORS:
        found = soup.select(selector)
        if found:
            best = max(found, key=lambda el: len(el.get_text()))
            if len(normalize(best.get_text())) >= 200:
                return [best], "fallback"
    return [soup.body or soup], "fallback"


def render(node: Tag, out: list[str]) -> None:
    """Flatten HTML to text, one line per block and one line per table row."""
    for child in node.children:
        if isinstance(child, PreformattedString):  # comments, doctype, CDATA
            continue
        if isinstance(child, NavigableString):
            out.append(re.sub(r"\s+", " ", str(child)))
        elif isinstance(child, Tag) and child.name not in SKIP_TAGS:
            if child.name == "br":
                out.append("\n")
            elif child.name == "tr" and not child.find("table"):
                cells = [inline_text(c) for c in child.find_all(["th", "td"], recursive=False)]
                out.append("\n" + " | ".join(cells) + "\n")
            elif child.name in BLOCK_TAGS:
                out.append("\n")
                render(child, out)
                out.append("\n")
            else:
                render(child, out)


def inline_text(node: Tag) -> str:
    out: list[str] = []
    render(node, out)
    return normalize("".join(out))


def extract_lines(elements: list[Tag], ignore_patterns: list[str]) -> list[str]:
    out: list[str] = []
    for element in elements:
        if element.name == "tr" and not element.find("table"):
            cells = element.find_all(["th", "td"], recursive=False)
            out.append(" | ".join(inline_text(c) for c in cells))
        else:
            render(element, out)
        out.append("\n")
    lines = (normalize(line) for line in "".join(out).split("\n"))
    ignored = [re.compile(p) for p in ignore_patterns]
    return [ln for ln in lines if ln.strip(" |") and not any(p.search(ln) for p in ignored)]


GENERIC_LINK_TEXT = re.compile(
    r"^[\[(【]?(pdf|pdf形式|pdfファイル|pdf版|ダウンロード|download|こちら|詳細|here)?[\])】]?$",
    re.I,
)


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def extract_pdfs(elements: list[Tag], base_url: str) -> dict[str, str]:
    """Map every PDF URL in the watched content to a readable title."""
    links: dict[str, tuple[str, Tag]] = {}
    for element in elements:
        for anchor in element.find_all("a", href=True):
            href = anchor["href"].strip()
            # Search the whole href: some sites use download.php?key=xxx.pdf
            if not re.search(r"\.pdf(?![a-z0-9])", unquote(href), re.I):
                continue
            try:
                url = requote_uri(urldefrag(urljoin(base_url, href)).url)
            except ValueError:
                continue
            if urlsplit(url).scheme not in ("http", "https"):
                continue
            text = inline_text(anchor)
            if url not in links or GENERIC_LINK_TEXT.match(links[url][0]):
                links[url] = (text, anchor)

    texts = [text for text, _ in links.values()]
    pdfs = {}
    for url, (text, anchor) in links.items():
        # "PDF" or a title used several times says little on its own.
        if GENERIC_LINK_TEXT.match(text) or texts.count(text) > 1:
            parent = anchor.find_parent(["tr", "li", "p", "dd", "td"])
            context = inline_text(parent) if parent else ""
            text = context or text or unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        pdfs[url] = shorten(text, 150)

    # Still not telling them apart? Add the file name.
    titles = list(pdfs.values())
    for url, title in pdfs.items():
        if GENERIC_LINK_TEXT.match(title) or titles.count(title) > 1:
            filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
            if filename != title:
                pdfs[url] = f"{title} ({shorten(filename, 60)})"
    return pdfs


def read_pdf_versions(
    session: requests.Session, urls: list[str], known: dict[str, str], settings: dict
) -> dict[str, str]:
    """Cheap fingerprints of PDFs, to notice a file replaced under the same URL.

    The size comes first. Some sites run on several servers that give the same file
    different dates, which would look like a new file again and again.
    """
    versions = {url: known[url] for url in urls if url in known}
    for url in urls:
        try:
            response = session.head(
                url,
                timeout=timeouts(settings),
                allow_redirects=True,
                headers={"Accept-Encoding": "identity"},  # the size of the file itself
            )
        except requests.RequestException as exc:
            # Keep what we knew, and don't wait for a timeout on every other file.
            log.warning("PDF check stopped early: %s", type(exc).__name__)
            break
        if response.status_code == 200:
            headers = response.headers
            if headers.get("Content-Length"):
                versions[url] = f"size:{headers['Content-Length']}"
            elif headers.get("Last-Modified"):
                versions[url] = f"modified:{headers['Last-Modified']}"
        time.sleep(0.2)
    return versions


@dataclass
class Snapshot:
    lines: list[str]
    pdfs: dict[str, str]
    extraction: str
    pdf_versions: dict[str, str] = field(default_factory=dict)

    @property
    def hash(self) -> str:
        return hashlib.sha256("\n".join(self.lines).encode("utf-8")).hexdigest()


def take_snapshot(
    session: requests.Session, target: dict, settings: dict, previous: dict | None
) -> Snapshot:
    soup, final_url = fetch_page(session, target["url"], settings)
    base_tag = soup.find("base", href=True)
    base_url = urljoin(final_url, base_tag["href"]) if base_tag else final_url

    for selector in target.get("exclude_selectors", []):
        for element in soup.select(selector):
            element.extract()
    elements, extraction = find_content(soup, target)
    if extraction == "fallback" and target.get("selectors"):
        log.warning("%s: no configured selector matched, using the main content", target["id"])

    patterns = settings["ignore_line_patterns"] + target.get("ignore_line_patterns", [])
    lines = extract_lines(elements, patterns)
    if sum(map(len, lines)) < MIN_TEXT_LENGTH:
        raise PageError("the page has almost no text (it may need JavaScript)")
    pdfs = extract_pdfs(elements, base_url)
    if target.get("guideline_title"):  # the link itself says only "PDF"
        for url, title in pdfs.items():
            if is_guideline(target, url, title):
                pdfs[url] = target["guideline_title"]
    snapshot = Snapshot(lines, pdfs, extraction)

    if target.get("watch_pdf_files"):
        known = (previous or {}).get("pdf_versions", {})
        snapshot.pdf_versions = read_pdf_versions(session, list(snapshot.pdfs), known, settings)
    return snapshot


def download_pdf(session: requests.Session, url: str, settings: dict) -> bytes:
    try:
        with session.get(url, timeout=timeouts(settings), stream=True) as response:
            if response.status_code != 200:
                raise PageError(f"HTTP {response.status_code}")
            content = b""
            for chunk in response.iter_content(1 << 18):
                content += chunk
                if len(content) > MAX_PDF_BYTES:
                    raise PageError("the PDF is too large to read")
    except requests.RequestException as exc:
        raise PageError(type(exc).__name__) from exc
    if b"%PDF" not in content[:1024]:
        raise PageError("the server did not return a PDF")
    return content


def is_guideline(target: dict, url: str, title: str) -> bool:
    pattern = target.get("guideline")
    return bool(pattern and re.search(pattern, f"{title} {unquote(url)}"))


def read_guidelines(
    session: requests.Session, target: dict, snapshot: Snapshot, known: dict, settings: dict
) -> dict[str, dict]:
    """Read the target's guideline PDFs. A PDF is downloaded again only if it changed."""
    results = {}
    for url, title in snapshot.pdfs.items():
        if not is_guideline(target, url, title):
            continue
        mark = {"version": snapshot.pdf_versions.get(url), "reader": READER_VERSION}
        old = known.get(url)
        if old and {key: old.get(key) for key in mark} == mark:
            results[url] = old
            continue
        try:
            from guidelines import read_guideline

            facts = read_guideline(download_pdf(session, url, settings), title)
        except ImportError:
            log.warning("PDFs can't be read. Run: pip install -r requirements.txt")
            return known
        except PageError as exc:  # try again on the next run
            log.warning("%s: could not download %s (%s)", target["id"], title, exc)
            if old:
                results[url] = old
            continue
        except Exception as exc:  # a damaged or protected file
            log.warning("%s: could not read %s (%s)", target["id"], title, exc)
            facts = {"error": "This PDF could not be read automatically."}
        results[url] = {**facts, **mark}
        log.info("%-14s read      %s", target["id"], shorten(title, 60))
    return results


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------


@dataclass
class Changes:
    new_pdfs: dict[str, str]
    replaced_pdfs: dict[str, str]
    removed_pdfs: dict[str, str]
    diff: list[str]
    keywords: list[str]

    def __bool__(self) -> bool:
        return bool(self.new_pdfs or self.replaced_pdfs or self.removed_pdfs or self.diff)


def matching(text: str, keywords: list[str]) -> list[str]:
    """Return the keywords found in text, ignoring spaces and character width."""
    haystack = re.sub(r"\s", "", normalize(text))
    return [k for k in keywords if re.sub(r"\s", "", normalize(k)) in haystack]


def is_replaced(old: str | None, new: str) -> bool:
    """Two fingerprints show a change only if they are of the same kind."""
    return bool(old) and old != new and old.split(":")[0] == new.split(":")[0]


def compare(old: dict, new: Snapshot, keywords: list[str]) -> Changes:
    diff: list[str] = []
    if old["hash"] != new.hash:
        unified = difflib.unified_diff(old["text"], new.lines, lineterm="", n=0)
        diff = [line for line in list(unified)[2:] if not line.startswith("@@")]

    old_pdfs, old_versions = old["pdfs"], old.get("pdf_versions", {})
    new_pdfs = {u: t for u, t in new.pdfs.items() if u not in old_pdfs}
    removed = {u: t for u, t in old_pdfs.items() if u not in new.pdfs}
    replaced = {
        u: new.pdfs[u]
        for u, version in new.pdf_versions.items()
        if u in old_pdfs and is_replaced(old_versions.get(u), version)
    }

    changed_text = " ".join([*diff, *new_pdfs.values(), *replaced.values()])
    return Changes(new_pdfs, replaced, removed, diff, matching(changed_text, keywords))


# --------------------------------------------------------------------------
# Config and state
# --------------------------------------------------------------------------


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name} must contain a JSON object")
    return data


def load_config(path: Path) -> tuple[dict, list[dict]]:
    config = read_json(path)
    settings = {**DEFAULT_SETTINGS, **config.get("settings", {})}
    targets = config.get("targets")
    if not targets:
        raise ConfigError(f"{path.name} has no targets")
    seen = set()
    ids = {target.get("id") for target in targets}
    for target in targets:
        if target.get("part_of", target.get("id")) not in ids:
            raise ConfigError(f"part_of names an unknown target: {target['part_of']}")
        missing = {"id", "name", "url"} - target.keys()
        if missing:
            raise ConfigError(f"a target is missing {', '.join(sorted(missing))}: {target}")
        if target["id"] in seen:
            raise ConfigError(f"duplicate target id: {target['id']}")
        seen.add(target["id"])
    return settings, targets


def load_state(path: Path) -> dict:
    if not path.exists():
        return {"version": STATE_VERSION, "targets": {}, "history": []}
    # A damaged file stops the run. Starting over silently would hide changes.
    state = read_json(path)
    if state.get("version") != STATE_VERSION or not isinstance(state.get("targets"), dict):
        raise ConfigError(f"{path.name} has an unexpected format; restore it from git history")
    state.setdefault("history", [])
    # Before December 2026 a file's date alone counted as a change, which gave false alarms.
    versions = [v for t in state["targets"].values() for v in t.get("pdf_versions", {}).values()]
    if any(not v.startswith(("size:", "modified:")) for v in versions):
        state["history"] = [
            c for c in state["history"] if c["new_pdfs"] or c["removed_pdfs"] or c["diff"]
        ]
    return state


def write_text(path: Path, text: str) -> None:
    """Replace a file in one step, so an interrupted run can't leave half of it."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temporary, path)


def save_state(path: Path, state: dict) -> None:
    write_text(path, json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


# --------------------------------------------------------------------------
# One run
# --------------------------------------------------------------------------


def now_jst() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def check_target(
    session: requests.Session, target: dict, settings: dict, entry: dict
) -> tuple[str, str, dict, dict | None]:
    """Check one page. Returns (status, detail, new state entry, change or None)."""
    if entry.get("url") != target["url"]:
        entry = {}  # new target, or its URL was edited: start from a fresh baseline
    previous = entry if "hash" in entry else None

    try:
        try:
            snapshot = take_snapshot(session, target, settings, previous)
        except PageError:
            raise
        except Exception as exc:  # e.g. an invalid selector: report it like any failure
            log.exception("%s: unexpected error", target["id"])
            raise PageError(f"{type(exc).__name__}: {exc}") from exc
        layout_lost = (
            previous is not None
            and previous["extraction"] == "selector"
            and snapshot.extraction == "fallback"
        )
        # Could be a temporary notice page, so wait for a second opinion.
        if layout_lost and not entry.get("failing_since"):
            raise PageError("the configured selector no longer matches")
    except PageError as exc:
        failed = {**entry, "name": target["name"], "url": target["url"]}
        failed.setdefault("failing_since", now_jst())
        failed["failures"] = min(entry.get("failures", 0) + 1, 2)  # "once" or "more than once"
        return "failed", str(exc), failed, None

    current = {
        "name": target["name"],
        "url": target["url"],
        "hash": snapshot.hash,
        "pdfs": snapshot.pdfs,
        "pdf_versions": snapshot.pdf_versions,
        "text": snapshot.lines,
        "extraction": snapshot.extraction,
        "last_changed": entry.get("last_changed"),
        "guidelines": read_guidelines(
            session, target, snapshot, entry.get("guidelines", {}), settings
        ),
    }
    if previous is None:
        warning = "" if snapshot.extraction == "selector" else " (selector did not match)"
        return "baseline", f"{len(snapshot.pdfs)} PDFs{warning}", current, None

    changes = compare(previous, snapshot, settings["keywords"])
    if not changes:
        return "unchanged", "", current, None

    current["last_changed"] = now_jst()
    change = {
        "time": current["last_changed"],
        "target": target["id"],
        "name": target["name"],
        "new_pdfs": changes.new_pdfs,
        "replaced_pdfs": changes.replaced_pdfs,
        "removed_pdfs": changes.removed_pdfs,
        "diff": [shorten(line, 400) for line in changes.diff[:DIFF_LIMIT]],
        "diff_omitted": max(0, len(changes.diff) - DIFF_LIMIT),
        "keywords": changes.keywords,
        "layout_changed": layout_lost,
        "read": {
            url: {"dates": facts["dates"], "year": facts["year"]}
            for url, facts in current["guidelines"].items()
            if (url in changes.new_pdfs or url in changes.replaced_pdfs) and facts.get("dates")
        },
    }
    if target.get("read_page"):  # the dates on the page count, not those in the PDFs
        before, after = read_web_page(previous["text"]), read_web_page(snapshot.lines)
        new_dates = after["dates"] and (after["year"], after["dates"]) != (
            before["year"],
            before["dates"],
        )
        read = {"dates": after["dates"], "year": after["year"]}
        change["read"] = {target["url"]: read} if new_dates else {}
    detail = f"{len(changes.new_pdfs)} new PDFs, {len(changes.diff)} diff lines"
    return "changed", detail, current, change


def one_page(target: dict, entry: dict, settings: dict) -> dict:
    """What one watched page says about the intake year."""
    pdfs, read = entry.get("pdfs", {}), dict(entry.get("guidelines", {}))
    wanted, year = settings["intake_keywords"], settings["intake_year"]
    ignored = [re.compile(pattern) for pattern in settings["intake_ignore_patterns"]]

    def about_intake(text: str) -> bool:
        # "令和10年度実施" is the year of the exam. Its entry year is one later.
        for pattern in ignored:
            text = pattern.sub("", normalize(text))
        return bool(matching(text, wanted))

    # A target's own keywords are also looked up in the file name.
    own = target.get("intake_keywords", [])
    intake_pdfs = {
        url: title
        for url, title in pdfs.items()
        if (year and read.get(url, {}).get("year") == year)
        or about_intake(title)
        or (own and matching(url, own))
    }
    # Text about the intake, without lines that only repeat a PDF title.
    lines = [
        shorten(line, 200)
        for line in dict.fromkeys(entry.get("text", []))
        if about_intake(line) and not any(t in line for t in intake_pdfs.values())
    ]
    # The guidelines for the intake year, or else the latest earlier ones.
    current = [u for u, t in intake_pdfs.items() if is_guideline(target, u, t)]
    if target.get("read_page"):  # the page itself is the guideline
        facts = read_web_page(entry.get("text", []))
        # Rules about TOEIC and 国費 may be only in the PDFs, so they are taken from there.
        for url, pdf in read.items():
            if facts["year"] and pdf.get("year") == facts["year"]:
                facts["notes"] += [{**note, "url": url} for note in pdf.get("notes", [])]
        facts["notes"] = list({note["text"]: note for note in facts["notes"]}.values())[:6]
        read = {target["url"]: facts}
        posted = year and facts["year"] == year and facts["dates"]
        current = [target["url"]] if posted else []
        lines = [] if posted else lines
    older = [u for u, f in read.items() if u not in current and f.get("year") and f.get("dates")]
    latest = max((read[u]["year"] for u in older), default=None)
    shown = current or [u for u in older if read[u]["year"] == latest][:3]
    return {
        "pdfs": pdfs,
        "intake_pdfs": intake_pdfs,
        "intake_lines": lines[:5],
        "guideline_posted": bool(current),
        "guidelines": [
            {
                "url": url,
                "title": pdfs.get(url, ""),
                "year": read.get(url, {}).get("year"),
                "dates": read.get(url, {}).get("dates", []),
                "notes": read.get(url, {}).get("notes", []),
                "error": read.get(url, {}).get("error"),
            }
            for url in shown
        ],
    }


def expected_text(target: dict, posted: bool) -> dict | None:
    """When the guideline came out last year, and whether it is late this year.

    The page writes the sentence itself, unless targets.json gives one.
    """
    last = target.get("last_posted")
    if not last or posted:
        return None
    if "warn_after" in last:  # the university has announced when to expect it
        due = datetime.fromisoformat(last["warn_after"]).replace(tzinfo=JST)
    else:
        then = datetime.fromisoformat(last["date"]).replace(tzinfo=JST)
        due = then + timedelta(days=365 + 14)
    return {"date": last.get("date"), "text": last.get("text"), "late": datetime.now(JST) > due}


def in_trouble(entry: dict) -> bool:
    """One missed check is normal, so the page mentions a failure from the second check on."""
    if "hash" not in entry:  # never read so far
        return bool(entry.get("failing_since"))
    return entry.get("failures", 0) > 1


def page_data(settings: dict, targets: list[dict], state: dict, errors: dict[str, str]) -> dict:
    """Everything the status page shows."""
    universities = []
    for target in targets:
        if target.get("part_of"):
            continue
        # Some universities need two pages; they share one card.
        parts = [target] + [t for t in targets if t.get("part_of") == target["id"]]
        entries = [state["targets"].get(t["id"], {}) for t in parts]
        pages = [one_page(t, e, settings) for t, e in zip(parts, entries, strict=True)]
        failing = next((n for n, e in enumerate(entries) if in_trouble(e)), None)
        posted = any(page["guideline_posted"] for page in pages)
        has_guideline = any(t.get("guideline") or t.get("read_page") for t in parts)
        # A page without guideline PDFs, such as MEXT's list, answers with its text.
        answered = posted or (not has_guideline and any(p["intake_lines"] for p in pages))
        guidelines = [g for page in pages for g in page["guidelines"]]
        if posted:
            year = settings["intake_year"]
            guidelines = [g for g in guidelines if g["year"] in (year, None)]
        universities.append(
            {
                "id": target["id"],
                "parts": [t["id"] for t in parts],
                "name": target["name"],
                "links": [{"url": t["url"], "text": t.get("link_text")} for t in parts],
                "readable": all("hash" in entry for entry in entries),
                "failing_since": entries[failing]["failing_since"] if failing is not None else None,
                "failing_url": parts[failing]["url"] if failing is not None else None,
                "error": shorten(errors.get(parts[failing or 0]["id"], ""), 200),
                "intake_pdfs": {u: t for page in pages for u, t in page["intake_pdfs"].items()},
                "intake_lines": [line for page in pages for line in page["intake_lines"]],
                "guideline_posted": posted,
                "guidelines": guidelines,
                "has_guideline": has_guideline,
                "expected": expected_text(
                    next((t for t in parts if t.get("last_posted")), target), answered
                ),
                "pdfs": {u: t for page in pages for u, t in page["pdfs"].items()},
            }
        )
    repo = os.environ.get("GITHUB_REPOSITORY")
    return {
        "name": settings["site_name"],
        "title": settings["page_title"],
        "intake": settings["intake_label"],
        "author": settings["author"],
        "subscribe_url": settings["subscribe_url"],
        "checked_at": now_jst(),
        "started_at": state.get("started_at"),
        "stale_after_hours": settings["stale_after_hours"],
        "actions_url": f"https://github.com/{repo}/actions" if repo else None,
        "universities": universities,
        "target_urls": {t["id"]: t["url"] for t in targets},
        "history": state["history"],
    }


def write_site(folder: Path, template: Path, data: dict) -> None:
    try:
        html = template.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read {template.name}: {exc}") from exc
    text = json.dumps(data, ensure_ascii=False)
    folder.mkdir(parents=True, exist_ok=True)
    write_text(folder / "data.json", text)
    # "<" is escaped so that text from a university page can't end the script tag.
    write_text(folder / "index.html", html.replace("__DATA__", text.replace("<", "\\u003c")))


def site_url() -> str | None:
    """The address of the GitHub Pages site, when running on GitHub."""
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    if not repo:
        return None
    host = f"{owner.lower()}.github.io"
    return f"https://{host}/" if repo.lower() == host else f"https://{host}/{repo}/"


def run(args: argparse.Namespace) -> int:
    settings, targets = load_config(args.config)
    if args.test_email:
        try:
            notify.send_test(settings, site_url())
        except notify.MailError as exc:
            log.error("the test email could not be sent: %s", exc)
            return 3
        log.info("test email sent")
        return 0
    run_started = now_jst()
    state = load_state(args.state)
    if args.target:
        unknown = set(args.target) - {t["id"] for t in targets}
        if unknown:
            raise ConfigError(f"unknown target: {', '.join(sorted(unknown))}")
    selected = [t for t in targets if not args.target or t["id"] in args.target]

    # Forget pages that were removed from targets.json.
    configured = {t["id"] for t in targets}
    entries = {k: v for k, v in state["targets"].items() if k in configured}
    state["targets"] = entries
    state.setdefault("started_at", now_jst())

    session = build_session(settings)
    results = {}
    before = {t["id"]: entries.get(t["id"], {}) for t in selected}
    # Pages that failed get a second try at the end: most outages last only a minute or two.
    for attempt in ("first", "second"):
        for target in selected:
            target_id = target["id"]
            if attempt == "second" and results[target_id][0] != "failed":
                continue
            if results:
                time.sleep(settings["delay_between_requests_seconds"])
            result = check_target(session, target, settings, before[target_id])
            results[target_id] = result
            log.info("%-14s %-9s %s", target_id, *result[:2])
            entries[target_id] = result[2]
            if result[3]:
                state["history"].insert(0, result[3])
        if all(result[0] == "failed" for result in results.values()):
            break  # the connection itself is down
    statuses = [result[0] for result in results.values()]
    errors = {k: result[1] for k, result in results.items() if result[0] == "failed"}
    del state["history"][HISTORY_LIMIT:]

    # GitHub disables schedules in public repositories after 60 days without
    # activity. Touching state.json monthly makes the workflow commit something.
    now = datetime.now(timezone.utc)
    last = state.get("last_heartbeat")
    if not last or now - datetime.fromisoformat(last) >= timedelta(days=KEEPALIVE_DAYS):
        state["last_heartbeat"] = now.isoformat(timespec="seconds")

    emailed = True
    if not args.dry_run:
        emailed = notify.send_pending(state, settings, targets, site_url(), run_started)
        save_state(args.state, state)
    write_site(args.site, ROOT / "page.html", page_data(settings, targets, state, errors))
    log.info("page written to %s", args.site / "index.html")
    if all(status == "failed" for status in statuses):
        return 1
    # GitHub emails the owner when a run fails, so a broken mail setup gets noticed.
    return 0 if emailed else 3


def main() -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles may not default to UTF-8
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Watch university admission pages.")
    parser.add_argument("--config", type=Path, default=ROOT / "targets.json")
    parser.add_argument("--state", type=Path, default=ROOT / "state.json")
    parser.add_argument("--site", type=Path, default=ROOT / "_site", help="output folder")
    parser.add_argument("--dry-run", action="store_true", help="do not save state.json")
    parser.add_argument("--target", action="append", metavar="ID", help="check only this target")
    parser.add_argument("--test-email", action="store_true", help="send a test email and stop")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")
    logging.getLogger("urllib3").setLevel(logging.ERROR)
    try:
        return run(args)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
