"""Read-only agenda and assignment projections from verified archive and current bytes."""
from collections import defaultdict
import re

import history_index as hi
import protocol_history as ph
from display_markdown import literal_markdown
from mp_io import META, local, require, safe_tree

_STATUS = {"-", "в работе", "не выполнено", "постоянно"}
_OFF = re.compile(r"(?im)^\s*(?:контроль:\s*)?снято с контроля:\s*неактуально\b")
_BUSINESS = set("CDEFGIJ")


def _pending_guard(root):
    folder = local(root, META + "/recovery/pending-publications")
    safe_tree(folder)
    require(not any(folder.glob("*.json")), "Сначала завершите ожидающую публикацию через resume")


def _snapshot(history, as_of):
    _pending_guard(history.root)
    current = local(history.root, ph.CURRENT_NAME)
    require(not current.exists() or current.is_file(), "Путь текущей книги не является файлом")
    status, _, data = history.current()
    require(status != "pending", "Сначала завершите ожидающую публикацию через resume")
    pending = []
    if data is None:
        require(history.book is not None, "Нет актуальной книги или проверенного архивного снимка")
        book, ids = history.book, history.ids
        path = history.meetings[-1]["after_snapshot"]
    else:
        ph.validate_workbook_profile(data)
        book = hi._Book(data)
        path = ph.CURRENT_NAME
        if not history.book:
            ids = hi._initial_ids(book)
        elif status == "modified":
            changes, ids = hi._difference(history.book, book, history.ids)
            pending = [dict(e, kind="external_pending", op="EXTERNAL", selected=None,
                            meeting_id=None, meeting_date=None, run=None, evidence=[], source=None,
                            before_snapshot=history.meetings[-1]["after_snapshot"],
                            after_snapshot=ph.CURRENT_NAME)
                       for e in changes]
            status = "external_pending"
        else:
            ids = history.ids
    return book, ids, pending, dict(path=path, sha256=book.sha, state=status, as_of=as_of)


def _owner(value):
    if not value or not value.strip() or value.strip().casefold() == "не установлен":
        return "unknown"
    # Preserve the exact cell, including punctuation/spacing. A list is not split.
    return "joint" if re.search(r"[,;\n]", value) else "exact"


def _event_info(event, history, cache):
    value = {k: event.get(k) for k in ("kind", "run", "meeting_id", "meeting_date",
        "field", "before", "after", "before_date", "after_date", "source", "evidence",
        "evidence_scope", "selected", "corrects_run", "before_snapshot", "after_snapshot")}
    value["formula_sides"] = []
    for side in ("before", "after"):
        if _field_formula(history, event, cache, side):
            value[side] = value[side + "_date"] = None
            value["formula_sides"].append(side)
    return value


def _field_formula(history, event, cache, side):
    path = event.get(side + "_snapshot")
    if not path:
        return False
    if path not in cache:
        cache[path] = set(hi._Book(local(history.root, path).read_bytes()).formulas)
    n = event.get("previous_row", event["row"]) if side == "before" else event["row"]
    return (n, event["field"]) in cache[path]


def _confirmed_field(history, event, cache):
    # _Book.calendar alone reads caches; require literals in BOTH archived snapshots.
    return all(event.get(side + "_snapshot") and not _field_formula(history, event, cache, side)
               for side in ("before", "after"))


def _comment_evidence(comment, events, history, cache):
    # The latest selected J change must match this exact literal cell. Older
    # quotations do not justify a manual replacement or a formula cache.
    unknown = dict(kind="unknown", source=None, evidence=[])
    if not comment:
        return unknown
    event = next((e for e in reversed(events) if e["field"] == "J"), None)
    if event is None or event.get("after") != comment or _field_formula(history, event, cache, "after"):
        return unknown
    kind = event["kind"]
    if kind not in {"meeting", "correction"}:
        return dict(kind=kind, source=None, evidence=[])
    if not event.get("source") or not event.get("evidence"):
        return unknown
    return _event_info(event, history, cache)


def _events(history, pending):
    order = list(dict.fromkeys(m["meeting_id"] for m in history.meetings
                               if m["kind"] == "meeting" and m["meeting_id"]))
    positions = {m: n for n, m in enumerate(order)}
    by_task = defaultdict(list)
    for event in history.events + pending:
        if (event.get("task_id") and event.get("field") in _BUSINESS
                and event.get("change", "cell") == "cell" and event.get("selected") is not False):
            by_task[event["task_id"]].append(event)
    return order, positions, by_task


def _exceptions(history, order):
    if not order:
        return None, []
    meeting = order[-1]
    revision = next(m for m in reversed(history.meetings) if m["meeting_id"] == meeting)
    result = []
    for event in history.decisions:
        if event["run"] == revision["run"] and event["result"] == "EXCEPTION":
            result.append({k: event.get(k) for k in ("item", "task_id", "meeting_id", "meeting_date",
                "run", "source", "detail", "extracted", "evidence", "corrects_run")})
    return {k: revision.get(k) for k in ("meeting_id", "meeting_date", "run", "kind", "source",
                                         "corrects_run")}, result


def project(root, *, as_of, agenda=False, near_days=7, stale_meetings=3):
    today = hi._iso(as_of)
    require(type(near_days) is int and near_days >= 0, "near-days должен быть неотрицательным целым")
    require(type(stale_meetings) is int and stale_meetings > 0, "stale-meetings должен быть положительным целым")
    history = hi._history(root)
    hi._publication_notes(history)
    book, ids, pending, snapshot = _snapshot(history, as_of)
    order, positions, events = _events(history, pending)
    cache = {snapshot["path"]: set(book.formulas)}
    groups, uncertain = defaultdict(list), []
    for n, row in sorted(book.tasks.items()):
        formulas = [f for f in "BCDFIJ" if (n, f) in book.formulas]
        owner = None if "C" in formulas else row.get("C")
        title = None if "D" in formulas else row.get("D")
        status = None if "I" in formulas else row.get("I")
        comment = None if "J" in formulas else row.get("J")
        normalized = (status or "").strip().casefold()
        if normalized == "выполнено" or (comment and _OFF.search(comment)):
            continue
        due = None if "F" in formulas else book.calendar(n, "F")
        days = (hi._iso(due) - today).days if due else None
        due_kind = ("unknown" if days is None else "overdue" if days < 0 else
                    "today" if days == 0 else "near" if days <= near_days else "later")
        task = ids[n]
        task_events = events[task]
        confirmed = [e for e in task_events if e["kind"] == "meeting"
                     and e.get("meeting_id") in positions and _confirmed_field(history, e, cache)]
        last = max((positions[e["meeting_id"]] for e in confirmed), default=None)
        baseline = any(e["kind"] == "baseline" for e in task_events)
        stale_basis = "meeting" if last is not None else "baseline" if baseline else None
        stale = len(order) - last - 1 if last is not None else len(order) if baseline else None
        transfers = [e for e in confirmed if e["field"] == "F" and e.get("op") != "ADD"
                     and e.get("before_date") and e.get("after_date")
                     and e["before_date"] != e["after_date"]]
        separate = [_event_info(e, history, cache) for e in task_events if e["kind"] in
                    {"correction", "external", "external_pending"}]
        reasons = []
        if due_kind in {"overdue", "today", "near", "unknown"}:
            reasons.append(due_kind)
        if transfers:
            reasons.append("meeting_transfers")
        if stale is not None and stale >= stale_meetings:
            reasons.append("stale_meetings")
        if stale is None:
            reasons.append("no_confirmed_meeting_change")
        if _owner(owner) == "unknown":
            reasons.append("owner_unknown")
        if comment and any(line.startswith("Условия:") for line in comment.splitlines()):
            reasons.append("conditions")
        item = dict(task_id=task, row=n, title=title, owner=owner, status=status,
                    due=due, due_kind=due_kind, days_until_due=days, comment=comment,
                    formula_fields=formulas, meeting_transfers=[_event_info(e, history, cache) for e in transfers],
                    stale_meetings=stale, stale_basis=stale_basis, reasons=reasons, other_changes=separate,
                    comment_evidence=_comment_evidence(comment, task_events, history, cache))
        if normalized not in _STATUS or "J" in formulas or "D" in formulas or "B" in formulas:
            uncertain.append(item)
        elif not agenda or any(r != "no_confirmed_meeting_change" for r in reasons):
            groups[(_owner(owner), owner)].append(item)
    # D formulas with empty caches cannot be identified as actual tasks; expose their rows separately.
    for n, f in sorted(book.formulas):
        if f == "D" and n >= 9 and n not in book.tasks:
            uncertain.append(dict(row=n, task_id=None, title=None, owner=None, status=None,
                                  due=None, due_kind="unknown", comment=None, formula_fields=["D"],
                                  meeting_transfers=[], stale_meetings=None, stale_basis=None, reasons=["formula_without_task_value"],
                                  other_changes=[], comment_evidence=dict(kind="unknown", source=None, evidence=[])))
    rank = {"overdue": 0, "today": 1, "near": 2, "unknown": 3, "later": 4}
    def sort_task(t):
        return rank[t["due_kind"]], t["due"] or "", t["row"], t["task_id"] or ""
    result = dict(snapshot=snapshot, groups=[dict(owner=owner, owner_kind=kind,
        tasks=sorted(tasks, key=sort_task)) for (kind, owner), tasks in sorted(
        groups.items(), key=lambda entry: (entry[0][0], entry[0][1] is not None, entry[0][1] or ""))],
        uncertain_tasks=sorted(uncertain, key=sort_task),
        scope="Текущее состояние книги, не реконструкция прошлой даты. Просрочка не доказывает невыполнение.",
        meeting_order_basis="Порядок отдельных опубликованных встреч Excel, исправления и текстовые расшифровки без книги не считаются.",
        near_days=near_days, stale_threshold=stale_meetings)
    if agenda:
        result["latest_meeting"], result["exceptions"] = _exceptions(history, order)
        included = [t for g in result["groups"] for t in g["tasks"]]
        result["counts"] = {kind: sum(t["due_kind"] == kind for t in included)
                            for kind in ("overdue", "today", "near", "unknown", "later")}
        result["counts"].update(tasks=len(included), uncertain=len(uncertain),
                                exceptions=len(result["exceptions"]))
    # Optimistic read-only consistency check: refuse a changing project, no
    # coordinator lock creation or log writes. This is a snapshot, not a live view.
    require(hi._read_runs(history.root) == history.runs,
            "История изменилась во время чтения; повторите отчёт")
    _, current_sha, _ = history.current()
    require(current_sha == (None if snapshot["state"] == "missing" else snapshot["sha256"]),
            "Рабочая книга изменилась во время чтения; повторите отчёт")
    _pending_guard(history.root)
    return result


def markdown(result, agenda):
    # No user-controlled Markdown syntax or raw newlines. Entities escape punctuation,
    # including URL separators, and the renderer can never create headings/lists from data.
    def lit(value):
        return literal_markdown("—" if value is None else str(value).replace("\n", " / ").replace("\r", " "))
    shot = result["snapshot"]
    state_labels = {"external_pending": "ручные изменения не включены в историю",
                    "missing": "рабочая книга отсутствует, архив",
                    "match": "совпадает с последним проверенным архивом",
                    "no_history": "текущая книга без истории"}
    lines = ["# Повестка планёрки" if agenda else "# Персональные списки поручений",
             "", f"Дата сравнения: {lit(shot['as_of'])}; источник: {lit(shot['path'])}; состояние: {lit(state_labels[shot['state']])}.",
             f"SHA-256: {lit(shot['sha256'])}", "", result["scope"], result["meeting_order_basis"], ""]
    labels = {"overdue":"просрочено", "today":"сегодня", "near":"ближайший срок",
              "unknown":"календарный срок неизвестен", "later":"позднее", "meeting_transfers":"срок менялся на встречах",
              "stale_meetings":"нет подтверждённых изменений в последующих встречах",
              "no_confirmed_meeting_change":"нет известного изменения на встрече",
              "owner_unknown":"ответственный не установлен", "conditions":"есть условия исполнения",
              "formula_without_task_value":"формула без подтверждённого результата"}
    owners = {"unknown":"ответственный неизвестен", "joint":"совместное назначение", "exact":"точное поле C"}
    if shot["state"] == "external_pending":
        lines.append("Ручные изменения текущей книги ещё не включены в историю.")
    elif shot["state"] == "missing":
        lines.append("Рабочая книга отсутствует; показан последний проверенный архивный снимок.")
    if agenda:
        counts = result["counts"]
        lines.extend(["", f"Поручений: {counts['tasks']}; просрочено: {counts['overdue']}; сегодня: {counts['today']}; "
                     f"ближайшие: {counts['near']}; неизвестный срок: {counts['unknown']}; позднее: {counts['later']}.",
                     f"Требуют проверки отдельно: {counts['uncertain']}; исключений: {counts['exceptions']}. "
                     f"Ближайшие сроки: {result['near_days']} дн.; без изменений: {result['stale_threshold']} встреч.", ""])
    def task(t):
        lines.extend([f"- {lit(t['task_id'])} (строка {t['row']}): {lit(t['title'])}",
            f"  Ответственный: {lit(t['owner'])}; срок: {lit(t['due'])}; статус: {lit(t['status'])}; категория срока: {lit(labels[t['due_kind']])}.",
            f"  Комментарий и условия: {lit(t['comment'])}."])
        if agenda:
            lines.append(f"  Без подтверждённых изменений в последующих встречах: {lit(t['stale_meetings'])}; причины отбора: {lit(', '.join(labels[r] for r in t['reasons']))}.")
            if t["stale_basis"] == "baseline":
                lines.append("  Отсчёт от исходного снимка: прежняя история неизвестна.")
            comment_basis = t["comment_evidence"]
            if t["comment"]:
                if comment_basis["kind"] in {"meeting", "correction"}:
                    lines.append(f"  Основание комментария: {lit(comment_basis['source'])}.")
                    for proof in comment_basis["evidence"]:
                        lines.append(f"  Абзац {lit(proof.get('paragraph'))}: {lit(proof.get('quote'))}")
                else:
                    lines.append("  Для текущего комментария нет подтверждённой цитаты встречи.")
        if t["formula_fields"]:
            lines.append(f"  Формульные поля, значения не подтверждены: {lit(', '.join(t['formula_fields']))}.")
        if agenda:
            for e in t["meeting_transfers"] + t["other_changes"]:
                lines.append(f"  Изменение ({lit(e['kind'])}): {lit(e['field'])}, {lit(e['before_date'] or e['before'])} → {lit(e['after_date'] or e['after'])}; встреча {lit(e['meeting_id'])}, источник {lit(e['source'])}.")
                for proof in e["evidence"] or []:
                    lines.append(f"  Абзац {lit(proof.get('paragraph'))}: {lit(proof.get('quote'))}")
                if e['formula_sides']:
                    lines.append("  Сохранённое значение формулы не подтверждено и не показано.")
    for group in result["groups"]:
        lines.extend(["", f"## {lit(group['owner'])} ({lit(owners[group['owner_kind']])})", ""])
        for t in group["tasks"]:
            task(t)
    if not result["groups"]:
        lines.extend(["", "Нет поручений, подходящих под критерии отчёта."])
    if result["uncertain_tasks"]:
        lines.extend(["", "## Требуют проверки (не включены в подтверждённые действующие поручения)", ""])
        for t in result["uncertain_tasks"]:
            task(t)
    if agenda:
        latest = result["latest_meeting"]
        lines.extend(["", "## Исключения последней отдельной опубликованной встречи", "",
                      "Наличие исключения не доказывает, что вопрос по-прежнему открыт."])
        if latest:
            lines.append(f"Встреча {lit(latest['meeting_id'])}, дата {lit(latest['meeting_date'])}, версия {lit(latest['run'])}.")
        for e in result["exceptions"]:
            lines.append(f"- Пункт {lit(e['item'])}; источник {lit(e['source'])}.")
            for key, label in (("title", "Вопрос"), ("reason", "Причина"), ("risk", "Риск"),
                               ("recommendation", "Рекомендация")):
                if e["detail"].get(key):
                    lines.append(f"  {label}: {lit(e['detail'][key])}.")
            for proof in e["evidence"] or []:
                lines.append(f"  Абзац {lit(proof.get('paragraph'))}: {lit(proof.get('quote'))}")
        if not result["exceptions"]:
            lines.append("Нет исключений в выбранной версии.")
    return "\n".join(lines) + "\n"
