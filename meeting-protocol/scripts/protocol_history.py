"""Apply evidence-backed decisions to the project's XLSX, retaining every version.

Only the existing single-sheet protocol profile is supported. Semantic decisions
are made by the agent; this tool validates evidence and applies the explicit delta.
No dependencies, network calls, model inference or date guessing.
"""

import argparse
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import errno
from io import BytesIO
import json
import os
from pathlib import Path, PureWindowsPath
import posixpath
import re
import shutil
import stat
import tempfile
import uuid
from xml.parsers import expat
from xml.sax.saxutils import escape
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None


NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
SHEET = "xl/worksheets/sheet1.xml"
WORKBOOK = "xl/workbook.xml"
COLUMNS = tuple("BCDEFGHIJK")
CURRENT_NAME = "Протокол Совещания.xlsx"
RUN_PATTERN = r"run-[0-9a-f]{20}"
HASH_PATTERN = r"[0-9a-f]{64}"
MEETING_PATTERN = r"M-[0-9]{6}"
CORRECTION_PATTERN = r"C-[0-9]{6}"
HISTORY_VERSION = 3
MANUAL_GUARD_HISTORY_VERSION = 4
SUPPORTED_HISTORY_VERSIONS = {2, HISTORY_VERSION, MANUAL_GUARD_HISTORY_VERSION}
TASK_MATCH_VERSION = 2
MANUAL_GUARD_VERSION = 1
REVISION_FIELDS = ("case_id", "previous_source_sha256", "correction_reason", "previous_meeting_date", "date_basis",
                   "event_identity", "source_logical_sha256", "task_match_version", "manual_guard_version")


def task_match_version(metadata):
    """Absence is the historic matcher, never the newest default."""
    if "task_match_version" not in metadata:
        return 1
    version = metadata["task_match_version"]
    if type(version) is not int or version != TASK_MATCH_VERSION:
        raise ValueError("Unsupported task_match_version")
    return version


def manual_guard_version(metadata):
    if "manual_guard_version" not in metadata:
        return 0
    version = metadata["manual_guard_version"]
    if type(version) is not int or version != MANUAL_GUARD_VERSION:
        raise ValueError("Unsupported manual_guard_version")
    return version


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _parse_json(data):
    """Keep the workbook handler standalone, including for the old output CLI."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result

    def invalid(value):
        raise ValueError(f"Invalid JSON number: {value}")

    return json.loads(data, object_pairs_hook=pairs, parse_constant=invalid)


def _rich_text(node):
    """Excel text runs, excluding phonetic annotations and formatting whitespace."""
    if node is None:
        return ""
    return "".join(t.text or "" for t in node.findall("m:t", NS) + node.findall("m:r/m:t", NS))


def _column_order(col):
    result = 0
    for char in col:
        result = result * 26 + ord(char) - 64
    return result


def _part(archive, name):
    data = archive.read(name)
    if b"<!DOCTYPE" in data:
        raise ValueError(f"Unsupported DTD in XLSX part: {name}")
    return ET.fromstring(data)


def read_rows(data):
    with ZipFile(BytesIO(data)) as archive:
        strings = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = [_rich_text(x) for x in _part(archive, "xl/sharedStrings.xml").findall("m:si", NS)]
        result = {}
        sheet = _part(archive, SHEET)
        if len(sheet.findall("m:sheetData", NS)) != 1:
            raise ValueError("Invalid worksheet data")
        previous_row = 0
        for row in sheet.findall("m:sheetData/m:row", NS):
            number = int(row.get("r", "0"))
            if not previous_row < number <= 1048576:
                raise ValueError("Duplicate or unordered XLSX row")
            previous_row = number
            cells = {}
            previous_column = 0
            for cell in row.findall("m:c", NS):
                reference = re.fullmatch(r"([A-Z]{1,3})(\d+)", cell.get("r", ""))
                if not reference or int(reference[2]) != number:
                    raise ValueError("XLSX cell does not belong to its row")
                col = reference[1]
                if not previous_column < _column_order(col) <= 16384:
                    raise ValueError("Duplicate or unordered XLSX cell")
                previous_column = _column_order(col)
                val = cell.find("m:v", NS)
                if cell.get("t") == "inlineStr":
                    text = _rich_text(cell.find("m:is", NS))
                elif val is not None and val.text is not None:
                    text = val.text
                    if cell.get("t") == "s":
                        index = int(text)
                        if not 0 <= index < len(strings):
                            raise ValueError("Invalid shared string index")
                        text = strings[index]
                else:
                    text = ""
                if text:
                    cells[col] = text
            result[number] = cells
        return result


def validate_workbook_profile(data):
    """Check structure, never the pilot's task count, IDs or content."""
    try:
        with ZipFile(BytesIO(data)) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)) or archive.testzip() is not None:
                raise ValueError("Workbook profile: duplicated or corrupt XLSX parts")
            book = _part(archive, WORKBOOK)
            properties = book.find('m:workbookPr', NS)
            if properties is not None and properties.get('date1904') in {'1', 'true'}:
                raise ValueError('Workbook profile requires the 1900 Excel date system')
            sheets = book.findall('m:sheets/m:sheet', NS)
            selected = [s for s in sheets if s.get('name') == 'Планерка']
            if len(selected) != 1:
                raise ValueError('Workbook profile requires one sheet named Планерка')
            relation_id = selected[0].get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
            relations = _part(archive, 'xl/_rels/workbook.xml.rels')
            matches = [r for r in relations if r.get('Id') == relation_id and
                       r.get('Type', '').endswith('/worksheet') and r.get('TargetMode') != 'External']
            target = matches[0].get('Target', '') if len(matches) == 1 else ''
            part = posixpath.normpath(target.lstrip('/') if target.startswith('/') else posixpath.join('xl', target))
            if part != SHEET:
                raise ValueError('Workbook profile has an unsupported worksheet mapping')
        rows = read_rows(data)
        stems = dict(zip(COLUMNS, ['№', 'ответствен', 'поручен', 'дата', 'срок',
                                  'прогноз', 'остаток', 'статус', 'комментар', 'планерк']))
        for column, stem in stems.items():
            header = ' '.join(rows.get(7, {}).get(column, '').casefold().split())
            if stem not in header:
                raise ValueError(f'Workbook profile has incompatible header {column}7')
        return {'profile': '1', 'sheet': 'Планерка', 'header_row': 7,
                'tasks': sum(1 for n, cells in rows.items() if n >= 9 and cells.get('D')),
                'workbook_sha256': sha256(data)}
    except (BadZipFile, KeyError, ET.ParseError) as error:
        raise ValueError('Workbook profile is missing required XLSX parts') from error


def cell_xml(col, row, value, style=None):
    attr = f' r="{col}{row}"' + (f' s="{style}"' if style is not None else "")
    if value is None or value == "":
        return f"<c{attr}/>"
    if isinstance(value, (float, int)) and not isinstance(value, bool):
        if not (-1e100 < value < 1e100):
            raise ValueError("Invalid numeric cell")
        return f"<c{attr}><v>{value}</v></c>"
    if not isinstance(value, str) or len(value) > 32767:
        raise ValueError("Cells must be strings or finite numbers up to Excel's size limit")
    if any(ord(c) < 32 and c not in "\t\r\n" for c in value):
        raise ValueError("Illegal XML control character in cell")
    escaped = escape(value).replace("\r", "&#13;")
    return f'<c{attr} t="inlineStr"><is><t xml:space="preserve">{escaped}</t></is></c>'


class _Span:
    """Offsets in the original UTF-8 XML, including the opening and closing tags."""

    def __init__(self, data, name, attrs, offset):
        self.name = name
        self.attrs = attrs
        self.start = offset
        self.open_end = re.compile(rb"""(?:[^>'"]+|'[^']*'|"[^"]*")*>""").match(data, offset).end()
        self.closed = data[self.open_end - 2:self.open_end] == b"/>"
        self.children = []

    def all(self, name):
        return [c for c in self.children if c.name == name]

    def first(self, name):
        return next((c for c in self.children if c.name == name), None)

    def set_attrs(self, data, **values):
        # Only known numeric attributes and A1 ranges are supplied here.
        tag = data[self.start:self.open_end]
        for name, value in values.items():
            value = str(value).encode("ascii")
            key = name.encode("ascii")
            if name in self.attrs:
                pattern = rb'(\s' + key + rb'\s*=\s*)(["' + b"'" + rb'])(.*?)\2'
                tag, changed = re.subn(pattern, lambda m: m[1] + b'"' + value + b'"', tag, count=1, flags=re.S)
                if not changed:
                    raise ValueError(f"Cannot safely edit XML attribute {name}")
            else:
                end = -2 if self.closed else -1
                tag = tag[:end] + b" " + key + b'="' + value + b'"' + tag[end:]
        return self.start, self.open_end, tag


def _spans(data):
    """Parse offsets instead of serializing XML: preserve prefixes, extensions and formatting."""
    if b"<!DOCTYPE" in data or b"\0" in data:
        raise ValueError("Unsupported worksheet XML encoding or DTD")
    data.decode("utf-8")
    parser = expat.ParserCreate()
    stack = []
    root = None

    def begin(name, attrs):
        nonlocal root
        span = _Span(data, name, attrs, parser.CurrentByteIndex)
        if stack:
            stack[-1].children.append(span)
        else:
            root = span
        stack.append(span)

    def finish(name):
        span = stack.pop()
        span.close_start = parser.CurrentByteIndex
        span.end = span.open_end if span.closed else data.index(b">", span.close_start) + 1

    parser.StartElementHandler, parser.EndElementHandler = begin, finish
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        raise ValueError("Unsupported worksheet XML") from exc
    return root


def _patch(data, edits):
    parts = []
    cursor = 0
    for start, end, value in sorted(edits, key=lambda x: (x[0], x[1])):
        if start < cursor or end < start:
            raise ValueError("Overlapping edits in worksheet")
        parts += [data[cursor:start], value]
        cursor = end
    return b"".join(parts + [data[cursor:]])


def _cells(row):
    cells = {}
    for c in row.all("c"):
        col = re.sub(r"\d+$", "", c.attrs.get("r", ""))
        if not col or col in cells:
            raise ValueError("Invalid row cells")
        cells[col] = c
    return cells


def _days_formula(number):
    return f'IF(OR(F{number}="",NOT(ISNUMBER(F{number}))),"",IF(I{number}="Выполнено","ок",F{number}-$J$1))'


def patch_row(raw, number, values, styles, *, adding=False):
    data = (raw or f'<row r="{number}"></row>').encode("utf-8")
    row = _spans(data)
    if row.name != "row" or row.attrs.get("r") != str(number):
        raise ValueError("Unexpected row while editing workbook")
    if row.closed:
        data = data[:row.open_end-2] + b"></row>"
        row = _spans(data)
    cells = _cells(row)
    edits = [row.set_attrs(data, ht=90, customHeight=1)] if adding else []
    tail = next((node.start for node in row.children if node.name != "c"), row.close_start)
    for col in sorted(values, key=_column_order):
        if col not in COLUMNS:
            raise ValueError(f"Unsupported column: {col}")
        cell = cells.get(col)
        if cell is not None:
            if cell.first("f") is not None:
                raise ValueError(f"Refusing to overwrite formula {col}{number}")
            if set(cell.attrs) - {"r", "s", "t"} or any(child.name not in {"is", "v"} for child in cell.children):
                raise ValueError(f"Unsupported cell metadata at {col}{number}")
            start, end = cell.start, cell.end
            # A missing explicit style on an existing task is itself significant.
            style = cell.attrs.get("s", styles.get(col) if adding else None)
        else:
            start = end = next((c.start for key, c in cells.items() if _column_order(key) > _column_order(col)), tail)
            style = styles.get(col)
        if style is not None and not re.fullmatch(r"\d+", style):
            raise ValueError("Invalid cell style")
        if adding and col == "H":
            attr = f' s="{style}"' if style is not None else ""
            content = f'<c r="H{number}"{attr}><f>{escape(_days_formula(number))}</f></c>'
        else:
            content = cell_xml(col, number, values[col], style)
        edits.append((start, end, content.encode()))
    return _patch(data, edits).decode("utf-8")


def _extend_status(sqref, previous, last):
    """Extend only a status list touching the last task. Leave intentional gaps intact."""
    areas = []
    for token in sqref.split():
        limits = re.fullmatch(r"\$?I\$?(\d+)(?::\$?I\$?(\d+))?", token)
        if not limits:
            return sqref
        areas.append((int(limits[1]), int(limits[2] or limits[1])))
    def covered(number):
        return any(a <= number <= b for a, b in areas)
    if not covered(previous):
        return sqref
    number = previous + 1
    while number <= last:
        if covered(number):
            number += 1
            continue
        start = number
        while number < last and not covered(number + 1):
            number += 1
        sqref += f" I{start}" + (f":I{number}" if number > start else "")
        number += 1
    return sqref


def _sheet_ranges(xml, sheet, previous, last):
    if last <= previous:
        return []
    edits = []
    for name in ("dimension", "autoFilter"):
        span = sheet.first(name)
        if span is None:
            continue
        ref = span.attrs.get("ref", "")
        pattern = r"([A-Z]+\d+:[A-Z]+)(\d+)" if name == "dimension" else r"(B[78]:[JK])(\d+)"
        limits = re.fullmatch(pattern, ref)
        if limits and int(limits[2]) < last:
            edits.append(span.set_attrs(xml, ref=limits[1] + str(last)))
    validations = sheet.first("dataValidations")
    if validations:
        for span in validations.all("dataValidation"):
            if span.attrs.get("type") == "list":
                ref = span.attrs.get("sqref", "")
                extended = _extend_status(ref, previous, last)
                if extended != ref:
                    edits.append(span.set_attrs(xml, sqref=extended))
    return edits


def _recalc_book(xml, previous, last):
    workbook = _spans(xml)
    if workbook.name != "workbook":
        raise ValueError("Unsupported workbook XML profile")
    edits = []
    names = workbook.first("definedNames")
    if last > previous and names:
        for span in names.all("definedName"):
            if span.attrs.get("name") != "_xlnm._FilterDatabase":
                continue
            text = xml[span.open_end:span.close_start].decode()
            ref = re.fullmatch(r"('Планерка'|Планерка)!\$B\$[78]:\$[JK]\$(\d+)", text)
            if ref and int(ref[2]) < last:
                edits.append((span.close_start-len(ref[2]), span.close_start, str(last).encode()))
    calc = workbook.first("calcPr")
    if calc:
        edits.append(calc.set_attrs(xml, fullCalcOnLoad=1, forceFullCalc=1))
    else:
        following = {"oleSize", "customWorkbookViews", "pivotCaches", "smartTagPr", "smartTagTypes",
                     "webPublishing", "fileRecoveryPr", "webPublishObjects", "extLst"}
        position = next((node.start for node in workbook.children if node.name in following), workbook.close_start)
        edits.append((position, position, b'<calcPr fullCalcOnLoad="1" forceFullCalc="1"/>'))
    return _patch(xml, edits)


def _check_merges(sheet, number, values):
    merges = sheet.first("mergeCells")
    if not merges:
        return
    for merge in merges.all("mergeCell"):
        ref = merge.attrs["ref"].replace("$", "")
        area = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", ref)
        if not area:
            raise ValueError(f"Unrecognized merged range {ref}")
        if int(area[2]) <= number <= int(area[4]) and any(
                _column_order(area[1]) <= _column_order(col) <= _column_order(area[3]) for col in values):
            raise ValueError(f"Refusing to edit merged cells {ref}")


def _task_end(rows):
    return max((n for n, row in rows.items()
                if n >= 9 and (row.get("D") or row.get("B", "").startswith("MP-"))), default=8)


def _identifiers(rows):
    ids = set()
    for n, row in rows.items():
        value = row.get("B", "")
        if n >= 9 and value.startswith("MP-"):
            key = value.removeprefix("MP-deleted-")
            if value in ids or key in ids:
                raise ValueError(f"Duplicated permanent task ID at row {n}")
            ids.update([value, key])
    return ids


def edit_workbook(data, operations):
    rows = read_rows(data)
    if not operations:
        return data, []
    with ZipFile(BytesIO(data)) as archive:
        if any(name.lower().startswith("_xmlsignatures/") for name in archive.namelist()):
            raise ValueError("Refusing to invalidate a signed workbook")
        xml = archive.read(SHEET)
        sheet = _spans(xml)
        body = sheet.first("sheetData")
        if sheet.name != "worksheet" or body is None:
            raise ValueError("Unsupported worksheet XML profile")
        protection = sheet.first("sheetProtection")
        if protection and protection.attrs.get("sheet") in {"1", "true"}:
            raise ValueError("Cannot modify a protected worksheet")
        raw_rows = {int(r.attrs["r"]): r for r in body.all("row")}
        if list(raw_rows) != list(rows):
            raise ValueError("Unsupported worksheet row serialization")
        previous = last = _task_end(rows)
        template = _cells(raw_rows[last]) if last in raw_rows else {}
        styles = {col: c.attrs.get("s") for col, c in template.items()}
        task_ids = _identifiers(rows)
        log, edits, changed = [], [], set()
        for operation in operations:
            kind, key = operation["op"], operation["task_id"]
            if kind not in {"ADD", "UPDATE", "DELETE"}:
                raise ValueError("Unsupported operation")
            adding = kind == "ADD"
            number = last + 1 if adding else operation["row"]
            if number in changed:
                raise ValueError("Multiple operations target one row")
            changed.add(number)
            row = raw_rows.get(number)
            raw = xml[row.start:row.end].decode() if row else ""
            cells = _cells(row) if row else {}
            before = dict(rows.get(number, {}))
            if adding:
                if key in task_ids or any(v.get("B") == key for v in rows.values()):
                    raise ValueError("Task ID already exists")
                if before or any(c.first("f") for c in cells.values()):
                    raise ValueError(f"Row {number} contains existing data; explicit layout migration required")
                if number > 700:
                    raise ValueError("Protocol capacity exceeded; extend formulas deliberately")
                last = number
                values = {c: "" for c in COLUMNS}
                values.update(operation["values"])
                values["B"] = key
                task_ids.add(key)
            else:
                if number < 9 or not before.get("D"):
                    raise ValueError(f"No task at row {number}")
                identity = before.get("B", "")
                if (identity.startswith("MP-") or key in task_ids or key.startswith("MP-")) and identity != key:
                    raise ValueError(f"Task ID does not match row {number}")
                values = dict(operation.get("values", {}))
                if kind == "DELETE":
                    values = {c: "" for c in COLUMNS if c in cells}
                    # Keep shared formula groups intact. Excel recalculates H after F is cleared.
                    if "H" in cells and cells["H"].first("f"):
                        values.pop("H", None)
                    values["B"] = "MP-deleted-" + key
                if operation.get("append_comment"):
                    values["J"] = "\n".join(filter(None, [before.get("J", ""), operation["append_comment"]]))
            _check_merges(sheet, number, values)
            patched = patch_row(raw, number, values, styles, adding=adding).encode()
            if row:
                edits.append((row.start, row.end, patched))
            else:
                position = next((r.start for n, r in raw_rows.items() if n > number), body.close_start)
                edits.append((position, position, patched))
            after = dict(before)
            for col, value in values.items():
                if value is None or value == "":
                    after.pop(col, None)
                else:
                    after[col] = str(value)
            log.append({**operation, "row": number, "before": before, "after": after})
        edits.extend(_sheet_ranges(xml, sheet, previous, last))
        parts = {SHEET: _patch(xml, edits), WORKBOOK: _recalc_book(archive.read(WORKBOOK), previous, last)}
        buffer = BytesIO()
        with ZipFile(buffer, "w") as dest:
            dest.comment = archive.comment
            for info in archive.infolist():
                dest.writestr(info, parts[info.filename] if info.filename in parts else archive.read(info))
        result = buffer.getvalue()
    verify_workbook_delta(data, result, log)
    return result, log


def verify_workbook_delta(before, after, log):
    """Check all visible values and raw unchanged XML sections after ZIP readback."""
    old_rows, new_rows = read_rows(before), read_rows(after)
    changed = {record["row"]: record for record in log}
    if len(changed) != len(log):
        raise ValueError("Multiple records for the same row")
    expected = dict(old_rows)
    previous = last = _task_end(old_rows)
    for record in log:
        number = record["row"]
        if record["op"] == "ADD":
            last += 1
            if number != last or record["after"].get("B") != record["task_id"]:
                raise ValueError("Unexpected ADD position or task ID")
        if old_rows.get(number, {}) != record["before"]:
            raise ValueError("Logged previous values differ from the workbook")
        expected[number] = record["after"]
    if expected != new_rows:
        raise ValueError("Workbook values do not match the recorded changes")
    _identifiers(new_rows)
    with ZipFile(BytesIO(before)) as old, ZipFile(BytesIO(after)) as new:
        if (old.namelist() != new.namelist() or old.comment != new.comment or new.testzip() is not None
                or len(new.namelist()) != len(set(new.namelist()))):
            raise ValueError("XLSX package has changed or is damaged")
        for part in old.namelist():
            if part not in {SHEET, WORKBOOK} and old.read(part) != new.read(part):
                raise ValueError(f"Unrelated workbook part changed: {part}")
        book = old.read(WORKBOOK)
        if new.read(WORKBOOK) != (_recalc_book(book, previous, last) if log else book):
            raise ValueError("Unexpected changes in workbook metadata")
        a, b = old.read(SHEET), new.read(SHEET)
        x, y = _spans(a), _spans(b)
        left, right = x.first("sheetData"), y.first("sheetData")
        if left is None or right is None:
            raise ValueError("Unsupported worksheet XML profile")
        # Remove only the row payload, then compare every byte of the remaining worksheet.
        outside = _sheet_ranges(a, x, previous, last) + [(left.open_end, left.close_start, b"")]
        if _patch(a, outside) != b[:right.open_end] + b[right.close_start:]:
            raise ValueError("Unexpected worksheet layout or range changes")
        original = {int(row.attrs["r"]): row for row in left.all("row")}
        template = _cells(original[previous]) if previous in original else {}
        formulas = 0
        for row in right.all("row"):
            number = int(row.attrs["r"])
            base = original.get(number)
            cells = _cells(row)
            formulas += sum(c.first("f") is not None for c in cells.values())
            if number not in changed:
                if base is None or a[base.start:base.end] != b[row.start:row.end]:
                    raise ValueError(f"Unexpected change in row {number}")
                continue
            record = changed[number]
            adding = record["op"] == "ADD"
            attrs = base.attrs.copy() if base else {"r": str(number)}
            if adding:
                attrs.update(ht="90", customHeight="1")
                formula = cells.get("H") and cells["H"].first("f")
                if not formula or b[formula.open_end:formula.close_start].decode() != escape(_days_formula(number)):
                    raise ValueError(f"Incorrect days formula in H{number}")
            if row.attrs != attrs:
                raise ValueError(f"Unexpected row formatting at {number}")
            old_cells = _cells(base) if base else {}
            allowed = set(record.get("values", {})) if record["op"] == "UPDATE" else set(COLUMNS)
            if record.get("append_comment"):
                allowed.add("J")
            if set(cells) - set(old_cells) - allowed:
                raise ValueError(f"Unexpected new cell in row {number}")
            for col in set(old_cells) | set(cells):
                old_cell, new_cell = old_cells.get(col), cells.get(col)
                if new_cell is None:
                    raise ValueError(f"Cell lost: {col}{number}")
                if col not in allowed or (old_cell and old_cell.first("f")):
                    if not old_cell or a[old_cell.start:old_cell.end] != b[new_cell.start:new_cell.end]:
                        raise ValueError(f"Unexpected change at {col}{number}")
                elif col != "H" and new_cell.first("f"):
                    raise ValueError(f"Unexpected formula at {col}{number}")
                style = old_cell and old_cell.attrs.get("s")
                if style is None and (adding or not old_cell) and col in template and col in allowed:
                    style = template[col].attrs.get("s")
                if style != new_cell.attrs.get("s"):
                    raise ValueError(f"Cell style changed: {col}{number}")
    return {"changed_rows": sorted(changed), "rows": len(new_rows), "formulas": formulas,
            "before_sha256": sha256(before), "after_sha256": sha256(after)}


def _evidence(plan, *, project=False):
    sections = ("operations", "exceptions", "context", "constraints")
    for section in sections + (("items",) if project else ()):
        for item in plan.get(section, []):
            if not isinstance(item, dict):
                continue  # Older exports can contain plain text notes.
            entries = item.get("evidence", [])
            if not isinstance(entries, list) or (section == "operations" and not entries):
                raise ValueError("Every operation requires evidence")
            yield from entries


def _filled(value):
    return isinstance(value, str) and bool(value.strip())


def logical_source_sha256(source):
    """Only line endings differ; preserve the exact archival source digest."""
    return sha256(source.replace(b"\r\n", b"\n").replace(b"\r", b"\n"))


def _same_text(plan, prior, prior_path):
    if plan["source_sha256"] == prior["source_sha256"]:
        return True
    logical = plan.get("source_logical_sha256")
    if logical is None:
        return False  # Exact historical behavior for old plans and archives.
    return logical == (prior.get("source_logical_sha256") or logical_source_sha256((prior_path / "source.txt").read_bytes()))


def _event_identity(plan):
    identity = plan.get("event_identity")
    if identity is None:
        return None
    if (not isinstance(identity, dict) or set(identity) != {"meeting_id", "set_sha256", "raw_sha256",
            "date", "date_basis", "separate_event_basis", "separate_from"} or identity.get("meeting_id") != plan.get("meeting_id")
            or not isinstance(identity.get("meeting_id"), str) or not re.fullmatch(MEETING_PATTERN, identity["meeting_id"])
            or not isinstance(identity.get("set_sha256"), str) or not re.fullmatch(HASH_PATTERN, identity["set_sha256"])
            or not isinstance(identity.get("raw_sha256"), list) or not identity["raw_sha256"]
            or any(not isinstance(h, str) or not re.fullmatch(HASH_PATTERN, h) for h in identity["raw_sha256"])
            or len(set(identity["raw_sha256"])) != len(identity["raw_sha256"])
            or not isinstance(identity.get("separate_from"), list)
            or any(not isinstance(m, str) or not re.fullmatch(MEETING_PATTERN, m) or m >= identity["meeting_id"]
                   for m in identity["separate_from"])
            or len(set(identity["separate_from"])) != len(identity["separate_from"])):
        raise ValueError("Invalid event identity")
    if identity["date"] is not None:
        if not isinstance(identity["date"], str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", identity["date"]) or not _filled(identity["date_basis"]):
            raise ValueError("Event identity date requires explicit basis")
        date.fromisoformat(identity["date"])
    if bool(identity["separate_from"]) != (identity["separate_event_basis"] is not None) or (
            identity["separate_from"] and (not _filled(identity["separate_event_basis"]) or identity["date"] is None)):
        raise ValueError("Separate event requires explicit confirmation and date")
    return identity


def _separate_events(left, right):
    a, b = _event_identity(left), _event_identity(right)
    if a is None or b is None:
        return False
    later = max((a, b), key=lambda x: x["meeting_id"])
    return (a["meeting_id"] != b["meeting_id"] and a["date"] is not None and b["date"] is not None
            and a["date"] != b["date"] and left.get("meeting_date") and right.get("meeting_date")
            and left["meeting_date"] != right["meeting_date"] and a["set_sha256"] != b["set_sha256"]
            and not set(a["raw_sha256"]) & set(b["raw_sha256"])
            and min(a["meeting_id"], b["meeting_id"]) in later["separate_from"])


def _managed_identity(root, transcript, plan, runs=()):
    """Caller-supplied identity metadata grants no exception to duplicate checking."""
    import project_flow as flow
    from mp_io import META, MEETINGS, INPUT, TEXT, load, local
    identity = _event_identity(plan)
    key = plan.get("case_id") or plan["meeting_id"]
    location = MEETINGS if key.startswith("M-") else META + "/corrections"
    candidate = local(root, location + "/" + key)
    original = local(root, MEETINGS + "/" + plan["meeting_id"])
    def pinned(case):
        return (case / INPUT / "event-identity.json").exists() or (
            (case / "manifest.json").is_file() and "event_identity" in load(case / "manifest.json"))
    if not identity and "event_identity" not in plan and not pinned(candidate) and not pinned(original):
        return  # Pre-migration archives and unmanaged API calls.
    if not identity or not plan.get("case_id"):
        raise ValueError("Event identity requires a managed processing case and metadata")
    case = flow.meeting_path(root, plan["case_id"])
    info = flow.ensure_inputs(root, case)
    if (flow.event_identity(root, case, info) != identity or
            info["meeting_id"] != plan["meeting_id"] or info["meeting_date"] != plan.get("meeting_date")
            or info["source_sha256"] != plan["source_sha256"]
            or plan.get("source_logical_sha256") != logical_source_sha256(transcript.read_bytes()) or transcript.resolve() != (case / TEXT / "transcript.txt").resolve()):
        raise ValueError("Event identity differs from verified managed source snapshots")
    for prior_path, prior in runs:
        if not _same_text(plan, prior, prior_path) or prior.get("meeting_id") == plan["meeting_id"]:
            continue
        if not _separate_events(plan, prior):
            raise ValueError("This transcript belongs to a different meeting")
        original = flow.meeting_path(root, prior["meeting_id"])
        verified = flow.ensure_inputs(root, original)
        if flow.event_identity(root, original, verified) != prior.get("event_identity"):
            raise ValueError("Prior event identity differs from verified managed source snapshots")


def _revision_metadata(plan, project):
    task_match_version(plan)
    guard = manual_guard_version(plan)
    if guard and (not project or not plan.get("case_id") or task_match_version(plan) != TASK_MATCH_VERSION):
        raise ValueError("Manual guard requires a managed project case and pinned matcher")
    if project and (("event_identity" in plan) != ("source_logical_sha256" in plan)):
        raise ValueError("Managed event identity and logical text digest must be present together")
    if project and "event_identity" in plan:
        if not _event_identity(plan) or not plan.get("case_id"):
            raise ValueError("Managed event identity requires a case ID")
        if not isinstance(plan.get("source_logical_sha256"), str) or not re.fullmatch(HASH_PATTERN, plan["source_logical_sha256"]):
            raise ValueError("Managed event requires logical text digest")

    correction = plan.get("corrects_run")
    case = plan.get("case_id")
    correction_case = project and isinstance(case, str) and re.fullmatch(CORRECTION_PATTERN, case)
    if correction is not None and (not isinstance(correction, str) or not re.fullmatch(RUN_PATTERN, correction)):
        raise ValueError("Invalid correction run ID")
    if not correction and (any(key in plan for key in ("previous_source_sha256", "previous_meeting_date"))
                           or ("correction_reason" in plan and not correction_case)):
        raise ValueError("Correction metadata requires corrects_run")
    if "correction_reason" in plan and not _filled(plan["correction_reason"]):
        raise ValueError("Correction reason must be nonempty")
    if "previous_source_sha256" in plan and (
            not project or not isinstance(plan["previous_source_sha256"], str)
            or not re.fullmatch(HASH_PATTERN, plan["previous_source_sha256"])
            or not _filled(plan.get("correction_reason"))):
        raise ValueError("A transcript revision requires project mode, a previous source hash and a reason")
    if "previous_meeting_date" in plan:
        old_date = plan["previous_meeting_date"]
        if old_date is not None:
            if not isinstance(old_date, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", old_date):
                raise ValueError("Previous meeting date must be an ISO date or null")
            date.fromisoformat(old_date)
        if old_date != plan.get("meeting_date") and (
                "previous_source_sha256" not in plan or not _filled(plan.get("date_basis"))):
            raise ValueError("A meeting date correction requires the previous source hash and explicit date evidence")
    if project:
        meeting = plan.get("meeting_id")
        if not isinstance(meeting, str) or not re.fullmatch(MEETING_PATTERN, meeting):
            raise ValueError("Project decisions require meeting_id M-NNNNNN")
        if "case_id" in plan:
            # A transcript can have been revised before its first publication to Excel.
            if not correction_case and (correction or case != meeting):
                raise ValueError("Case ID does not match the meeting or correction")
            if correction_case and not _filled(plan.get("correction_reason")):
                raise ValueError("A project correction requires an explicit reason")
    external = plan.get("external_basis")
    if external is not None:
        if (not isinstance(external, dict) or not isinstance(external.get("previous_output_sha256"), str)
                or not re.fullmatch(HASH_PATTERN, external["previous_output_sha256"])
                or not _filled(external.get("reason"))):
            raise ValueError("Invalid external basis")
        if correction and not project:
            raise ValueError("An external basis cannot be combined with a correction in legacy mode")


def _field_evidence(op):
    """Field references must be exact copies of verified operation-level citations."""
    fields = op["field_evidence"]
    expected = {"DELETE"} if op["op"] == "DELETE" else set(op.get("values", {})) - {"K"}
    if op["op"] == "UPDATE" and not expected:
        expected = {"K"}
    if not isinstance(fields, dict) or set(fields) != expected:
        raise ValueError("Evidence must cover the exact business fields of the operation")
    operation = {canonical(e) for e in op.get("evidence", [])}
    covered = set()
    for refs in fields.values():
        if not isinstance(refs, list) or not refs or any(canonical(e) not in operation for e in refs):
            raise ValueError("Unverified field citation")
        covered.update(canonical(e) for e in refs)
    if covered != operation:
        raise ValueError("An operation citation is missing from its field references")


def validate_plan(plan, source, *, project=False):
    if not isinstance(plan, dict) or plan.get("source_sha256") != sha256(source):
        raise ValueError("Transcript hash changed")
    if project and "source_logical_sha256" in plan and plan["source_logical_sha256"] != logical_source_sha256(source):
        raise ValueError("Logical transcript hash changed")
    if not isinstance(plan.get("operations"), list) or not re.fullmatch(HASH_PATTERN, str(plan.get("workbook_sha256"))):
        raise ValueError("A valid workbook hash and list of operations are required")
    if plan.get("protocol_contract") is not None:
        try:
            validate_contract(plan)
        except (KeyError, TypeError, AttributeError) as error:
            raise ValueError("Invalid protocol contract data") from error
    _revision_metadata(plan, project)
    if manual_guard_version(plan):
        conflicts = plan.get("manual_conflicts")
        if not isinstance(conflicts, list) or any(not isinstance(c, dict) for c in conflicts):
            raise ValueError("Manual guard requires a conflicts list")
    elif "manual_conflicts" in plan:
        raise ValueError("Manual conflicts require manual_guard_version")
    review = plan.get("verification", {})
    if project and (not isinstance(review, dict) or ("field_evidence" in review and (
            type(review["field_evidence"]) is not int or review["field_evidence"] != 1
            or not plan.get("case_id") or not all(isinstance(review.get(key), str)
                and re.fullmatch(HASH_PATTERN, review[key]) for key in ("critical", "source_map"))))):
        raise ValueError("Invalid review metadata")
    # Compare logical text across LF/CRLF exports; hash and archive original bytes.
    text = source.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = [p for p in text.split("\n\n") if p.strip()]
    ids, targets = set(), set()
    if plan.get("meeting_id") is not None and (not isinstance(plan["meeting_id"], str)
                                               or not plan["meeting_id"].strip()):
        raise ValueError("Invalid meeting ID")
    for op in plan["operations"]:
        if not isinstance(op, dict) or op.get("op") not in {"ADD", "UPDATE", "DELETE"}:
            raise ValueError("Unsupported operation")
        if not isinstance(op.get("task_id"), str) or not op["task_id"].strip() or "\n" in op["task_id"]:
            raise ValueError("Task ID required")
        if op["task_id"] in ids:
            raise ValueError("Duplicate task ID in decisions")
        ids.add(op["task_id"])
        if op["op"] != "ADD":
            if type(op.get("row")) is not int or op["row"] < 9:
                raise ValueError("Expected a valid task row")
            if op["row"] in targets:
                raise ValueError("Merge updates to the same row before applying")
            targets.add(op["row"])
        if op["op"] == "ADD" and not op.get("values", {}).get("D"):
            raise ValueError("New task requires a title")
        if op["op"] == "DELETE" and (not isinstance(op.get("reason"), str) or not op["reason"].strip()):
            raise ValueError("Deletion requires an explicit reason")
        if project:
            if set(op) & {"before", "after"} or (op["op"] == "ADD" and op.get("row") is not None):
                raise ValueError("Only the workbook handler may assign snapshots and new row numbers")
            if "field_evidence" in op:
                _field_evidence(op)
            elif review.get("field_evidence"):
                raise ValueError("Reviewed operations require field-level evidence")
    for e in _evidence(plan, project=project):
        n = e.get("paragraph") if isinstance(e, dict) else None
        if (type(n) is not int or not 1 <= n <= len(paragraphs) or not isinstance(e.get("quote"), str)
                or not e["quote"].strip() or e["quote"] not in paragraphs[n - 1]):
            raise ValueError("Evidence quote is not present in its source paragraph")
        if project and "original_sha256" in e and (
                not _filled(e.get("original")) or not isinstance(e["original_sha256"], str)
                or not re.fullmatch(HASH_PATTERN, e["original_sha256"])):
            raise ValueError("Invalid original source reference")


def validate_contract(plan):
    """Validate the fixed user-facing format; legacy archived plans stay replayable."""
    if plan["protocol_contract"] != "1":
        raise ValueError("Unsupported protocol contract version")
    required = {"protocol_contract", "workbook_sha256", "source_sha256", "meeting_date",
                "operations", "dispositions", "exceptions", "context", "constraints"}
    if not required.issubset(plan):
        raise ValueError("Protocol contract requires all root fields explicitly")
    meeting = plan.get("meeting_date")
    if meeting is not None and (not isinstance(meeting, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", meeting)):
        raise ValueError("Meeting date must be ISO date or null")
    label = date.fromisoformat(meeting).strftime("%d.%m.%Y") if meeting else "Дата не установлена"
    prefixes = ["Срок:", "Условия:", "Контроль:", "Связь:"]
    applied = {}
    for op in plan["operations"]:
        values = op.get("values", {})
        if not isinstance(values, dict) or set(values) - set("CDEFGIJK") or "append_comment" in op:
            raise ValueError("Contract v1 forbids B/H edits and unstructured comment append")
        if op["op"] == "DELETE" and values:
            raise ValueError("DELETE cannot include replacement values")
        if op["op"] == "ADD" and not {"C", "D", "I", "K"}.issubset(values):
            raise ValueError("Contract v1 ADD requires C, D, I, K")
        if op["op"] == "ADD":
            pattern = "MP-" + re.escape(plan["source_sha256"][:12]) + r"-[0-9]{3}"
            if not re.fullmatch(pattern, op["task_id"]) or op["task_id"].endswith("-000"):
                raise ValueError("New task ID must use the source hash and ordinal")
        if op["op"] == "UPDATE" and "K" not in values:
            raise ValueError("Contract v1 UPDATE requires the meeting label in K")
        for col, limit in {"C": 120, "D": 240, "J": 700}.items():
            if col in values:
                text = values[col]
                if not isinstance(text, str) or len(text) > limit or re.search(r"\b[TP]\d{3,}\b", text):
                    raise ValueError(f"Invalid working text in {col}")
                if col in {"C", "D"} and (not text.strip() or "\n" in text or "\r" in text):
                    raise ValueError(f"{col} must be a nonempty single line")
        if "I" in values and values["I"] not in {"-", "в работе", "выполнено", "не выполнено", "постоянно"}:
            raise ValueError("Status is outside protocol contract")
        if "K" in values and values["K"] != label:
            raise ValueError("K must identify the meeting, not technical evidence")
        for col in "EFG":
            value = values.get(col)
            if value is not None and value != "":
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 2958466 or int(value) != value:
                    raise ValueError("Calendar fields require integral Excel dates; relative dates belong in J")
                if col == "E" and op["op"] == "ADD" and meeting is None:
                    raise ValueError("New assignment date is unknown")
        if values.get("J"):
            lines = values["J"].splitlines()
            positions = []
            for line in lines:
                found = [i for i, prefix in enumerate(prefixes) if line.startswith(prefix + " ") and line[len(prefix):].strip()]
                if len(found) != 1:
                    raise ValueError("Comment must use the four ordered business slots")
                positions.append(found[0])
            if len(lines) > 4 or positions != sorted(set(positions)):
                raise ValueError("Comment slots must be unique and in contract order")
        if (not isinstance(op.get("items"), list) or not op["items"]
                or not all(isinstance(item, str) and item.strip() for item in op["items"])):
            raise ValueError("Each operation must link extracted items")
        for item in op["items"]:
            if item in applied:
                raise ValueError("An extracted item cannot be applied twice")
            applied[item] = (op["task_id"], op["op"])
    if any(not isinstance(plan.get(key), list) for key in ["dispositions", "exceptions", "context", "constraints"]):
        raise ValueError("Contract v1 requires dispositions, exceptions, context and constraints")
    seen = set()
    for d in plan["dispositions"]:
        item = d["item"]
        if item in seen:
            raise ValueError("Duplicate item disposition")
        seen.add(item)
        if d["result"] == "APPLIED":
            if applied.get(item) != (d.get("task_id"), d.get("operation")):
                raise ValueError("Disposition does not match its operation")
        elif d["result"] in {"CONTEXT", "EXCEPTION"}:
            collection = plan["context"] if d["result"] == "CONTEXT" else plan["exceptions"]
            if item in applied or not any(x.get("id") == item for x in collection):
                raise ValueError("Unaccounted context or exception")
        else:
            raise ValueError("Unsupported disposition")
    if not set(applied).issubset(seen):
        raise ValueError("Applied item has no disposition")
    for collection, result in (("exceptions", "EXCEPTION"), ("context", "CONTEXT")):
        entries = [item["id"] for item in plan[collection]]
        expected = {d["item"] for d in plan["dispositions"] if d["result"] == result}
        if len(entries) != len(set(entries)) or set(entries) != expected:
            raise ValueError(f"Unmatched or duplicate {collection} entry")


def _write_new(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


@contextmanager
def _lock_current(path, create_only):
    _no_link(path, regular=True)
    # Windows refuses replacement of an open Excel file itself. On POSIX also
    # respect cooperating editors taking a file lock, beside the Office marker.
    if create_only or fcntl is None or not path.exists():
        yield
        return
    with path.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise PermissionError("Workbook is open in another application") from exc
        yield


def atomic_write(path, data, *, before_replace=None, create_only=False):
    _no_link(path.parent)
    _no_link(path, regular=True)
    tmp = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    try:
        _write_new(tmp, data)
        if tmp.read_bytes() != data:
            raise ValueError("Temporary workbook failed verification")
        with _lock_current(path, create_only):
            if before_replace is not None:
                before_replace()
            _no_link(path, regular=True)
            if create_only:
                # Never replace a file which appeared after an initially empty selection.
                if os.name == "nt":
                    os.rename(tmp, path)
                else:
                    os.link(tmp, path)
            else:
                os.replace(tmp, path)
        if path.read_bytes() != data:
            raise ValueError("Published workbook differs from the verified result")
    finally:
        if tmp.exists():
            tmp.unlink()


def journal_text(log):
    lines = ["# История изменений", "", "Полные значения и цитаты: changes.jsonl.", "",
             "| Операция | ID | Строка | Задача |", "|---|---|---|---|"]
    for r in log:
        title = r["after"].get("D", r["before"].get("D", ""))
        lines.append(f"| {r['op']} | {r['task_id']} | {r['row']} | {title.replace('|', '/')} |")
    for r in log:
        if r["op"] == "ADD":
            continue
        lines += ["", f"## {r['op']} {r['task_id']} — строка {r['row']}", ""]
        for c in COLUMNS:
            before, after = r["before"].get(c, ""), r["after"].get(c, "")
            if before != after:
                lines += [f"Поле {c}, было:", before or "(пусто)", "", "Стало:", after or "(пусто)", ""]
    return "\n".join(lines) + "\n"


@contextmanager
def output_lock(output):
    # Cooperative process lock lives beside output, so failed validation need not
    # create a partial output/history. No locks or writes are made to input files.
    _no_link(output.parent)
    output.parent.mkdir(parents=True, exist_ok=True)
    name = ".protocol-" + sha256(os.path.normcase(str(output.resolve())).encode())[:16] + ".lock"
    lock = output.parent / name
    with _checked_append(lock, "a+b") as stream:
        if fcntl is None:
            if msvcrt is None:
                raise RuntimeError("File locking is unavailable on this platform")
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
        try:
            if fcntl is not None:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            raise ValueError("Another process is updating this output") from error
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(stream, fcntl.LOCK_UN)
            else:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def _check_node(info, path, *, regular=False, allow_hardlink=False):
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"Refusing a linked project path: {path.name}")
    if stat.S_ISREG(info.st_mode):
        if not allow_hardlink and info.st_nlink > 1:
            raise ValueError(f"Refusing a multiply linked project file: {path.name}")
    elif regular or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Refusing a non-regular project path: {path.name}")


def _no_link(path, *, regular=False, allow_hardlink=False):
    path = Path(path)
    if PureWindowsPath(path.name).is_reserved():
        raise ValueError(f"Refusing a reserved device path: {path.name}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    _check_node(info, path, regular=regular, allow_hardlink=allow_hardlink)


@contextmanager
def _checked_append(path, mode, **kwargs):
    """Check before opening and again on the descriptor before any in-place write."""
    path = Path(path)
    _no_link(path, regular=True)
    flags = os.O_APPEND | os.O_CREAT | (os.O_RDWR if "+" in mode else os.O_WRONLY)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o666)
    try:
        opened = os.fstat(fd)
        _check_node(opened, path, regular=True)
        actual = path.lstat()
        _check_node(actual, path, regular=True)
        # Some Windows filesystems do not expose usable inode numbers.
        if opened.st_ino and actual.st_ino and not os.path.samestat(opened, actual):
            raise ValueError(f"Project file changed while opening: {path.name}")
        stream = os.fdopen(fd, mode, **kwargs)
        fd = None
        with stream:
            yield stream
    finally:
        if fd is not None:
            os.close(fd)


def _project_path(root, path):
    path = Path(path).absolute()
    try:
        parts = path.relative_to(root).parts
    except ValueError as exc:
        raise ValueError("Workbook and transcript must be inside this project") from exc
    win_parts = PureWindowsPath(*parts).parts
    if (".." in parts or ".." in win_parts or any(":" in part for part in parts)
            or any(part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                   for part in win_parts)):
        raise ValueError("Parent directory traversal or reserved device is not a project path")
    current = root
    for part in parts:
        current /= part
        _no_link(current)


def _managed_case_from_source(root, source):
    """Derive a case identifier from a protected project transcript path."""
    root = Path(root).resolve()
    source = Path(source).absolute()
    _project_path(root, source)
    source = source.resolve(strict=True)
    _project_path(root, source)
    parts = source.relative_to(root).parts
    if len(parts) < 4 or parts[0].casefold() != ".meeting-protocol":
        return None
    pattern = {"meetings": MEETING_PATTERN, "corrections": CORRECTION_PATTERN}.get(parts[1].casefold())
    if pattern is None:
        return None
    case = parts[2].upper()  # Windows paths may use equivalent casing.
    if not re.fullmatch(pattern, case):
        raise ValueError("Invalid managed source case path")
    return case


def _managed_task_match_pin(root, plan, transcript):
    """Bind the plan and its matching algorithm to the managed source case."""
    source_case = _managed_case_from_source(root, transcript)
    case = plan.get("case_id")
    if source_case is not None and source_case != case:
        raise ValueError("Plan does not identify its managed source case")
    if case is None:
        return None  # The independent project-root API also accepts legacy plans.
    root = Path(root).resolve()
    branch = "corrections" if case.startswith("C-") else "meetings"
    path = root / ".meeting-protocol" / branch / case / "manifest.json"
    _project_path(root, path)
    if not path.exists():
        if source_case is not None:
            raise ValueError("Managed source case manifest is missing")
        return None  # Unmanaged/legacy projects need not have meeting manifests.
    info = _parse_json(path.read_bytes())
    if not isinstance(info, dict) or info.get("case_id") != case:
        raise ValueError("Invalid managed case manifest")
    version = task_match_version(info)
    guard = manual_guard_version(info)
    if guard != manual_guard_version(plan):
        raise ValueError("Manual guard version differs from the managed case")
    if ("task_match_version" in info) != ("task_match_version" in plan) or version != task_match_version(plan):
        raise ValueError("Task matcher version differs from the managed case")
    transition = path.parent / "transition.json"
    selection = path.parent / "01-input" / "selection.json"
    _project_path(root, transition)
    _project_path(root, selection)
    if transition.exists():
        raise ValueError("Complete the managed source case transition before publication")
    chosen = _parse_json(selection.read_bytes()) if selection.is_file() else {}
    if not isinstance(chosen, dict) or ("task_match_version" in chosen) != ("task_match_version" in info) or task_match_version(chosen) != version:
        raise ValueError("Task matcher version differs from the selected workbook basis")
    if manual_guard_version(chosen) != guard:
        raise ValueError("Manual guard version differs from the selected workbook basis")
    return version, guard


def _require_managed_guard_source(root, runs):
    """New standalone writes must not bypass an activated managed project guard."""
    import project_flow as flow

    def reject_if_guarded(metadata):
        if manual_guard_version(metadata):
            raise ValueError("Manual guard requires a managed source case for new project writes")

    for _, info in runs:
        reject_if_guarded(info)
    for case, info, _ in flow.all_cases(root):
        reject_if_guarded(info)
        pointer = flow.local(case, "transition.json")
        if pointer.exists():
            active = _parse_json(pointer.read_bytes())
            reject_if_guarded(active["selection"] or {})
            # A committed successor can precede publication of its updated
            # pointer and manifest. Read its immutable chain, never recover or
            # mutate the transition from the low-level write preflight.
            version = flow.clean_id(active["version"], r"[0-9a-f]{12}")
            archive = flow.local(case, "previous-bases/" + version)
            if flow.local(archive, "transition.json").is_file():
                for _, record in flow._transition_chain(case, archive):
                    reject_if_guarded(record["selection"] or {})
            elif any(archive.glob("successor-*.json")):
                raise ValueError("Manual guard cannot verify the incomplete basis transition")


def _review_files(root, plan):
    """The source map is hashed as stored. The critical report is hashed as canonical JSON."""
    review = plan.get("verification", {})
    if not review.get("field_evidence"):
        return None
    case = plan["case_id"]
    branch = "corrections" if case.startswith("C-") else "meetings"
    folder = Path(root) / ".meeting-protocol" / branch / case
    mapping = folder / "03-transcription" / "merged-transcript.json"
    critical = folder / "05-review" / "critical-fields.json"
    _project_path(root, mapping)
    _project_path(root, critical)
    data = mapping.read_bytes()
    report = _parse_json(critical.read_bytes())
    if sha256(data) != review["source_map"] or sha256(canonical(report).encode()) != review["critical"]:
        raise ValueError("Source map or critical field review changed")
    return mapping, _parse_json(data), critical, report


def _check_originals(root, plan):
    seen = {}
    reviewed = _review_files(root, plan)
    citations = list(_evidence(plan, project=True))
    if reviewed:
        citations.extend({"original": row["original"], "original_sha256": row["source_sha256"]}
                         for row in reviewed[1])
    for entry in citations:
        if not entry.get("original_sha256"):
            continue
        name = entry.get("original")
        if (not isinstance(name, str) or not name or Path(name).anchor or PureWindowsPath(name).anchor
                or ".." in PureWindowsPath(name).parts
                or any(":" in p or p.endswith((" ", ".")) for p in PureWindowsPath(name).parts)):
            raise ValueError("Expected project-relative evidence path")
        if name not in seen:
            path = root / name
            _project_path(root, path)
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            seen[name] = digest.hexdigest()
        if seen[name] != entry["original_sha256"]:
            raise ValueError(f"Evidence original has changed: {name}")


def _validate_run(run, expected_name=None):
    """Read back a new or legacy archive and bind each hash to its exact role."""
    _no_link(run)
    path = run / "manifest.json"
    _no_link(path)
    if not path.is_file():
        raise ValueError(f"History manifest not found: {run.name}")
    manifest = _parse_json(path.read_bytes())
    required = {"before.xlsx", "after.xlsx", "source.txt", "decisions.json",
                "changes.jsonl", "journal.md", "processor.py"}
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise ValueError(f"Invalid manifest structure: {run.name}")
    version = manifest.get("history_version")
    if "history_version" in manifest and (type(version) is not int or version not in SUPPORTED_HISTORY_VERSIONS
            or manifest.get("project_mode") is not True or "sequence" not in manifest):
        raise ValueError(f"Unsupported history version: {run.name}")
    if manifest.get("project_mode") and "sequence" not in manifest:
        raise ValueError(f"Missing publication sequence: {run.name}")
    files = manifest["files"]
    if manifest.get("external_basis") is not None:
        required.add("previous-current.xlsx")
    if manifest.get("displaced_current_sha256") is not None:
        required.add("displaced-current.xlsx")
    if set(files) != required:
        raise ValueError(f"History file set is invalid: {run.name}")
    for name, digest in files.items():
        path = run / name
        _no_link(path)
        if not path.is_file() or sha256(path.read_bytes()) != digest:
            raise ValueError(f"History integrity check failed: {run.name}/{name}")
    plan = _parse_json((run / "decisions.json").read_bytes())
    if not isinstance(plan, dict) or not isinstance(plan.get("operations"), list):
        raise ValueError(f"Invalid decisions in archive: {run.name}")
    if task_match_version(manifest) != task_match_version(plan):
        raise ValueError(f"Inconsistent task matcher version: {run.name}")
    if manual_guard_version(manifest) != manual_guard_version(plan):
        raise ValueError(f"Inconsistent manual guard version: {run.name}")
    if bool(manual_guard_version(plan)) != (version == MANUAL_GUARD_HISTORY_VERSION):
        raise ValueError(f"Guarded plans require their matching history version: {run.name}")
    if version == 2 and any(k in plan or k in manifest for k in (
            "task_match_version", "event_identity", "source_logical_sha256", "manual_guard_version")):
        raise ValueError(f"New matching/event metadata requires history version 3: {run.name}")
    digest = sha256(canonical(plan).encode())
    if (manifest.get("plan_sha256") != digest or (expected_name or run.name) != "run-" + digest[:20]
            or manifest.get("source_sha256") != files["source.txt"]
            or manifest.get("before_sha256") != files["before.xlsx"]
            or manifest.get("after_sha256") != files["after.xlsx"]
            or plan.get("source_sha256") != files["source.txt"]
            or plan.get("workbook_sha256") != files["before.xlsx"]
            or manifest.get("operation_count") != len(plan["operations"])
            or manifest.get("meeting_date") != plan.get("meeting_date")
            or manifest.get("external_basis") != plan.get("external_basis")
            or manifest.get("displaced_current_sha256") != files.get("displaced-current.xlsx")):
        raise ValueError(f"History manifest mismatches its contents: {run.name}")
    if manifest.get("external_basis") and manifest["external_basis"].get(
            "previous_output_sha256") != files["previous-current.xlsx"]:
        raise ValueError(f"Invalid previous workbook hash: {run.name}")
    if version in SUPPORTED_HISTORY_VERSIONS:
        if (plan.get("protocol_contract") != "1" or not {"current_at_start_sha256", "previous_run",
                "previous_manifest_sha256", "meeting_date", "meeting_id"} <= manifest.keys()
                or any((k in manifest) != (k in plan) or manifest.get(k) != plan.get(k)
                       for k in REVISION_FIELDS)
                or ("displaced-current.xlsx" in files
                    and manifest["current_at_start_sha256"] != files["displaced-current.xlsx"])):
            raise ValueError(f"Inconsistent revision metadata: {run.name}")
        validate_plan(plan, (run / "source.txt").read_bytes(), project=True)
    elif "previous_source_sha256" in plan or "previous_meeting_date" in plan:
        raise ValueError(f"Missing revision metadata: {run.name}")
    if "sequence" in manifest:
        if (type(manifest["sequence"]) is not int or manifest["sequence"] < 1
                or manifest.get("meeting_id") != plan.get("meeting_id")
                or manifest.get("corrects_run") != plan.get("corrects_run")
                or manifest.get("current_at_start_sha256") not in
                {None, files["before.xlsx"], files.get("previous-current.xlsx"), files.get("displaced-current.xlsx")}):
            raise ValueError(f"Invalid publication metadata: {run.name}")
    logs = [_parse_json(line) for line in (run / "changes.jsonl").read_bytes().splitlines() if line.strip()]
    if len(logs) != len(plan["operations"]):
        raise ValueError(f"Incorrect number of change records: {run.name}")
    for record, operation in zip(logs, plan["operations"]):
        if (not isinstance(record, dict) or not isinstance(operation, dict)
                or not all(record.get(key) == value for key, value in operation.items()
                           if key != "row" or value is not None)
                or (version in SUPPORTED_HISTORY_VERSIONS and (set(record) != set(operation) | {"before", "after", "row"}
                    or type(record["row"]) is not int or record["row"] < 9
                    or not isinstance(record["before"], dict) or not isinstance(record["after"], dict)))):
            raise ValueError(f"Change record differs from plan: {run.name}")
    return manifest


def verified_history(history):
    """Return all checked (run path, manifest) pairs, oldest first; never execute archived code."""
    history = Path(history)
    _no_link(history)
    if not history.exists():
        return []
    if not history.is_dir():
        raise ValueError("History location is not a directory")
    entries = []
    for path in history.iterdir():
        if not path.name.startswith("run-"):
            continue
        if not re.fullmatch(RUN_PATTERN, path.name):
            raise ValueError(f"Unrecognized history entry: {path.name}")
        try:
            manifest = _validate_run(path)
            stamp = datetime.fromisoformat(manifest["processed_at_utc"].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("Run timestamp lacks a time zone")
        except (KeyError, AttributeError, TypeError, UnicodeError) as exc:
            raise ValueError(f"Invalid archive: {path.name}") from exc
        # The previous release had no sequence number. Its processing UTC, not
        # the meeting date or filesystem modification time, establishes its order.
        entries.append((manifest.get("sequence", 0), stamp, path, manifest))
    ordered = []
    previous_hash = previous_name = None
    for sequence, _, path, manifest in sorted(entries):
        if sequence:
            if (sequence != len(ordered) + 1 or manifest.get("previous_run") != previous_name
                    or manifest.get("previous_manifest_sha256") != previous_hash):
                raise ValueError(f"History chain is incomplete or has changed: {path.name}")
            if manifest.get("project_mode"):
                external = manifest.get("external_basis") or {}
                origin = external.get("previous_output_sha256", manifest["before_sha256"])
                if (ordered and origin != ordered[-1][1]["after_sha256"]) or (
                        external and (not ordered or origin == manifest["before_sha256"])):
                    raise ValueError(f"History basis mismatch: {path.name}")
                if manifest.get("history_version") in SUPPORTED_HISTORY_VERSIONS:
                    logical = (logical_source_sha256((path / "source.txt").read_bytes())
                               if manifest["history_version"] >= 3 else None)
                    _check_meeting(manifest, ordered, True, actual_logical=logical)
        previous_hash = sha256((path / "manifest.json").read_bytes())
        previous_name = path.name
        ordered.append((path, manifest))
    return ordered


def _check_ordinals(plan, runs):
    if plan.get("protocol_contract") != "1":
        return
    prefix = "MP-" + plan["source_sha256"][:12] + "-"
    ordinal = 0
    for path, _ in runs:
        old = _parse_json((path / "decisions.json").read_bytes())
        for op in old["operations"]:
            key = op["task_id"]
            if op["op"] == "ADD" and re.fullmatch(re.escape(prefix) + r"\d{3}", key):
                ordinal = max(ordinal, int(key[-3:]))
    for op in plan["operations"]:
        if op["op"] == "ADD":
            ordinal += 1
            if op["task_id"] != f"{prefix}{ordinal:03}":
                raise ValueError("New task ordinal must follow earlier tasks, including deleted ones")


def _calendar_value(value):
    value = value.strip()
    try:
        if re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", value):
            return datetime.strptime(value, "%d.%m.%Y").date()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:T00:00:00(?:\.0+)?Z?)?", value):
            return date.fromisoformat(value[:10])
        if re.fullmatch(r"\d{1,7}(?:\.0+)?", value) and 60 < float(value) < 2958466:
            return date(1899, 12, 30) + timedelta(days=int(float(value)))
    except ValueError:
        pass
    return None


def _date_owner(row, number, task, field, basis, runs):
    """Trace one date backwards, stopping at an unproved identity or an external replacement."""
    for path, info in reversed(runs):
        if basis != info["after_sha256"]:
            previous = read_rows((path / "after.xlsx").read_bytes())
            if task.startswith("MP-"):
                candidates = [n for n, r in previous.items() if n >= 9 and r.get("B") == task]
            else:
                # A position by itself is insufficient after a manual edit.
                candidates = [n for n, r in previous.items() if n >= 9 and r.get("D")
                              and (r.get("B"), r["D"]) == (row.get("B"), row.get("D"))]
            if len(candidates) != 1 or previous[candidates[0]].get(field) != row.get(field):
                return None
            number = candidates[0]
            row = previous[number]
        for line in (path / "changes.jsonl").read_bytes().splitlines():
            if not line.strip():
                continue
            record = _parse_json(line)
            if number != record["row"]:
                continue
            if record["task_id"] != task or record["op"] == "DELETE" or record["after"] != row:
                return None
            if record["op"] == "ADD" or field in record.get("values", {}):
                return info.get("meeting_id")
            row = record["before"]
            break
        basis = info["before_sha256"]
    return None


def _check_chronology(data, plan, runs=()):
    revised_date = (plan.get("corrects_run") and "previous_meeting_date" in plan
                    and plan["previous_meeting_date"] != plan.get("meeting_date"))
    # An unknown meeting date cannot establish priority over a known workbook date.
    meeting = date.fromisoformat(plan["meeting_date"]) if plan.get("meeting_date") else None
    old_date = date.fromisoformat(plan["previous_meeting_date"]) if plan.get("previous_meeting_date") else None
    rows = read_rows(data)
    basis = sha256(data)
    for op in plan["operations"]:
        if op["op"] == "ADD":
            continue
        row = rows.get(op["row"], {})
        values = op.get("values", {})
        for col in ("K", "E"):
            known = _calendar_value(row.get(col, ""))
            later = known and (known > meeting if meeting else col == "K" or col in values)
            date_only = revised_date and (set(values) == {"K"} and col == "K"
                                          or col == "E" and col in values)
            if not later and not date_only:
                continue
            # Only undo the date demonstrably assigned by this meeting. A new
            # label or a stated reason cannot waive another meeting's priority.
            if (revised_date and op["op"] == "UPDATE" and col in values and known == old_date
                    and _calendar_value(str(values[col] or "")) == meeting
                    and _date_owner(row, op["row"], op["task_id"], col, basis, runs) == plan["meeting_id"]):
                continue
            raise ValueError(f"Later or unrelated workbook fact at {col}{op['row']}; keep it and record an exception")


def _check_meeting(plan, runs, project, *, actual_logical=None):
    """Use actual bytes for new writes/v3 reads, without reinterpreting v2 history."""
    _revision_metadata(plan, project)
    meeting_id = plan.get("meeting_id")
    source_hash = plan["source_sha256"]
    correction = plan.get("corrects_run")
    matching = []
    # V2 could already contain separate meeting IDs with the same logical text
    # but different exact bytes. A correction that keeps its own verified
    # historical source is not a new event or a new collision.
    v2_sources = {(m.get("meeting_id"), m["source_sha256"]) for _, m in runs
                  if m.get("history_version") == 2}
    latest_own = next(((p, m) for p, m in reversed(runs)
                       if m.get("meeting_id") == meeting_id), None) if correction and project else None
    keeps_v2_source = bool(actual_logical is not None and latest_own
                           and latest_own[0].name == correction
                           and latest_own[1]["source_sha256"] == source_hash
                           and (meeting_id, source_hash) in v2_sources
                           and not plan.get("event_identity"))
    for path, manifest in runs:
        same_text = _same_text(plan, manifest, path) if project else manifest["source_sha256"] == source_hash
        if project and not same_text and actual_logical is not None:
            same_text = actual_logical == (manifest.get("source_logical_sha256")
                                          or logical_source_sha256((path / "source.txt").read_bytes()))
        same_event = project and meeting_id and meeting_id == manifest.get("meeting_id")
        known_v2_collision = (keeps_v2_source and manifest["source_sha256"] != source_hash
                              and (manifest.get("meeting_id"), manifest["source_sha256"]) in v2_sources
                              and not manifest.get("event_identity"))
        if (project and same_text and not same_event and not known_v2_collision
                and not _separate_events(plan, manifest)):
            raise ValueError("This transcript belongs to a different meeting")
        if same_event and plan.get("event_identity") != manifest.get("event_identity"):
            raise ValueError("Event identity has changed between revisions")
        if project and plan.get("case_id") and plan["case_id"] == manifest.get("case_id"):
            raise ValueError("This processing case has already been published")
        if same_event or (same_text and not project):
            matching.append((path, manifest))
    if not correction:
        if matching:
            raise ValueError("Transcript or meeting already applied; use corrects_run for an explicit correction")
        return
    if not matching or matching[-1][0].name != correction:
        raise ValueError("Correction must reference the latest run of the same meeting")
    prior = matching[-1][1]
    if not project and prior["after_sha256"] != plan["workbook_sha256"]:
        raise ValueError("Correction must name the current run of the same transcript")
    if project:
        if source_hash != prior["source_sha256"] or "previous_source_sha256" in plan or plan.get("case_id"):
            if (prior.get("meeting_id") != meeting_id or plan.get("previous_source_sha256") != prior["source_sha256"]
                    or not _filled(plan.get("correction_reason"))):
                raise ValueError("Correction must identify the latest archived source of this meeting and its reason")
        if ("previous_meeting_date" in plan or plan.get("meeting_date") != prior.get("meeting_date")) and (
                "previous_meeting_date" not in plan or plan["previous_meeting_date"] != prior.get("meeting_date")):
            raise ValueError("Correction must identify the previous date of the same meeting")


def _check_unlocked(path):
    for marker in ("~$" + path.name, ".~lock." + path.name + "#"):
        if path.with_name(marker).exists():
            raise PermissionError(f"Close the workbook and retry publication: {path.name}")


def _read_current(path):
    _no_link(path, regular=True)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _digest_if_present(data):
    return sha256(data) if data is not None else None


def apply_run(workbook, transcript, plan, output, *, project=False, expected_current_sha256=None):
    """Use a project-root workbook and internal history, or the original output API."""
    workbook, transcript, output = Path(workbook), Path(transcript), Path(output)
    if project:
        output = output.resolve()
        for path in (workbook, transcript, output / ".meeting-protocol" / "history", output / CURRENT_NAME):
            _project_path(output, path)
        source_case = _managed_case_from_source(output, transcript)
        if source_case is not None and (not isinstance(plan, dict) or plan.get("case_id") != source_case):
            raise ValueError("Нет сохранённой обработки с указанными данными: plan does not identify its managed source case")
        if expected_current_sha256 is not None and not re.fullmatch(HASH_PATTERN, str(expected_current_sha256)):
            raise ValueError("Invalid expected working workbook hash")
    for path in (workbook, transcript):
        _no_link(path, regular=True)
    validate_plan(plan, transcript.read_bytes(), project=project)
    validate_workbook_profile(workbook.read_bytes())
    # In project mode the lock file must stay inside the movable project.
    lock_target = output / ".meeting-protocol" / "history" if project else output
    with output_lock(lock_target):
        return apply_locked(workbook, transcript, plan, output, project=project,
                            expected_current_sha256=expected_current_sha256)


def apply_locked(workbook, transcript, plan, output, *, project=False, expected_current_sha256=None):
    workbook, transcript, output = Path(workbook), Path(transcript), Path(output)
    if project:
        source_case = _managed_case_from_source(output, transcript)
        if source_case is not None and plan.get("case_id") != source_case:
            raise ValueError("Нет сохранённой обработки с указанными данными: plan does not identify its managed source case")
    for path in (workbook, transcript):
        _no_link(path, regular=True)
    data, source = workbook.read_bytes(), transcript.read_bytes()
    validate_plan(plan, source, project=project)
    validate_workbook_profile(data)
    match_pin = _managed_task_match_pin(output, plan, transcript) if project else None
    if manual_guard_version(plan):
        if not match_pin or match_pin[1] != MANUAL_GUARD_VERSION:
            raise ValueError("Manual guard requires its managed case")
        import review
        import project_flow as flow
        guarded_case = flow.meeting_path(output, plan["case_id"])
        if review.verified_plan(output, guarded_case) != plan:
            raise ValueError("Manual guard requires the sealed matching review")
    plan_hash = sha256(canonical(plan).encode())
    history = (output / ".meeting-protocol" if project else output) / "history"
    current = output / CURRENT_NAME
    current_data = _read_current(current)
    current_hash = _digest_if_present(current_data)
    runs = verified_history(history)
    if not project and (any(m.get("project_mode") for _, m in runs)
                        or (output / ".meeting-protocol" / "project.json").is_file()
                        or (output.name.casefold() == ".meeting-protocol" and (output / "project.json").is_file())):
        raise ValueError("A managed project cannot be updated through the legacy output directory")
    run = history / ("run-" + plan_hash[:20])
    previous, prior = runs[-1] if runs else (None, None)
    previous_digest = sha256((previous / "manifest.json").read_bytes()) if previous else None

    new_run = not run.exists()

    def unchanged():
        if project:
            for path in (workbook, transcript, history, current):
                _project_path(output, path)
            if _managed_task_match_pin(output, plan, transcript) != match_pin:
                raise ValueError("Managed case matcher version changed during processing")
            if new_run and source_case is None:
                _require_managed_guard_source(output, runs)
            if manual_guard_version(plan) and review.verified_plan(output, guarded_case) != plan:
                raise ValueError("Manual guard review changed during processing")
            _check_originals(output, plan)
            _managed_identity(output, transcript, plan, runs)
        if workbook.read_bytes() != data or transcript.read_bytes() != source:
            raise ValueError("Input changed during processing")
        if previous and sha256((previous / "manifest.json").read_bytes()) != previous_digest:
            raise ValueError("The previous history manifest has changed")
        _check_unlocked(current)
        if _read_current(current) != current_data:
            raise ValueError("Current workbook changed during processing")

    def publish(manifest):
        checked = _validate_run(run)
        if checked != manifest:
            raise ValueError("History changed before publication")
        after = (run / "after.xlsx").read_bytes()
        if sha256(after) != checked["after_sha256"]:
            raise ValueError("Archived workbook changed before publication")
        validate_workbook_profile(after)
        atomic_write(current, after, before_replace=unchanged, create_only=current_data is None)
        return run

    if run.exists():
        if previous != run or prior["plan_sha256"] != plan_hash:
            raise ValueError("Current workbook has advanced; old run will not overwrite it")
        if sha256(data) not in {prior["before_sha256"], prior["after_sha256"]}:
            raise ValueError("Replay input does not belong to archived run")
        if project:
            _check_originals(output, plan)
            _managed_identity(output, transcript, plan, runs)
        if current_hash == prior["after_sha256"]:
            return run  # Already published; a lost acknowledgement is safe to repeat.
        if project and current_hash != expected_current_sha256:
            raise ValueError("Working workbook changed since selection")
        if "current_at_start_sha256" in prior:
            allowed = {prior["current_at_start_sha256"]}
        else:
            allowed = {None, prior["before_sha256"], prior["files"].get("previous-current.xlsx")}
        if not project:
            allowed.update({None, prior["before_sha256"]})
        if current_hash not in allowed:
            raise ValueError("Refusing to overwrite an edited workbook during recovery")
        return publish(prior)

    if project and source_case is None:
        _require_managed_guard_source(output, runs)
    if project and plan.get("protocol_contract") != "1":
        raise ValueError("New project decisions require protocol_contract=1")
    if project and current_hash != expected_current_sha256:
        raise ValueError("Working workbook changed since selection")
    if plan["workbook_sha256"] != sha256(data):
        raise ValueError("Workbook differs from decision basis")
    if project:
        _managed_identity(output, transcript, plan, runs)
    _check_meeting(plan, runs, project,
                   actual_logical=logical_source_sha256(source) if project else None)
    _check_ordinals(plan, runs)
    if project:
        _check_chronology(data, plan, runs)
        if task_match_version(plan) == TASK_MATCH_VERSION:
            # The project contract may also be invoked directly, outside the
            # reviewer. A v2 identity must be proven before creating any run or
            # replacing the workbook; old replay retains its frozen algorithm.
            import history_index
            identities = history_index.task_ids(output, data, task_match_version=TASK_MATCH_VERSION)
            if any(op["op"] != "ADD" and identities.get(op["row"]) != op["task_id"]
                   for op in plan["operations"]):
                raise ValueError("Task ID does not match the selected workbook basis")
    # A user can edit the working file in place. The previous publication then
    # lives only in the archive and must not be confused with the edited bytes.
    if project:
        previous_data = (previous / "after.xlsx").read_bytes() if previous else None
    else:
        previous_data = current_data
    external_change = previous_data is not None and previous_data != data
    external = plan.get("external_basis")
    if external_change:
        if not external or external["previous_output_sha256"] != sha256(previous_data):
            raise ValueError("Use the current workbook or record external_basis with the previous publication hash")
    elif external:
        raise ValueError("External basis requires a differing previous output")
    after, log = edit_workbook(data, plan["operations"])
    validate_workbook_profile(after)
    if not log and data != after:
        raise ValueError("A meeting with no operations cannot modify the workbook")

    # Publish a fully verified immutable run first. A failed workbook replacement
    # is completed by replaying the same plan, never by creating a second run.
    output.mkdir(parents=True, exist_ok=True)
    history.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".pending-", dir=history))
    try:
        files = {"before.xlsx": data, "after.xlsx": after, "source.txt": source,
                 "decisions.json": (json.dumps(plan, ensure_ascii=False, indent=2) + "\n").encode(),
                 "changes.jsonl": "".join(canonical(r) + "\n" for r in log).encode(),
                 "journal.md": journal_text(log).encode(), "processor.py": Path(__file__).read_bytes()}
        manifest = {"processed_at_utc": datetime.now(timezone.utc).isoformat(),
                    "source_name": transcript.name, "input_workbook_name": workbook.name,
                    "meeting_date": plan.get("meeting_date"), "source_sha256": sha256(source),
                    "before_sha256": sha256(data), "after_sha256": sha256(after),
                    "plan_sha256": plan_hash, "operation_count": len(log),
                    "project_mode": project, "sequence": len(runs) + 1,
                    "previous_run": previous.name if previous else None,
                    "previous_manifest_sha256": previous_digest, "current_at_start_sha256": current_hash}
        for key in ("meeting_id", "corrects_run"):
            if plan.get(key) is not None:
                manifest[key] = plan[key]
        if project:
            manifest["history_version"] = MANUAL_GUARD_HISTORY_VERSION if manual_guard_version(plan) else HISTORY_VERSION
            manifest.update({key: plan[key] for key in REVISION_FIELDS if key in plan})
        elif "task_match_version" in plan:
            # The legacy export CLI may receive a newly compiled project plan.
            # Preserve the matcher used rather than silently downgrading it.
            manifest["task_match_version"] = plan["task_match_version"]
        if plan.get("corrects_run"):
            note = ["# Исправление разбора", "", "Исправляемый запуск — " + plan["corrects_run"] + "."]
            if plan.get("correction_reason"):
                note.append(plan["correction_reason"])
            if plan.get("previous_source_sha256"):
                note += ["SHA-256 прежней расшифровки — " + plan["previous_source_sha256"],
                         "SHA-256 принятой расшифровки — " + plan["source_sha256"]]
            if "previous_meeting_date" in plan and plan["previous_meeting_date"] != plan.get("meeting_date"):
                note += ["Прежняя дата — " + (plan["previous_meeting_date"] or "не установлена"),
                         "Уточнённая дата — " + (plan.get("meeting_date") or "не установлена"), plan["date_basis"]]
            files["journal.md"] = ("\n".join(note) + "\n\n").encode() + files["journal.md"]
        if external_change:
            files["previous-current.xlsx"] = previous_data
            manifest["external_basis"] = external
            note = ("# Внешняя редакция основания\n\n" + external["reason"] +
                    "\n\nПредыдущий результат сохранён в previous-current.xlsx, новая редакция в before.xlsx.\n"
                    "Изменения заказчика между ними не приписываются этому совещанию.\n\n")
            files["journal.md"] = note.encode() + files["journal.md"]
        if current_data is not None and current_data != data and current_data != previous_data:
            # An explicitly selected different book must never discard manual
            # edits to the working file, even on the first run in the folder.
            files["displaced-current.xlsx"] = current_data
            manifest["displaced_current_sha256"] = current_hash
            note = ("# Книга в корне отличалась от выбранной редакции\n\n"
                    "Сохранена без изменений в displaced-current.xlsx отдельно от изменений совещания.\n\n")
            files["journal.md"] = note.encode() + files["journal.md"]
        manifest["files"] = {name: sha256(value) for name, value in files.items()}
        for name, content in files.items():
            _write_new(staging / name, content)
        _write_new(staging / "manifest.json", (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode())
        if _validate_run(staging, run.name) != manifest:
            raise ValueError("Staging archive verification failed")
        unchanged()
        staging.rename(run)
        return publish(manifest)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workbook", required=True, type=Path)
    parser.add_argument("--check-profile", action='store_true', help='Inspect workbook compatibility without writing')
    parser.add_argument("--transcript", type=Path)
    parser.add_argument("--decisions", type=Path)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--output", type=Path, help="Legacy output directory (default: output)")
    target.add_argument("--project", type=Path, help="Project root with .meeting-protocol/history")
    parser.add_argument("--expected-current", help="Selected working workbook SHA-256, or missing for first publication")
    args = parser.parse_args()
    if args.check_profile:
        print(json.dumps(validate_workbook_profile(args.workbook.read_bytes()), indent=2))
        return
    if args.transcript is None or args.decisions is None:
        parser.error('--transcript and --decisions are required for applying changes')
    if bool(args.project) != bool(args.expected_current):
        parser.error("--project and --expected-current must be specified together")
    output = args.project or args.output or Path("output")
    history = (output / ".meeting-protocol" if args.project else output) / "history"
    try:
        plan = _parse_json(args.decisions.read_bytes())
        if not isinstance(plan, dict):
            parser.error("Expected a JSON decisions object")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if plan.get("protocol_contract") != "1":
        digest = sha256(canonical(plan).encode())
        if not any(x["plan_sha256"] == digest for _, x in verified_history(history)):
            parser.error("New decisions require protocol_contract=1; legacy plans can only replay archived runs")
    expected = None if args.expected_current == "missing" else args.expected_current
    try:
        run = apply_run(args.workbook, args.transcript, plan, output, project=bool(args.project),
                        expected_current_sha256=expected)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(run)


if __name__ == "__main__":
    main()
