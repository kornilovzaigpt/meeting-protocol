"""Visible meeting outputs and a recoverable publication on top of protocol_history."""
from collections import Counter
import json
from pathlib import Path

import history_index
import comparisons
import listening
import project_flow as flow
import protocol_history as ph
import review
import vocabulary
from mp_io import (META, INPUT, TEXT, VALIDATION, PUBLICATION, REVIEWS, DECISIONS, load, local, optional,
                   relative, require, copy_checked, put, digest, sha256, moment, cell, checkpoint, event, safe_tree, filled)

MONTHS = "Январь Февраль Март Апрель Май Июнь Июль Август Сентябрь Октябрь Ноябрь Декабрь".split()
LATEST = "Последняя сводка.md"
FIELDS = dict(zip(ph.COLUMNS, ("Номер", "Ответственный", "Поручение", "Дата", "Срок",
                               "Прогноз", "Остаток", "Статус", "Комментарий", "Планёрка")))


def pending_file(root, case):
    return local(root, META + f"/recovery/pending-publications/{case.name}.json")


def _archive_name(info, *, only=False):
    key = info["meeting_id"]
    suffix = f"Совещание №{int(key[2:]):03}"
    day = info.get("meeting_date")
    if day:
        month = int(day[5:7])
        folder = f"{day[:4]}/{month:02} — {MONTHS[month-1]}/{day} — {suffix}"
    else:
        folder = f"Дата не установлена/{suffix}"
    if info.get("corrects_run") or info["case_id"].startswith("C-"):
        folder += f" — Исправление {info['case_id']}"
    if only:
        folder += " — " + ("Сверка" if info["mode"] == "check" else "Расшифровка")
    return "Архив совещаний/" + folder


def _evidence(lines, clues):
    for clue in clues:
        origin = f"Абзац {clue['paragraph']}"
        if clue.get("time_start"):
            origin += " · " + clue["time_start"]
            if clue.get("time_end"):
                origin += "–" + clue["time_end"]
        if clue.get("speaker"):
            origin += f" · {clue['speaker']}"
            if clue.get("speaker_status") == "tentative":
                origin += " (предположительно)"
        lines.extend(["", origin, ""])
        lines.extend("> " + s for s in clue["quote"].splitlines())
        lines.append("")


def _changes(records, info):
    lines = ["# Изменения протокола", ""]
    if info.get("corrects_run"):
        lines += [f"Исправление {info['corrects_run']}. {info['correction_reason']}", ""]
    if info.get("external_basis"):
        lines += ["В основание приняты внешние правки. Они учтены отдельно от поручений встречи.", ""]
    if not records:
        lines.append("Изменений в рабочей книге нет.")
    for row in records:
        kind = {"ADD": "Добавлено", "UPDATE": "Обновлено", "DELETE": "Удалено"}[row["op"]]
        lines.extend([f"## {kind} · {row['task_id']} · строка {row['row']}", "",
                      row.get("reason", ""), "", "| Поле | Раньше | Сейчас |", "|---|---|---|"])
        for col in ph.COLUMNS:
            a = row["before"].get(col)
            b = row["after"].get(col)
            if a != b:
                lines.append(f"| {FIELDS[col]} | {cell(a)} | {cell(b)} |")
        _evidence(lines, row["evidence"])
    return "\n".join(lines) + "\n"


def _exceptions(plan):
    lines = ["# Исключения", ""]
    if not plan["exceptions"]:
        lines += ["Нерешённых изменений протокола не зарегистрировано."]
    for item in plan["exceptions"]:
        lines += [f"## {item['title']}", "", item["reason"], "", f"**Риск** — {item['risk']}",
                  "", f"**Рекомендация** — {item['recommendation']}"]
        _evidence(lines, item["evidence"])
    return "\n".join(lines) + "\n"


def _unclear(case, entries):
    unresolved = load(case / TEXT / "unresolved.json")
    lines = ["# Неразборчивые фрагменты", ""]
    if not unresolved:
        lines += ["Отдельные неразборчивые места не отмечены. Это не гарантирует точность распознавания."]
    for question in unresolved:
        n = question["paragraph"]
        row = entries[n - 1]
        start = question.get("start_ms", row["start_ms"])
        end = question.get("end_ms", row["end_ms"])
        lines += [f"## Абзац {n} · {moment(start)}–{moment(end)}", "",
                  question["question"], "", "> " + row["text"].replace("\n", "\n> "), ""]
        if question.get("uncertain_quote"):
            lines += ["Участок с сомнительным чтением — " + question["uncertain_quote"], ""]
        for key, label in (("reason", "Наблюдение"), ("risk", "Риск"), ("recommendation", "Дальше")):
            if question.get(key):
                lines.extend([f"**{label}** — {question[key]}", ""])
        if question.get("variants"):
            lines.extend(["Варианты для проверки, не цитаты", ""] + ["- " + x for x in question["variants"]] + [""])
    return "\n".join(lines) + "\n"


def _quality(case, info, plan):
    q = load(case / TEXT / "transcription-coverage.json")
    lines = ["# Качество и полнота", "", f"Встреча {info['meeting_id']}. Абзацев в расшифровке — {q['paragraphs']}.", ""]
    if q["audio"]:
        lines += ["| Проверка | Результат |", "|---|---|",
                  f"| Длительность записи | {moment(q['duration_ms'])} |",
                  f"| Покрыто без двойного подсчёта | {moment(q['covered_ms'])} |",
                  f"| Пропуски на временной шкале | {len(q['gaps'])} |",
                  f"| Первичный проход | {q['primary_chunks']} из {q['chunk_count']} |",
                  f"| Независимый проход по звуку | {q['independent_chunks']} из {q['chunk_count']} |",
                  f"| Проверено стыков | {q['boundaries']} |",
                  f"| Удалено повторов в перекрытиях | {q['duplicates_removed']} |",
                  f"| Независимые находки | {q['independent_findings']} |",
                  f"| Расхождения | {q['discrepancies']} |",
                  f"| Разрешено | {q['resolved']} |", f"| Осталось неопределённостей | {q['unresolved']} |", ""]
        lines.extend(["- " + str(w) for w in q.get("warnings", [])])
        if info.get("parallel"):
            lines += ["", "Дополнительные дорожки имеют собственные шкалы. В длительность включена только основная."]
            alignment = load(case / TEXT / "comparison.json")["parallel"]
            for record in info["parallel"]:
                extra = alignment[record["sha256"]]
                lines += ["", f"**{record['original']}** · {extra['alignment']}", "", extra["result"]]
        if info.get("transcript_revision"):
            lines += ["", f"Версия после переслушивания — {info['transcript_revision']['number']}."]
        lines += ["", "Полное покрытие времени не гарантирует точность распознавания. "
                  "Независимые проходы одной моделью могут повторить ошибку. Процент точности без эталона не определён.", ""]
    else:
        lines.extend(["Передан текст без звука. Таймкоды и метки спикеров из экспорта не проверены по записи.",
                      f"Неразборчивых мест в тексте — {len(load(case / TEXT / 'unresolved.json'))}.", ""])
    if plan:
        stats = load(case / VALIDATION / "coverage-validation.json")
        counts = Counter(d["result"] for d in plan["dispositions"])
        require(stats["items"] == sum(counts.values()) == len(plan["items"]) and stats["outcomes"] == dict(counts),
                "Не сходится счётчик исходов")
        lines.extend([f"Учтено {stats['items']} пунктов. В операциях — {counts['APPLIED']}, "
                      f"для контекста — {counts['CONTEXT']}, в исключениях — {counts['EXCEPTION']}.",
                      "", f"Проверок протокола — {stats['reviews']}. Разобрано замечаний — {stats['findings']}. "
                      f"Операций записи — {len(plan['operations'])}."])
    return "\n".join(lines) + "\n"


def _summary(info, plan, folder):
    counts = Counter(x["op"] for x in plan["operations"])
    date = info["meeting_date"] or "не установлена"
    lines = [f"# Совещание №{int(info['meeting_id'][2:]):03}", "", f"Дата — {date}.", "", plan["summary"], "",
             f"Добавлено — {counts['ADD']}. Изменено — {counts['UPDATE']}. Удалено — {counts['DELETE']}. "
             f"Исключений — {len(plan['exceptions'])}.", ""]
    if info.get("external_basis"):
        lines += ["Ручные правки основания учтены отдельно. Автор изменений не устанавливался.", ""]
    if info.get("corrects_run"):
        lines += ["Исправление предыдущего разбора. " + info["correction_reason"], ""]
    for name, title in (("operations", "Изменения"), ("context", "Контекст"), ("exceptions", "Требуют уточнения")):
        if plan[name]:
            lines.extend(["## " + title, ""])
        for entry in plan[name]:
            if name == "operations":
                task = entry.get("values", {}).get("D") or next(i["title"] for i in plan["items"] if i["id"] == entry["items"][0])
                lines.append(f"- {entry['task_id']} · {task}")
            else:
                lines.append(f"- {entry['title']}. {entry['reason']}")
        lines.append("")
    lines += ["Подробные изменения, цитаты, исключения и отчёт о качестве находятся в архиве встречи.", "",
              f"`{folder}`", ""]
    return "\n".join(lines)


def _mapping(info):
    paths = {}
    seen = set()
    for group in ("sources", "parallel", "references", "materials"):
        for record in info[group]:
            name = Path(record["original"]).name
            path = "Исходные материалы/" + ("Дополнительные материалы/" if group == "materials" else "") + name
            if path.casefold() in seen:
                path = f"Исходные материалы/Файл {len(paths)+1:03}/{name}"
            require(path.casefold() not in seen, "Коллизия имён в архиве")
            paths[path] = record
            seen.add(path.casefold())
    return paths


def _visible(root, case, info, plan=None, run=None, records=None):
    """Only add files to a new archive or finish a documented pending archive."""
    folder = _archive_name(info, only=plan is None)
    destination = local(root, folder)
    safe_tree(destination)
    publication = case / PUBLICATION
    if not plan:
        publication /= "transcript"
    intent = publication / "intent.json"
    if not intent.exists():
        require(not destination.exists(), f"Каталог занят. Ничего не заменено — {folder}")
        put(intent, {"folder": folder, "case": case.name, "plan": digest(plan)}, immutable=True)
    require(load(intent) == {"folder": folder, "case": case.name, "plan": digest(plan)}, "Не совпадает ожидаемый архив")
    entries = load(case / TEXT / "merged-transcript.json")
    files = {"Расшифровка.md": (case / TEXT / "Расшифровка.md").read_bytes(),
             "Неразборчивые фрагменты.md": _unclear(case, entries),
             "Отчёт о качестве.md": _quality(case, info, plan)}
    if info["references"] and not info.get("transcript_revision"):
        ref = load(case / TEXT / "comparison.json")["reference"]
        source = load(case / INPUT / "reference" / TEXT / "merged-transcript.json")
        lines = ["# Сверка переданного текста со звуком", ""]
        for e in source:
            note = ref[str(e["paragraph"])]
            lines += [f"## Абзац {e['paragraph']}", "", "> " + e["text"].replace("\n", "\n> "),
                      "", f"{note['result']} · {note['target']}", ""]
        files["Сверка с аудио.md"] = "\n".join(lines)
    if plan:
        files["Протокол до совещания.xlsx"] = (run / "before.xlsx").read_bytes()
        files["Протокол после совещания.xlsx"] = (run / "after.xlsx").read_bytes()
        files["Исключения.md"] = _exceptions(plan)
        files["Сводка совещания.md"] = _summary(info, plan, folder)
        files["Изменения протокола.md"] = _changes(records, info)
    paths = {}
    for name, source in _mapping(info).items():
        target = local(destination, name)
        copy_checked(local(root, source["path"]), target, source["sha256"])
        paths[relative(root, target)] = source["sha256"]
    for name, data in files.items():
        target = local(destination, name)
        put(target, data, immutable=True)
        paths[relative(root, target)] = sha256(target)
    result = {"archive": folder, "run": run.name if run else None, "files": paths, "case_id": info["case_id"]}
    if not plan:
        result.update(mode=info["mode"], meeting_date=info["meeting_date"], source_sha256=info["source_sha256"])
    put(publication / "publication-manifest.json", result, immutable=True)
    put(publication / "checksums.json", paths, immutable=True)
    return result


def _latest(root, result, settlement=None):
    path = local(root, LATEST)
    previous = local(root, META + "/last-summary.json")
    recorded = optional(previous, {})
    data = local(root, result["archive"] + "/Сводка совещания.md").read_bytes()
    if settlement:
        data = ("> **Сохранена ручная редакция.** Архивный результат этой встречи отличается от рабочей книги. "
                "Сверьте изменения до применения корректирующей дельты.\n\n").encode() + data
    if path.exists():
        existing = path.read_bytes()
        h = ph.sha256(existing)
        # A crash can leave generated bytes on disk but the old receipt. An
        # exact match to the verified visible summary is not a manual edit.
        if existing != data and h != recorded.get("sha256"):
            copy_checked(path, local(root, META + "/history/manual-summaries/" + h + ".md"), h)
    put(path, data)
    expected = ph.sha256(data)
    require(sha256(path) == expected, "Сводка изменилась во время публикации")
    put(previous, {"sha256": expected, "run": result["run"]})


def verify_visible(root, case, *, only=False):
    publication = case / PUBLICATION
    if only:
        publication /= "transcript"
    report = load(publication / "publication-manifest.json")
    info = load(case / "manifest.json")
    if only:
        info["mode"] = report.get("mode", "check" if report["archive"].endswith(" — Сверка") else "transcribe")
        info["meeting_date"] = report.get("meeting_date", info["meeting_date"])
        require(info["mode"] in {"check", "transcribe"} and report.get("source_sha256", info["source_sha256"])
                == info["source_sha256"], "Не совпала исходная выдача текста")
    intent = load(publication / "intent.json")
    require(intent["case"] == case.name and intent["folder"] == report["archive"]
            and report["files"], "Нарушена связь с планом публикации")
    require(report["case_id"] == case.name and report["archive"] == _archive_name(info, only=only)
            and report["files"] == load(publication / "checksums.json"), "Нарушена связь архива встречи")
    for path, h in report["files"].items():
        require(path.startswith(report["archive"] + "/") and sha256(local(root, path)) == h,
                f"Изменён архивный файл {path}")
    return report


def _text_finalization_paths(case):
    return (case / PUBLICATION / "text-finalization-pending.json",
            case / PUBLICATION / "text-finalization-complete.json")


def _text_finalization_record(case, result):
    return {"case_id": case.name, "archive_sha256": digest(result)}


def _text_vocabulary_basis(root, case, runs):
    # Rebuild from the newest frozen accepted basis, never from an unavailable
    # or unrelated live workbook, and never rewrite an active case's context.
    active = [(path, info) for path, info, state in flow.all_cases(root)
              if info["mode"] == "update" and state["stage"] not in flow.FINISHED
              and info.get("workbook_copy")]
    if active:
        require(len(active) == 1, "Несколько активных оснований; сохраните их и уточните обработку")
        active_case, _ = active[0]
        info = flow.ensure_inputs(root, active_case)
        snapshot = local(root, info["workbook_copy"])
        data = snapshot.read_bytes()
        require(ph.sha256(data) == info["workbook_sha256"], "Повреждён снимок активной книги")
        return True, data
    if runs:
        last, _ = runs[-1]
        for path, _, state in flow.all_cases(root):
            if state.get("run") != last.name or not state.get("settlement"):
                continue
            report = load(path / VALIDATION / "final-report.json")
            saved = report["preserved_manual"]
            require(saved["run"] == last.name and state["settlement"] == digest(saved),
                    "Нарушена связь сохранённой ручной редакции")
            data = local(root, saved["file"]).read_bytes()
            require(ph.sha256(data) == saved["sha256"], "Повреждён снимок ручной редакции")
            return True, data
        return True, (last / "after.xlsx").read_bytes()
    if not local(root, ph.CURRENT_NAME).exists() and not load(case / INPUT / "selection.json").get("workbook"):
        return True, None
    return False, None


def _finish_text_publication(root, case, result):
    """Repair only incomplete finalization, preserving context of later work."""
    pending, done = _text_finalization_paths(case)
    record = _text_finalization_record(case, result)
    state = load(case / "processing-state.json")
    registry = optional(root / META / "registry/meetings.json", {})
    stale = registry.get(case.name, {}).get("stage") != state["stage"]
    if done.exists():
        require(load(done) == record and pending.is_file() and load(pending) == record,
                "Нарушена квитанция текстовой публикации")
        if stale:
            flow.registry(root, save=True)
        return result
    if not pending.exists():
        # Legacy completed text publications have no receipt. Do not rebuild
        # their vocabulary unconditionally; a stale terminal registry proves a gap.
        if not stale:
            return result
        put(pending, record, immutable=True)
    require(load(pending) == record, "Нарушено намерение завершить текстовую публикацию")
    flow.registry(root, save=True)
    runs = flow.history(root)
    should_build, data = _text_vocabulary_basis(root, case, runs)
    if should_build:
        vocabulary.build(root, data, runs)
    put(done, record, immutable=True)
    return result


def publish_text(root, case):
    info = flow.ensure_inputs(root, case)
    require(info["mode"] in {"transcribe", "check"}, "Для обновления Excel нужны решения")
    state = load(case / "processing-state.json")
    if state["stage"] in {"transcribed", "checked"}:
        result = verify_visible(root, case, only=True)
        return _finish_text_publication(root, case, result)
    require(state["stage"] == "transcript_ready", "Сначала завершите сверку записи")
    quality = listening.verify(root, case)
    put(case / VALIDATION / "audio-validation.json", quality)
    result = _visible(root, case, info)
    verify_visible(root, case, only=True)
    pending, _ = _text_finalization_paths(case)
    put(pending, _text_finalization_record(case, result), immutable=True)
    checkpoint(root, case, "transcribed" if info["mode"] == "transcribe" else "checked", archive=result["archive"])
    return _finish_text_publication(root, case, result)


def _repair_published_pointer(root, case, state, plan, report, runs):
    """Repair only a same-case pending diagnostic pointer after terminal commit."""
    pointer = local(root, META + "/state.json")
    previous = optional(pointer, {})
    require(isinstance(previous, dict), "Неверная общая контрольная точка")
    if previous.get("path") != relative(root, case) or previous.get("stage") != "pending":
        return  # A later case owns the global status; never roll it back.
    info = flow.ensure_inputs(root, case)
    attempt = {"case_id": case.name, "run": "run-" + digest(plan)[:20], "plan_sha256": digest(plan),
               "reviewed_sha256": state["reviewed_sha256"], "expected_current_sha256": info["expected_current_sha256"],
               "workbook_sha256": info["workbook_sha256"], "source_sha256": info["source_sha256"]}
    pending = pending_file(root, case)
    require({k: v for k, v in previous.items() if k not in {"stage", "path", "updated_utc"}} == attempt
            and (not pending.exists() or load(pending) == attempt)
            and state["run"] == attempt["run"] == report["run"]
            and state["plan_sha256"] == attempt["plan_sha256"] and state["archive"] == report["archive"]
            and state["path"] == relative(root, case), "Не совпала незавершенная общая контрольная точка")
    matching = [(path, manifest) for path, manifest in runs if path.name == state["run"]]
    require(len(matching) == 1, "Отсутствует проверенный архив завершенной публикации")
    run, manifest = matching[0]
    receipt = load(case / VALIDATION / "final-report.json")
    saved = receipt.get("preserved_manual")
    require(manifest["plan_sha256"] == attempt["plan_sha256"]
            and receipt == {"case": case.name, "run": run.name,
                            "workbook_sha256": saved["sha256"] if saved else manifest["after_sha256"],
                            "archive_sha256": digest(report), "preserved_manual": saved,
                            "reviewed_sha256": attempt["reviewed_sha256"],
                            "history_manifest_sha256": sha256(run / "manifest.json")},
            "Не совпала квитанция завершенной публикации")
    if saved:
        path = local(root, saved["file"])
        require(state.get("settlement") == digest(saved) and sha256(path) == saved["sha256"]
                and load(path.with_suffix(".json")) == saved and saved["run"] == run.name
                and saved["archive_sha256"] == manifest["after_sha256"], "Не совпала сохраненная ручная редакция")
    else:
        require(not state.get("settlement"), "Не хватает сведений о сохраненной ручной редакции")
    put(pointer, state)


def publish(root, case, *, keep_current=None, basis=None):
    """Complete an interrupted commit without generating a new set of decisions."""
    state = load(case / "processing-state.json")
    require(not (case / "transition.json").exists(), "Завершите смену основания через resume")
    if keep_current is not None:
        require(state["stage"] == "pending" and filled(basis),
                "Завершить без замены можно только ожидающий запуск с явным основанием")
    if state["stage"] == "published":
        report = verify_visible(root, case)
        require(report["run"] == state["run"], "Не совпадает запуск")
        plan = review.verified_plan(root, case)
        runs = flow.history(root)
        _repair_published_pointer(root, case, state, plan, report, runs)
        pending_file(root, case).unlink(missing_ok=True)
        # Excel, archive and dictionaries were completed before the terminal
        # checkpoint. Rebuild only the persisted registry, never the workbook.
        flow.registry(root, save=True)
        return report
    info = flow.ensure_inputs(root, case)
    if info["mode"] != "update":
        return publish_text(root, case)
    plan = review.verified_plan(root, case)
    attempt = {"case_id": case.name, "run": "run-" + digest(plan)[:20], "plan_sha256": digest(plan),
               "reviewed_sha256": state["reviewed_sha256"], "expected_current_sha256": info["expected_current_sha256"],
               "workbook_sha256": info["workbook_sha256"], "source_sha256": info["source_sha256"]}
    pending = pending_file(root, case)
    others = [p for p in pending.parent.glob("*.json") if p != pending]
    require(not others, f"Завершите публикацию {', '.join(p.stem for p in others)}")
    if state["stage"] == "pending":
        require(optional(pending) == attempt, "Не совпадает контрольная точка публикации")
    else:
        put(pending, attempt, immutable=True)
        checkpoint(root, case, "pending", **attempt)
    target = root / META / "history" / attempt["run"]
    current = local(root, ph.CURRENT_NAME)
    source = local(root, info["workbook"])
    settlement = None
    if keep_current is not None:
        runs = flow.history(root)
        require(runs and runs[-1][0] == target and runs[-1][1]["plan_sha256"] == digest(plan)
                and runs[-1][1]["before_sha256"] == info["workbook_sha256"]
                and runs[-1][1]["source_sha256"] == info["source_sha256"]
                and runs[-1][1]["current_at_start_sha256"] == info["expected_current_sha256"],
                "Для settle нужен последний проверенный архив этой публикации")
        require(current.is_file() and sha256(current) == keep_current and keep_current not in
                {runs[-1][1]["after_sha256"], info["expected_current_sha256"]},
                "Нужна действительно изменённая рабочая книга и её точный SHA-256")
        ph.validate_workbook_profile(current.read_bytes())
        saved = case / VALIDATION / "manual-after-run" / (keep_current + ".xlsx")
        copy_checked(current, saved, keep_current)
        settlement = {"file": relative(root, saved), "sha256": keep_current, "basis": basis,
                      "run": target.name, "archive_sha256": runs[-1][1]["after_sha256"]}
        put(saved.with_suffix(".json"), settlement, immutable=True)
        run = target
    else:
        if target.exists():
            archive = load(target / "manifest.json")
            if not source.exists() or (current.exists() and sha256(current) == archive["after_sha256"]):
                source = local(root, info["workbook_copy"])
            if current.is_file() and sha256(current) not in {info["expected_current_sha256"], archive["after_sha256"]}:
                raise ValueError("Архив записан, рабочая книга изменена. Сопоставьте редакции перед settle.")
        require(source.is_file(), f"Не найдено выбранное основание {info['workbook']}")
        require(sha256(source) == info["workbook_sha256"], "Изменилось основание. Повторите сверку книги через refresh.")
        run = ph.apply_run(source, case / TEXT / "transcript.txt", plan, root, project=True,
                           expected_current_sha256=info["expected_current_sha256"])
        require(run == target, "Неожиданный запуск в истории")
    stored = load(run / "manifest.json")
    expected = keep_current or stored["after_sha256"]
    require(sha256(current) == expected, "Рабочая книга изменилась после записи")
    records = [json.loads(s) for s in (run / "changes.jsonl").read_text(encoding="utf-8").splitlines() if s.strip()]
    before = (run / "before.xlsx").read_bytes()
    after = (run / "after.xlsx").read_bytes()
    checked = ph.verify_workbook_delta(before, after, records)
    put(case / VALIDATION / "workbook-validation.json", checked)
    runs = flow.history(root)
    flow.baseline(root, runs)
    summary = history_index.build(root)
    require(summary["current_state"] == ("pending" if settlement else "match") and summary["latest_run"] == run.name
            and summary["current_sha256"] == expected and summary["expected_sha256"] == stored["after_sha256"],
            "История расходится с рабочей книгой")
    put(case / VALIDATION / "history-validation.json", summary)
    active_book = saved.read_bytes() if settlement else after
    put(root / META / "registry/tasks.json", history_index.task_ids(root, active_book, task_match_version=ph.task_match_version(plan)))
    vocabulary.build(root, active_book, runs)
    result = _visible(root, case, info, plan, run, records)
    require(result == verify_visible(root, case), "Ошибка проверки архива")
    _latest(root, result, settlement)
    require(sha256(current) == expected, "Книга изменилась до завершения публикации")
    put(case / VALIDATION / "final-report.json", {"case": case.name, "run": run.name,
        "workbook_sha256": expected, "archive_sha256": digest(result), "preserved_manual": settlement,
        "reviewed_sha256": attempt["reviewed_sha256"], "history_manifest_sha256": sha256(run / "manifest.json")})
    checkpoint(root, case, "published", run=run.name, archive=result["archive"], plan_sha256=digest(plan),
               reviewed_sha256=attempt["reviewed_sha256"], settlement=digest(settlement) if settlement else None)
    pending.unlink(missing_ok=True)
    flow.registry(root, save=True)
    event(root, "publication_verified", log="validation", case_id=case.name, run=run.name)
    if settlement:
        event(root, "manual_preserved", case_id=case.name, sha256=expected, run=run.name)
        return {**result, "preserved_manual": settlement, "next": "Сопоставьте расхождения и внесите только нужную дельту через correct"}
    return result


def verify_project(root):
    safe_tree(local(root, META))
    history = history_index.verify(root)
    tracked = {p.name: m for p, m in flow.history(root)}
    cases, additional, manual, pending_finalization = {}, [], {}, []
    flow.registry(root)
    for case, info, state in flow.all_cases(root):
        flow.ensure_inputs(root, case)
        require(not (case / "transition.json").exists(), f"Завершите переход через resume --case {case.name}")
        for archive in (case / "previous-bases").glob("*"):
            if not archive.is_dir():
                continue
            origin = archive / "transition.json"
            if origin.is_file() or (archive / "completed.json").exists() or list(archive.glob("successor-*.json")):
                require(origin.is_file(), f"Отсутствует исходное намерение смены основания {archive.name}")
                flow.verify_previous(case, archive)
        transcript_publication = case / PUBLICATION / "transcript/publication-manifest.json"
        pending_text, done_text = _text_finalization_paths(case)
        if transcript_publication.exists() or pending_text.exists() or done_text.exists():
            visible = verify_visible(root, case, only=True)
            receipt = _text_finalization_record(case, visible)
            if pending_text.exists() or done_text.exists():
                require(pending_text.is_file() and load(pending_text) == receipt,
                        "Нарушена связь с завершением текстовой выдачи")
                if done_text.exists():
                    require(load(done_text) == receipt, "Нарушена квитанция текстовой публикации")
                else:
                    pending_finalization.append(case.name)
        additional.extend(comparisons.verify(root, case, info))
        if state["stage"] == "published":
            plan = review.verified_plan(root, case)
            publication = verify_visible(root, case)
            key = state["run"]
            summary = load(case / VALIDATION / "final-report.json")
            saved = summary.get("preserved_manual")
            if saved:
                file = local(root, saved["file"])
                require(state.get("settlement") == digest(saved) and sha256(file) == saved["sha256"]
                        and load(file.with_suffix(".json")) == saved and saved["run"] == key
                        and saved["archive_sha256"] == tracked[key]["after_sha256"],
                        "Нет подтверждения о сохранении ручной версии")
                manual[case.name] = saved
            else:
                require(not state.get("settlement"), "Не хватает сведений о сохранённой ручной версии")
            require(key in tracked and tracked[key]["plan_sha256"] == digest(plan)
                    and summary["archive_sha256"] == digest(publication) and publication["run"] == key
                    and summary["workbook_sha256"] == (saved["sha256"] if saved else tracked[key]["after_sha256"])
                    and summary["run"] == key and summary["case"] == case.name
                    and summary["history_manifest_sha256"] == sha256(root / META / "history" / key / "manifest.json"),
                    f"Разорвана связь с историей {case.name}")
        elif state["stage"] in {"transcribed", "checked"}:
            listening.verify(root, case)
            verify_visible(root, case, only=True)
        elif state["stage"] in {"decided", "pending"}:
            review.verified_plan(root, case)
        elif state["stage"] == "listening":
            listening.progress(root, case)
        elif state["stage"] in {"independent_ready", "review"}:
            review.verify_progress(case)
            listening.verify(root, case)
        elif info.get("source_sha256"):
            listening.verify(root, case)
        cases[case.name] = state["stage"]
    return {"history": history, "cases": cases, "pending_comparisons": additional, "preserved_manual": manual,
            "pending_finalization": pending_finalization,
            "unfinished": [k for k, s in cases.items() if s not in flow.FINISHED or k in pending_finalization]}
