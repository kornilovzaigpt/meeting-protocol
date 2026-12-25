"""Rebuild meeting history from immutable protocol_history archives.

The JSON indexes and analytical XLSX files are projections, never the source of
truth. The only supported writer of the working book remains protocol_history.
"""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
import json
from pathlib import Path
import re
import tempfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_DEFLATED

import protocol_history as ph
import source_text
from mp_io import META, VALIDATION, digest, local, load, moment, put, relative, require, safe_tree, sha256

FIELDS = dict(zip("BCDEFGHIJK", ("Номер", "Ответственный", "Поручение", "Дата поручения",
                               "Срок", "Прогноз", "Остаток дней", "Статус", "Комментарий", "Планёрка")))
ALIASES = {"owner": "C", "исполнитель": "C", "deadline": "F", "status": "I", "прогноз": "G"}
ALIASES.update((name.casefold(), code) for code, name in FIELDS.items())


def _json(data):
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def _iso(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Ожидалась календарная дата ГГГГ-ММ-ДД")
    return date.fromisoformat(value)


def _date(value, cell_type, date1904):
    """Ignore unanchored/relative dates, text serials and Excel's fictitious leap day."""
    if not value:
        return None
    try:
        if cell_type != "n":
            if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", value):
                return datetime.strptime(value, "%d.%m.%Y").date().isoformat()
            return _iso(value.split("T", 1)[0] if cell_type == "d" else value).isoformat()
        n = Decimal(value)
        if not n.is_finite() or not 0 <= n < 2958466 or int(n) != n:
            return None
        if not date1904 and n in (0, 60):
            return None
        base = date(1904, 1, 1) if date1904 else date(1899, 12, 31 if n < 60 else 30)
        return (base + timedelta(days=int(n))).isoformat()
    except (ValueError, InvalidOperation, OverflowError):
        return None


class _Book:
    def __init__(self, data):
        self.data = data
        self.sha = ph.sha256(data)
        self.rows = ph.read_rows(data)
        self.tasks = {n: row for n, row in self.rows.items() if n >= 9 and row.get("D")
                      and not row.get("B", "").startswith("MP-deleted-")}
        self.types, self.styles, self.formulas = {}, {}, {}
        with ZipFile(BytesIO(data)) as archive:
            config = ET.fromstring(archive.read("xl/workbook.xml")).find("m:workbookPr", ph.NS)
            self.date1904 = config is not None and config.get("date1904") in ("true", "1")
            sheet = ET.fromstring(archive.read(ph.SHEET))
            for cell in sheet.findall("m:sheetData/m:row/m:c", ph.NS):
                col, row = re.fullmatch(r"([A-Z]+)(\d+)", cell.get("r")).groups()
                address = int(row), col
                if "s" in cell.attrib:
                    self.styles[address] = cell.get("s")
                if "t" in cell.attrib:
                    self.types[address] = cell.get("t")
                formula = cell.find("m:f", ph.NS)
                if formula is not None:
                    self.formulas[address] = {"formula": formula.text, **formula.attrib}

    def calendar(self, row, field):
        value = self.rows.get(row, {}).get(field)
        return _date(value, self.types.get((row, field), "n"), self.date1904)


def _mp(row):
    number = row.get("B", "")
    return number if number.startswith("MP-") else None


def _initial_ids(book):
    counts = Counter(_mp(row) for row in book.tasks.values())
    return {n: _mp(row) if _mp(row) and counts[_mp(row)] == 1
            else "legacy-" + ph.sha256(f"{book.sha}:{n}".encode())[:16]
            for n, row in book.tasks.items()}


def _match(old, new, *, legacy=False, task_match_version=ph.TASK_MATCH_VERSION):
    """Map new row -> (previous row, basis). Never assume row number = identity."""
    if type(task_match_version) is not int or task_match_version not in {1, ph.TASK_MATCH_VERSION}:
        raise ValueError("Unsupported task matcher version")
    matches = {}
    used = set()

    def signatures(rows, key):
        result = defaultdict(list)
        for n, row in rows.items():
            value = key(row)
            if value:
                result[value].append(n)
        return result

    def unique(key, label):
        previous = signatures(old.tasks, key)
        for value, targets in signatures(new.tasks, key).items():
            if len(targets) == 1 and len(previous[value]) == 1:
                a, b = previous[value][0], targets[0]
                if b not in matches and a not in used:
                    matches[b] = (a, label)
                    used.add(a)

    unique(_mp, "MP")
    # Legacy numbers in column B are often repeated or renumbered by hand.
    # Require unique content on *both* sides, including multi-row comparisons.
    unique(lambda r: None if _mp(r) else tuple(r.get(c) for c in "BCDEFGIJK"), "unchanged")
    unique(lambda r: None if _mp(r) or not r.get("B") else (r["B"], r["D"]), "number_title")
    if legacy or task_match_version == 1:
        unique(lambda r: None if _mp(r) else r["D"], "title")
    else:
        # A renumbered legacy task needs a unique title on both sides AND
        # identical substantive payload, not just a repeated title or row.
        titles_old = Counter(r["D"] for r in old.tasks.values())
        titles_new = Counter(r["D"] for r in new.tasks.values())

        def renumbered(r):
            if (_mp(r) or titles_old[r["D"]] != 1 or titles_new[r["D"]] != 1
                    or not any(r.get(c) and str(r[c]).strip().casefold() not in
                               {"", "-", "не установлен", "дата не установлена"}
                               for c in "CEFGJK")):
                return None
            return tuple(r.get(c) for c in "CDEFGIJK")

        unique(renumbered, "title_payload")
    # For older immutable external-edits archives reproduce the original
    # projection. Otherwise a matching row number must not resolve duplicates.
    if legacy or old.tasks == new.tasks:
        for n, row in new.tasks.items():
            if n not in matches and n not in used and row == old.tasks.get(n):
                matches[n] = (n, "unchanged")
    return matches


def _transfer(old, new, ids, *, legacy=False, task_match_version=ph.TASK_MATCH_VERSION):
    mapped = _initial_ids(new)
    if old is None:
        return mapped, {}
    pairs = _match(old, new, legacy=legacy, task_match_version=task_match_version)
    for target, (previous, _) in pairs.items():
        mapped[target] = ids[previous]
    return mapped, pairs


def _cell(field, old, a, new, b):
    result = {"field": field, "before": old.rows.get(a, {}).get(field) if old else None,
              "after": new.rows.get(b, {}).get(field) if new else None}
    if field in {"E", "F", "G"}:
        result.update(before_date=old.calendar(a, field) if old else None,
                      after_date=new.calendar(b, field) if new else None)
    return result


def _difference(old, new, ids, *, legacy=False, task_match_version=ph.TASK_MATCH_VERSION):
    mapped, pairs = _transfer(old, new, ids, legacy=legacy, task_match_version=task_match_version)
    if old.sha == new.sha:
        return [], mapped
    changes = []
    matched = {a for a, _ in pairs.values()}
    # Task values follow a proven identity. All other cells follow physical coordinates.
    rows = [(a, b, label) for b, (a, label) in sorted(pairs.items())]
    rows += [(n, None, "unresolved") for n in sorted(old.tasks.keys() - matched)]
    rows += [(None, n, "unresolved") for n in sorted(new.tasks.keys() - pairs.keys())]
    rows += [(n if n not in old.tasks else None, n if n not in new.tasks else None, "address")
             for n in sorted(old.rows.keys() | new.rows.keys())
             if n not in old.tasks or n not in new.tasks]
    for a, b, how in rows:
        left, right = old.rows.get(a, {}), new.rows.get(b, {})
        task = mapped.get(b) or ids.get(a)
        base = {"row": b or a, "previous_row": a, "match": how,
                "task_id": task, "title": right.get("D") or left.get("D")}
        if a and b and a != b:
            changes.append(dict(base, change="move", field=None, before=a, after=b))
        for col in sorted(left.keys() | right.keys()):
            calendar_changed = (not legacy and col in {"E", "F", "G"}
                                and old.calendar(a, col) != new.calendar(b, col))
            if left.get(col) != right.get(col) or calendar_changed:
                cache = ((a, col) in old.formulas and
                         old.formulas[a, col] == new.formulas.get((b, col)))
                changes.append(dict(base, change="cache" if cache else "cell",
                                    **_cell(col, old, a, new, b)))
    for name in ("formulas", "styles", "types"):
        first, last = getattr(old, name), getattr(new, name)
        for address in sorted(first.keys() | last.keys()):
            if first.get(address) != last.get(address):
                n, col = address
                changes.append(dict(change=name[:-1], field=col, row=n, match="address",
                                    task_id=mapped.get(n) or ids.get(n),
                                    before=first.get(address), after=last.get(address)))
    # Record changes outside the task table (including other sheets, formatting,
    # drawings, ranges and metadata) without copying private XML into reports.
    with ZipFile(BytesIO(old.data)) as before, ZipFile(BytesIO(new.data)) as after:
        names1, names2 = set(before.namelist()), set(after.namelist())
        for part in sorted(names1 | names2):
            previous = ph.sha256(before.read(part)) if part in names1 else None
            current = ph.sha256(after.read(part)) if part in names2 else None
            if previous != current:
                changes.append(dict(change="part", part=part, field=None, task_id=None, row=None,
                                    before=previous, after=current))
    if not changes:
        changes.append(dict(change="container", field=None, task_id=None, row=None,
                            before=old.sha, after=new.sha))
    return changes, mapped


def compare(before: bytes, after: bytes, *, ids=None, task_match_version=ph.TASK_MATCH_VERSION) -> list:
    """Inspect two snapshots without modifying the project. SHA values denote package parts."""
    old, new = _Book(before), _Book(after)
    return _difference(old, new, _initial_ids(old) if ids is None else ids,
                       task_match_version=task_match_version)[0]


def _read_runs(root):
    history = local(root, META + "/history")
    if not history.is_dir():
        return []
    safe_tree(history)
    runs = ph.verified_history(history)
    baseline = history / "baseline"
    if baseline.exists():
        require(runs and (baseline / "manifest.json").is_file() and (baseline / "original.xlsx").is_file(),
                "Неполная история исходной книги")
        manifest = load(baseline / "manifest.json")
        require(manifest["run"] == runs[0][0].name and
                manifest["sha256"] == runs[0][1]["before_sha256"] ==
                ph.sha256((baseline / "original.xlsx").read_bytes()),
                "Нарушена связь исходной книги с первым запуском")
    return runs


def _original(root, originals, name, expected, message):
    if name not in originals:
        originals[name] = sha256(local(root, name))
    require(originals[name] == expected, message)


def _review_links(root, plan, paragraphs, originals, message):
    reviewed = ph._review_files(root, plan)
    if not reviewed:
        return None, {}, {}
    source_path, rows, report_path, report = reviewed
    require(isinstance(rows, list) and len(rows) == len(paragraphs)
            and isinstance(report, dict) and type(report.get("audio")) is bool, message)
    for number, row in enumerate(rows, 1):
        require(type(row["paragraph"]) is int and row["paragraph"] == number
                and row["text"] == paragraphs[number - 1], message)
        _original(root, originals, row["original"], row["source_sha256"], message)
    links = {"source_map": relative(root, source_path), "critical_review": relative(root, report_path),
             "audio": report["audio"]}
    if not report["audio"]:
        require(not report.get("checks"), message)
        return rows, links, {}
    checks = {check["task_id"]: check for check in report["checks"]}
    require(len(checks) == len(report["checks"])
            and checks.keys() == {op["task_id"] for op in plan["operations"]}, message)
    proofs = {}
    clips = {}
    for op in plan["operations"]:
        task = op["task_id"]
        check = checks[task]
        fields = op["field_evidence"]
        require(check["confirmed"] is True and set(check["fields"]) == set(fields), message)
        file_map = {entry["path"]: entry for entry in check["files"]}
        expected = {(field, e["paragraph"], e["quote"]) for field, refs in fields.items() for e in refs}
        for proof in check["proofs"]:
            number, quote = proof["paragraph"], proof["quote"]
            require(type(number) is int and 1 <= number <= len(rows) and proof["clips"], message)
            entry = rows[number - 1]
            start, end = proof["interval"]
            require(type(start) is type(end) is int
                    and entry["start_ms"] <= start < end <= entry["end_ms"], message)
            for name in proof["clips"]:
                file = file_map[name]
                require(file["source_sha256"] == entry["source_sha256"], message)
                _original(root, clips, name, file["sha256"], message)
            for field in proof["fields"]:
                key = field, number, quote
                require(key in expected, message)
                expected.remove(key)
                proofs.setdefault((task, field), []).append(proof)
        require(not expected, message)
    return rows, links, proofs


def _validate_delta(root, run, old, new, plan, *, project):
    """Cross-check archive records against the actual snapshots, not only hashes."""
    records = [ph._parse_json(line) for line in (run / "changes.jsonl").read_bytes().splitlines() if line.strip()]
    source = (run / "source.txt").read_bytes()
    paragraphs = [p for p in source.decode("utf-8").replace("\r\n", "\n").replace(
        "\r", "\n").split("\n\n") if p.strip()]
    message = f"Изменения не соответствуют снимкам или источнику в {run.name}"
    originals = {}
    require(len(records) == len(plan["operations"]) and plan["workbook_sha256"] == old.sha and
            plan["source_sha256"] == ph.sha256(source), message)
    source_map, links, proofs = None, {}, {}
    sections = ("operations", "exceptions", "context", "constraints")
    if project:
        ph.verify_workbook_delta(old.data, new.data, records)
        source_map, links, proofs = _review_links(root, plan, paragraphs, originals, message)
        sections += ("items",)
    for section in sections:
        for item in plan.get(section, []):
            if not isinstance(item, dict):
                continue  # Historical, unstructured non-operation notes.
            evidence = item.get("evidence", [])
            if section == "operations":
                require(evidence, message)
            for clue in evidence:
                n, quote = clue["paragraph"], clue["quote"]
                require(type(n) is int and 1 <= n <= len(paragraphs) and
                        isinstance(quote, str) and quote.strip() and quote in paragraphs[n - 1], message)
                if source_map is not None:
                    require(ph.canonical(clue) == ph.canonical(source_text.evidence(source_map[n - 1], quote)),
                            message)
                if clue.get("original_sha256"):
                    _original(root, originals, clue["original"], clue["original_sha256"],
                              f"Нарушена связь с первоисточником в {run.name}")
    touched = set()
    for record, decision in zip(records, plan["operations"]):
        n = record["row"]
        require(n not in touched and all(record.get(k) == v for k, v in decision.items()
                                         if k != "row" or v is not None) and
                old.rows.get(n, {}) == record["before"] and new.rows.get(n, {}) == record["after"], message)
        touched.add(n)
        # A historical processor may differ from the current template writer.
        # Check its declared business fields without executing archived code.
        values = dict(decision.get("values", {}))
        if decision["op"] == "ADD":
            require(n not in old.tasks and n in new.tasks, message)
            values["B"] = decision["task_id"]
        elif decision["op"] == "DELETE":
            require(n in old.tasks and n not in new.tasks, message)
            values = dict.fromkeys(ph.COLUMNS)
            # Current handlers preserve shared H formulas and their caches.
            # An older archive may instead have cleared H along with B–K.
            if (n, "H") in new.formulas:
                require(new.formulas[n, "H"] == old.formulas.get((n, "H")), message)
                del values["H"]
            values["B"] = "MP-deleted-" + decision["task_id"]
        else:
            require(decision["op"] == "UPDATE" and n in old.tasks and n in new.tasks, message)
            if decision.get("append_comment"):
                values["J"] = "\n".join(filter(None, (record["before"].get("J"), decision["append_comment"])))
        expected = dict(record["before"])
        for col, value in values.items():
            if value is None or value == "":
                expected.pop(col, None)
            else:
                expected[col] = str(value)
        require(expected == record["after"], message)
    for n in (old.rows.keys() | new.rows.keys()) - touched:
        require(old.rows.get(n, {}) == new.rows.get(n, {}), message)
    return records, originals, links, proofs


def _decisions(plan, details, matched, *, project):
    """One result per extracted item, including non-applications and constraints."""
    ops = {item: op for op in plan["operations"] for item in op.get("items", [])}
    notes = {note["id"]: note for key in ("context", "exceptions") for note in plan.get(key, [])
             if isinstance(note, dict) and "id" in note}
    items = {obj["id"]: obj for obj in plan.get("items", [])} if project else {}
    for decision in plan.get("dispositions", []):
        item = decision["item"]
        target = ops.get(item, notes.get(item, {}))
        subject = matched.get(target.get("task_id"), target.get("task_id"))
        original_item = items.get(item)
        yield dict(details, kind="decision", item=item, task_id=subject, result=decision["result"],
                   detail=target, extracted=original_item, evidence=(original_item or target).get("evidence", []))
    for entry in plan.get("constraints", []):
        if isinstance(entry, dict):
            yield dict(details, kind="decision", item=entry.get("id"), result="CONSTRAINT",
                       detail=entry, evidence=entry.get("evidence", []))


class _History:
    def __init__(self, root, *, runs=None):
        self.root = Path(root).resolve(strict=True)
        self.runs = _read_runs(self.root) if runs is None else runs
        self.book = None
        self.ids, self.aliases, self.external = {}, defaultdict(set), {}
        self.events, self.decisions, self.meetings = [], [], []
        self.by_run = {}
        for run, manifest in self.runs:
            self._ingest(run, manifest)

    def _baseline(self, book, path):
        self.ids = _initial_ids(book)
        for n, row in sorted(book.tasks.items()):
            for col in sorted(row):
                if col in ph.COLUMNS:
                    self.events.append(dict(kind="baseline", op="BASELINE", task_id=self.ids[n],
                                            row=n, title=row["D"], evidence=[], source=None,
                                            meeting_date=None, meeting_id=None, run=None,
                                            before_snapshot=None, after_snapshot=path,
                                            **_cell(col, None, None, book, n)))

    def _external(self, run, info, book, *, displaced=False):
        branch = "-displaced" if displaced else ""
        key = "E-" + run.name.removeprefix("run-") + branch
        filename = "displaced-current.xlsx" if displaced else "before.xlsx"
        previous = run / "previous-current.xlsx"
        if not self.meetings:
            previous = run / "before.xlsx"
        elif info["files"].get("previous-current.xlsx") != self.book.sha:
            previous = self.runs[len(self.meetings) - 1][0] / "after.xlsx"
        basis = info.get("external_basis") or {}
        version = ph.task_match_version(info)
        changes, ids = _difference(self.book, book, self.ids, task_match_version=version,
                                   legacy=version == 1 and info.get("history_version") is None)
        context = dict(kind="external", edit_id=key, selected=not displaced, author=None, op="EXTERNAL",
                       run=run.name, meeting_date=None, meeting_id=None, evidence=[], source=None,
                       basis=basis.get("reason", "Разница снимков прежней истории, причина неизвестна")
                       if not displaced else "Отдельная сохранённая рабочая редакция",
                       before_snapshot=relative(self.root, previous),
                       after_snapshot=relative(self.root, run / filename))
        self.events.extend(dict(context, **change) for change in changes)
        files = {"previous.xlsx": self.book.data, "external.xlsx": book.data,
                 "differences.json": _json(changes)}
        files["manifest.json"] = _json(dict(context, files={k: ph.sha256(v) for k, v in files.items()}))
        self.external[key] = files
        return ids

    def _ingest(self, run, info):
        plan = load(run / "decisions.json")
        after = _Book((run / "after.xlsx").read_bytes())
        before = self.book if self.book and self.book.sha == info["before_sha256"] else _Book(
            (run / "before.xlsx").read_bytes())
        versioned = info.get("history_version") in ph.SUPPORTED_HISTORY_VERSIONS
        records, originals, links, proofs = _validate_delta(self.root, run, before, after, plan, project=versioned)
        if versioned and plan.get("corrects_run"):
            ph._check_chronology(before.data, plan, self.runs[:len(self.meetings)])
        source = relative(self.root, run / "source.txt")
        base_path = relative(self.root, run / "before.xlsx")
        if self.book is None:
            self._baseline(before, base_path)
            self.book = before
        if "displaced-current.xlsx" in info["files"]:
            branch = _Book((run / "displaced-current.xlsx").read_bytes())
            self._external(run, info, branch, displaced=True)
        if before.sha != self.book.sha:
            if info.get("project_mode"):
                require((info.get("external_basis") or {}).get("previous_output_sha256") == self.book.sha,
                        f"Нет основания для внешней редакции в {run.name}")
            self.ids = self._external(run, info, before)

        day = info.get("meeting_date")
        if day is not None:
            _iso(day)
        corrected = self.by_run.get(plan.get("corrects_run"))
        if plan.get("corrects_run"):
            require(corrected is not None, f"Нет предшествующего запуска для исправления {run.name}")
        details = dict(run=run.name, meeting_date=day, meeting_id=plan.get("meeting_id"),
                       case_id=plan.get("case_id") if info.get("project_mode") else None,
                       corrects_run=plan.get("corrects_run"), source=source,
                       correction_reason=plan.get("correction_reason"),
                       previous_source=corrected["source"] if corrected else None,
                       previous_source_sha256=corrected["source_sha256"] if corrected else None,
                       transcript_changed=bool(corrected and corrected["source_sha256"] != info["source_sha256"]),
                       previous_meeting_date=corrected["meeting_date"] if corrected else None,
                       date_basis=plan.get("date_basis"),
                       source_sha256=info["source_sha256"], before_snapshot=base_path,
                       after_snapshot=relative(self.root, run / "after.xlsx"), **links)
        kind = "correction" if details["corrects_run"] else "meeting"
        self.meetings.append(dict(details, kind=kind, processed_at_utc=info["processed_at_utc"],
                                  previous_run=self.meetings[-1]["run"] if self.meetings else None,
                                  external_basis=info.get("external_basis"),
                                  source_name=info.get("source_name"), originals=originals, operations=len(records),
                                  outcomes=dict(Counter(d["result"] for d in plan.get("dispositions", []))),
                                  before_sha256=before.sha, after_sha256=after.sha,
                                  decisions=relative(self.root, run / "decisions.json")))
        self.by_run[run.name] = self.meetings[-1]
        matched = {}
        for record in records:
            n, op = record["row"], record["op"]
            declared = record["task_id"]
            if op == "ADD":
                self.ids[n] = declared
            task = self.ids[n]
            matched[declared] = task
            if task != declared:
                require(not (versioned and (ph.task_match_version(plan) == ph.TASK_MATCH_VERSION
                                            or plan.get("verification", {}).get("field_evidence"))),
                        f"Неверный ID поручения в строке {n} запуска {run.name}")
                # Preserve old operation identifiers in migrated, pre-registry archives.
                self.aliases[task].add(declared)
            title = record["after"].get("D") or record["before"]["D"]
            field_evidence = record.get("field_evidence", {}) if versioned else {}
            for col in ph.COLUMNS:
                if record["before"].get(col) != record["after"].get(col):
                    field = "DELETE" if op == "DELETE" else col
                    self.events.append(dict(details, kind=kind, op=op, task_id=task, row=n, title=title,
                                            declared_task_id=declared,
                                            evidence=field_evidence.get(field, record["evidence"]),
                                            evidence_scope="field" if field in field_evidence else "operation",
                                            audio_proofs=proofs.get((declared, field), []),
                                            items=record.get("items", []), reason=record.get("reason"),
                                            chronology=record.get("chronology"),
                                            **_cell(col, before, n, after, n)))
            if op == "DELETE":
                self.ids.pop(n)
        self.decisions.extend(_decisions(plan, details, matched, project=versioned))
        self.book = after

    def current(self):
        path = local(self.root, ph.CURRENT_NAME)
        data = path.read_bytes() if path.is_file() else None
        digest = ph.sha256(data) if data is not None else None
        if self.book is None:
            return "no_history", digest, data
        if digest != self.book.sha:
            pending = local(self.root, META + "/recovery/pending-publications")
            safe_tree(pending)
            if any(load(p).get("run") == self.meetings[-1]["run"] for p in pending.glob("*.json")):
                return "pending", digest, data
        if digest is None:
            return "missing", None, None
        return ("match" if digest == self.book.sha else "modified"), digest, data

    def summary(self, indexes):
        status, digest, _ = self.current()
        return dict(runs=len(self.runs), events=len(self.events), tasks=len(self.ids),
                    decisions=len(self.decisions), external_edits=len(self.external),
                    latest_run=self.meetings[-1]["run"] if self.meetings else None,
                    expected_sha256=self.book.sha if self.book else None, current_sha256=digest,
                    current_state=status, indexes=indexes)

    def pending(self):
        status, _, data = self.current()
        require(status != "pending", "Сначала завершите ожидающую публикацию протокола")
        if status != "modified":
            return [], self.book, self.ids
        ph.validate_workbook_profile(data)
        candidate = _Book(data)
        changes, ids = _difference(self.book, candidate, self.ids)
        context = dict(kind="external_pending", op="EXTERNAL", selected=None, author=None, run=None,
                       meeting_date=None, meeting_id=None, evidence=[], source=None,
                       before_snapshot=self.meetings[-1]["after_snapshot"], after_snapshot=ph.CURRENT_NAME)
        return [dict(context, **change) for change in changes], candidate, ids


def _history(root):
    try:
        return _History(root)
    except (BadZipFile, ET.ParseError, KeyError, TypeError, IndexError, AttributeError, FileNotFoundError) as exc:
        raise ValueError(f"Недоступен или повреждён архив истории: {exc}") from exc


def task_ids(root, data: bytes, *, task_match_version=ph.TASK_MATCH_VERSION) -> dict[int, str]:
    """Return persistent task IDs for the proposed basis. No writes or row renumbering."""
    history = _history(root)
    if history.book and history.book.sha == ph.sha256(data):
        return history.ids
    return _transfer(history.book, _Book(data), history.ids, task_match_version=task_match_version)[0]


def manual_conflicts(root, data, plan):
    """Proven business-cell overlaps with the latest customer-owned value.

    Replay the verified prefix that existed before this plan, not the current
    mutable workbook or saved diff JSON. A later meeting that never changed a
    particular field does not silently take ownership of an external value.
    """
    if not ph.manual_guard_version(plan):
        return []
    require(ph.sha256(data) == plan["workbook_sha256"], "Основание защиты ручных правок изменено")
    runs = _read_runs(root)
    plan_hash = digest(plan)
    archived = [i for i, (_, info) in enumerate(runs) if info["plan_sha256"] == plan_hash]
    require(len(archived) <= 1, "Неоднозначная история защиты ручных правок")
    if archived:
        runs = runs[:archived[0]]
    history = _History(root, runs=runs)
    if not history.book:
        require(not plan.get("external_basis"), "Нет прежней книги для ручных правок")
        return []
    candidate = _Book(data)
    external = plan.get("external_basis")
    require((history.book.sha != candidate.sha) == bool(external)
            and (not external or external["previous_output_sha256"] == history.book.sha),
            "Основание ручных правок отличается от проверенной истории")
    fields = set("CDEFGIJ")
    latest = {}
    unresolved = {}

    def record(event, origin):
        task, field = event.get("task_id"), event.get("field")
        if not task or field not in fields or event.get("change", "cell") != "cell":
            return
        if event.get("kind") in {"meeting", "correction"}:
            latest.pop((task, field), None)
            return
        if event.get("kind") not in {"external", "current"} or event.get("selected") is False:
            return
        if event.get("match") == "unresolved":
            # An independently matched current row has a fresh identity. Never
            # infer a previous field from its physical position or title.
            if event.get("previous_row") is None and event.get("after") is not None:
                unresolved[task, field] = {**event, "origin": origin}
            return
        if event.get("match") == "address":
            return
        latest[task, field] = {**event, "origin": origin}

    for event in history.events:
        record(event, event.get("run"))
    if history.book.sha == candidate.sha:
        ids = history.ids
    else:
        changes, ids = _difference(history.book, candidate, history.ids,
                                  task_match_version=ph.task_match_version(plan))
        for event in changes:
            record({**event, "kind": "current"}, None)

    def norm(value):
        return None if value is None or value == "" else str(value)

    result = []
    for op in plan["operations"]:
        if op["op"] not in {"UPDATE", "DELETE"}:
            continue
        row, task = op["row"], op["task_id"]
        require(ids.get(row) == task, "Ручные правки: ID не соответствует выбранной строке")
        values = candidate.tasks[row]
        for field in sorted(fields):
            event = latest.get((task, field))
            if op["op"] == "DELETE":
                event = event or unresolved.get((task, field))
                proposed = None
                evidence_field = "DELETE"
            else:
                if field not in op.get("values", {}):
                    continue
                proposed = norm(op["values"][field])
                if proposed == norm(values.get(field)):
                    continue
                evidence_field = field
            if not event or norm(event["after"]) != norm(values.get(field)):
                continue
            conflict = {"task_id": task, "row": row, "field": field, "op": op["op"],
                        "before": norm(event["before"]), "manual": norm(event["after"]),
                        "proposed": proposed, "match": event["match"], "origin": event["origin"],
                        "previous_output_sha256": history.book.sha, "workbook_sha256": candidate.sha,
                        "field_evidence": op.get("field_evidence", {}).get(evidence_field, []),
                        "chronology": op.get("chronology")}
            result.append({"id": "manual-" + digest(conflict), **conflict})
    return result


def _business(events):
    return [event for event in events if event.get("task_id") and
            event.get("change", "cell") in {"cell", "move"}]


def _index_data(history):
    events = _business(history.events)
    tasks = [{"row": n, "task_id": identity, "aliases": sorted(history.aliases.get(identity, [])),
              "cells": history.book.tasks[n]} for n, identity in sorted(history.ids.items())]
    evidence = []
    sources = defaultdict(list)
    for run in history.meetings:
        sources[run["source_sha256"]].append({k: run[k] for k in (
            "meeting_id", "case_id", "run", "corrects_run", "previous_source_sha256",
            "source", "decisions", "meeting_date")})
        for path, digest in run["originals"].items():
            sources[digest].append(dict(meeting_id=run["meeting_id"], case_id=run["case_id"],
                                        run=run["run"], original=path, meeting_date=run["meeting_date"],
                                        source=run["source"], source_sha256=run["source_sha256"]))
    for event in history.decisions:
        for clue in event["evidence"]:
            evidence.append(dict(kind="decision", run=event["run"], case_id=event["case_id"],
                                 meeting_id=event["meeting_id"], item=event["item"],
                                 source=event["source"], task_id=event.get("task_id"), evidence=clue))
    for event in events:
        for clue in event.get("evidence", []):
            evidence.append(dict(kind="field", run=event["run"], case_id=event["case_id"],
                                 meeting_id=event["meeting_id"], field=event["field"], op=event["op"],
                                 row=event["row"], source=event["source"], items=event["items"],
                                 task_id=event["task_id"], evidence=clue, evidence_scope=event["evidence_scope"],
                                 source_map=event.get("source_map"), critical_review=event.get("critical_review"),
                                 audio_proofs=[proof for proof in event["audio_proofs"]
                                               if (proof["paragraph"], proof["quote"])
                                               == (clue["paragraph"], clue["quote"])]))
    payload = {"task-history": events, "latest-tasks": tasks, "decision-history": history.decisions,
               "meeting-index": history.meetings, "source-index": sources, "evidence-index": evidence,
               "external-edits": [e for e in history.events if e["kind"] == "external"]}
    for name, field in (("deadline", "F"), ("owner", "C"), ("status", "I")):
        payload[name + "-history"] = [e for e in events if e["field"] == field]
    content = {name + ".json": _json(rows) for name, rows in payload.items()}
    content["manifest.json"] = _json({
        "version": 2, "runs": [p.name for p, _ in history.runs],
        "files": {name: ph.sha256(b) for name, b in content.items()}})
    return content


def _check_external(history, *, write, indexed):
    folder = local(history.root, META + "/history/external-edits")
    for path in folder.glob("E-*"):
        require(path.name in history.external, f"Нет связанного запуска для {path.name}")
    for key, files in history.external.items():
        target = folder / key
        if not target.exists():
            if not write:
                require(not indexed, f"Нет архива ручной редакции {key}")
                continue
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=folder, prefix=".new-") as tmp:
                stage = Path(tmp) / key
                stage.mkdir()
                for name, content in files.items():
                    put(stage / name, content, immutable=True)
                stage.rename(target)
        for name, content in files.items():
            path = target / name
            require(path.is_file() and path.read_bytes() == content, f"Повреждён снимок {key}/{name}")


def _indexes(history, *, write=False):
    folder = local(history.root, META + "/indexes")
    safe_tree(folder)
    present = folder.exists() and any(folder.iterdir())
    _check_external(history, write=write, indexed=present)
    if not present and not write:
        return "absent"
    content = _index_data(history)
    # Emit the manifest last. An interrupted write is detectable and rebuildable.
    for name, data in content.items():
        path = folder / name
        if write:
            put(path, data)
        require(path.is_file() and path.read_bytes() == data,
                f"Индекс {name} отсутствует или устарел. Требуется пересборка из архива.")
    return "ok"


def build(root) -> dict:
    """Rebuild the disposable indexes, preserving every external edit and verifying the writes."""
    history = _history(root)
    return history.summary(_indexes(history, write=True))


def verify(root) -> dict:
    """Read-only archive, cross-snapshot and index checks. Manual edits never become meeting facts."""
    history = _history(root)
    return history.summary(_indexes(history))


def _overdue(book, ids, as_of, events, snapshot):
    on_date = _iso(as_of)
    last_deadlines = {}
    for event in _business(events):
        if event["field"] == "F" and event.get("selected") is not False:
            last_deadlines[event["task_id"]] = event
    result = []
    for n, task in sorted(ids.items()):
        row = book.tasks[n]
        due = book.calendar(n, "F")
        if (not due or due >= as_of or row.get("I", "").strip().casefold() == "выполнено"
                or any((n, field) in book.formulas for field in ("F", "I"))):
            continue
        if re.search(r"(?im)^\s*(?:контроль:\s*)?снято с контроля:\s*неактуально\b", row.get("J", "")):
            continue
        event = last_deadlines.get(task, {})
        result.append(dict(kind="overdue", row=n, task_id=task, title=row["D"], field="F",
                           due=due, as_of=as_of, days_overdue=(on_date - _iso(due)).days,
                           owner=row.get("C"), status=row.get("I"), comment=row.get("J"),
                           snapshot=snapshot, evidence=event.get("evidence", []),
                           source=event.get("source"), run=event.get("run"),
                           meeting_id=event.get("meeting_id"), meeting_date=event.get("meeting_date"),
                           case_id=event.get("case_id"), audio_proofs=event.get("audio_proofs", []),
                           critical_review=event.get("critical_review"),
                           basis_kind=event.get("kind")))
    return sorted(result, key=lambda x: (x["due"], x["row"]))


def _snapshot(history, pending):
    if pending:
        return ph.CURRENT_NAME
    return history.meetings[-1]["after_snapshot"] if history.meetings else None


def _publication_notes(history):
    """Annotate views after settlement, without changing immutable runs or pre-publication indexes."""
    saved = {}
    for record in history.meetings:
        case = record.get("case_id")
        if not case or not re.fullmatch(r"[MC]-[0-9]{6}", case):
            continue
        branch = "corrections" if case.startswith("C-") else "meetings"
        folder = f"{META}/{branch}/{case}"
        state_file = local(history.root, folder + "/processing-state.json")
        if not state_file.is_file():
            continue
        state = load(state_file)
        if not state.get("settlement"):
            continue
        report = load(local(history.root, f"{folder}/{VALIDATION}/final-report.json"))
        item = report.get("preserved_manual")
        message = f"Утрачена связь с рабочей книгой, сохранённой при завершении {case}"
        require(item and state["settlement"] == digest(item)
                and state["run"] == item["run"] == record["run"]
                and item["archive_sha256"] == record["after_sha256"]
                and item["sha256"] == report["workbook_sha256"], message)
        path = local(history.root, item["file"])
        require(path.is_file() and sha256(path) == item["sha256"], message)
        record["preserved_manual"] = saved[record["run"]] = item
    for group in (history.events, history.decisions):
        for event in group:
            if event["kind"] in {"meeting", "correction", "decision"} and event["run"] in saved:
                event["preserved_manual"] = saved[event["run"]]


def search(root, *, task_id=None, field=None, kind=None, query=None, since=None, until=None,
           overdue_on=None, meeting_id=None, run=None) -> list:
    """Consult verified archives directly. Range filters are inclusive and exclude unknown dates."""
    if since is not None:
        _iso(since)
    if until is not None:
        _iso(until)
    require(not (since and until and since > until), "Начало периода позже окончания")
    if field is not None:
        field = ALIASES.get(field.strip().casefold(), field.strip().upper())
        require(field in FIELDS, "Укажите столбец B–K либо название поля")
    if meeting_id is not None:
        require(re.fullmatch(ph.MEETING_PATTERN, meeting_id), "Укажите ID встречи M-000001")
    if run is not None:
        require(re.fullmatch(ph.RUN_PATTERN, run), "Нужен ID запуска run-…")
    if kind is not None:
        require(kind in {"baseline", "meeting", "correction", "external", "external_pending",
                         "decision", "overdue", "run"}, "Неизвестный вид события")
    if kind == "run":
        require(not task_id and not field, "Для поиска по строке или полю выберите события, а не запуски")
    if kind == "overdue" and overdue_on is None:
        raise ValueError("Для проверки просрочки нужна дата сравнения")
    if overdue_on is not None and kind not in {None, "overdue"}:
        raise ValueError("Оценка просрочки имеет отдельный вид события overdue")
    history = _history(root)
    events = history.events
    require(history.current()[0] != "pending", "Сначала завершите ожидающую публикацию протокола")
    _publication_notes(history)
    if overdue_on is not None or kind in {None, "external_pending"}:
        pending, book, ids = history.pending()
        events = events + pending
        if overdue_on is not None:
            events = _overdue(book, ids, overdue_on, events, _snapshot(history, pending))
    elif kind == "decision":
        events = history.decisions
    elif kind == "run":
        events = [dict(record, kind="run", run_kind=record["kind"]) for record in history.meetings]
    rows = []
    for item in events:
        if kind and item["kind"] != kind:
            continue
        if meeting_id and item.get("meeting_id") != meeting_id:
            continue
        if run and item.get("run") != run:
            continue
        if field and item.get("field") != field:
            continue
        if task_id and item.get("task_id") != task_id and task_id not in history.aliases.get(
                item.get("task_id"), ()):
            continue
        day = item.get("due") if overdue_on is not None else item.get("meeting_date")
        if (since and (not day or day < since)) or (until and (not day or day > until)):
            continue
        if query and query.casefold() not in ph.canonical(item).casefold():
            continue
        rows.append(item)
    return rows


# Analytical exports are new, independent read-only views. Never round-trip the
# working protocol through this small writer. All source strings are inline text.
_MAIN = ph.NS["m"]
_PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
_DOCUMENT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_STYLES = f"""<styleSheet xmlns="{_MAIN}">
<fonts count="4">
 <font><sz val="11"/><color rgb="FF172C41"/><name val="Calibri"/></font>
 <font><b/><sz val="16"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
 <font><sz val="10"/><color rgb="FF304F65"/><name val="Calibri"/></font>
 <font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>
</fonts>
<fills count="6">
 <fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>
 <fill><patternFill patternType="solid"><fgColor rgb="FF19354E"/><bgColor indexed="64"/></patternFill></fill>
 <fill><patternFill patternType="solid"><fgColor rgb="FFE3F1F4"/><bgColor indexed="64"/></patternFill></fill>
 <fill><patternFill patternType="solid"><fgColor rgb="FF116C71"/><bgColor indexed="64"/></patternFill></fill>
 <fill><patternFill patternType="solid"><fgColor rgb="FFF0F5F8"/><bgColor indexed="64"/></patternFill></fill>
</fills>
<borders count="1"><border/></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="6">
 <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
""" + "".join(
    f'<xf numFmtId="0" fontId="{font}" fillId="{fill}" borderId="0" xfId="0" '
    f'applyFont="1" applyFill="1" applyAlignment="1"><alignment vertical="{align}" wrapText="1"/></xf>'
    for font, fill, align in ((1, 2, "center"), (2, 3, "center"), (3, 4, "center"),
                              (0, 0, "top"), (0, 5, "top"))) + """
</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
</styleSheet>"""


def _value(value):
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        return ph.canonical(value)
    return str(value)


def _xlsx_text(value):
    text = _value(value)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "�", text)
    text = re.sub(r"_(?=x[0-9A-Fa-f]{4}_)", "_x005F_", text)
    if len(text.encode("utf-16-le")) > 65534:
        text = text[:16000] + "… Полный текст сохранён в архиве."
    return escape(text)


def _sheet(title, note, columns, rows):
    labels = [chr(65 + n) for n in range(len(columns))]
    bottom = len(rows) + 3
    require(len(labels) <= 26 and bottom <= 1048576, "Превышен размер аналитического листа")
    widths = "".join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
                     for i, (_, w) in enumerate(columns, 1))
    xml = [f'<worksheet xmlns="{_MAIN}"><sheetPr><tabColor rgb="FF116C71"/></sheetPr>',
           f'<dimension ref="A1:{labels[-1]}{bottom}"/>',
           '<sheetViews><sheetView workbookViewId="0" showGridLines="0">'
           '<pane xSplit="1" ySplit="3" topLeftCell="B4" activePane="bottomRight" state="frozen"/>'
           '<selection pane="bottomRight" activeCell="B4" sqref="B4"/></sheetView></sheetViews>',
           f'<sheetFormatPr defaultRowHeight="16"/><cols>{widths}</cols><sheetData>']

    def row(number, values, style, height):
        xml.append(f'<row r="{number}" ht="{height}" customHeight="1">')
        for letter, value in zip(labels, values):
            attrs = f'r="{letter}{number}" s="{style}"'
            if type(value) is int:
                xml.append(f'<c {attrs}><v>{value}</v></c>')
            elif value is None or value == "":
                xml.append(f'<c {attrs}/>')
            else:
                xml.append(f'<c {attrs} t="inlineStr"><is><t xml:space="preserve">{_xlsx_text(value)}</t></is></c>')
        xml.append("</row>")

    row(1, [title], 1, 33)
    row(2, [note], 2, 30)
    row(3, [h for h, _ in columns], 3, 31)
    for number, values in enumerate(rows, 4):
        require(len(columns) == len(values), "Неверная ширина строки аналитики")
        lines = max(sum(1 + len(line) // max(1, w - 3) for line in _value(value).split("\n"))
                    for (_, w), value in zip(columns, values))
        row(number, values, 4 + number % 2, min(200, 17 * lines + 6))
    end = labels[-1]
    xml.extend(["</sheetData>", f'<autoFilter ref="A3:{end}{bottom}"/>',
                f'<mergeCells count="2"><mergeCell ref="A1:{end}1"/><mergeCell ref="A2:{end}2"/></mergeCells>',
                '<pageMargins left="0.3" right="0.3" top="0.5" bottom="0.5" header="0.2" footer="0.2"/>',
                '<pageSetup orientation="landscape" fitToWidth="1" fitToHeight="0"/></worksheet>'])
    return "".join(xml)


def _xlsx(tabs):
    types = ['<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
             '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
             '<Default Extension="xml" ContentType="application/xml"/>']
    content = "application/vnd.openxmlformats-officedocument.spreadsheetml"
    relations = [f'<Relationships xmlns="{_PACKAGE}">',
                 f'<Relationship Id="styles" Type="{_DOCUMENT}/styles" Target="styles.xml"/>']
    data = {"_rels/.rels": f'<Relationships xmlns="{_PACKAGE}"><Relationship Id="rId1" '
                           f'Type="{_DOCUMENT}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
            "xl/styles.xml": _STYLES}
    book = [f'<workbook xmlns="{_MAIN}" xmlns:r="{_DOCUMENT}"><bookViews><workbookView/></bookViews><sheets>']
    for number, (name, sheet) in enumerate(tabs.items(), 1):
        filename = f"worksheets/sheet{number}.xml"
        data["xl/" + filename] = sheet
        book.append(f'<sheet name={quoteattr(name)} sheetId="{number}" r:id="rId{number}"/>')
        relations.append(f'<Relationship Id="rId{number}" Type="{_DOCUMENT}/worksheet" Target="{filename}"/>')
        types.append(f'<Override PartName="/xl/{filename}" ContentType="{content}.worksheet+xml"/>')
    types += [f'<Override PartName="/xl/workbook.xml" ContentType="{content}.sheet.main+xml"/>',
              f'<Override PartName="/xl/styles.xml" ContentType="{content}.styles+xml"/></Types>']
    data["[Content_Types].xml"] = "".join(types)
    data["xl/workbook.xml"] = "".join(book) + "</sheets></workbook>"
    data["xl/_rels/workbook.xml.rels"] = "".join(relations) + "</Relationships>"
    target = BytesIO()
    with ZipFile(target, "w") as archive:
        for name, body in data.items():
            # Fixed ZIP metadata allows idempotent, content-addressed reruns.
            ET.fromstring(body)
            archive.writestr(ZipInfo(name), body.encode(), compress_type=ZIP_DEFLATED)
    with ZipFile(target) as archive:
        require(archive.testzip() is None, "Ошибка проверки аналитической книги")
    return target.getvalue()


_KIND = {"baseline": "Исходная книга", "meeting": "Совещание", "correction": "Исправление",
         "external": "Внешняя редакция", "external_pending": "Ручные правки до принятия"}
_OUTCOME = {"APPLIED": "Внесено", "CONTEXT": "Контекст", "EXCEPTION": "Исключение",
            "CONSTRAINT": "Ограничение"}
_OP = {"ADD": "Добавление", "UPDATE": "Обновление", "DELETE": "Удаление"}
_EVIDENCE_COLUMNS = [("Цитата", 60), ("Абзац", 12), ("Таймкод", 27), ("Говорящий", 25),
                     ("Первичный файл", 47), ("Канонический текст", 46)]


def _proof(event):
    def stamp(value):
        return moment(value) if type(value) is int else (value or "—")

    evidence = event.get("evidence", [])
    result = [[] for _ in range(5)]
    for clue in evidence:
        person = clue.get("speaker") or "Не установлен"
        if clue.get("speaker_status") == "tentative":
            person += " (предположительно)"
        elif clue.get("speaker_status") == "reported":
            person += " (метка экспорта)"
        for values, part in zip(result, (clue["quote"], str(clue["paragraph"]),
                                stamp(clue.get("time_start")) + "–" + stamp(clue.get("time_end")),
                                person, clue.get("original"))):
            values.append(_value(part) or "—")
    return ["\n".join(items) for items in result] + [event.get("source")]


def _audio_paths(event):
    return "\n".join(dict.fromkeys(path for proof in event.get("audio_proofs", []) for path in proof["clips"]))


def _history_sheet(title, events, field=None):
    rows = []
    for event in events:
        if field and event["field"] != field:
            continue
        label = _KIND[event["kind"]]
        if event.get("preserved_manual"):
            label += " · в архиве, рабочая книга сохранена отдельно"
        if event.get("selected") is False:
            label = "Сохранённая, не принята"
        if event.get("match") == "unresolved":
            label += " · связь не доказана"
        action = _OP.get(event["op"], "Перемещение" if event.get("change") == "move" else None)
        scope = {"field": "Поле", "operation": "Операция целиком"}.get(event.get("evidence_scope"))
        rows.append([event["task_id"], event["title"], event["meeting_date"], label,
                     FIELDS.get(event["field"], "Строка"), event.get("before_date") or event["before"],
                     event.get("after_date") or event["after"], action, event["meeting_id"], event["row"],
                     *_proof(event), event.get("reason") or event.get("basis"), event.get("run"),
                     event.get("before_snapshot"), event.get("after_snapshot"),
                     event.get("case_id"), scope, event.get("correction_reason"),
                     event.get("critical_review"), _audio_paths(event), event.get("date_basis")])
    return _sheet(title, "Порядок соответствует архиву. Пустая дата означает отсутствие подтверждённой даты встречи. "
                  "Исходные значения и внешние редакции показаны отдельно.",
                  [("ID поручения", 27), ("Поручение", 48), ("Дата встречи", 16), ("Основание", 27),
                   ("Поле", 21), ("Было", 34), ("Стало", 34), ("Операция", 17), ("Встреча", 16),
                   ("Строка", 12), *_EVIDENCE_COLUMNS, ("Причина", 38), ("Запуск", 29),
                   ("Снимок до", 46), ("Снимок после", 46), ("Обработка", 16),
                   ("Цитаты к", 22), ("Причина исправления", 42), ("Сверка полей", 48),
                   ("Фрагменты сверки", 56), ("Основание даты", 43)], rows)


def _registry(history):
    rows = [[e["meeting_id"], e["meeting_date"], _KIND[e["kind"]], e["operations"],
             *(e["outcomes"].get(status, 0) for status in ("APPLIED", "CONTEXT", "EXCEPTION")),
             e["run"], e["corrects_run"], e["processed_at_utc"], "\n".join(e["originals"]), e["source"],
             e["decisions"], e["source_sha256"], e["case_id"], e["previous_run"], e["previous_source_sha256"],
             e["correction_reason"], e["previous_meeting_date"], e["date_basis"], e.get("source_map"),
             e.get("critical_review"), {True: "Есть", False: "Только текст"}.get(e.get("audio")),
             (e.get("external_basis") or {}).get("reason"),
             (e.get("preserved_manual") or {}).get("file")] for e in history.meetings]
    runs = _sheet("Реестр совещаний", "Одна строка на запуск. Исправление связано с исходным запуском. "
                  "Момент обработки указан в UTC.",
                  [("Встреча", 16), ("Дата встречи", 16), ("Тип", 21), ("Операций", 14),
                   ("Пунктов внесено", 15), ("Контекст", 14), ("Исключения", 16), ("Запуск", 30),
                   ("Исправляет", 30), ("Обработка UTC", 36), ("Исходные файлы", 47),
                   ("Канонический текст", 47), ("Решения", 47), ("SHA-256 текста", 68),
                   ("Обработка", 16), ("Предыдущий запуск проекта", 31), ("SHA-256 прежнего текста", 68),
                   ("Причина исправления", 44), ("Прежняя дата", 16), ("Основание даты", 42),
                   ("Карта абзацев", 46), ("Сверка полей", 46), ("Звук", 16),
                   ("Выбор внешней редакции", 42), ("Сохранено без замены книги", 55)], rows)
    rows = []
    for item in history.decisions:
        detail = item["detail"]
        extracted = item.get("extracted") or {}
        summary = detail.get("text") or detail.get("reason") or detail.get("title")
        if not summary:
            summary = "\n".join(f"{FIELDS.get(col, col)} — {_value(val)}"
                                for col, val in detail.get("values", {}).items())
        outcome = _OUTCOME.get(item["result"], item["result"])
        if item.get("preserved_manual") and item["result"] == "APPLIED":
            outcome = "В архиве, без замены книги"
        rows.append([item["meeting_id"], item["meeting_date"], item["item"],
                     outcome, item.get("task_id"), summary,
                     detail.get("recommendation"), *_proof(item), item["run"], item["case_id"],
                     extracted.get("title"), extracted.get("owner"), extracted.get("due_raw"),
                     "\n".join(extracted.get("conditions", [])), detail.get("risk"),
                     "\n".join(detail.get("linked_items", []))])
    decisions = _sheet("Решения и ограничения", "Один пункт извлечения может входить в общую операцию.",
                       [("Встреча", 16), ("Дата встречи", 16), ("Пункт", 14), ("Исход", 19),
                        ("ID поручения", 27), ("Содержание или основание", 52), ("Рекомендация", 41),
                        *_EVIDENCE_COLUMNS, ("Запуск", 30), ("Обработка", 16), ("Исходный пункт", 42),
                        ("Назначение", 30), ("Срок дословно", 26), ("Условия", 42),
                        ("Риск", 42), ("Связанные пункты", 22)], rows)
    return {"Совещания": runs, "Решения": decisions}


def _late_sheet(late, as_of, snapshot):
    rows = [[e["task_id"], e["title"], e["owner"], e["due"], e["days_overdue"], e["status"],
             e["comment"], e["row"], _KIND.get(e["basis_kind"]), *_proof(e), e.get("run"),
             e.get("case_id"), _audio_paths(e)] for e in late]
    return _sheet(f"Просроченные поручения на {as_of}",
                  f"Сроки из книги {snapshot or '—'} сопоставлены с указанной датой. "
                  "Формулы срока и статуса исключены. Просрочка сама по себе не доказывает невыполнение.",
                  [("ID поручения", 27), ("Поручение", 49), ("Ответственный", 32), ("Срок", 15),
                   ("Просрочка, дней", 16), ("Статус", 20), ("Комментарий", 50), ("Строка", 12),
                   ("Источник срока", 26), *_EVIDENCE_COLUMNS, ("Запуск", 30),
                   ("Обработка", 16), ("Фрагменты сверки", 56)], rows)


def _publish_reports(root, reports, as_of):
    # Never replace an unrelated or edited workbook. Keep a complete coherent
    # set together in a fresh version directory when a destination is occupied.
    digest = ph.sha256(b"".join(ph.sha256(x).encode() for x in reports.values()))[:12]
    attempt = 0
    while True:
        name = "Аналитика"
        if attempt:
            name += f"/Отчёты/{as_of} — {digest}" + (f" ({attempt})" if attempt > 1 else "")
        attempt += 1
        folder = local(root, name)
        paths = {local(root, name + "/" + key + ".xlsx"): data for key, data in reports.items()}
        if any(path.exists() and (not path.is_file() or path.read_bytes() != data)
               for path, data in paths.items()):
            continue
        folder.mkdir(parents=True, exist_ok=True)
        try:
            for path, content in paths.items():
                if not path.exists():
                    ph.atomic_write(path, content, create_only=True)
                require(path.read_bytes() == content, f"Не удалось подтвердить содержимое {path.name}")
        except FileExistsError:
            # A different writer populated a destination after the preflight.
            continue
        return [relative(root, p) for p in paths]


def analytics(root, as_of: str) -> list:
    """Produce five Russian XLSX views; comparison date must be explicit."""
    _iso(as_of)
    history = _history(root)
    require(history.meetings, "Для аналитики нужна хотя бы одна опубликованная встреча")
    _publication_notes(history)
    pending, book, ids = history.pending()
    events = _business(history.events + pending)
    snapshot = _snapshot(history, pending)
    late = _overdue(book, ids, as_of, events, snapshot)
    reports = {"Реестр совещаний": _xlsx(_registry(history))}
    for title, field in (("История поручений", None), ("История изменения сроков", "F"),
                         ("История изменения ответственных", "C")):
        reports[title] = _xlsx({"История": _history_sheet(title, events, field)})
    reports["Просроченные поручения"] = _xlsx({"Просрочки": _late_sheet(late, as_of, snapshot)})
    return _publish_reports(history.root, reports, as_of)
