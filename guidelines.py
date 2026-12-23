"""Read dates and key rules from a guideline PDF (募集要項).

Everything found keeps its page number, because tables don't always survive text
extraction. The result is a pointer to the right page, not a replacement for it.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date

MAX_PAGES = 60
LABELS = {
    "apply": r"出願(?:書類)?(?:受付|提出|登録)?期間|出願書類等?の(?:受付|提出)期間"
    r"|願書受付期間|出願期日|郵送受付期間",
    "exam": r"試験日程?|試験期日|選抜期日|学力検査日|学力試験|筆記試験日|面接試験|試験実施日"
    r"|(?:試験|検査)の(?:日時|期日)|面接の日時",
    "result": r"合格者?の?発表日?(?!後|前)",
}
# Headings that end a label's reach, so that their dates aren't taken for exam dates.
OTHER = r"入学手続|検定料|納入期間|支払(?:い)?期間|振込|事前確認|事前相談|受験票|成績開示|追加合格"


def spaced(words: str) -> str:
    """Let a label match when a table spreads its characters out, as in 試 験 日."""
    return re.sub(r"(?<=[^\x00-\x7f])(?=[^\x00-\x7f])", r"\\s*", words)


# "合格発表を確認する" is a step in a list, not a label.
ANY_LABEL = re.compile(
    "|".join(
        f"(?P<{kind}>{spaced(words)})(?!程?を)"
        for kind, words in [*LABELS.items(), ("other", OTHER)]
    )
)

WEEKDAY = r"(?:\((?:[月火水木金土日](?:曜日?)?)(?:[・,、]?祝日?)?\))?"
YEAR = (
    r"(?:(?:令和(?P<{0}r>\d{{1,2}})(?:\(20\d\d\))?年|(?P<{0}y>20\d\d)年)"
    r"(?:\((?:20\d\d|令和\d{{1,2}})年?\))?)?"
)
CLOCK = r"(?:(?:午前|午後)?\d{1,2}(?:時(?:\d{1,2}分)?|:\d{2})(?:\(予定\))?)?"
DATE_RANGE = re.compile(
    YEAR.format("a")
    + r"(?P<am>\d{1,2})月(?P<ad>\d{1,2})日"
    + WEEKDAY
    + CLOCK
    + r"(?:(?:[~\-–−―‐]|から|及び|および|・|、|,)"
    + YEAR.format("b")
    + r"(?:(?P<bm>\d{1,2})月)?(?P<bd>\d{1,2})日(?!間)"
    # Not the start of another period, as when a table prints two start dates side by side.
    + r"(?!(?:\([^)]*\))?(?:\d{1,2}時(?:\d{1,2}分)?)?から)"
    + WEEKDAY
    + r")?"
)
FISCAL_YEAR = r"令和(\d{1,2})(?:\(20\d\d\))?年度|(20\d\d)(?:\(令和\d{1,2}\))?年度"
SENTENCE_START = r"(?<=。)|(?=[※■●○◇①-⑳])|(?=\(\d{1,2}\))|(?=【注)|(?<!【)(?=注[^意文目入力記】])"
NOTE_TOPICS = {"TOEIC": r"TOEIC", "国費": r"国費"}
NOTE_HINTS = r"以降|以内|有効|認め|無効|提出|不徴収|不要|免除|証明書|延長|検定料"


def extract_pages(content: bytes) -> list[str]:
    """Return the text of each page. Raises if the file is not a readable PDF."""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(content)
    try:
        pages = []
        for index in range(min(len(document), MAX_PAGES)):
            page = document[index]
            text_page = page.get_textpage()
            pages.append(text_page.get_text_bounded())
            text_page.close()
            page.close()
        return pages
    finally:
        document.close()


def tidy(text: str) -> str:
    """Normalize width and remove the spaces Japanese PDFs put between characters."""
    text = unicodedata.normalize("NFKC", text).replace("\r", "\n").replace("〜", "~")
    text = re.sub(r"[​-‏⁠﻿￾­\x00]", "", text)
    text = re.sub(r"(?<!\d)\d(?:[ \t]\d)+(?!\d)", lambda m: re.sub(r"\s", "", m.group()), text)
    text = re.sub(r"[ \t]+(?=[^\x00-\x7f]|[()~])|(?<=[^\x00-\x7f]|[()~])[ \t]+", "", text)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*", "\n", text)).strip()


def intake_year(pages: list[str]) -> int | None:
    """The entry year the guideline is for, from its first pages."""
    for page in pages[:3]:
        flat = page.replace("\n", "")
        match = re.search(FISCAL_YEAR, flat)
        if match:
            return int(match.group(1)) + 2018 if match.group(1) else int(match.group(2))
    return None


def to_date(year: int, month: str, day: str) -> date | None:
    try:
        return date(year, int(month), int(day))
    except ValueError:
        return None


def parse_range(match: re.Match, intake: int, year_hint: int | None) -> tuple | None:
    """Turn a match into (start, end, year). Years are often written only once."""
    written = match["ay"] or match["ar"]
    year = int(match["ay"]) if match["ay"] else int(match["ar"]) + 2018 if written else None
    if year is None:
        # Exams are in the year before entry; January to March belong to the entry year.
        year = year_hint or (intake if int(match["am"]) <= 3 else intake - 1)
    start = to_date(year, match["am"], match["ad"])
    if not start:
        return None
    end = start
    if match["bd"]:
        end_year = int(match["by"]) if match["by"] else start.year
        if match["br"]:
            end_year = int(match["br"]) + 2018
        end = to_date(end_year, match["bm"] or match["am"], match["bd"]) or start
        if not 0 <= (end - start).days <= 45:
            end = start
    return start, end, (year if written else None)


def find_dates(pages: list[str], intake: int) -> list[dict]:
    """Dates that follow a label such as 出願期間, until the next label."""
    earliest, latest = date(intake - 1, 1, 1), date(intake, 4, 30)
    found: dict[tuple, dict] = {}
    for number, page in enumerate(pages, 1):
        flat = page.replace("\n", " ")
        labels = list(ANY_LABEL.finditer(flat))
        for index, label in enumerate(labels):
            if label.lastgroup == "other":
                continue
            stop = labels[index + 1].start() if index + 1 < len(labels) else len(flat)
            window = flat[label.end() : min(stop, label.end() + 260)]
            # Table cells add line breaks inside a date; remove them for matching.
            window = re.sub(r"(?<=[^\x00-\x7f]|[\d()~]) (?=[^\x00-\x7f]|[\d()~])", "", window)
            position, year_hint = 0, None
            for match in DATE_RANGE.finditer(window):
                # An exam table has the subjects and times of one day before the next day.
                reach = 140 if label.lastgroup == "exam" and position else 60
                if match.start() - position > reach:
                    break  # too far away to belong to the label
                position = match.end()
                # "July 2024 or later" and "shown until 25 June" are not events.
                if re.match(r"\s*(?:以降|以前|現在|まで(?:掲載|公開|閲覧))", window[match.end() :]):
                    continue
                parsed = parse_range(match, intake, year_hint)
                if not parsed:
                    continue
                start, end, year_hint = parsed[0], parsed[1], parsed[2] or year_hint
                kind = label.lastgroup
                if not earliest <= start <= latest or (kind, start, end) in found:
                    continue
                found[kind, start, end] = {
                    "kind": kind,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "page": number,
                    "text": f"{re.sub(chr(32), '', label.group())} {match.group()}",
                }
    add_unlabeled_periods(found, pages, intake)
    drop_misread(found, pages)
    result = []
    for kind in LABELS:
        dates = [d for d in found.values() if d["kind"] == kind]
        result += sorted(dates, key=lambda d: d["start"])[:6]
    return result


def add_unlabeled_periods(found: dict[tuple, dict], pages: list[str], intake: int) -> None:
    """A period that ends with 必着 is for applications, wherever its label went.

    Only before the first exam, because later ones are for 入学手続.
    """
    exams = [key[1] for key in found if key[0] == "exam"]
    if not exams:
        return
    for number, page in enumerate(pages, 1):
        tight = page.replace("\n", "")
        for match in DATE_RANGE.finditer(tight):
            parsed = parse_range(match, intake, None)
            if not parsed or not re.match(r"(?:まで)?[\[(【〔]?必着", tight[match.end() :]):
                continue
            start, end = parsed[0], parsed[1]
            early = date(intake - 1, 1, 1) <= start < end < min(exams)
            if early and ("apply", start, end) not in found:
                found["apply", start, end] = {
                    "kind": "apply",
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "page": number,
                    "text": f"{match.group()} 必着",
                }


def exam_page(pages: list[str], day: date) -> int | None:
    """The page that names this day right after a word such as 面接."""
    words = r"(?:面接|筆記|口述|口頭試問|学力検査|試験)(?:(?!出願|発表)[^。]){0,30}?"
    pattern = rf"{words}(?<!\d){day.month}月{day.day}日"
    for number, page in enumerate(pages, 1):
        if re.search(pattern, page.replace("\n", "")):
            return number
    return None


def drop_misread(found: dict[tuple, dict], pages: list[str]) -> None:
    """Remove or correct dates that a table put next to the wrong label."""
    apply = [key for key in found if key[0] == "apply"]
    exams = [key for key in found if key[0] == "exam"]
    exam_days = {day for _, start, end in exams for day in (start, end)}
    periods = [key for key in apply if key[1] != key[2]]
    for key in apply:
        _, start, end = key
        # With a full period known, a single day is a deadline or belongs to another row.
        if (periods and start == end) or (end - start).days <= 1 and {start, end} <= exam_days:
            entry = found.pop(key)
            # Outside every application period, it may be an exam day that lost its label.
            stray = start == end and not any(s <= start <= e for _, s, e in periods)
            page = exam_page(pages, start) if stray and start not in exam_days else None
            if page:
                text = f"試験 {start.month}月{start.day}日"
                found["exam", start, end] = {**entry, "kind": "exam", "page": page, "text": text}
    for key in exams:
        _, start, end = key
        part_of_longer = any(
            (s, e) != (start, end) and s <= start and end <= e and (e - s).days <= 3
            for _, s, e in exams
        )
        if part_of_longer or (start != end and ("apply", start, end) in found):
            del found[key]
    # Results can't come before applications open, and an exam on a results day is the results.
    opening = min((k[1] for k in found if k[0] == "apply"), default=None)
    results = [k for k in found if k[0] == "result"]
    for key in results:
        if opening and key[1] <= opening and len(results) > 1:
            del found[key]
    result_days = {k[1] for k in found if k[0] == "result"}
    exams = [k for k in found if k[0] == "exam"]
    for key in exams:
        if key[1] == key[2] and key[1] in result_days and len(exams) > 1:
            del found[key]


def find_notes(pages: list[str]) -> list[dict]:
    """Sentences that state a rule about TOEIC or 国費 students."""
    notes = []
    for topic, pattern in NOTE_TOPICS.items():
        candidates = []
        for number, page in enumerate(pages, 1):
            flat = re.sub(r"(?<=[^\x00-\x7f])\n|\n(?=[^\x00-\x7f])", "", page).replace("\n", " ")
            for sentence in re.split(SENTENCE_START, flat):
                sentence = sentence.strip()
                hit = re.search(pattern, sentence)
                score = len(set(re.findall(NOTE_HINTS, sentence)))
                if not hit or (not score and topic != "TOEIC"):
                    continue
                if hit.start() > 70:  # a table without punctuation: keep the part around it
                    sentence = "…" + sentence[hit.start() - 50 :]
                if len(sentence) > 180:
                    sentence = sentence[:179] + "…"
                candidates.append((score, number, sentence))
        seen: set[str] = set()
        for _, number, sentence in sorted(candidates, key=lambda c: (-c[0], c[1])):
            if sentence not in seen and len(seen) < 3:
                seen.add(sentence)
                notes.append({"topic": topic, "page": number, "text": sentence})
    return notes


def read_guideline(content: bytes, title: str = "") -> dict:
    """Everything the status page shows about one guideline PDF.

    The year in the link title is more certain than the first year printed in the PDF.
    """
    pages = [tidy(text) for text in extract_pages(content)]
    if sum(map(len, pages)) < 100:
        return {"error": "The PDF has no readable text. It may be a scan."}
    return facts_from(pages, intake_year([tidy(title)]) or intake_year(pages))


def read_web_page(lines: list[str]) -> dict:
    """The same facts from a web page, for a university that has no guideline PDF.

    The page number is 0, because there is none.
    """
    pages = [tidy("\n".join(lines))]
    facts = facts_from(pages, intake_year(pages))
    for item in facts["dates"] + facts["notes"]:
        item["page"] = 0
    return facts


def facts_from(pages: list[str], year: int | None) -> dict:
    return {
        "year": year,
        "dates": find_dates(pages, year) if year else [],
        "notes": find_notes(pages),
    }
