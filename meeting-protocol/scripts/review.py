"""Bind Codex extractions, independent findings and final operations to a single source version."""
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date
import re

import history_index
import listening
import project_flow as flow
import protocol_history as ph
import source_text
from mp_io import (ITEMS, REVIEWS, DECISIONS, INPUT, TEXT, VALIDATION, put, load, local, filled, require,
                   digest, sha256, clean_id, checkpoint, cell)

ROLES = ("completeness", "grounding", "matching")
FIELDS = set("CDEFGIJ") | {"DELETE"}


def _agent(doc):
    require(isinstance(doc, dict) and filled(doc.get("agent")), "Не указан агент")
    return doc["agent"].strip().casefold()


def _refs(values, message, *, allowed=None, empty=False, number=False):
    require(isinstance(values, list) and (empty or values)
            and all(type(x) is int if number else filled(x) for x in values)
            and len(set(values)) == len(values), message)
    result = set(values)
    require(allowed is None or result <= allowed, message)
    return result


def _entries(case, info):
    file = case / TEXT / "merged-transcript.json"
    require(sha256(file) == info["map_sha256"], "Нарушена карта абзацев")
    rows = load(file)
    text = source_text.paragraphs((case / TEXT / "transcript.txt").read_bytes())
    originals = {(s["path"], s["sha256"]) for s in info["sources"]}
    require(len(rows) == info["paragraphs"] == len(text) and all(
        type(e["paragraph"]) is int and e["paragraph"] == n and e["text"] == text[n - 1]
        and (e["original"], e["source_sha256"]) in originals for n, e in enumerate(rows, 1)
    ), "Карта абзацев расходится с текстом или исходными материалами")
    return rows


def _citations(rows, clues):
    require(isinstance(clues, list) and clues, "Не хватает цитаты")
    result = []
    for clue in clues:
        if isinstance(clue, list):
            require(len(clue) == 2, "Ожидается пара [абзац, цитата]")
            number, quote = clue
        else:
            require(isinstance(clue, dict) and {"paragraph", "quote"} <= clue.keys(), "Неверная ссылка на цитату")
            number, quote = clue["paragraph"], clue["quote"]
        require(type(number) is int and 1 <= number <= len(rows), f"Нет абзаца {number}")
        e = source_text.evidence(rows[number - 1], quote)
        if isinstance(clue, dict):
            require(all(k in e and digest(e[k]) == digest(v) for k, v in clue.items()), "Неверные метки цитаты")
        if e not in result:
            result.append(e)
    return result


def _unique(items, what):
    require(isinstance(items, list) and all(isinstance(x, dict) and "id" in x for x in items),
            "Ожидается список " + what)
    ids = [clean_id(x["id"], r"[\w.-]{1,60}") for x in items]
    require(len(ids) == len(set(ids)), "Повторяются идентификаторы " + what)
    return {i["id"]: i for i in items}


def _quote_key(e):
    return e["paragraph"], e["quote"]


def _intersects(rows, left, right):
    if left["paragraph"] != right["paragraph"]:
        return False
    text = rows[left["paragraph"] - 1]["text"]
    a, b = left["quote"], right["quote"]
    i, j = text.find(a), text.find(b)
    while min(i, j) >= 0:
        if i + len(a) <= j:
            i = text.find(a, i + 1)
        elif j + len(b) <= i:
            j = text.find(b, j + 1)
        elif any(ch.isalnum() for ch in text[max(i, j):min(i + len(a), j + len(b))]):
            return True
        elif i < j:
            i = text.find(a, i + 1)
        else:
            j = text.find(b, j + 1)
    return False


def _quote_positions(rows, evidence):
    """Return unique source-character positions containing letters/digits."""
    text = rows[evidence["paragraph"] - 1]["text"]
    try:
        start, end = source_text.unique_span(text, evidence["quote"])
    except ValueError:
        return set()
    return {i for i in range(start, end) if text[i].isalnum()}


def _combined(records):
    return list({_quote_key(e): e for record in records for e in record["evidence"]}.values())


def _independent(doc, rows, info):
    require(doc["source_sha256"] == info["source_sha256"] and doc.get("blind") is True
            and filled(doc["agent"]), "Нужно самостоятельное извлечение из этой версии источника")
    items = _unique(doc["items"], "независимого извлечения")
    require(bool(items) != filled(doc.get("no_items")), "Объясните отсутствие поручений только при пустом списке")
    for item in items.values():
        require(filled(item["title"]), "Не описана независимая находка")
        _citations(rows, item["evidence"])
    return items


def independent(root, case, doc):
    info = flow.ensure_inputs(root, case)
    state = load(case / "processing-state.json")
    require(info["mode"] == "update" and state["stage"] in {"transcript_ready", "independent_ready"},
            "Сначала сохраните независимое извлечение до передачи списка проверяющему")
    rows = _entries(case, info)
    _independent(doc, rows, info)
    file = case / REVIEWS / "independent-items.json"
    if state["stage"] == "independent_ready":
        _blind(case, info, rows)
        require(state.get("independent_sha256", digest(doc)) == digest(doc),
                "Независимое извлечение уже принято")
    put(file, doc, immutable=True)
    put(file.with_suffix(".sha256"), sha256(file) + "\n", immutable=True)
    checkpoint(root, case, "independent_ready", independent_sha256=digest(doc))
    return {"agent": doc["agent"], "items": len(doc["items"]), "sha256": sha256(file),
            "independent_sha256": digest(doc)}


def _blind(case, info, rows):
    file = case / REVIEWS / "independent-items.json"
    require(file.is_file() and file.with_suffix(".sha256").is_file()
            and sha256(file) == file.with_suffix(".sha256").read_text(encoding="ascii").strip(),
            "Независимое извлечение отсутствует или изменено")
    doc = load(file)
    state = load(case / "processing-state.json")
    require(state.get("independent_sha256", digest(doc)) == digest(doc),
            "Независимое извлечение отличается от принятой версии")
    return doc, _independent(doc, rows, info)


def _coverage(data, items, rows):
    require(isinstance(data, list), "Нужен список диапазонов покрытия")
    cited = defaultdict(set)
    for key, item in items.items():
        for clue in item["evidence"]:
            cited[clue["paragraph"]].add(key)
    cursor, lines = 1, ["# Учёт расшифровки", "", "| Абзац | Пункты или основание невключения |", "|---|---|"]
    for entry in data:
        first, last = entry["first"], entry["last"]
        require(type(first) is type(last) is int and cursor == first <= last <= len(rows),
                f"Пропуск, повтор или неверная граница у абзаца {cursor}")
        refs = _refs(entry.get("items", []), "Неизвестный или повторный пункт в покрытии",
                     allowed=items.keys(), empty=True)
        reason = entry.get("reason")
        require("reason" not in entry if refs else filled(reason),
                "Укажите пункты либо причину невключения фрагмента")
        if not refs:
            require(reason.strip().casefold() not in {"прочитано", "проверено", "-", "нет"},
                    "Укажите конкретную причину невключения")
        found = set()
        for number in range(first, last + 1):
            actual = cited[number]
            require(bool(actual) == bool(refs) and actual <= refs,
                    f"Абзац {number} требует всех ID по цитатам либо отдельной причины невключения")
            found.update(actual)
            lines.append(f"| {number} | {cell(', '.join(sorted(actual)) or reason)} |")
        require(found == refs, f"Пункты без цитат в абзацах {first}–{last}")
        cursor = last + 1
    require(cursor == len(rows) + 1, "Не все абзацы отражены в покрытии")
    return "\n".join(lines) + "\n"


def _next_ordinal(runs, info):
    prefix = f"MP-{info['source_sha256'][:12]}-"
    highest = 0
    for run, manifest in runs:
        if manifest.get("plan_sha256") == info.get("published_plan_sha256"):
            break
        for op in load(run / "decisions.json")["operations"]:
            task = op["task_id"]
            if op["op"] == "ADD" and re.fullmatch(re.escape(prefix) + r"\d{3}", task):
                highest = max(highest, int(task[-3:]))
    return prefix, highest


def _clarification(entry, items, rows):
    """Keep the original instruction and the actual later words as separate citations."""
    if "clarification" not in entry:
        return
    spec = entry["clarification"]
    require(isinstance(spec, dict) and filled(spec.get("reason")), "Объясните влияние позднего уточнения")
    _refs(spec.get("fields"), "Укажите поля позднего уточнения", allowed=FIELDS)

    def earlier(a, b):
        if a["paragraph"] != b["paragraph"]:
            return a["paragraph"] < b["paragraph"]
        text = rows[a["paragraph"] - 1]["text"]
        return text.rfind(a["quote"]) + len(a["quote"]) <= text.find(b["quote"])

    for key in entry["linked_items"]:
        require(all(any(earlier(a, b) for a in items[key]["evidence"]) for b in entry["evidence"]),
                f"Уточнение {entry['id']} должно идти после исходной цитаты {key}")


def _fields(op):
    if op["op"] == "DELETE":
        return {"DELETE"}
    return set(op["values"]) - {"K"} or {"K"}


def _field_links(candidate, op, base, constraints, rows, audio):
    fields = _fields(op)
    evidence = op["evidence"]
    links = candidate.get("field_evidence")
    if links is None:
        # A single citation is unambiguous. Older text drafts also used one
        # instruction plus a separately quoted working condition recorded in J.
        if len(evidence) == 1:
            return {field: evidence for field in sorted(fields)}
        if (not audio and len(base) == len(constraints) == 1 and len(base[0]["evidence"]) == 1
                and len(constraints[0]["evidence"]) == 1 and "J" in fields
                and constraints[0]["kind"].casefold() in {"запрет", "условие"}
                and "clarification" not in constraints[0]):
            return {field: evidence if field == "J" else base[0]["evidence"] for field in sorted(fields)}
        raise ValueError(f"{op['task_id']}: свяжите поля с несколькими цитатами через field_evidence")
    require(isinstance(links, dict) and set(links) == fields, "Свяжите с цитатами каждое поле, кроме K")
    result = {field: _citations(rows, links[field]) for field in sorted(links)}
    require({_quote_key(e) for clues in result.values() for e in clues} == {_quote_key(e) for e in evidence},
            "Цитаты полей должны точно покрывать доказательства операции и её ограничений")
    for constraint in constraints:
        if "clarification" in constraint:
            for field in constraint["clarification"]["fields"]:
                require(field in result and all(e in result[field] for e in constraint["evidence"]),
                        f"Уточнение {constraint['id']} не учтено в доказательствах поля {field}")
    return result


def _compile(root, case, info, rows, draft):
    """Make a contract-1 delta. Never infer assignments, dates, status or intent from text."""
    require(draft.get("source_sha256") == info["source_sha256"] and
            draft.get("workbook_sha256") == info["workbook_sha256"], "Черновик относится к другой версии входов")
    require(filled(draft.get("agent")) and filled(draft.get("summary")), "Не указан автор разбора или итог")
    draft = deepcopy(draft)
    items = _unique(draft["items"], "пунктов")
    constraints = _unique(draft["constraints"], "ограничений")
    require(not set(items) & set(constraints), "Пункт и ограничение имеют общий ID")
    for item in items.values():
        require(filled(item["title"]) and filled(item["owner_basis"]) and
                all(k in item for k in ("owner", "state", "due_raw", "conditions", "kind"))
                and filled(item["kind"]), "Неполное описание пункта " + item["id"])
        if isinstance(item["owner"], list):
            _refs(item["owner"], "Для группы исполнителей нужны непустые имена без повторов")
        else:
            require(item["owner"] is None or filled(item["owner"]), "Укажите исполнителя или null")
        require(all(item[k] is None or filled(item[k]) for k in ("state", "due_raw")),
                "Неизвестный ответственный, статус или срок обозначается null")
        require(isinstance(item["conditions"], list) and all(filled(v) for v in item["conditions"]),
                "Условия должны быть списком")
        item["evidence"] = _citations(rows, item["evidence"])
    linked = defaultdict(list)
    for entry in constraints.values():
        require(filled(entry["text"]) and filled(entry["kind"]), "Нужно описание ограничения")
        _refs(entry["linked_items"], "Ограничение без связи с пунктами", allowed=items.keys())
        entry["evidence"] = _citations(rows, entry["evidence"])
        _clarification(entry, items, rows)
        for key in entry["linked_items"]:
            linked[key].append(entry)
    coverage_md = _coverage(draft["coverage"], {**items, **constraints}, rows)
    data = local(root, info["workbook_copy"]).read_bytes()
    ids = history_index.task_ids(root, data, task_match_version=ph.task_match_version(info))
    plan = {"protocol_contract": "1", **{k: info[k] for k in (
            "source_sha256", "workbook_sha256", "meeting_date", "meeting_id", "case_id")},
            "operations": [], "dispositions": [], "context": [], "exceptions": [], "constraints": list(constraints.values()),
            "summary": draft["summary"], "items": list(items.values()), "date_basis": info.get("date_basis")}
    for key in ("external_basis", "corrects_run", "correction_reason", "previous_source_sha256"):
        if info.get(key):
            plan[key] = info[key]
    if "previous_meeting_date" in info:
        plan["previous_meeting_date"] = info["previous_meeting_date"]
    if info.get("event_identity"):
        plan["event_identity"] = flow.event_identity(root, case, info)
        plan["source_logical_sha256"] = ph.logical_source_sha256((case / TEXT / "transcript.txt").read_bytes())
    if "task_match_version" in info:
        plan["task_match_version"] = info["task_match_version"]

    runs = flow.history(root)
    ph._check_meeting(plan, runs, True)
    prefix, ordinal = _next_ordinal(runs, info)
    assigned, used = {}, set()
    for key, result in (("exceptions", "EXCEPTION"), ("context", "CONTEXT")):
        require(isinstance(draft[key], list), f"Ожидается список {key}")
        for record in draft[key]:
            ref = record["id"]
            require(ref in items and ref not in assigned and filled(record.get("reason")), "Неверная причина или исход " + ref)
            if result == "EXCEPTION":
                require(filled(record.get("risk")) and filled(record.get("recommendation")), "Для исключения нужны риск и рекомендация")
            assigned[ref] = {"item": ref, "result": result}
            evidence = _combined([items[ref], *linked[ref]])
            if "evidence" in record:
                require(_citations(rows, record["evidence"]) == evidence,
                        "Цитаты исхода не совпадают с пунктом и связанными ограничениями")
            plan[key].append({**record, "title": items[ref]["title"], "evidence": evidence})
    unresolved = load(case / TEXT / "unresolved.json")
    positions = []
    require(isinstance(draft["operations"], list), "Ожидается список операций")
    for candidate in draft["operations"]:
        kind = candidate["op"]
        refs = candidate["items"]
        _refs(refs, "Операция с неизвестным или повторным пунктом", allowed=items.keys() - assigned.keys())
        require(set(candidate) <= {"op", "items", "values", "row", "reason", "chronology", "merge_basis",
                                   "field_evidence", "task_id"}, "Неизвестное поле операции")
        require(kind in {"ADD", "UPDATE", "DELETE"} and filled(candidate.get("reason")),
                "Для операции нужны вид и основание сопоставления")
        if len(refs) > 1:
            require(filled(candidate.get("merge_basis")), "Нужно обосновать общий результат нескольких пунктов")
        op = {k: candidate[k] for k in ("op", "items", "values", "row", "reason", "chronology", "merge_basis") if k in candidate}
        base = [items[k] for k in refs]
        related = [c for c in constraints.values() if set(c["linked_items"]) & set(refs)]
        op["evidence"] = _combined(base + related)
        for clue in op["evidence"]:
            entry = rows[clue["paragraph"] - 1]
            require(entry["text"].find(clue["quote"]) == entry["text"].rfind(clue["quote"]),
                    "Для записи нужна однозначная цитата. Включите соседние слова.")
            source_text.require_clear_quote(entry, clue["quote"], unresolved)
        op["constraints"] = [c["id"] for c in related]
        if kind == "ADD":
            require("row" not in candidate, "Строку добавления выбирает обработчик")
            ordinal += 1
            task = f"{prefix}{ordinal:03d}"
            positions.append(min(e["paragraph"] for ref in refs for e in items[ref]["evidence"]))
        else:
            require(type(op.get("row")) is int and op["row"] in ids and filled(op.get("chronology")),
                    "Для существующей строки укажите актуальную строку и проверку хронологии")
            task = ids[op["row"]]
        require(candidate.get("task_id", task) == task and task not in used, "Идентификатор не соответствует задаче")
        used.add(task)
        op["task_id"] = task
        if kind != "DELETE":
            label = date.fromisoformat(info["meeting_date"]).strftime("%d.%m.%Y") if info["meeting_date"] else "Дата не установлена"
            values = op["values"]
            require(values.get("K", label) == label, "Метка K противоречит дате")
            require(set(values) - {"K"} or (kind == "UPDATE" and info.get("corrects_run")
                    and "previous_meeting_date" in info and info["previous_meeting_date"] != info["meeting_date"]
                    and values == {"K": label}), "Только K можно менять при явном исправлении даты встречи")
            values["K"] = label
        else:
            require(not op.get("values"), "DELETE не принимает новых значений")
        op["field_evidence"] = _field_links(candidate, op, base, related, rows, info["kind"] == "audio")
        plan["operations"].append(op)
        for ref in refs:
            assigned[ref] = {"item": ref, "result": "APPLIED", "operation": kind, "task_id": task}
    require(positions == sorted(positions), "Расположите новые поручения в порядке появления в речи")
    require(set(items) == set(assigned), f"Нет решений для {sorted(set(items) - set(assigned))}")
    plan["dispositions"] = [assigned[k] for k in items]
    if ph.manual_guard_version(info):
        plan["manual_guard_version"] = ph.manual_guard_version(info)
        plan["manual_conflicts"] = history_index.manual_conflicts(root, data, plan)
    ph.validate_plan(plan, (case / TEXT / "transcript.txt").read_bytes(), project=True)
    ph._check_chronology(data, plan, runs)
    return plan, coverage_md


def _review_inputs(case):
    files = [p for folder in (ITEMS, TEXT) for p in (case / folder).rglob("*") if p.is_file()]
    files.extend(p for p in (case / INPUT).glob("*.json") if p.is_file())
    files.extend([case / "manifest.json", case / "source-manifest.json",
                  case / REVIEWS / "independent-items.json", case / REVIEWS / "independent-items.sha256"])
    return digest({p.relative_to(case).as_posix(): sha256(p) for p in files})


def _current(case):
    state = load(case / "processing-state.json")
    require(state["stage"] == "review", "Нет зафиксированной версии проверки")
    require(_review_inputs(case) == state.get("review_inputs_sha256"),
            "Изменены входные материалы проверки. Для новой редакции используйте reopen.")
    bundle = load(case / ITEMS / "review-input.json")
    require(digest(bundle) == state["version"], "Изменена версия черновика")
    for role, expected in state["reports"].items():
        file = case / REVIEWS / f"review-{role}.json"
        require(file.is_file() and sha256(file) == expected, f"Нарушена принятая проверка {role}")
    return state, bundle


def verify_progress(case, *, allow_legacy=False):
    """Validate checkpointed inputs without accepting files left by an interrupted write."""
    state = load(case / "processing-state.json")
    require(state["stage"] in {"independent_ready", "review"}, "Нет незавершённых проверок")
    info = load(case / "manifest.json")
    rows = _entries(case, info)
    blind, _ = _blind(case, info, rows)
    if state["stage"] == "review":
        if allow_legacy and "review_inputs_sha256" not in state and "reports" not in state:
            # Only for archiving an old draft before reopening. Never accept
            # its unsealed reports as reviews of a new version.
            bundle = load(case / ITEMS / "review-input.json")
            require(digest(bundle) == state["version"] and bundle["independent_sha256"] == digest(blind),
                    "Архивный черновик не соответствует своей версии или независимому извлечению")
            return {"independent_sha256": digest(blind), "reports": {}, "legacy": True}
        state, bundle = _current(case)
        require(bundle["independent_sha256"] == digest(blind), "Изменилась независимая версия")
        for role in state["reports"]:
            _report(case, role, load(case / REVIEWS / f"review-{role}.json"), rows, info, bundle)
    return {"independent_sha256": digest(blind), "reports": state.get("reports", {})}


def prepare(root, case, draft):
    info = flow.ensure_inputs(root, case)
    state = load(case / "processing-state.json")
    require(info["mode"] == "update" and state["stage"] in {
            "independent_ready", "review"}, "Для проверки нужна книга и независимое извлечение")
    rows = _entries(case, info)
    blind, _ = _blind(case, info, rows)
    require(_agent(draft) != _agent(blind), "Автор и проверяющий полноту должны быть независимы")
    plan, coverage = _compile(root, case, info, rows, draft)
    bundle = {"draft": draft, "plan": plan, "independent_sha256": digest(blind)}
    version = digest(bundle)
    folder = case / ITEMS
    if state["stage"] == "review":
        _current(case)
        require(state["version"] == version, "Уже принят другой черновик. Для новой редакции используйте reopen.")
    put(folder / "review-input.json", bundle, immutable=True)
    put(folder / "items.json", plan["items"], immutable=True)
    put(folder / "constraints.json", plan["constraints"], immutable=True)
    put(folder / "coverage.md", coverage, immutable=True)
    put(folder / "task-matching.json", plan["operations"], immutable=True)
    put(folder / "review-version.txt", version + "\n", immutable=True)
    if state["stage"] != "review":
        checkpoint(root, case, "review", version=version, review_inputs_sha256=_review_inputs(case),
                   independent_sha256=digest(blind), reports={})
    return {"version": version, "items": len(plan["items"]), "paragraphs": len(rows),
            "operations": len(plan["operations"]), "independent_sha256": digest(blind),
            **({"manual_conflicts": plan["manual_conflicts"]} if ph.manual_guard_version(plan) else {})}


def _manual_acknowledgements(plan, report, *, final=False):
    """A matching reviewer must identify the exact proposed replacement and proof."""
    acknowledgements = report.get("manual_conflicts", {})
    require(isinstance(acknowledgements, dict), "Ручные правки: неверные подтверждения")
    if not ph.manual_guard_version(plan):
        require(not acknowledgements, "Ручные правки: защита не активирована")
        return
    conflicts = {c["id"]: c for c in plan["manual_conflicts"]}
    if not final:
        require(set(acknowledgements) <= set(conflicts), "Ручные правки: неизвестный конфликт")
    for key in conflicts:
        conflict = conflicts[key]
        ack = acknowledgements.get(key)
        if ack is not None:
            require(isinstance(ack, dict) and set(ack) == {"decision", "basis", "conflict"}
                    and ack["decision"] in {"allow", "exception"} and filled(ack["basis"])
                    and ack["conflict"] == conflict
                    and conflict["id"] == "manual-" + digest({k: v for k, v in conflict.items() if k != "id"}),
                    "Ручные правки: подтверждение не совпадает с конфликтом")
        if final:
            require(conflict["match"] != "unresolved" and ack is not None and ack["decision"] == "allow"
                    and filled(conflict["chronology"]) and conflict["field_evidence"],
                    "Ручные правки: нужна независимая проверка конкретного изменения или исключение")


def _report(case, role, doc, rows, info, bundle):
    require(role in ROLES and filled(doc.get("agent")), "Не указан проверяющий")
    version = digest(bundle)
    require(doc["version"] == version, "Замечания относятся к другой версии")
    plan = bundle["plan"]
    ids = {x["id"] for x in plan["items"]}
    require(_agent(doc) != _agent(bundle["draft"]), "Проверяющий совпадает с автором")
    blind, extracted = _blind(case, info, rows)
    require((_agent(doc) == _agent(blind)) == (role == "completeness"),
            "Автор независимого извлечения делает только проверку полноты")
    required = set(range(1, len(rows) + 1)) if role == "completeness" else ids
    require(_refs(doc["checked"], "Повтор или неверный тип в checked", number=role == "completeness",
                  empty=True) == required, "Неполная проверка " + role)
    require(filled(doc["conclusion"]), "Нужен вывод проверки")
    findings = _unique(doc["findings"], "замечаний")
    targets = {record["id"]: record for record in plan["items"] + plan["constraints"]}
    require(not findings.keys() & targets.keys(), "ID замечания совпадает с пунктом или ограничением")
    for finding in findings.values():
        require(filled(finding["finding"]) and filled(finding["proposal"]), "Замечание без предмета или предложения")
        _refs(finding["item_ids"], "Неизвестный или повторный пункт в замечании", allowed=ids, empty=True)
        _citations(rows, finding["evidence"])
    if role == "completeness":
        require(doc["agent"] == blind["agent"] and doc["independent_sha256"] == digest(blind)
                and bundle["independent_sha256"] == digest(blind), "Изменилось самостоятельное извлечение")
        require(isinstance(doc["matches"], dict) and doc["matches"].keys() == extracted.keys(),
                "Не все находки сопоставлены")
        targets.update(findings)
        for key, refs in doc["matches"].items():
            _refs(refs, "Независимая находка без сопоставления или замечания", allowed=targets.keys())
            clues = _citations(rows, extracted[key]["evidence"])
            positions = [_quote_positions(rows, clue) for clue in clues]
            covered = [set() for _ in clues]
            flagged = set()
            for ref in refs:
                # A finding flags a problem; partial overlap may localise it.
                # Positive matches must collectively cover the independent quote,
                # not just share a name or other isolated phrase.
                cited = _citations(rows, targets[ref]["evidence"])
                shared = set()
                for i, clue in enumerate(clues):
                    if ref in findings:
                        if any(_intersects(rows, clue, e) for e in cited):
                            flagged.add(i)
                            shared.add(i)
                    else:
                        for e in cited:
                            if e["paragraph"] != clue["paragraph"]:
                                continue
                            overlap = positions[i] & _quote_positions(rows, e)
                            if overlap:
                                covered[i].update(overlap)
                                shared.add(i)
                require(shared, f"Находка {key} и {ref}: нет достаточного совпадения цитат; оформите замечание")
            missing = {i for i, needed in enumerate(positions)
                       if i not in flagged and (not needed or not needed <= covered[i])}
            require(not missing, f"Не сопоставлены все цитаты находки {key}; оформите замечание")
    if role == "matching":
        targets = {x["row"] for x in plan["operations"] if "row" in x}
        checked = _refs(doc["rows"], "Неизвестный или повторный номер строки", number=True, empty=True)
        available = {record["row"] for record in load(case / INPUT / "rows.json")}
        require(targets <= checked <= available and doc.get("book_sha256") == info["workbook_sha256"],
                "Проверьте каждую изменяемую строку по текущей книге")
        require(filled(doc.get("chronology")), "Отдельно проверьте хронологию фактов в книге")
        _manual_acknowledgements(plan, doc)
    elif "manual_conflicts" in doc:
        raise ValueError("Ручные правки подтверждает только независимая проверка строк")
    return findings


def report(root, case, role, doc):
    state, bundle = _current(case)
    info = flow.ensure_inputs(root, case)
    rows = _entries(case, info)
    findings = _report(case, role, doc, rows, info, bundle)
    path = case / REVIEWS / f"review-{role}.json"
    for other in ROLES:
        other_file = case / REVIEWS / f"review-{other}.json"
        if other != role and other_file.exists():
            previous = load(other_file)
            require(_agent(previous) != _agent(doc), "Нужны три разных проверяющих")
            require(not {x["id"] for x in previous["findings"]} & findings.keys(),
                    "Нужны уникальные номера замечаний от разных агентов")
    put(path, doc, immutable=True)
    reports = {**state["reports"], role: sha256(path)}
    if reports != state["reports"]:
        checkpoint(root, case, "review", version=state["version"], review_inputs_sha256=state["review_inputs_sha256"],
                   independent_sha256=bundle["independent_sha256"], reports=reports)
    return {"role": role, "findings": len(findings), "sha256": reports[role]}


def _proofs(root, source, op, check, rows, unresolved):
    """Resolve each WAV to a quoted utterance and the exact set of supported fields."""
    expected = defaultdict(set)
    for field, citations in op["field_evidence"].items():
        for clue in citations:
            expected[_quote_key(clue)].add(field)
    proofs, clips = [], []
    require(isinstance(check["proofs"], list) and len(check["proofs"]) == len(expected),
            "Нужно по одному звуковому доказательству каждой цитаты операции")
    for proof in check["proofs"]:
        number = proof["paragraph"]
        require(type(number) is int and 1 <= number <= len(rows), "Неверный номер абзаца переслушивания")
        entry = rows[number - 1]
        whole = [entry["start_ms"], entry["end_ms"]]
        interval = proof.get("interval", whole)
        require(isinstance(interval, list) and len(interval) == 2, "Ожидается интервал [начало, конец]")
        a, b = interval
        require(type(a) is type(b) is int and whole[0] <= a < b <= whole[1],
                "Сверенный интервал вне реплики")
        quote, fields = proof.get("quote"), proof.get("fields")
        if len(op["evidence"]) == 1 and interval == whole:
            # Compatibility with single-quote reports covering the whole utterance.
            if "quote" not in proof:
                quote = op["evidence"][0]["quote"]
            if "fields" not in proof:
                fields = check["fields"]
        require(filled(quote) and (number, quote) in expected, "Нет точной или повторно указана проверенная цитата")
        require(_refs(fields, "Нужны поля для цитаты") == expected.pop((number, quote)),
                "Поля звукового доказательства расходятся с field_evidence")
        if interval != whole:
            require(filled(proof.get("basis")) and entry["text"].count(quote) == 1,
                    "Для части реплики укажите однозначную цитату и основание границ")
        source_text.require_clear_quote(entry, quote, unresolved)
        source_text.require_clear_interval(entry, a, b, unresolved, quote)
        _refs(proof["clips"], "Пустой или повторный путь WAV")
        files = listening.clip_proofs(root, source, proof["clips"], a, b)
        require(all(f["source_sha256"] == entry["source_sha256"] for f in files),
                "Звук и цитата относятся к разным оригиналам")
        for file in files:
            if file not in clips:
                clips.append(file)
        proofs.append({**proof, "quote": quote, "fields": fields, "interval": interval})
    require(not expected, "Не все цитаты проверены по звуку")
    return {**check, "proofs": proofs, "files": clips}


def _legacy_proofs(root, source, op, check, rows):
    """Reproduce hashes of previously published, paragraph-level audio reviews only."""
    require({x["paragraph"] for x in check["proofs"]} == {e["paragraph"] for e in op["evidence"]},
            "Неполная архивная сверка")
    clips = []
    for proof in check["proofs"]:
        entry = rows[proof["paragraph"] - 1]
        a, b = proof.get("interval", [entry["start_ms"], entry["end_ms"]])
        require(type(a) is type(b) is int and entry["start_ms"] <= a < b <= entry["end_ms"],
                "Архивный интервал вне реплики")
        clips.extend(listening.clip_proofs(root, source, proof["clips"], a, b))
    return {**check, "files": clips}


def _critical(root, case, info, plan, checks, rows, *, archived=False):
    require(isinstance(checks, list), "critical_fields должен быть списком")
    if info["kind"] == "text":
        require(not checks, "У текстового источника нет проверок звука")
        return {"audio": False, "reason": "Передана готовая расшифровка без записи"}
    source = flow.audio_case(root, info)
    unresolved = load(case / TEXT / "unresolved.json")
    targets = {op["task_id"]: op for op in plan["operations"]}
    require({x["task_id"] for x in checks} == set(targets)
            and len(checks) == len(targets), "Не все операции перепроверены по звуку")
    details = []
    for check in checks:
        op = targets[check["task_id"]]
        require(_refs(check["fields"], "Неверные поля проверки") == _fields(op) and check.get("confirmed") is True
                and filled(check["conclusion"]) and filled(check["agent"]), "Не все поля подтверждены по звуку")
        if archived and "field_evidence" not in op:
            details.append(_legacy_proofs(root, source, op, check, rows))
        else:
            details.append(_proofs(root, source, op, check, rows, unresolved))
    return {"audio": True, "checks": details}


def _affected(old, new):
    def keyed(plan):
        indexed = {item["id"]: {"item": item} for item in plan["items"]}
        for k in ("constraints", "context", "exceptions", "operations"):
            for entry in plan[k]:
                if k == "operations" and entry["op"] == "ADD":
                    # Inserting an earlier, missed task renumbers later new IDs.
                    entry = {key: value for key, value in entry.items() if key != "task_id"}
                ids = (entry["items"] if k == "operations" else entry["linked_items"] if k == "constraints"
                       else [entry["id"]])
                for i in ids:
                    indexed[i].setdefault(k, []).append(entry)
        return indexed
    a, b = keyed(old), keyed(new)
    return {i for i in set(a) | set(b) if a.get(i) != b.get(i)}


def _adjudicate(doc, findings, old, plan, rows):
    decisions = doc["adjudication"]
    require(isinstance(decisions, list) and {x["finding_id"] for x in decisions} == set(findings)
            and len(decisions) == len(findings), "Не все замечания разобраны ровно один раз")
    affected = _affected(old, plan)
    addressed = set()
    outcomes = {d["item"]: d["result"] for d in plan["dispositions"]}
    old_items = {x["id"] for x in old["items"]}
    require(old_items <= set(outcomes), "Нельзя стирать пункт после проверки. Сохраните его исход и основание.")
    require({x["id"] for x in old["constraints"]} <= {x["id"] for x in plan["constraints"]},
            "Нельзя терять исходное ограничение. Отразите его уточнение или исключение.")
    by_item = {x["id"]: list(x["evidence"]) for x in plan["items"]}
    for constraint in plan["constraints"]:
        for ref in constraint["linked_items"]:
            by_item[ref].extend(constraint["evidence"])
    for entry in decisions:
        key = entry["finding_id"]
        ids = _refs(entry["affected_items"], "Некорректные пункты разбора " + key, empty=True)
        require(entry["decision"] in {"ACCEPT", "REJECT", "EXCEPTION"} and filled(entry["reason"])
                and ids <= set(outcomes) and ids >= set(findings[key]["item_ids"]), "Неполный разбор " + key)
        if entry["decision"] == "EXCEPTION":
            require(any(outcomes[i] == "EXCEPTION" for i in ids), "Не сохранено исключение " + key)
        if entry["decision"] == "ACCEPT":
            require(ids & affected, "Принято замечание без адресного исправления " + key)
        if entry["decision"] != "REJECT":
            require(ids, "Не указаны затронутые пункты " + key)
            citations = _citations(rows, findings[key]["evidence"])
            relevant = {i for i in ids if any(_intersects(rows, a, b) for a in citations for b in by_item[i])}
            require(relevant and (ids - old_items) <= relevant, "Замечание не связано с цитатами исправления " + key)
            implicated = relevant | set(findings[key]["item_ids"])
            related = {ref for p in (old, plan) for op in p["operations"]
                       if implicated.intersection(op["items"]) for ref in op["items"]}
            require(ids <= implicated | related, "Затронут посторонний пункт при разборе " + key)
            if entry["decision"] == "EXCEPTION":
                require(any(outcomes[i] == "EXCEPTION" for i in relevant),
                        "Исключение не содержит доказательства замечания " + key)
            addressed |= ids
    require(affected <= addressed, "Внесены изменения, не связанные с замечаниями")
    require(affected or old["summary"] == plan["summary"], "Сводка изменена без разбора замечания")
    recheck = doc.get("recheck", {})
    require(isinstance(recheck, dict) and set(recheck) == affected and all(filled(v) for v in recheck.values()),
            "Нужна адресная повторная проверка изменённых пунктов")


def review_files(case):
    paths = [case / "manifest.json", case / "source-manifest.json", case / "processing-input.json"]
    paths = [p for p in paths if p.is_file()]
    for folder in (INPUT, TEXT, ITEMS, REVIEWS, DECISIONS):
        paths.extend(p for p in (case / folder).rglob("*") if p.is_file()
                     and "aliases" not in p.relative_to(case / folder).parts)
    return {path.relative_to(case).as_posix(): sha256(path) for path in sorted(paths)}


def decide(root, case, doc):
    state, bundle = _current(case)
    require(set(state["reports"]) == set(ROLES), "Сначала примите три проверки")
    info = flow.ensure_inputs(root, case)
    quality = listening.verify(root, case)
    rows = _entries(case, info)
    require(digest(bundle) == state["version"] == doc["version"], "Версия материалов изменилась")
    before, _ = _compile(root, case, info, rows, bundle["draft"])
    require(before == bundle["plan"], "Черновик и исходные кандидаты расходятся")
    agents, findings, reviews = set(), {}, {}
    for role in ROLES:
        file = case / REVIEWS / f"review-{role}.json"
        require(file.is_file(), f"Нет проверки {role}")
        report_doc = load(file)
        current = _report(case, role, report_doc, rows, info, bundle)
        require(not findings.keys() & current.keys(), "Нужны уникальные номера замечаний от разных агентов")
        findings.update(current)
        agents.add(_agent(report_doc))
        reviews[role] = sha256(file)
    require(len(agents) == 3 and reviews == state["reports"], "Изменились проверки или авторы")
    final = doc.get("corrected", bundle["draft"])
    require(final["agent"] == bundle["draft"]["agent"], "Нельзя менять автора по ходу проверки")
    plan, coverage = _compile(root, case, info, rows, final)
    _adjudicate(doc, findings, before, plan, rows)
    _manual_acknowledgements(plan, load(case / REVIEWS / "review-matching.json"), final=True)
    if before["items"] == plan["items"] and before["constraints"] == plan["constraints"]:
        require(final["coverage"] == bundle["draft"]["coverage"], "Покрытие изменено без изменения извлечения")
    critical = _critical(root, case, info, plan, doc.get("critical_fields", []), rows)
    checks = {"review_version": doc["version"], "reviews": reviews, "audio": digest(quality), "field_evidence": 1,
              "critical": digest(critical), "independent": bundle["independent_sha256"],
              "adjudication": digest(doc), "source_map": info["map_sha256"]}
    plan["verification"] = checks
    put(case / REVIEWS / "adjudication.json", doc, immutable=True)
    put(case / REVIEWS / "critical-fields.json", critical, immutable=True)
    put(case / REVIEWS / "review-audio.json", quality, immutable=True)
    put(case / DECISIONS / "decisions.json", plan, immutable=True)
    put(case / DECISIONS / "coverage.md", coverage, immutable=True)
    put(case / DECISIONS / "final-extraction.json", final, immutable=True)
    put(case / DECISIONS / "evidence.json", {x["id"]: x["evidence"] for x in plan["items"] + plan["constraints"]},
        immutable=True)
    for key, name in (("exceptions", "exceptions"), ("context", "context"), ("operations", "applied")):
        put(case / DECISIONS / (name + ".json"), plan[key], immutable=True)
    outcomes = Counter(x["result"] for x in plan["dispositions"])
    validation = {"paragraphs": len(rows), "items": len(plan["items"]), "outcomes": dict(outcomes),
                  "operations": len(plan["operations"]), "reviews": len(reviews), "findings": len(findings),
                  "plan_sha256": digest(plan)}
    put(case / VALIDATION / "coverage-validation.json", validation, immutable=True)
    put(case / VALIDATION / "audio-validation.json", quality, immutable=True)
    hashes = review_files(case)
    put(case / VALIDATION / "reviewed-files.json", hashes, immutable=True)
    checkpoint(root, case, "decided", reviewed_sha256=digest(hashes), plan_sha256=digest(plan))
    return validation


def verified_plan(root, case):
    state = load(case / "processing-state.json")
    require(state["stage"] in {"decided", "pending", "published"}, "Применять можно только проверенные решения")
    files = load(case / VALIDATION / "reviewed-files.json")
    require(review_files(case) == files and digest(files) == state["reviewed_sha256"],
            "Материалы изменились после проверки")
    plan = load(case / DECISIONS / "decisions.json")
    require(digest(plan) == state["plan_sha256"], "Решения отличаются от одобренной версии")
    require(plan["verification"].get("field_evidence") == 1 or state["stage"] == "published",
            "До публикации необходима актуальная проверка связей полей с цитатами")
    ph.validate_plan(plan, (case / TEXT / "transcript.txt").read_bytes(), project=True)
    quality = listening.verify(root, case)
    require(plan["verification"]["audio"] == digest(quality), "Не совпадает отчёт о качестве")
    info = load(case / "manifest.json")
    require(ph.task_match_version(plan) == ph.task_match_version(info),
            "Версия сопоставления поручений отличается от основания")
    require(ph.manual_guard_version(plan) == ph.manual_guard_version(info),
            "Версия защиты ручных правок отличается от основания")
    identity = flow.event_identity(root, case, info)
    require(("event_identity" in plan) == (identity is not None)
            and (identity is None or (plan["event_identity"] == identity and
                 plan.get("source_logical_sha256") == ph.logical_source_sha256(
                     (case / TEXT / "transcript.txt").read_bytes()))),
            "Идентичность встречи отличается от принятого источника")
    doc = load(case / REVIEWS / "adjudication.json")
    require(plan["verification"]["adjudication"] == digest(doc)
            and plan["verification"]["source_map"] == info["map_sha256"],
            "Решения отличаются от разбора замечаний или исходной карты")
    validation = load(case / VALIDATION / "coverage-validation.json")
    reports = plan["verification"]["reviews"]
    require(validation == {"paragraphs": info["paragraphs"], "items": len(plan["items"]),
                           "outcomes": dict(Counter(x["result"] for x in plan["dispositions"])),
                           "operations": len(plan["operations"]), "reviews": len(reports),
                           "findings": sum(len(load(case / REVIEWS / f"review-{r}.json")["findings"])
                                           for r in ROLES), "plan_sha256": digest(plan)}
            and set(reports) == set(ROLES) and all(sha256(case / REVIEWS / f"review-{r}.json") == reports[r]
                                                   for r in ROLES)
            and load(case / VALIDATION / "audio-validation.json") == quality,
            "Изменились итоги покрытия, проверок или контроля звука")
    if ph.manual_guard_version(plan):
        basis = local(root, info["workbook_copy"]).read_bytes()
        require(history_index.manual_conflicts(root, basis, plan) == plan["manual_conflicts"],
                "Ручные правки: изменился список конфликтов")
        _manual_acknowledgements(plan, load(case / REVIEWS / "review-matching.json"), final=True)
    rows = _entries(case, info)
    result = _critical(root, case, info, plan, doc.get("critical_fields", []), rows,
                       archived=state["stage"] == "published")
    require(digest(result) == plan["verification"]["critical"], "Изменены звуковые доказательства")
    return plan

