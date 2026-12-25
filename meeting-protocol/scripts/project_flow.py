"""Selection, immutable inputs and portable workflow checkpoints. Run under the project lock."""
from pathlib import Path
import shutil
import tempfile
import uuid
import zipfile

import protocol_history as ph
from project.discover_inputs import discover, sha256, EXTENSIONS, derived_hashes, SKIP_DIRS
import source_text
import vocabulary
from mp_io import (VERSION, SCHEMA, META, MEETINGS, INPUT, TEXT, ITEMS, REVIEWS, DECISIONS, PUBLICATION,
                   put, load, optional, digest, local, relative, safe_tree, copy_checked, event, now,
                   check_date, clean_id, checkpoint, require, filled)

DEFAULTS = Path(__file__).resolve().parents[1] / "assets/defaults/settings.json"
TEXT_DONE = {"transcribed", "checked"}
FINISHED = {"published", "duplicate"} | TEXT_DONE


def history(root):
    folder = local(root, META + "/history")
    if folder.is_dir():
        safe_tree(folder)
    return ph.verified_history(folder) if folder.is_dir() else []


def baseline(root, runs):
    if runs:
        first, info = runs[0]
        dest = local(root, META + "/history/baseline")
        copy_checked(first / "before.xlsx", dest / "original.xlsx", info["before_sha256"])
        put(dest / "manifest.json", {"sha256": info["before_sha256"], "run": first.name}, immutable=True)


def import_legacy(root):
    """Import only a verified local legacy chain. Never write into the old output."""
    old = local(root, "output/history")
    target = local(root, META + "/history")
    marker = local(root, META + "/legacy-import.json")
    if not old.is_dir() or marker.exists():
        return
    safe_tree(old)
    runs = ph.verified_history(old)
    if not runs:
        return
    if target.exists():
        ours = history(root)
        require(ours and [r.name for r, _ in ours] == [r.name for r, _ in runs],
                "Обнаружены две истории. Проверьте происхождение старой output.")
    else:
        stage = Path(tempfile.mkdtemp(dir=target.parent, prefix=".import-"))
        for path, _ in runs:
            shutil.copytree(path, stage / path.name)
        ph.verified_history(stage)
        stage.rename(target)
    current = local(root, ph.CURRENT_NAME)
    previous = local(root, "output/" + ph.CURRENT_NAME)
    if not current.exists() and previous.is_file():
        copy_checked(previous, current, sha256(previous))
    put(marker, {"runs": [p.name for p, _ in runs], "imported_utc": now()}, immutable=True)
    event(root, "legacy_import", runs=len(runs))


def initialize(root):
    meta = local(root, META)
    safe_tree(meta)
    for name in (META, MEETINGS, META + "/registry", META + "/recovery/pending-publications",
                 "Входящие/Дополнительные материалы", "Справочники", "Архив совещаний"):
        local(root, name).mkdir(parents=True, exist_ok=True)
    project = meta / "project.json"
    if not project.exists():
        put(project, {"schema": SCHEMA, "project_id": str(uuid.uuid4()), "version": VERSION,
                      "created_utc": now(), "current": ph.CURRENT_NAME}, immutable=True)
    else:
        require(load(project)["schema"] in {2, SCHEMA}, "Требуется совместимая версия скилла")
    if not (meta / "settings.json").exists():
        put(meta / "settings.json", load(DEFAULTS))
    import_legacy(root)
    baseline(root, history(root))
    return upgrade_project_schema(root)


def upgrade_project_schema(root):
    """Preserve old metadata and mark the project for a compatible reader."""
    project = local(root, META + "/project.json")
    value = load(project)
    require(type(value.get("schema")) is int and value["schema"] in {2, SCHEMA},
            "Требуется совместимая версия скилла")
    if value["schema"] == 2:
        # Refuse to migrate a damaged history, preserving original bytes.
        history(root)
        put(local(root, META + "/migrations/project-schema-2.json"), project.read_bytes(), immutable=True)
        value = {**value, "schema": SCHEMA, "version": VERSION}
        put(project, value)
    return value


def meeting_path(root, key):
    clean_id(key, r"[MC]-[0-9]{6}")
    folder = MEETINGS if key.startswith("M-") else META + "/corrections"
    path = local(root, f"{folder}/{key}")
    require((path / "manifest.json").is_file(), f"Нет сохранённой обработки {key}")
    return path


def audio_case(root, info):
    """Keep the original time axis when corrections use a later transcript."""
    case = meeting_path(root, info.get("recording_case") or info["meeting_id"])
    owner = load(case / "manifest.json")
    require(owner["meeting_id"] == info["meeting_id"] and owner["kind"] == "audio"
            and owner["set_sha256"] == info["set_sha256"], "Отличается исходная запись встречи")
    return case


def latest_case(root, meeting_id):
    versions = [(p, m, s) for p, m, s in all_cases(root)
                if m["meeting_id"] == meeting_id and s["stage"] != "duplicate"]
    require(versions, "Встреча не найдена или является повтором")
    return versions[-1]


def all_cases(root):
    for category, prefix in (("meetings", "M"), ("corrections", "C")):
        folder = local(root, META + "/" + category)
        for path in sorted(folder.glob(prefix + "-*/manifest.json")):
            item = load(local(root, relative(root, path)))
            require(item["case_id"] == path.parent.name, "Неверная связь манифеста с каталогом")
            yield path.parent, item, optional(path.parent / "processing-state.json", {"stage": "started"})


def next_case(root, correction):
    prefix = "C" if correction else "M"
    nums = [int(p.name[2:]) for p, _, _ in all_cases(root) if p.name.startswith(prefix)]
    return f"{prefix}-{max(nums, default=0)+1:06d}"


def registry(root, *, save=False):
    runs = history(root)
    books, sources, meetings, canonical_sources, logical_sources = {}, {}, {}, {}, {}
    def raw(h, owner):
        require(sources.get(h, owner) == owner, "Исходный файл относится к разным встречам")
        sources[h] = owner

    def canonical(h, owner, text):
        data = text.read_bytes()
        require(ph.sha256(data) == h, "Изменён канонический текст")
        canonical_sources.setdefault(h, set()).add(owner)
        logical_sources.setdefault(ph.logical_source_sha256(data), set()).add(owner)
    for run, info in runs:
        for key in ("before_sha256", "after_sha256"):
            books[info[key]] = {"run": run.name, "kind": key}
        canonical(info["source_sha256"], info.get("meeting_id") or run.name, run / "source.txt")
    for case, info, state in all_cases(root):
        if info.get("workbook_sha256"):
            books.setdefault(info["workbook_sha256"], {"case": case.name, "kind": "input"})
        meetings[case.name] = {k: info.get(k) for k in ("meeting_id", "meeting_date", "mode", "layout",
                                                        "set_sha256", "source_sha256", "corrects_run")}
        meetings[case.name].update(stage=state["stage"], path=relative(root, case), run=state.get("run"))
        owner = info["meeting_id"]
        if state["stage"] == "duplicate":
            owner = duplicate_target(root, case, info, state)
            meetings[case.name]["duplicate_of"] = owner
        for s in info["sources"] + info.get("parallel", []) + info.get("references", []):
            raw(s["sha256"], owner)
        if info.get("source_sha256"):
            canonical(info["source_sha256"], owner, case / TEXT / "transcript.txt")
        for path in sorted((case / "supplemental-checks").glob("*/input.json")):
            extra = load(path)
            require(extra["case_id"] == case.name and path.parent.name == extra["sha256"],
                    "Нарушена связь дополнительного текста с обработкой")
            raw(extra["sha256"], owner)
    for entry in optional(root / META / "registry/aliases.json", []):
        parent = meetings.get(entry["meeting_id"])
        require(parent and sha256(local(root, entry["path"])) == entry["sha256"],
                "У записи-дубля нет исходной встречи или повреждена копия")
        owner = parent.get("duplicate_of", entry["meeting_id"])
        require(sources.get(entry["sha256"], owner) == owner, "У копии разные встречи")
        raw(entry["sha256"], owner)
    result = {"workbooks": books, "sources": sources, "meetings": meetings,
              "canonical_sources": {h: sorted(owners) for h, owners in canonical_sources.items()},
              "logical_sources": {h: sorted(owners) for h, owners in logical_sources.items()}}
    if save:
        for name, value in result.items():
            put(root / META / f"registry/{name}.json", value)
    return result


def _text_equivalent(root, owner, data, entries):
    """Same canonical words alone are insufficient when cue provenance differs."""
    logical = ph.logical_source_sha256(data)
    marks = [(e["start_ms"], e["end_ms"], e["speaker"]) for e in entries]
    known_case = False
    for case, info, state in all_cases(root):
        if info["meeting_id"] != owner or state["stage"] == "duplicate":
            continue
        known_case = True
        for source in info["sources"] + info.get("references", []):
            path = local(root, source["path"])
            if path.suffix.casefold() not in EXTENSIONS["transcript"]:
                continue
            require(sha256(path) == source["sha256"], "Изменён исходный материал прежней встречи")
            previous, old_entries = source_text.canonical_export(path)
            old_marks = [(e["start_ms"], e["end_ms"], e["speaker"]) for e in old_entries]
            if ph.logical_source_sha256(previous) == logical and old_marks == marks:
                return True
    # Legacy history predates managed case snapshots. Preserve existing
    # plaintext/BOM compatibility without asserting equivalence of timed cues.
    return not known_case and all(a is None and b is None for a, b, _ in marks)


def selection(root, *, workbook=None, sources=None, layout=None, mode="update", separate_event_basis=None):
    """Read-only recommendations. Ambiguity is returned as one set of questions."""
    inventory = discover(root)
    records = registry(root)
    runs = history(root)
    last = runs[-1][1]["after_sha256"] if runs else None
    current = local(root, ph.CURRENT_NAME)
    current_hash = sha256(current) if current.is_file() else None
    books, new, known, questions = [], [], [], []
    for group in inventory["candidates"]:
        path = group["paths"][0]
        h = group["sha256"]
        if group["kind"] == "workbook":
            group["known"] = h in records["workbooks"]
            if ph.CURRENT_NAME in group["paths"]:
                group["status"] = ("manual" if last and h != last else "current")
            else:
                group["status"] = "old" if group["known"] else "new"
            books.append(group)
        else:
            group["meeting_id"] = records["sources"].get(h)
            if group["kind"] == "transcript":
                group["meeting_id"] = records["sources"].get(h)
                if not group["meeting_id"]:
                    try:
                        data, entries = source_text.canonical_export(root / path, validate_order=True)
                        group["canonical_sha256"] = ph.sha256(data)
                        prior = records["logical_sources"].get(ph.logical_source_sha256(data), [])
                        if prior:
                            equivalent = [owner for owner in prior if _text_equivalent(root, owner, data, entries)]
                            if len(equivalent) == 1:
                                group["meeting_id"] = equivalent[0]
                            else:
                                group["possible_meeting_ids"] = prior
                    except (OSError, ValueError, KeyError) as error:
                        group["read_error"] = str(error)
            (known if group["meeting_id"] else new).append(group)
    book = None
    needs_book = mode == "update"
    if workbook:
        book = check_explicit(root, workbook, {"workbook"})
    else:
        unknown = [b["paths"][0] for b in books if b["status"] == "new"]
        competing = unknown + ([ph.CURRENT_NAME] if current_hash else [])
        if len(competing) == 1 and (current_hash or not last):
            book = competing[0]
        elif not competing and not last and len(books) == 1:
            book = books[0]["paths"][0]
        elif needs_book:
            names = competing or [b["paths"][0] for b in books]
            questions.append(("Какая книга актуальна — " + ", ".join(names) + "?") if names else
                             "Где актуальная книга Excel?")
    chosen, continuation = [], None
    if sources:
        chosen = [check_explicit(root, path, {"audio", "transcript"}) for path in sources]
    elif mode == "check":
        for kind, title in (("audio", "запись"), ("transcript", "расшифровку")):
            matches = [g for g in new if g["kind"] == kind] or [g for g in known if g["kind"] == kind]
            if len(matches) == 1:
                chosen.append(matches[0]["paths"][0])
            else:
                names = ", ".join(g["paths"][0] for g in matches)
                questions.append(f"Уточните {title} для сверки" + (f" — {names}?" if names else "."))
    else:
        eligible = [g for g in new if mode != "transcribe" or g["kind"] == "audio"]
        if len(eligible) == 1:
            chosen = [eligible[0]["paths"][0]]
        elif len(eligible) > 1:
            questions.append("Какие файлы относятся к одной встрече, в каком порядке и есть ли параллельные записи — "
                             + ", ".join(g["paths"][0] for g in eligible) + "?")
        elif needs_book:
            published = {m.get("meeting_id") for _, m in runs}
            versions = {v["meeting_id"]: k for k, v in records["meetings"].items()
                        if v["meeting_id"] not in published and v["stage"] != "duplicate"}
            available = [k for k in versions.values() if records["meetings"][k]["stage"] in TEXT_DONE]
            if len(available) == 1:
                continuation = available[0]
            elif available:
                options = [k + " — " + load(meeting_path(root, k) / "manifest.json")["sources"][0]["original"]
                           for k in available]
                questions.append("Какую из готовых расшифровок внести в протокол — " + ", ".join(options) + "?")
    if mode != "check" and not filled(separate_event_basis):
        for candidate in new:
            if candidate.get("possible_meeting_ids") and set(candidate["paths"]) & set(chosen):
                questions.append("Текст совпал с " + ", ".join(candidate["possible_meeting_ids"]) +
                                 ", но метки времени/источника различаются. Проверьте, копия ли это; "
                                 "отдельная встреча с тем же текстом требует отдельного подтверждения.")
    if len(chosen) > 1 and mode != "check" and layout not in {"parts", "parallel", "check"}:
        questions.append("Укажите состав и последовательность частей или основную запись — " + ", ".join(chosen) + "?")
    unfinished = {k: v for k, v in records["meetings"].items() if v["stage"] not in FINISHED}
    return {**inventory, "task_match_version": ph.TASK_MATCH_VERSION,
            "workbook": book, "sources": chosen, "new": new, "known": known,
            "current_sha256": current_hash, "last_output_sha256": last,
            "unfinished": unfinished, "questions": questions, "mode": mode, "continue_case": continuation}


def check_explicit(root, name, kinds):
    path = Path(name)
    if path.is_absolute():
        path = path.relative_to(root)
    candidate = local(root, path)
    require(not any(p.casefold() in SKIP_DIRS - {"дополнительные материалы"} or p.startswith((".", "~"))
                    for p in path.parts), f"Служебный путь нельзя использовать как вход {path}")
    require(candidate.is_file(), f"Указанный файл недоступен {path}")
    require(any(candidate.suffix.casefold() in EXTENSIONS[k] for k in kinds),
            f"Неподдерживаемый тип входа {path}")
    if candidate.suffix.casefold() in EXTENSIONS["audio"]:
        require(sha256(candidate) not in derived_hashes(root), f"Это технический фрагмент {path}")
    return path.as_posix()


def alias(root, key, path, basis):
    case = meeting_path(root, key)
    require(load(case / "processing-state.json")["stage"] != "duplicate", "Укажите исходную встречу")
    ensure_inputs(root, case)
    require(key.startswith("M-") and filled(basis), "Для подтверждения копии нужно основание")
    path = check_explicit(root, path, {"audio", "transcript"})
    h = sha256(root / path)
    record = registry(root)["sources"].get(h)
    require(not record or record == key, "Файл уже относится к другой встрече")
    if not record and Path(path).suffix.casefold() in EXTENSIONS["transcript"]:
        source_text.canonical_export(root / path, validate_order=True)
    dest = case / INPUT / "aliases" / h / Path(path).name
    copy_checked(root / path, dest, h)
    store = root / META / "registry/aliases.json"
    entries = optional(store, [])
    if not any(x["sha256"] == h for x in entries):
        entries.append({"meeting_id": key, "sha256": h, "basis": basis, "path": relative(root, dest),
                        "original": path, "added_utc": now()})
        put(store, entries)
    registry(root, save=True)
    return entries[-1] if not record else {"meeting_id": key, "sha256": h}


def duplicate_target(root, case, info, state):
    link = load(case / "duplicate.json")
    target = link["meeting_id"]
    require(target.startswith("M-") and target < case.name and digest(link) == state["link_sha256"]
            and target == state["duplicate_of"] and link["case_id"] == case.name
            and info["set_sha256"] == link["set_sha256"], "Нарушена связь с исходной встречей")
    parent = meeting_path(root, target)
    require(load(parent / "processing-state.json")["stage"] != "duplicate"
            and ensure_inputs(root, parent)["set_sha256"] == link["prior_set_sha256"],
            "Нет действующего исходного набора")
    return target


def duplicate(root, case, target, basis, begin, end):
    """Retain the rejected candidate, its passes and immutable copies. No second application."""
    info = ensure_inputs(root, case)
    state = load(case / "processing-state.json")
    if state["stage"] == "duplicate":
        require(duplicate_target(root, case, info, state) == target, "Повтор уже связан с другой встречей")
        return state
    require(case.name.startswith("M-") and target.startswith("M-") and target < case.name
            and state["stage"] in {"inputs_ready", "listening", "transcript_ready"}
            and info["kind"] == "audio" and not (case / PUBLICATION).exists()
            and not (case / "supplemental-checks").exists(), "Подтвердите повтор до разбора и выдачи")
    require(all(filled(v) for v in (begin, end, basis)), "Нужны основание и сравнения начала и конца речи")
    prior = meeting_path(root, target)
    older = ensure_inputs(root, prior)
    require(older["kind"] == "audio" and load(prior / "processing-state.json")["stage"] != "duplicate",
            "Укажите исходную аудиовстречу")
    require(not any(s.get("duplicate_of") == case.name for _, _, s in all_cases(root)),
            "Есть связанные повторы. Нельзя создать цепочку дублей")
    link = {"case_id": case.name, "meeting_id": target, "set_sha256": info["set_sha256"],
            "prior_set_sha256": older["set_sha256"], "basis": basis, "begin": begin, "end": end}
    put(case / "duplicate.json", link, immutable=True)
    state = checkpoint(root, case, "duplicate", duplicate_of=target, link_sha256=digest(link))
    registry(root, save=True)
    return state


def attach_book(root, case, choice, *, explicit=False):
    import history_index
    manifest = load(case / "manifest.json")
    match_version = ph.task_match_version(choice)
    guard_version = ph.manual_guard_version(choice)
    if not (case / "transition.json").exists():
        require(match_version == ph.task_match_version(manifest), "Не совпала версия сопоставления поручений")
        require(guard_version == ph.manual_guard_version(manifest), "Не совпала версия защиты ручных правок")
    require(choice["workbook"], "Не указана книга")
    path = local(root, choice["workbook"])
    data = path.read_bytes()
    profile = ph.validate_workbook_profile(data)
    h = ph.sha256(data)
    if choice.get("selected_sha256"):
        require(choice["selected_sha256"] == h, "Поменялось выбранное основание. Выполните refresh")
    require(sha256(root / ph.CURRENT_NAME) == choice["current_sha256"]
            if (root / ph.CURRENT_NAME).exists() else choice["current_sha256"] is None,
            "Книга изменилась во время выбора")
    runs = history(root)
    last = choice["last_output_sha256"]
    require(last == (runs[-1][1]["after_sha256"] if runs else None), "Изменилась история")
    external = None
    differences = []
    if last and h != last:
        previous = (runs[-1][0] / "after.xlsx").read_bytes()
        external = {"previous_output_sha256": last,
                    "reason": "Явно выбрана актуальная редакция заказчика" if explicit else "Изменена рабочая книга между встречами"}
        differences = history_index.compare(previous, data, ids=history_index.task_ids(root, previous),
                                            task_match_version=match_version)
    snapshot = case / INPUT / "books" / f"{h}.xlsx"
    put(snapshot, data, immutable=True)
    mapping = history_index.task_ids(root, data, task_match_version=match_version)
    put(case / INPUT / "workbook-profile.json", profile)
    put(case / INPUT / "workbook-changes.json", differences)
    put(case / INPUT / "rows.json", [{"row": n, "task_id": mapping.get(n), "cells": cells}
                                       for n, cells in sorted(ph.read_rows(data).items())])
    if not runs:
        put(root / META / "registry/tasks.json", mapping)
    vocabulary.build(root, data, runs, meeting=case)
    manifest.update(workbook=choice["workbook"], workbook_sha256=h, workbook_copy=relative(root, snapshot),
                    workbook_reason="Явный выбор" if explicit else "Единственное актуальное основание",
                    expected_current_sha256=choice["current_sha256"], previous_output_sha256=last,
                    external_basis=external, mode="update")
    if "task_match_version" in choice:
        manifest["task_match_version"] = match_version
    else:
        manifest.pop("task_match_version", None)
    if guard_version:
        manifest["manual_guard_version"] = guard_version
    else:
        manifest.pop("manual_guard_version", None)
    save_manifest(case, manifest)
    return manifest


def save_manifest(case, manifest):
    put(case / "manifest.json", manifest)
    put(case / "source-manifest.json", manifest)
    put(case / INPUT / "source-hashes.json", {x["original"]: x["sha256"] for key in
                                              ("sources", "parallel", "references", "materials")
                                              for x in manifest.get(key, [])})
    put(case / INPUT / "meeting-date.json", {"meeting_date": manifest.get("meeting_date"),
                                            "basis": manifest.get("date_basis")})


def ensure_inputs(root, case):
    info = load(case / "manifest.json")
    version = ph.task_match_version(info)
    guard_version = ph.manual_guard_version(info)
    choice = case / INPUT / "selection.json"
    if not (case / "transition.json").exists():
        # Existing pre-version inputs intentionally use the historical matcher.
        selected = load(choice) if choice.exists() else {}
        require(version == ph.task_match_version(selected), "Не совпала версия сопоставления поручений")
        require(guard_version == ph.manual_guard_version(selected), "Не совпала версия защиты ручных правок")
    require(info["project_id"] == load(root / META / "project.json")["project_id"], "Смена проекта")
    require(info["case_id"] == case.name and info["set_sha256"] == digest([s["sha256"] for s in info["sources"]]),
            "Нарушена связь с исходным набором")
    for group in ("sources", "parallel", "references", "materials"):
        for record in info.get(group, []):
            require(sha256(local(root, record["path"])) == record["sha256"],
                    f"Повреждён исходный материал {record['original']}")
    if info.get("workbook_copy"):
        require(sha256(local(root, info["workbook_copy"])) == info["workbook_sha256"], "Изменён снимок книги")
    if info.get("source_sha256"):
        require(sha256(case / TEXT / "transcript.txt") == info["source_sha256"], "Изменён канонический текст")
    event_identity(root, case, info)
    return info


def event_identity(root, case, info):
    """Derive identity from the original case; revisions keep their event anchor."""
    identity = info.get("event_identity")
    original = meeting_path(root, info["meeting_id"])
    origin = load(original / "manifest.json")
    pin = original / INPUT / "event-identity.json"
    if identity is None:
        require("event_identity" not in info and "event_identity" not in origin and not pin.exists()
                and not (case / INPUT / "event-identity.json").exists(), "Удалена идентичность встречи")
        return None
    require(pin.is_file(), "Нет закрепленной идентичности встречи")
    pinned = load(pin)
    raw_hashes = []
    for group in ("sources", "parallel", "references"):
        for record in origin[group]:
            require(sha256(local(root, record["path"])) == record["sha256"], "Поврежден исходник идентичности встречи")
            raw_hashes.append(record["sha256"])
    require(pinned == identity == origin.get("event_identity") and
            identity["meeting_id"] == info["meeting_id"] == origin["meeting_id"] and
            identity["raw_sha256"] == raw_hashes and
            identity["set_sha256"] == origin["set_sha256"] == digest([s["sha256"] for s in origin["sources"]]),
            "Нарушена идентичность встречи")
    return identity


def continue_update(root, case, choice, explicit, meeting_date=None):
    import listening
    import publication
    info = ensure_inputs(root, case)
    require(load(case / "processing-state.json")["stage"] in TEXT_DONE and info["mode"] != "update",
            "Для продолжения нужна выданная расшифровка")
    require(not any(m.get("meeting_id") == info["meeting_id"] for _, m in history(root)),
            "Для изменения ранее применённой встречи используйте correct")
    require(not meeting_date or meeting_date == info["meeting_date"],
            "Сначала продолжите с прежней датой, затем задайте date с основанием")
    listening.verify(root, case)
    publication.verify_visible(root, case, only=True)
    require(not any(k != case.name and v["mode"] == "update" for k, v in choice["unfinished"].items()),
            "Завершите предыдущее обновление книги")
    begin_transition(root, case, "continue", "Внести готовую расшифровку в книгу", choice, explicit)
    return {"action": "continue", "case_id": case.name, "stage": "transcript_ready"}


def start(root, *, mode="update", workbook=None, sources=None, layout=None, basis=None,
          meeting_date=None, date_basis=None, materials=(), order_basis=None, separate_event_basis=None,
          separate_from=None, manual_guard=False):
    project = initialize(root)
    require(mode in {"update", "transcribe", "check"}, "Неизвестный режим")
    check_date(meeting_date)
    require(meeting_date is None or filled(date_basis), "Нужно свидетельство даты, например указание заказчика")
    if mode == "check":
        layout = "check"
        basis = basis or "Сверка указанной записи и расшифровки по запросу"
    require(separate_event_basis is None or (filled(separate_event_basis) and sources and meeting_date and filled(date_basis)),
            "Подтвердите отдельную встречу, явный источник и дату")
    require(separate_from is None or (filled(separate_event_basis) and isinstance(separate_from, (list, tuple))
            and separate_from and all(isinstance(m, str) for m in separate_from)
            and len(set(separate_from)) == len(separate_from)),
            "Укажите отдельное основание и конкретные прежние встречи")
    requested_separation = sorted(separate_from or [])
    choice = selection(root, workbook=workbook, sources=sources, layout=layout, mode=mode,
                       separate_event_basis=separate_event_basis)
    if mode == "update" and manual_guard:
        choice["manual_guard_version"] = ph.MANUAL_GUARD_VERSION
    paths = choice["sources"]
    if not paths and choice["unfinished"] and not sources and not choice["continue_case"]:
        return {"action": "resume", "unfinished": choice["unfinished"]}
    if choice["questions"]:
        return {"action": "clarify", "questions": choice["questions"], "unfinished": choice["unfinished"]}
    if not paths:
        if choice["continue_case"]:
            return continue_update(root, meeting_path(root, choice["continue_case"]), choice,
                                   bool(workbook), meeting_date)
        return {"action": "no_new_input" if choice["known"] else "missing_input", "known": choice["known"]}
    layout = layout or "single"
    require(layout in {"single", "parts", "parallel", "check"}, "Неизвестное расположение файлов")
    require((layout == "single") == (len(paths) == 1), "Для нескольких входов задайте их связь")
    if layout != "single":
        require(filled(basis), "Укажите основание группировки, основной файл и порядок")
    audio = [p for p in paths if Path(p).suffix.casefold() in EXTENSIONS["audio"]]
    texts = [p for p in paths if p not in audio]
    if layout == "check":
        require(len(audio) == 1 and len(texts) == 1, "Для сверки выберите запись и готовую расшифровку")
    elif layout != "single":
        require(not texts, "Частями или параллельными записями могут быть аудиофайлы")
    if mode == "transcribe":
        require(audio, "Для расшифровки нужна запись")
    keys = [sha256(root / path) for path in paths]
    require(len(keys) == len(set(keys)), "Повторяются точные копии одного файла")
    records = registry(root)
    known = {records["sources"][h] for h in keys if h in records["sources"]}
    separate_from = requested_separation
    if texts and (not audio or layout == "check"):
        # Previously committed exact sources retain legacy replay semantics.
        fresh_text = keys[paths.index(texts[0])] not in records["sources"]
        data, entries = source_text.canonical_export(root / texts[0], validate_order=fresh_text)
        candidates = records["logical_sources"].get(ph.logical_source_sha256(data), [])
        if sha256(root / texts[0]) not in records["sources"] and candidates:
            equivalent = [owner for owner in candidates if _text_equivalent(root, owner, data, entries)]
            if len(equivalent) == 1:
                known.add(equivalent[0])
            elif mode == "check" and known and set(candidates) == known:
                # Supplemental text for this one known recording is checked,
                # not silently published as an independent meeting.
                pass
            elif mode == "check" or not filled(separate_event_basis):
                return {"action": "clarify", "questions": ["Совпадает текст; подтвердите принадлежность записи."],
                        "unfinished": choice["unfinished"]}
            else:
                require(not equivalent and not audio and layout == "single", "Для отдельной встречи нужен самостоятельный исходник")
                require(not separate_from or set(candidates) <= set(separate_from),
                        "Подтвердите отдельность от всех встреч с совпавшим текстом")
                separate_from = separate_from or sorted(candidates)
    parent = None
    if known:
        require(len(known) == 1, "Указаны материалы разных обработанных встреч")
        key = next(iter(known))
        if key.startswith("M-"):
            existing, _, state = latest_case(root, key)
            info = ensure_inputs(root, existing)
            if meeting_date is not None and info.get("meeting_date") not in (None, meeting_date):
                return {"action": "clarify", "meeting_id": key,
                        "questions": ["Дата предоставленного материала противоречит дате известной встречи. "
                                      "Проверьте принадлежность файла либо оформите исправление даты."],
                        "unfinished": choice["unfinished"]}
            hashes = [s["sha256"] for s in info["sources"] + info["parallel"] + info["references"]]
            if layout == "check" and set(hashes) != set(keys):
                require(mode == "check", "Для дополнительной сверки существующей встречи используйте --mode check")
                if state["stage"] not in FINISHED:
                    return {"action": "resume", "case_id": existing.name, "stage": state["stage"],
                            "next": "Сначала завершите начатую обработку, затем запросите сверку"}
                if info["kind"] == "audio":
                    import comparisons
                    require(records["sources"].get(sha256(root / audio[0])) == key,
                            "Незнакомая запись. Сначала установите, является ли она копией")
                    return comparisons.open_check(root, existing, texts[0], basis)
                require(sha256(root / audio[0]) not in records["sources"],
                        "Для обратной сверки к тексту нужна новая запись")
                parent = existing.name
            elif len(paths) > 1:
                require((hashes == keys and info["layout"] == layout)
                        or (layout == "check" and set(hashes) == set(keys)),
                        "Части пересекаются с существующей встречей. Проверьте состав и порядок.")
            if not parent:
                if mode == "update" and state["stage"] in TEXT_DONE and not any(
                        m.get("meeting_id") == key for _, m in history(root)):
                    return continue_update(root, existing, choice, bool(workbook), meeting_date)
                return {"action": "repeat" if state["stage"] in FINISHED else "resume", "case_id": existing.name,
                        "meeting_id": key, "stage": state["stage"]}
        else:
            return {"action": "repeat", "prior_run": key}
    require(separate_event_basis is None or bool(separate_from),
            "Укажите конкретные прежние встречи либо выберите материал с совпадающим текстом")
    for owner in separate_from:
        require(isinstance(owner, str) and owner.startswith("M-"), "Нет проверенных исходных данных прежней встречи")
        prior_case = meeting_path(root, owner)
        prior = ensure_inputs(root, prior_case)
        latest, _, state = latest_case(root, owner)
        latest_info = ensure_inputs(root, latest)
        require(state["stage"] != "duplicate" and load(prior_case / "processing-state.json")["stage"] != "duplicate"
                and prior.get("event_identity") and prior.get("meeting_date") and
                prior["meeting_date"] != meeting_date and latest_info["meeting_date"] == prior["meeting_date"] and
                prior["event_identity"]["date"] == prior["meeting_date"] and
                not set(keys) & set(prior["event_identity"]["raw_sha256"]),
                "Нужны разные подтвержденные даты и проверенные независимые исходники обеих встреч")
    if mode == "update":
        active = {k: v for k, v in choice["unfinished"].items() if v["mode"] == "update"}
        if active:
            return {"action": "resume", "unfinished": active,
                    "next": "Завершите предыдущее обновление, затем повторите выбор новой встречи"}
    extra = [check_explicit(root, p, {"workbook", "audio", "transcript"}) for p in materials]
    require(not set(paths) & set(extra), "Один файл указан как основной и дополнительный")
    if choice["workbook"] and (mode == "update" or workbook):
        ph.validate_workbook_profile((root / choice["workbook"]).read_bytes())
    key = next_case(root, bool(parent))
    case = root / (META + "/corrections" if parent else MEETINGS) / key
    case.parent.mkdir(exist_ok=True)
    stage = Path(tempfile.mkdtemp(dir=case.parent, prefix=".input-"))
    matcher = {"task_match_version": ph.TASK_MATCH_VERSION} if mode == "update" else {}
    if "manual_guard_version" in choice:
        matcher["manual_guard_version"] = choice["manual_guard_version"]
    info = {**matcher, "case_id": key, "meeting_id": key, "version": VERSION, "project_id": project["project_id"],
            "created_utc": now(), "meeting_date": meeting_date, "date_basis": date_basis,
            "order_basis": order_basis, "mode": mode, "layout": layout, "kind": "audio" if audio else "text",
            "selection": basis or ("Явно указан источник" if sources else "Единственный новый источник"),
            "sources": [], "parallel": [], "references": [], "materials": [], "source_sha256": None}
    if parent:
        old = ensure_inputs(root, meeting_path(root, parent))
        require(not meeting_date or not old["meeting_date"] or meeting_date == old["meeting_date"],
                "Сверка противоречит дате исходной встречи")
        info.update(meeting_id=old["meeting_id"], parent_case=parent, recording_case=key,
                    meeting_date=meeting_date or old["meeting_date"], date_basis=date_basis or old["date_basis"],
                    correction_reason="Поступила запись к ранее обработанному тексту")
    main = audio or texts
    groups = {"sources": main[:1] if layout == "parallel" else main,
              "parallel": main[1:] if layout == "parallel" else [],
              "references": texts if audio else [], "materials": extra}
    for group, group_paths in groups.items():
        for i, original in enumerate(group_paths, 1):
            sub = Path(INPUT) / group / f"{i:03d}" / Path(original).name
            h = keys[paths.index(original)] if original in paths else sha256(root / original)
            copy_checked(root / original, stage / sub, h)
            if group in {"sources", "references"} and Path(original).suffix.casefold() in EXTENSIONS["transcript"]:
                # Verify the exact copied bytes before committing the new case.
                source_text.canonical_export(stage / sub, validate_order=True)
            info[group].append({"original": original, "path": relative(root, case / sub), "sha256": h})
    info["set_sha256"] = digest([s["sha256"] for s in info["sources"]])
    if parent:
        old_identity = old.get("event_identity")
        if old_identity:
            info["event_identity"] = old_identity
    else:
        identity = {"meeting_id": key, "set_sha256": info["set_sha256"],
                    "raw_sha256": [s["sha256"] for g in ("sources", "parallel", "references") for s in info[g]],
                    "date": meeting_date, "date_basis": date_basis, "separate_event_basis": separate_event_basis,
                    "separate_from": separate_from}
        info["event_identity"] = identity
        put(stage / INPUT / "event-identity.json", identity, immutable=True)
    save_manifest(stage, info)
    put(stage / "processing-state.json", {"stage": "started", "updated_utc": now(), "path": relative(root, case)})
    put(stage / INPUT / "selection.json", {**matcher, "workbook": choice["workbook"], "explicit": bool(workbook),
                                          "selected_sha256": sha256(root / choice["workbook"])
                                          if choice["workbook"] and mode == "update" else None,
                                          "current_sha256": choice["current_sha256"],
                                          "last_output_sha256": choice["last_output_sha256"]})
    stage.rename(case)
    finish_start(root, case)
    registry(root, save=True)
    return {"action": "created", "case_id": key, "workbook": choice["workbook"],
            "sources": paths, "stage": load(case / "processing-state.json")["stage"]}


def finish_start(root, case):
    info = ensure_inputs(root, case)
    choice = load(case / INPUT / "selection.json")
    if info["mode"] == "update" and not info.get("workbook_copy"):
        info = attach_book(root, case, choice, explicit=choice["explicit"])
    elif info["mode"] != "update":
        book = None
        if choice["workbook"]:
            try:
                data = local(root, choice["workbook"]).read_bytes()
                ph.validate_workbook_profile(data)
                book = data
            except (ValueError, OSError, zipfile.BadZipFile):
                if choice["explicit"]:
                    raise
                event(root, "unavailable_optional_book", case_id=case.name)
        vocabulary.build(root, book, history(root), meeting=case)
    if info["kind"] == "text":
        original = info["sources"][0]
        info["source_sha256"] = source_text.save_text(case, root / original["path"], original["path"],
                                                     info["meeting_date"])
        seal_text(case, info)
        checkpoint(root, case, "transcript_ready")
    else:
        if info["references"]:
            ref = info["references"][0]
            source_text.save_text(case / INPUT / "reference", root / ref["path"], ref["path"], info["meeting_date"])
        checkpoint(root, case, "inputs_ready")


def seal_text(case, info):
    info["map_sha256"] = sha256(case / TEXT / "merged-transcript.json")
    info["paragraphs"] = len(load(case / TEXT / "merged-transcript.json"))
    info["speakers_sha256"] = sha256(case / TEXT / "speakers.json")
    save_manifest(case, info)


def begin_transition(root, case, kind, reason, choice=None, explicit=False):
    """Snapshot the old basis before releasing any sealed version. Replay is idempotent."""
    import listening
    import review
    info = ensure_inputs(root, case)
    state = load(case / "processing-state.json")
    require(kind in {"continue", "refresh", "reopen"} and filled(reason), "Укажите причину перехода")
    require(not (case / "transition.json").exists(), "Завершите прежний переход через resume")
    pending = root / META / "recovery/pending-publications" / (case.name + ".json")
    if pending.exists():
        attempt = load(pending)
        run = clean_id(attempt["run"], r"run-[0-9a-f]{20}")
        require(not (root / META / "history" / run).exists(),
                "Запуск уже в истории. Для новой ручной правки используйте settle без замены книги.")
    if state["stage"] in {"decided", "pending"}:
        review.verified_plan(root, case)
    elif state["stage"] in {"independent_ready", "review"}:
        review.verify_progress(case, allow_legacy=kind == "reopen")
    if info.get("source_sha256"):
        listening.verify(root, case)
    selected = None
    if choice:
        selected = {k: choice[k] for k in ("workbook", "current_sha256", "last_output_sha256")}
        selected["task_match_version"] = ph.TASK_MATCH_VERSION
        if ph.manual_guard_version(choice) or ph.manual_guard_version(info):
            selected["manual_guard_version"] = ph.MANUAL_GUARD_VERSION
        selected["selected_sha256"] = sha256(local(root, choice["workbook"]))
        selected["explicit"] = explicit
        ph.validate_workbook_profile(local(root, choice["workbook"]).read_bytes())
    version = uuid.uuid4().hex[:12]
    archive = case / "previous-bases" / version
    archive.mkdir(parents=True, exist_ok=False)
    files = [case / n for n in ("manifest.json", "source-manifest.json", "processing-state.json")]
    files += [p for p in (case / INPUT).glob("*.json")]
    files += [p for p in (case / TEXT).rglob("*") if p.is_file()]
    saved = {}
    for p in files:
        name = relative(case, p)
        saved[name] = sha256(p)
        copy_checked(p, archive / name, saved[name])
    folders = [name for name in (ITEMS, REVIEWS, DECISIONS, "07-validation") if (case / name).is_dir()]
    for name in folders:
        saved.update({relative(case, p): sha256(p) for p in (case / name).rglob("*") if p.is_file()})
    if pending.exists():
        saved["pending.json"] = sha256(pending)
    transition = {"case_id": case.name, "kind": kind, "version": version, "reason": reason,
                  "time_utc": now(), "selection": selected, "files": saved, "folders": folders,
                  "journal_schema": 1}
    # The active initial intent commits first. Before then, copied snapshots are
    # not an authorized transition. Recovery can complete its immutable archive.
    put(case / "transition.json", {**transition, "initial_sha256": digest(transition)}, immutable=True)
    return finish_transition(root, case)


def _selection_shape(selected):
    required = {"workbook", "selected_sha256", "current_sha256", "last_output_sha256", "explicit"}
    require(isinstance(selected, dict) and required <= set(selected) <= required | {"task_match_version", "manual_guard_version"}
            and filled(selected["workbook"]) and type(selected["explicit"]) is bool,
            "Неверный выбор основания")
    ph.task_match_version(selected)
    ph.manual_guard_version(selected)
    clean_id(selected["selected_sha256"], r"[0-9a-f]{64}")
    for key in ("current_sha256", "last_output_sha256"):
        if selected[key] is not None:
            clean_id(selected[key], r"[0-9a-f]{64}")


def _transition_chain(case, archive):
    """The initial archive is immutable; only selection can be superseded."""
    origin = load(local(archive, "transition.json"))
    require(origin.get("case_id") == case.name and origin.get("version") == archive.name,
            "Не совпала версия прежнего основания")
    if origin["selection"] is not None:
        _selection_shape(origin["selection"])
    successors = {}
    for path in archive.glob("successor-*.json"):
        record = load(local(archive, path.name))
        require(isinstance(record, dict) and set(record) == {"previous_sha256", "transition"}
                and path.name == "successor-" + digest(record) + ".json",
                "Повреждён преемник смены основания")
        prior = clean_id(record["previous_sha256"], r"[0-9a-f]{64}")
        later = record["transition"]
        require(isinstance(later, dict) and set(later) == set(origin)
                and {k: v for k, v in later.items() if k != "selection"} ==
                    {k: v for k, v in origin.items() if k != "selection"}
                and origin["selection"] is not None and prior not in successors,
                "Несвязанный или конфликтующий преемник основания")
        _selection_shape(later["selection"])
        require(later["selection"]["explicit"], "Преемнику требуется явный выбор основания")
        successors[prior] = (digest(record), later)
    chain = [(digest(origin), origin)]
    while chain[-1][0] in successors:
        chain.append(successors.pop(chain[-1][0]))
    require(not successors, "Несвязанный или конфликтующий преемник основания")
    return chain


def _active_transition(root, case):
    active = load(case / "transition.json")
    version = clean_id(active["version"], r"[0-9a-f]{12}")
    archive = local(case, "previous-bases/" + version)
    record = {k: v for k, v in active.items() if k not in {"initial_sha256", "successor_sha256"}}
    if "initial_sha256" in active:
        require("successor_sha256" not in active and active["initial_sha256"] == digest(record)
                and record.get("journal_schema") == 1 and record.get("case_id") == case.name,
                "Повреждён первый план восстановления основания")
        if not (archive / "transition.json").is_file():
            require(not list(archive.glob("successor-*.json")) and not (archive / "completed.json").exists(),
                    "Нельзя восстановить первоначальный план из неполной цепочки")
            if record["selection"] is not None:
                _selection_shape(record["selection"])
            _validate_transition_inputs(root, case, archive, record)
            put(archive / "transition.json", record, immutable=True)
    chain = _transition_chain(case, archive)
    anchor = active.get("successor_sha256", active.get("initial_sha256", chain[0][0]))
    require((anchor, record) in chain, "Повреждён план восстановления основания")
    tip_hash, tip = chain[-1]
    _verify_transition_receipt(case, archive, tip_hash, required=False)
    pointer = {**tip, "successor_sha256": tip_hash} if len(chain) > 1 else tip
    return archive, active, tip, tip_hash, pointer


def _transition_receipt(case, archive, tip_hash):
    return {"case_id": case.name, "version": archive.name, "tip_sha256": tip_hash}


def _verify_transition_receipt(case, archive, tip_hash, *, required):
    path = local(archive, "completed.json")
    if path.exists() or required:
        require(path.is_file() and load(path) == _transition_receipt(case, archive, tip_hash),
                "Не совпала завершённая цепочка смены основания")


def _validate_transition_selection(root, selected):
    _selection_shape(selected)
    workbook = local(root, check_explicit(root, selected["workbook"], {"workbook"}))
    data = workbook.read_bytes()
    require(ph.sha256(data) == selected["selected_sha256"],
            "Редакция изменилась во время перехода. Повторите refresh с новым основанием")
    ph.validate_workbook_profile(data)
    current = local(root, ph.CURRENT_NAME)
    require((sha256(current) if current.is_file() else None) == selected["current_sha256"],
            "Книга изменилась во время выбора")
    runs = history(root)
    require((runs[-1][1]["after_sha256"] if runs else None) == selected["last_output_sha256"],
            "Изменилась история")


def _validate_transition_inputs(root, case, archive, transition):
    """Verify the old materials even when folder/pending renames were interrupted."""
    info = ensure_inputs(root, case)
    folders = transition["folders"]
    require(isinstance(folders, list) and all(f in {ITEMS, REVIEWS, DECISIONS, "07-validation"}
            for f in folders), "Неизвестный каталог перехода")
    for name, h in transition["files"].items():
        saved = local(archive, name)
        if not saved.exists():
            if name == "pending.json":
                saved = local(root, META + "/recovery/pending-publications/" + case.name + ".json")
            elif any(name.startswith(f + "/") and not (archive / f).exists() for f in folders):
                saved = local(case, name)
        require(saved.is_file() and sha256(saved) == h, "Изменена предыдущая версия материалов " + name)
        if name.startswith(TEXT + "/"):
            active = local(case, name)
            require(active.is_file() and sha256(active) == h, "Изменена исходная расшифровка " + name)
    # attach_book may have partially completed, but it never changes the source identity.
    old = load(local(archive, "manifest.json"))
    basis_fields = {"workbook", "workbook_sha256", "workbook_copy", "workbook_reason",
                    "expected_current_sha256", "previous_output_sha256", "external_basis", "mode", "task_match_version", "manual_guard_version"}
    require({k: v for k, v in info.items() if k not in basis_fields} ==
            {k: v for k, v in old.items() if k not in basis_fields},
            "Изменились исходные материалы во время перехода")


def finish_transition(root, case):
    path = case / "transition.json"
    archive, active, transition, tip_hash, pointer = _active_transition(root, case)
    version = transition["version"]
    selected = transition["selection"]
    _validate_transition_inputs(root, case, archive, transition)
    if (archive / "completed.json").is_file():
        # A crash after completion did not authorize reattaching a newer customer book.
        info = ensure_inputs(root, case)
        state = load(case / "processing-state.json")
        require(state.get("transition") == version and state.get("transition_tip_sha256") == tip_hash
                and (selected is None or info["workbook_sha256"] == selected["selected_sha256"]),
                "Не совпала завершённая контрольная точка смены основания")
        verify_previous(case, archive)
        path.unlink()
        registry(root, save=True)
        return {"action": "review_new_basis" if selected else "reopened", "stage": state["stage"],
                "workbook_sha256": info.get("workbook_sha256"), "case_id": case.name,
                "archive": relative(root, archive)}
    if selected:
        _validate_transition_selection(root, selected)
    if active != pointer:
        # A successfully recorded successor is the new intent even if writing the
        # active pointer was interrupted. Subsequent recovery is idempotent.
        put(path, pointer)

    for folder in transition["folders"]:
        require(folder in {ITEMS, REVIEWS, DECISIONS, "07-validation"}, "Неизвестный каталог перехода")
        if not (archive / folder).exists():
            (case / folder).rename(archive / folder)
    if "pending.json" in transition["files"] and not (archive / "pending.json").exists():
        pending = root / META / "recovery/pending-publications" / (case.name + ".json")
        require(sha256(pending) == transition["files"]["pending.json"], "Изменилось ожидание публикации")
        pending.rename(archive / "pending.json")
    verify_previous(case, archive, completed=False)
    if selected:
        info = attach_book(root, case, selected, explicit=selected["explicit"])
        put(case / INPUT / "selection.json", selected)
    else:
        info = ensure_inputs(root, case)
    previous = load(archive / "processing-state.json")
    stage = "transcript_ready" if info.get("source_sha256") else (
        "listening" if previous["stage"] == "listening" else "inputs_ready")
    checkpoint(root, case, stage, transition=version, transition_tip_sha256=tip_hash)
    event(root, "basis_transition", case_id=case.name, version=version, kind_name=transition["kind"])
    put(archive / "completed.json", _transition_receipt(case, archive, tip_hash), immutable=True)
    path.unlink()
    registry(root, save=True)
    return {"action": "review_new_basis" if selected else "reopened", "stage": stage,
            "workbook_sha256": info.get("workbook_sha256"), "case_id": case.name, "archive": relative(root, archive)}


def verify_previous(case, archive, *, completed=True):
    chain = _transition_chain(case, archive)
    tip_hash, record = chain[-1]
    _verify_transition_receipt(case, archive, tip_hash,
                               required=completed and bool(record.get("journal_schema") or len(chain) > 1))
    for name, h in record["files"].items():
        require(sha256(local(archive, name)) == h, "Изменена предыдущая версия материалов " + name)


def refresh(root, case, workbook=None, *, manual_guard=False):
    """Rebase on a changed customer book without losing transcription or old reviews."""
    info = ensure_inputs(root, case)
    state = load(case / "processing-state.json")
    pending_change = case / "transition.json"
    require(state["stage"] not in FINISHED or pending_change.exists(),
            "Опубликованную встречу можно изменить только корректировкой")
    require(info["mode"] == "update" or pending_change.exists(), "Основание меняется только при обновлении книги")
    choice = selection(root, workbook=workbook)
    if manual_guard or ph.manual_guard_version(info):
        choice["manual_guard_version"] = ph.MANUAL_GUARD_VERSION
    require(choice.get("workbook"), "Выберите актуальную книгу")
    old = info.get("workbook_sha256")
    if pending_change.exists():
        archive, active, change, tip_hash, pointer = _active_transition(root, case)
        if (archive / "completed.json").is_file():
            finish_transition(root, case)
            return refresh(root, case, workbook, manual_guard=manual_guard)
        require(change["selection"] and workbook, "Укажите явное новое основание либо продолжите через resume")
        _validate_transition_inputs(root, case, archive, change)
        selected = {k: choice[k] for k in ("workbook", "current_sha256", "last_output_sha256")}
        selected["task_match_version"] = ph.TASK_MATCH_VERSION
        if (ph.manual_guard_version(choice) or ph.manual_guard_version(change["selection"])):
            selected["manual_guard_version"] = ph.MANUAL_GUARD_VERSION
        selected.update(selected_sha256=sha256(local(root, choice["workbook"])), explicit=True)
        _validate_transition_selection(root, selected)
        if change["selection"] != selected:
            successor = {**change, "selection": selected}
            record = {"previous_sha256": tip_hash, "transition": successor}
            # Commit the immutable successor before atomically moving the active pointer.
            successor_sha = digest(record)
            put(archive / ("successor-" + successor_sha + ".json"), record, immutable=True)
            pointer = {**successor, "successor_sha256": successor_sha}
        if active != pointer:
            put(pending_change, pointer)
        return finish_transition(root, case)
    if old and old == sha256(root / choice["workbook"]) and info["expected_current_sha256"] == choice["current_sha256"]:
        return {"action": "unchanged"}
    return begin_transition(root, case, "refresh", "Изменение актуального основания", choice, bool(workbook))


def reopen(root, case, reason):
    state = load(case / "processing-state.json")
    require(state["stage"] in {"independent_ready", "review", "decided", "pending"},
            "Повторный анализ доступен до публикации после начала проверок")
    return begin_transition(root, case, "reopen", reason)


def correction(root, meeting_id, reason, *, text_only=False, workbook=None, manual_guard=False):
    """Fork a new case from the last evidence, and apply only its delta to today's basis."""
    import listening
    import publication
    require(filled(reason), "Укажите основание исправления")
    requested = meeting_path(root, meeting_id)
    meeting_id = ensure_inputs(root, requested)["meeting_id"]
    original, _, state = latest_case(root, meeting_id)
    require(state["stage"] in {"published", "transcribed", "checked"}, "Сначала завершите начатую обработку")
    info = ensure_inputs(root, original)
    listening.verify(root, original)
    publication.verify_visible(root, original, only=state["stage"] in TEXT_DONE)
    runs = [(r, m) for r, m in history(root) if m.get("meeting_id") == meeting_id]
    update = bool(runs) and not text_only
    choice = selection(root, workbook=workbook, mode="update" if update else "transcribe")
    require(not any(v["mode"] == "update" for v in choice["unfinished"].values()) or not update,
            "Сначала завершите незаконченные изменения рабочей книги")
    if update:
        require(choice["workbook"], "Выберите актуальную книгу для корректировки")
        prior, history_entry = runs[-1]
        previous = load(prior / "decisions.json")
        require(sha256(prior / "source.txt") == history_entry["source_sha256"], "Отличается прежний текст")
        info.update(corrects_run=prior.name, previous_source_sha256=history_entry["source_sha256"],
                    previous_meeting_date=previous.get("meeting_date"))
    else:
        require(info["kind"] == "audio", "Для исправления самой расшифровки нужна запись")
        for field in ("corrects_run", "previous_meeting_date", "previous_source_sha256"):
            info.pop(field, None)
    for field in ("workbook", "workbook_copy", "workbook_sha256", "workbook_reason", "external_basis",
                  "expected_current_sha256", "previous_output_sha256"):
        info.pop(field, None)
    key = next_case(root, True)
    case = root / META / "corrections" / key
    case.parent.mkdir(exist_ok=True)
    stage = Path(tempfile.mkdtemp(dir=case.parent, prefix=".input-"))
    info.update(case_id=key, parent_case=original.name, correction_reason=reason, created_utc=now(),
                mode="update" if update else "transcribe", version=VERSION)
    matcher = {"task_match_version": ph.TASK_MATCH_VERSION} if update else {}
    if update and (manual_guard or ph.manual_guard_version(info)):
        matcher["manual_guard_version"] = ph.MANUAL_GUARD_VERSION
    info.pop("task_match_version", None)
    info.pop("manual_guard_version", None)
    info.update(matcher)
    shutil.copytree(original / TEXT, stage / TEXT)
    if (original / INPUT / "reference").exists():
        shutil.copytree(original / INPUT / "reference", stage / INPUT / "reference")
    save_manifest(stage, info)
    selected = {**matcher, "workbook": choice["workbook"] if update else None, "explicit": bool(workbook),
                "selected_sha256": sha256(root / choice["workbook"]) if update else None,
                "current_sha256": choice["current_sha256"], "last_output_sha256": choice["last_output_sha256"]}
    put(stage / INPUT / "selection.json", selected)
    put(stage / "processing-state.json", {"stage": "started", "updated_utc": now(), "path": relative(root, case)})
    stage.rename(case)
    if update:
        attach_book(root, case, selected, explicit=bool(workbook))
    checkpoint(root, case, "transcript_ready")
    registry(root, save=True)
    return {"case_id": key, "meeting_id": meeting_id, "corrects_run": info.get("corrects_run"),
            "parent_case": original.name, "mode": info["mode"]}
