"""Email the people who subscribed on the page about the changes a run found.

apps-script/Code.gs keeps the addresses and sends the emails. This file writes the message
and hands it over. It needs "subscribe_url" in targets.json and the NOTIFY_KEY secret.
Without them, no email is sent and everything else works as usual.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime
from html import escape

import requests

log = logging.getLogger("monitor")

DIFF_LINES = 12
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
TEXT = {
    "en": {
        "guideline": "{year} guideline is out",
        "new": "New PDFs",
        "replaced": "Files replaced, same link",
        "removed": "PDF links removed",
        "text": "Text on the page",
        "more": "{n} more lines on the page",
        "only_text": "page text changed",
        "only_new": "new PDF",
        "only_replaced": "PDF replaced",
        "only_removed": "PDF removed",
        "many": "{n} changes: {names}",
        "apply": "Apply",
        "exam": "Exam",
        "result": "Results",
        "dates": "Dates read from the PDF. Check them in the original.",
        "open": "Open the university's page",
        "site": "Open {name}",
        "test": "Test email",
        "test_body": "Email works. You will get a message like this when a page changes.",
    },
    "ja": {
        "guideline": "{year}年度の募集要項が公開されました",
        "new": "新しいPDF",
        "replaced": "差し替えられたPDF（リンクは同じ）",
        "removed": "削除されたPDFリンク",
        "text": "ページ本文の変更",
        "more": "ほか{n}行",
        "only_text": "ページ本文の変更",
        "only_new": "新しいPDF",
        "only_replaced": "PDFの差し替え",
        "only_removed": "PDFの削除",
        "many": "更新{n}件：{names}",
        "apply": "出願",
        "exam": "試験",
        "result": "合格発表",
        "dates": "PDFから自動で読み取った日程です。必ず元の資料で確認してください。",
        "open": "大学のページを開く",
        "site": "{name}を開く",
        "test": "テストメール",
        "test_body": "メールの設定は正常です。ページに変更があると、このようなメールが届きます。",
    },
}


class MailError(Exception):
    """The email could not be sent."""


def service(settings: dict) -> dict | None:
    """Where to send messages, or None if it is not set up."""
    key = os.environ.get("NOTIFY_KEY", "").strip()
    if not key or not settings["subscribe_url"]:
        return None
    return {"url": settings["subscribe_url"], "key": key}


def local(text: str | dict | None, language: str) -> str:
    if isinstance(text, dict):
        return text.get(language) or text.get("en") or ""
    return text or ""


def short_name(name: str) -> str:
    return name.split(" (")[0].split(" ")[0]


def day(iso: str, language: str) -> str:
    value = date.fromisoformat(iso)
    if language == "ja":
        return f"{value.year}年{value.month}月{value.day}日"
    return f"{value.day} {MONTHS[value.month - 1]} {value.year}"


def span(item: dict, language: str) -> str:
    first, last = day(item["start"], language), day(item["end"], language)
    if first == last:
        return first
    return f"{first}～{last}" if language == "ja" else f"{first} to {last}"


def headline(change: dict, intake_year: int | None, words: dict) -> str:
    """The most important thing about a change, in a few words."""
    if intake_year and any(f["year"] == intake_year for f in change.get("read", {}).values()):
        return words["guideline"].format(year=intake_year)
    for key in ("new", "replaced"):
        if change[f"{key}_pdfs"]:
            return words[f"only_{key}"]
    return words["only_text"] if change["diff"] else words["only_removed"]


def compose(
    changes: list[dict], settings: dict, urls: dict[str, str], site: str | None, language: str
) -> dict:
    """The message in one language, for a list of changes."""
    words, year = TEXT[language], settings["intake_year"]
    name = local(settings["site_name"], language) or local(settings["page_title"], language)

    # A guideline for the intake year goes first.
    important = words["guideline"].format(year=year)
    changes = sorted(changes, key=lambda c: headline(c, year, words) != important)
    if len(changes) == 1:
        title = f"{short_name(changes[0]['name'])}: {headline(changes[0], year, words)}"
    else:
        names = list(dict.fromkeys(short_name(c["name"]) for c in changes))
        listed = "、".join(names[:4]) + ("…" if len(names) > 4 else "")
        title = words["many"].format(n=len(changes), names=listed)
        if headline(changes[0], year, words) == important:
            title = f"{names[0]}: {important} ({title})"

    plain, html = [], []
    for change in changes:
        head = headline(change, year, words)
        head = head[0].upper() + head[1:]
        plain += [change["name"], head, ""]
        block = [
            f'<h2 style="margin:0;font-size:18px">{escape(change["name"])}</h2>',
            f'<p style="margin:4px 0 12px;font-weight:bold;color:#b3261e">{escape(head)}</p>',
        ]
        for key in ("new", "replaced", "removed"):
            pdfs = change[f"{key}_pdfs"]
            if not pdfs:
                continue
            plain.append(f"{words[key]}:")
            block.append(f'<p style="margin:12px 0 4px;font-weight:bold">{escape(words[key])}</p>')
            for url, label in pdfs.items():
                plain += [f"- {label}", f"  {url}"]
                link = f'<a href="{escape(url)}" style="color:#1a5a8a">{escape(label)}</a>'
                block.append(f'<p style="margin:0 0 4px">{link}</p>')
            plain.append("")
        for facts in change.get("read", {}).values():
            rows = [(words[d["kind"]], span(d, language)) for d in facts["dates"]]
            plain += [f"{label}: {value}" for label, value in rows] + [words["dates"], ""]
            cells = "".join(
                f'<tr><td style="padding:2px 16px 2px 0;color:#55635d">{escape(label)}</td>'
                f'<td style="padding:2px 0">{escape(value)}</td></tr>'
                for label, value in rows
            )
            block.append(f'<table style="margin-top:12px;border-collapse:collapse">{cells}</table>')
            block.append(
                f'<p style="margin:4px 0;font-size:13px;color:#55635d">{escape(words["dates"])}</p>'
            )
        if change["diff"]:
            lines = [f"{line[0]} {line[1:]}" for line in change["diff"][:DIFF_LINES]]
            rest = len(change["diff"]) - len(lines) + change.get("diff_omitted", 0)
            plain += [f"{words['text']}:", *lines]
            block.append(
                f'<p style="margin:12px 0 4px;font-weight:bold">{escape(words["text"])}</p>'
            )
            for line in lines:
                colors = (
                    "#e3f1e8;color:#1d4a34" if line.startswith("+") else "#f8e6e3;color:#7a2a20"
                )
                style = f"margin:0 0 2px;padding:3px 8px;background:{colors}"
                block.append(f'<p style="{style}">{escape(line)}</p>')
            if rest:
                plain.append(words["more"].format(n=rest))
                block.append(f'<p style="margin:4px 0">{escape(words["more"].format(n=rest))}</p>')
            plain.append("")
        url = urls.get(change["target"])
        if url:
            plain += [f"{words['open']}: {url}", ""]
            block.append(
                f'<p style="margin:14px 0 0"><a href="{escape(url)}" style="color:#1a5a8a">'
                f"{escape(words['open'])}</a></p>"
            )
        plain += ["-" * 40, ""]
        html.append('<div style="padding:20px;border-bottom:1px solid #d3dad6">' + "".join(block))
        html.append("</div>")
    return frame(f"{name} | {title}", name, plain, html, site, words)


def frame(
    subject: str, name: str, plain: list[str], html: list[str], site: str | None, words: dict
) -> dict:
    footer = ""
    if site:
        label = words["site"].format(name=name)
        plain = [*plain, f"{label}: {site}"]
        footer = (
            f'<p style="margin:0;padding:20px"><a href="{escape(site)}">{escape(label)}</a></p>'
        )
    page = (
        "<div style=\"max-width:640px;font-family:'Noto Sans JP',Meiryo,sans-serif;"
        'font-size:15px;line-height:1.6;color:#17231e;border:1px solid #d3dad6">'
        '<p style="margin:0;padding:16px 20px;background:#215443;color:#fff;font-size:20px;'
        f'font-weight:bold">{escape(name)}</p>{"".join(html)}{footer}</div>'
    )
    return {"subject": " ".join(subject.split()), "text": "\n".join(plain), "html": page}


def post(target: dict, action: str, data: dict) -> None:
    """Hand a message to the script. Sending to everyone can take a few minutes."""
    body = json.dumps({"action": action, "key": target["key"], **data}, ensure_ascii=False)
    try:
        response = requests.post(target["url"], data=body.encode(), timeout=(10, 350))
        answer = response.json()
    except requests.RequestException as exc:  # also covers an answer that is not JSON
        raise MailError(type(exc).__name__) from exc
    if not isinstance(answer, dict) or not answer.get("ok"):
        code = answer.get("code") if isinstance(answer, dict) else None
        reasons = {
            "key": "NOTIFY_KEY is not the key that setup() showed",
            "quota": "today's limit of the Google account is used up; it is tried again later",
        }
        raise MailError(reasons.get(code, f"the script answered {code!r}"))
    if answer.get("failed"):
        log.warning("%d address(es) could not be reached", answer["failed"])


def send_pending(
    state: dict, settings: dict, targets: list[dict], site: str | None, run_started: str
) -> bool:
    """Email every change that has not been emailed yet. Returns False if that failed.

    state["emailed_until"] is the time of the newest change already sent. It moves only
    after a success, so a failed email is tried again on the next run.
    """
    target = service(settings)
    if not target:
        return True
    history = state["history"]
    if "emailed_until" in state:
        last = datetime.fromisoformat(state["emailed_until"])
        new = [c for c in history if datetime.fromisoformat(c["time"]) > last]
    else:  # just set up: changes from earlier runs are old news
        first = datetime.fromisoformat(run_started)
        new = [c for c in history if datetime.fromisoformat(c["time"]) >= first]
    if new:
        urls = {t["id"]: t["url"] for t in targets}
        messages = {lang: compose(new, settings, urls, site, lang) for lang in TEXT}
        try:
            post(target, "send", {"id": new[0]["time"], "messages": messages})
        except MailError as exc:
            log.error("the email could not be sent: %s", exc)
            return False
        log.info("emailed %d change(s)", len(new))
    state["emailed_until"] = history[0]["time"] if history else state["started_at"]
    return True


def send_test(settings: dict, site: str | None) -> None:
    """Send a test to the owner of the script."""
    target = service(settings)
    if not target:
        raise MailError("NOTIFY_KEY or subscribe_url is not set")
    words = TEXT["en"]
    name = local(settings["site_name"], "en") or local(settings["page_title"], "en")
    body = f'<p style="margin:0;padding:20px">{escape(words["test_body"])}</p>'
    message = frame(
        f"{name} | {words['test']}", name, [words["test_body"], ""], [body], site, words
    )
    post(target, "test", {"messages": {"en": message}})
