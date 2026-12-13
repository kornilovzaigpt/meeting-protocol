"""Build provenance-tagged hints. Nothing here rewrites a transcript or decides a speaker."""
from collections import defaultdict
import re

import protocol_history as ph
from mp_io import META, TEXT, put, optional, filled, require, local, cell, digest, now, load, sha256

NAMES = {"people": "Участники проекта", "organizations": "Организации и подрядчики",
         "abbreviations": "Сокращения и аббревиатуры", "terms": "Терминология проекта",
         "objects": "Объекты и участки", "corrections": "Подтверждённые исправления"}
PATTERNS = {
    "organizations": r"\b(?:ООО|АО|ОАО|ПАО|ЗАО|ИП|ФГУП|ГУП|НКО|МУП|ФКУ|ГБУ)\s+(?:«[^»\n]+»|\"[^\"\n]+\"|[А-ЯЁA-Z][\w.-]+(?:\s+[А-ЯЁ]\.[А-ЯЁ]\.)?)",
    "abbreviations": r"\b[А-ЯЁA-Z]{2,12}(?:-[А-ЯЁA-Z0-9]+)?\b",
    "people": r"\b[А-ЯЁ][а-яё-]{2,}\s+[А-ЯЁ]\.\s*[А-ЯЁ]\.",
    "objects": r"(?i)\b(?:объект|участок|корпус|этаж|здание|секция|площадка|блок|ось|оси|помещение|склад|станция|цех)\w{0,3}\s+(?:«[^»\n]{1,80}»|№?\s*[\w./-]+)",
    "terms": r"(?i)\b(?:договор|контракт|соглашени)\w{0,3}\s+(?:от\s+[\d.]+\s+)?№?\s*[\w./-]+|«[^»\n]{3,70}»"
}


def confirm(root, category, value, basis, *, previous=None, hypothesis=False, role=None, organization=None):
    require(category in NAMES and filled(value) and filled(basis), "Укажите раздел, запись и основание")
    require(category != "corrections" or filled(previous), "Нужна прежняя форма исправления")
    require((role is None and organization is None) or category == "people",
            "Роль и организацию можно указать для участника")
    item = {"category": category, "value": value, "basis": basis, "previous": previous,
            "status": "hypothesis" if hypothesis else "confirmed"}
    for key, link in (("role", role), ("organization", organization)):
        if link is not None:
            require(filled(link), "Уточните значение " + key)
            item[key] = link
    folder = local(root, META + "/context/entries")
    path = folder / (digest(item) + ".json")
    if not path.exists():
        put(path, {**item, "recorded_at_utc": now()}, immutable=True)
    return path.name


def build(root, book, runs, *, meeting=None):
    folder = local(root, META + "/context")
    pages = local(root, "Справочники")
    values = {k: defaultdict(list) for k in NAMES}

    def add(cat, raw, status, source, **attributes):
        value = " ".join(str(raw).split()).strip(" \t,;")
        if not value or value in {"-", "Не установлен"}:
            return
        entry = {"value": value, "status": status, "source": source, **attributes}
        if entry not in values[cat][value.casefold()]:
            values[cat][value.casefold()].append(entry)

    def scan(text, origin):
        for cat, expression in PATTERNS.items():
            for match in re.finditer(expression, text):
                add(cat, match.group(), "candidate", origin)

    if book:
        h = ph.sha256(book)
        rows = ph.read_rows(book)
        for row, fields in rows.items():
            if row < 9:
                continue
            if fields.get("C"):
                add("people", fields["C"], "workbook", f"{h} · C{row}")
            for col in "CDJ":
                if col in fields:
                    scan(str(fields[col]), f"{h} · {col}{row}")
    for run, _ in runs:
        decisions = load(run / "decisions.json")
        for op in decisions["operations"]:
            vals = op.get("values", {})
            origin = f"{run.name} · {op['task_id']}"
            if vals.get("C"):
                add("people", vals["C"], "recorded", origin)
            scan(" ".join(str(vals.get(k, "")) for k in ("C", "D", "J")), origin)
        for entry in decisions.get("vocabulary", []):
            add(entry["category"], entry["value"], "candidate", f"{run.name} · {entry['basis']}")
    # Speaker evidence belongs to a particular meeting. It never authenticates a voice in a new recording.
    import project_flow as flow
    in_history = {m.get("case_id") or m.get("meeting_id") for _, m in runs}
    for case, info, state in flow.all_cases(root):
        if case.name not in in_history and state["stage"] not in flow.TEXT_DONE | {"published"}:
            continue
        path = case / TEXT / "merged-transcript.json"
        if not info.get("map_sha256"):
            continue
        require(sha256(path) == info["map_sha256"], "Нарушена карта для справочника " + case.name)
        for row in load(path):
            source = f"{case.name} · абзац {row['paragraph']}"
            if row.get("speaker"):
                confirmed = row.get("speaker_status") == "confirmed" and filled(row.get("speaker_basis"))
                add("people", row["speaker"], "speaker" if confirmed else "candidate",
                    source + (" · " + row["speaker_basis"] if confirmed else ""))
            scan(row["text"], source)
    for path in sorted((folder / "entries").glob("*.json")):
        entry = load(path)
        fields = {k: v for k, v in entry.items() if k != "recorded_at_utc"}
        require(digest(fields) == path.stem, "Справочная запись изменилась " + path.name)
        v = (entry["previous"] + " → " if entry["previous"] else "") + entry["value"]
        links = {k: entry[k] for k in ("organization", "role") if k in entry}
        add(entry["category"], v, entry["status"], entry["basis"], **links)
        if "organization" in links:
            add("organizations", links["organization"], entry["status"], entry["basis"] + " · " + v)

    summary, uncertain = {}, []
    old_pages = optional(folder / "pages.json", {})
    for cat, title in NAMES.items():
        listing = [entry for key in sorted(values[cat]) for entry in values[cat][key]]
        put(folder / (cat + ".json"), listing)
        uncertain.extend(dict(e, category=cat) for e in listing if e["status"] in {"candidate", "hypothesis"})
        summary[cat] = [e for e in listing if e["status"] not in {"candidate", "hypothesis"}]
        lines = ["# " + title, "", "Записи служат подсказками при прослушивании. Назначение и личность требуют отдельного подтверждения.",
                 "", "| Запись | Основание | Источники |", "|---|---|---|"]
        descriptions = {"confirmed": "подтверждено", "workbook": "указано в книге", "recorded": "из предыдущего протокола",
                        "candidate": "кандидат из текста", "hypothesis": "гипотеза", "speaker": "установлен в своей записи"}
        for k in sorted(values[cat]):
            group = values[cat][k]
            group.sort(key=lambda g: (g["status"] in {"candidate", "hypothesis"}, g["status"] != "confirmed"))
            desc = ", ".join(sorted({descriptions[g["status"]] for g in group}))
            sources = " · ".join(cell(g["source"]) for g in group[:3])
            if len(group) > 3:
                sources += f" и ещё {len(group)-3}"
            details = [cell(g["status"] == "hypothesis" and "гипотеза" or descriptions[g["status"]]) + " · "
                       + " · ".join(cell(g[field]) for field in ("role", "organization") if field in g)
                       for g in group if "role" in g or "organization" in g]
            lines.append(f"| {cell(group[0]['value'])} | {', '.join([desc, *details])} | {sources} |")
        if not listing:
            lines.append("| Сведений пока нет | — | — |")
        output = local(root, f"Справочники/{title}.md")
        if output.is_file() and old_pages.get(cat) != ph.sha256(output.read_bytes()):
            # Never discard handwritten notes. Only refresh the generated block.
            content = output.read_text(encoding="utf-8-sig")
            start = "<!-- mp:begin -->"
            end = "<!-- mp:end -->"
            archived = folder / "manual-pages" / (ph.sha256(output.read_bytes()) + ".md")
            put(archived, output.read_bytes(), immutable=True)
            if content.count(start) != 1 or content.count(end) != 1 or content.index(start) >= content.index(end):
                put(folder / f"{cat}.md", "\n".join(lines) + "\n")
                continue
        else:
            content = output.read_text(encoding="utf-8") if output.is_file() else ""
        block = "<!-- mp:begin -->\n" + "\n".join(lines) + "\n<!-- mp:end -->"
        if "<!-- mp:begin -->" in content and "<!-- mp:end -->" in content:
            content = content.split("<!-- mp:begin -->", 1)[0] + block + content.split("<!-- mp:end -->", 1)[1]
        else:
            content = block + "\n"
        put(output, content)
        old_pages[cat] = ph.sha256(output.read_bytes())
    put(folder / "pages.json", old_pages)
    put(folder / "unconfirmed.json", uncertain)
    put(root / META / "registry/participants.json", summary["people"])
    put(folder / "affiliations.json", [e for e in summary["people"] if e.get("organization") or e.get("role")])
    if meeting:
        put(meeting / "01-input/context.json", {**summary, "unconfirmed": uncertain})
    return {k: len(v) for k, v in values.items()}
