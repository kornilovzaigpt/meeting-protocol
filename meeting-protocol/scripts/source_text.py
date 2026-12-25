"""Lossless source snapshots and paragraph provenance for supplied transcripts."""
import re
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

import protocol_history as ph
from display_markdown import literal_markdown
from mp_io import TEXT, put, require, moment, sha256, filled

STAMP = r"(?:\d{1,3}:)?[0-5]?\d:[0-5]\d(?:[.,]\d{1,3})?"
CUE = re.compile(rf"(?m)^\s*({STAMP})\s*-->\s*({STAMP})[^\n]*\n")
LEAD = re.compile(rf"^\s*[\[(]?({STAMP})(?:\s*(?:-|–|—|-->)\s*({STAMP}))?[\])]?\s*")
SPEAKER = re.compile(r"^\s*([А-Яа-яЁёA-Za-z][\w .()\-]{0,60}):\s+")
VTT_VOICE = re.compile(r"<v(?:\.[^\s.>]+)*[ \t]+([^>\n]+)>", re.I)
UNCLEAR = re.compile(r"\[(?:неразборчиво|не слышно|одновременная речь|помехи)[^\]]*\]", re.I)


def milliseconds(raw):
    if not raw:
        return None
    h, m, s = (["0"] + raw.replace(",", ".").split(":"))[-3:]
    return (int(h) * 3600 + int(m) * 60) * 1000 + round(float(s) * 1000)


def paragraphs(data):
    text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return [p for p in text.split("\n\n") if p.strip()]


def read_docx(path):
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with ZipFile(path) as archive:
            xml = ET.fromstring(archive.read("word/document.xml"))
    except (BadZipFile, ET.ParseError, KeyError) as exc:
        raise ValueError(f"Некорректный DOCX: {exc}") from exc
    lines = []
    for i, p in enumerate(xml.iter(ns + "p"), 1):
        content = "".join(el.text or "" if el.tag == ns + "t" else
                          "\n" if el.tag in (ns + "br", ns + "cr") else
                          "\t" if el.tag == ns + "tab" else "" for el in p.iter()).strip()
        for block in re.split(r"\n\s*\n", content):
            if block.strip():
                lines.append((block, {"docx_paragraph": i}))
    return lines


def decode_export(path):
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def require_chronological_order(entries):
    """Reject reversed known starts without sorting or changing source citations."""
    previous = None
    for entry in entries:
        start = entry["start_ms"]
        if start is None:
            continue
        if previous is not None:
            require(start >= previous["start_ms"],
                    f"Таймкоды абзацев {previous['paragraph']} и {entry['paragraph']} "
                    "идут в обратном порядке. Проверьте исходную расшифровку.")
        previous = entry


def canonical_export(path, *, validate_order=False):
    """Canonical representation is stable for replay; new imports opt into order checks."""
    ph._no_link(path, regular=True, allow_hardlink=True)
    suffix = path.suffix.casefold()
    raw = None
    if suffix == ".docx":
        blocks = read_docx(path)
    else:
        text = decode_export(path)
        require("\x00" not in text, "В тексте обнаружены нулевые байты. Проверьте кодировку экспорта.")
        lf = text.replace("\r\n", "\n").replace("\r", "\n")
        if suffix in (".srt", ".vtt"):
            blocks = []
            for block in re.split(r"\n[ \t]*\n+", lf.strip()):
                match = CUE.search(block)
                if not match:
                    require(block.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")),
                            "Нераспознанный блок субтитров")
                    continue
                start, end = map(milliseconds, match.groups())
                body = block[match.end():].strip()
                require(body and start < end and len(CUE.findall(block)) == 1, "Некорректный блок субтитров")
                blocks.append((body, {"cue": len(blocks) + 1, "start_ms": start, "end_ms": end}))
        else:
            raw = text.encode("utf-8")
            blocks = [(p, {"source_paragraph": n}) for n, p in enumerate(paragraphs(raw), 1)]
    require(blocks, "В расшифровке нет реплик")
    data = raw if raw is not None else ("\n\n".join(b[0] for b in blocks) + "\n").encode()
    original_sha = sha256(path)
    entries = []
    for n, ((_, origin), body) in enumerate(zip(blocks, paragraphs(data), strict=True), 1):
        stamp = LEAD.match(body)
        start, end = (map(milliseconds, stamp.groups()) if stamp else (None, None))
        require(start is None or end is None or start < end, "Некорректный интервал времени в тексте")
        speaker_match = SPEAKER.match(body[stamp.end():] if stamp else body)
        speaker = speaker_match.group(1).strip() if speaker_match else None
        if suffix == ".vtt":
            voices = {m.group(1).strip() for m in VTT_VOICE.finditer(body)}
            if voices:
                speaker = next(iter(voices)) if len(voices) == 1 and all(voices) else None
        entries.append({"paragraph": n, "text": body, "start_ms": origin.get("start_ms", start),
                        "end_ms": origin.get("end_ms", end), "speaker": speaker,
                        "speaker_status": "reported" if speaker else "unknown",
                        "speaker_basis": "Метка в исходном экспорте" if speaker else None,
                        "origin": origin, "source_sha256": original_sha, "unclear": bool(UNCLEAR.search(body))})
    if validate_order:
        require_chronological_order(entries)
    return data, entries


def render(entries, date, topics=None, *, audio=False, literal=False):
    display = literal_markdown if literal else lambda value: value
    lines = ["# Расшифровка совещания", "", f"Дата — {date or 'не установлена'}.",
             "Время отсчитывается от начала записи. Интервалы реплик приблизительны." if audio
             else "Источник — переданный текст. Метки спикеров взяты из экспорта.", ""]
    for e in entries:
        topic = (topics or {}).get(str(e["paragraph"]))
        if topic:
            lines.extend(["## " + display(topic), ""])
        who = display(e.get("speaker") or "Говорящий не установлен")
        if e.get("speaker_status") == "tentative":
            who += " (предположительно)"
        stamp = moment(e["start_ms"])
        if e["end_ms"] is not None:
            stamp += "–" + moment(e["end_ms"])
        if audio:
            lines.extend([f"**{stamp} · {who}**  ", display(e["text"]), ""])
        else:
            lines.extend([display(e["text"]), ""])
    return "\n".join(lines)


def speakers(entries):
    return [{"paragraph": e["paragraph"], "speaker": e["speaker"],
             "status": e["speaker_status"], "basis": e["speaker_basis"]} for e in entries]


def text_questions(entries):
    """Keep offsets into the original paragraph. Never infer word timing from character counts."""
    return [{"paragraph": e["paragraph"], "start_ms": e["start_ms"], "end_ms": e["end_ms"],
             "question": "Неразборчивая реплика в переданном тексте", "variants": [],
             "span": [mark.start(), mark.end()], "uncertain_quote": mark.group()}
            for e in entries for mark in UNCLEAR.finditer(e["text"])]


def save_text(meeting, path, original, date):
    data, entries = canonical_export(path, validate_order=True)
    for e in entries:
        e["original"] = original
    folder = meeting / TEXT
    put(folder / "transcript.txt", data)
    put(folder / "merged-transcript.json", entries)
    put(folder / "speakers.json", speakers(entries))
    put(folder / "unresolved.json", text_questions(entries))
    put(folder / "Расшифровка.md", render(entries, date))
    put(folder / "transcription-coverage.json", {"audio": False, "paragraphs": len(entries),
                                                "source_sha256": ph.sha256(data)})
    return ph.sha256(data)


def unique_span(text, quote):
    """Offsets are Python character indices into exactly this text, without normalization."""
    require(filled(quote), "Нужна точная непустая цитата")
    start = text.find(quote)
    require(start >= 0 and text.find(quote, start + 1) < 0,
            "Цитата отсутствует или повторяется. Уточните её соседними словами.")
    return [start, start + len(quote)]


def _uncertain_spans(entry, unresolved):
    text = entry["text"]
    for q in unresolved:
        if q["paragraph"] != entry["paragraph"]:
            continue
        span = q.get("span")
        require(isinstance(span, list) and len(span) == 2 and all(type(n) is int for n in span)
                and 0 <= span[0] < span[1] <= len(text)
                and text[span[0]:span[1]] == q.get("uncertain_quote"),
                f"Неразрешённое место в абзаце {entry['paragraph']} не локализовано")
        yield q, span


def require_clear_quote(entry, quote, unresolved):
    """For applied changes only. Questions and exceptions may still cite the full wording."""
    text = entry["text"]
    require(filled(quote) and quote in text, "В абзаце нет точной цитаты")
    spans = [span for _, span in _uncertain_spans(entry, unresolved)]
    spans.extend(m.span() for m in UNCLEAR.finditer(text))
    if spans:
        a, b = unique_span(text, quote)
        require(all(b <= left or a >= right for left, right in spans),
                "Неразрешённое место нельзя использовать для записи")


def require_clear_interval(entry, start_ms, end_ms, unresolved, quote=None):
    """A local proof must lie on the clear side of every localized audio question."""
    require(type(start_ms) is type(end_ms) is int
            and entry["start_ms"] <= start_ms < end_ms <= entry["end_ms"], "Интервал вне реплики")
    for q, span in _uncertain_spans(entry, unresolved):
        a, b = q.get("start_ms"), q.get("end_ms")
        require(type(a) is type(b) is int and entry["start_ms"] <= a < b <= entry["end_ms"]
                and (end_ms <= a or b <= start_ms), "Проверка пересекает неразрешённое место")
        if quote is not None:
            left, right = unique_span(entry["text"], quote)
            require((right <= span[0] and end_ms <= a) or (left >= span[1] and start_ms >= b),
                    "Цитата и прослушанный интервал с разных сторон спорного места")


def evidence(entry, quote):
    require(filled(quote) and quote in entry["text"], f"Нет точной цитаты в абзаце {entry['paragraph']}")
    return {"paragraph": entry["paragraph"], "quote": quote,
            "time_start": moment(entry["start_ms"]) if entry["start_ms"] is not None else None,
            "time_end": moment(entry["end_ms"]) if entry["end_ms"] is not None else None,
            "speaker": entry.get("speaker"), "speaker_status": entry["speaker_status"],
            "speaker_basis": entry.get("speaker_basis"), "original": entry["original"],
            "original_sha256": entry["source_sha256"], "origin": entry["origin"]}
