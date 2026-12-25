"""Координатор скилла meeting-protocol. Смысловую работу выполняют GPT и независимые агенты."""
import argparse
from datetime import datetime
import json
import platform
from pathlib import Path
import sys
import zipfile

import audio_tools
import comparisons
import history_index
import listening
import next_tools
import project_flow as flow
import protocol_history as ph
import publication
import review
import source_text
import vocabulary
from mp_io import (META, INPUT, TEXT, ITEMS, REVIEWS, DECISIONS, VERSION, local, relative, load,
                   optional, dump, require, safe_tree, sha256, check_date, filled, put, event, checkpoint)

READ_ONLY = {"doctor", "inspect", "status", "verify", "search", "probe", "agenda", "assignments"}


def doctor(root):
    try:
        version = audio_tools.ffmpeg_version()
        error = None
    except (ValueError, OSError) as exc:
        version = None
        error = str(exc)
    return {"skill": VERSION, "python": platform.python_version(), "python_ok": sys.version_info >= (3, 10),
            "ffmpeg": version, "ffmpeg_error": error, "text_available": sys.version_info >= (3, 10),
            "project_initialized": local(root, META + "/project.json").is_file(),
            "listening": "Проверить реальным коротким звуком в этом чате и отдельном контексте до полного прохода",
            "independent_reviews": "Нужны три отдельные проверки через средства делегирования Codex"}


def find_case(root, key):
    if key:
        return flow.meeting_path(root, key)
    active = [p for p, _, s in flow.all_cases(root) if s["stage"] not in flow.FINISHED]
    if len(active) != 1:
        raise ValueError("Укажите --case. Незавершённые обработки — " + ", ".join(p.name for p in active))
    return active[0]


def status(root, case):
    state = load(case / "processing-state.json")
    if any((case / p).is_file() for p in ("transition.json", "transcript-pending.json", "date-pending.json")):
        return {"case_id": case.name, "state": state, "action": "resume", "path": relative(root, case)}
    info = flow.ensure_inputs(root, case)
    facts = {k: info.get(k) for k in ("case_id", "meeting_id", "mode", "kind", "layout", "workbook",
                                        "meeting_date", "source_sha256", "paragraphs", "workbook_sha256",
                                        "corrects_run", "parent_case", "recording_case", "duration_ms", "chunk_count")}
    result = {**facts, "path": relative(root, case), "state": state,
              "sources": [s["original"] for s in info["sources"]], "parallel": [s["original"] for s in info["parallel"]]}
    if state["stage"] == "listening":
        result.update(listening.progress(root, case))
    if state["stage"] == "review":
        result["missing_reviews"] = [r for r in review.ROLES if r not in state.get("reports", {})]
        result["review_version"] = state["version"]
        result["independent_sha256"] = load(case / ITEMS / "review-input.json")["independent_sha256"]
    if info.get("workbook_sha256"):
        path = local(root, info["workbook"])
        result["basis_still_matches"] = path.is_file() and sha256(path) == info["workbook_sha256"]
    if state["stage"] == "pending":
        current = local(root, ph.CURRENT_NAME)
        result["current_sha256"] = sha256(current) if current.is_file() else None
        result["run_archived"] = (local(root, META + "/history/" + state["run"]) / "manifest.json").is_file()
    if (case / "supplemental-checks").exists():
        result["pending_comparisons"] = comparisons.verify(root, case, info)
    return result


def _repair_transcript_pointer(root, case, state):
    """Repair a lagging diagnostic pointer only for the latest verified checkpoint."""
    pointer = local(root, META + "/state.json")
    previous = optional(pointer)
    if previous == state or state.get("path") != relative(root, case):
        return
    cases = [(path, value) for path, _, value in flow.all_cases(root)]
    # An existing pointer must identify an exact checkpoint of another case.
    # Do not silently overwrite an unrecognized or contradictory pointer.
    if previous is not None and not any(path != case and value == previous for path, value in cases):
        return
    def timestamp(value):
        try:
            stamp = datetime.fromisoformat(value["updated_utc"])
            return stamp if stamp.utcoffset() is not None else None
        except (ValueError, KeyError, TypeError):
            return None
    current = timestamp(state)
    if current is None or not any(path == case and value == state for path, value in cases):
        return
    # These are service checkpoint times, not dates/order of real meetings.
    for path, value in cases:
        if path != case:
            stamp = timestamp(value)
            if stamp is None or stamp >= current:
                return
    put(pointer, state)


def resume(root, case):
    if (case / "transition.json").exists():
        flow.finish_transition(root, case)
    listening.recover(root, case)
    if (case / "date-pending.json").exists():
        finish_date(root, case)
    state = load(case / "processing-state.json")
    info = flow.ensure_inputs(root, case)
    if state["stage"] == "started":
        if info.get("parent_case") and info.get("source_sha256"):
            if info["mode"] == "update" and not info.get("workbook_copy"):
                choice = load(case / INPUT / "selection.json")
                flow.attach_book(root, case, choice, explicit=choice["explicit"])
            checkpoint(root, case, "transcript_ready")
        else:
            flow.finish_start(root, case)
        state = load(case / "processing-state.json")
    if state["stage"] == "duplicate":
        return status(root, case)
    if state["stage"] in {"inputs_ready", "listening"}:
        listening.prepare(root, case)
    elif state["stage"] in {"pending", "decided", "published", "transcribed", "checked"}:
        return publication.publish(root, case)
    elif state["stage"] == "transcript_ready" and info["mode"] != "update":
        return publication.publish_text(root, case)
    else:
        listening.verify(root, case)
        if state["stage"] == "transcript_ready":
            _repair_transcript_pointer(root, case, state)
    flow.registry(root, save=True)
    return status(root, case)


def set_day(root, case, value, basis):
    info = flow.ensure_inputs(root, case)
    stage = load(case / "processing-state.json")["stage"]
    require(stage in {"inputs_ready", "listening", "transcript_ready"},
            "Уточнить дату можно до независимой проверки этой встречи")
    require(filled(basis), "Укажите прямое свидетельство даты")
    if stage == "transcript_ready":
        listening.verify(root, case)
    new = {**info, "meeting_date": check_date(value), "date_basis": basis}
    put(case / "date-pending.json", {"previous": info, "current": new}, immutable=True)
    return finish_date(root, case)


def finish_date(root, case):
    from mp_io import digest
    pending = case / "date-pending.json"
    change = load(pending)
    info = flow.ensure_inputs(root, case)
    before, after = change["previous"], change["current"]
    require(info in (before, after) and filled(after["date_basis"])
            and {**before, "meeting_date": check_date(after["meeting_date"]),
                 "date_basis": after["date_basis"]} == after, "Изменены данные при уточнении даты")
    put(case / INPUT / "dates" / (digest(change) + ".json"), change, immutable=True)
    flow.save_manifest(case, after)
    if after.get("source_sha256"):
        put(case / TEXT / "Расшифровка.md", listening.markdown(case, after["meeting_date"]))
        listening.verify(root, case)
    pending.unlink()
    event(root, "meeting_date", case_id=case.name, date=after["meeting_date"])
    flow.registry(root, save=True)
    return {"meeting_date": after["meeting_date"], "basis": after["date_basis"]}


def add_arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=".", type=Path, help="Корень одного проекта")
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("doctor", "init", "verify", "index"):
        sub.add_parser(name)
    sub.add_parser("probe").add_argument("path")
    for name in ("inspect", "start"):
        command = sub.add_parser(name)
        command.add_argument("--workbook")
        command.add_argument("--source", action="append", dest="sources")
        command.add_argument("--mode", choices=["update", "transcribe", "check"], default="update")
        command.add_argument("--layout", choices=["single", "parts", "parallel", "check"])
        if name == "start":
            command.add_argument("--basis")
            command.add_argument("--date", dest="meeting_date")
            command.add_argument("--date-basis")
            command.add_argument("--separate-event-basis", help="Явное свидетельство отдельной встречи при совпадающем тексте")
            command.add_argument("--separate-from", action="append", help="ID конкретной прежней встречи, от которой отличается новая запись")
            command.add_argument("--order-basis")
            command.add_argument("--material", dest="materials", action="append", default=[])
    commands = {}
    for name in ("status", "resume", "prepare", "record", "notes", "extract", "merge", "independent",
                 "draft", "review", "decide", "publish", "refresh", "correct", "date", "alias",
                 "duplicate", "reopen", "revise", "settle", "compare", "relisten"):
        cmd = commands[name] = sub.add_parser(name)
        cmd.add_argument("--case", help="M-000001 или C-000001")
        if name in {"record", "notes", "merge", "independent", "draft", "review", "decide", "revise", "compare", "relisten"}:
            cmd.add_argument("--file", required=True, help="JSON относительно корня")
    commands["record"].add_argument("--pass", dest="kind", choices=list(listening.PASSED), required=True)
    commands["notes"].add_argument("--chunk", required=True)
    commands["notes"].add_argument("--agent", required=True)
    commands["review"].add_argument("--role", choices=list(review.ROLES), required=True)
    commands["extract"].add_argument("--start-ms", type=int, required=True)
    commands["extract"].add_argument("--end-ms", type=int, required=True)
    commands["extract"].add_argument("--variant", default="original")
    commands["extract"].add_argument("--parallel", type=int)
    commands["refresh"].add_argument("--workbook")
    commands["correct"].add_argument("--reason", required=True)
    commands["correct"].add_argument("--workbook")
    commands["correct"].add_argument("--text-only", action="store_true")
    commands["reopen"].add_argument("--reason", required=True)
    for k in ("of", "basis", "begin", "end"):
        commands["duplicate"].add_argument("--" + k, required=True)
    commands["settle"].add_argument("--current-sha256", required=True)
    commands["settle"].add_argument("--basis", required=True)
    commands["date"].add_argument("--date", required=True)
    commands["date"].add_argument("--basis", required=True)
    commands["alias"].add_argument("--source", required=True)
    commands["alias"].add_argument("--basis", required=True)
    confirm = sub.add_parser("dictionary")
    confirm.add_argument("category", choices=list(vocabulary.NAMES))
    confirm.add_argument("--value", required=True)
    confirm.add_argument("--basis", required=True)
    confirm.add_argument("--previous")
    confirm.add_argument("--hypothesis", action="store_true")
    confirm.add_argument("--role")
    confirm.add_argument("--organization")
    search = sub.add_parser("search")
    for name in ("task-id", "field", "kind", "query", "since", "until", "overdue-on", "meeting-id", "run"):
        search.add_argument("--" + name)
    sub.add_parser("analytics").add_argument("--as-of", required=True)
    for name in ("agenda", "assignments"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--as-of", required=True)
        cmd.add_argument("--format", choices=("json", "markdown"), default="json")
        if name == "agenda":
            cmd.add_argument("--near-days", type=int, default=7)
            cmd.add_argument("--stale-meetings", type=int, default=3)
        else:
            cmd.add_argument("--owner", help="Точное известное значение поля C; черновик только этой группы")
    return parser


def execute(root, args):
    action = args["action"]
    kwargs = {k: v for k, v in args.items() if k not in {"project", "action", "case", "file"}}
    if action == "doctor":
        return doctor(root)
    if action == "inspect":
        return flow.selection(root, **kwargs)
    if action == "probe":
        return audio_tools.probe(root / flow.check_explicit(root, args["path"], {"audio"}))
    if action == "init":
        return flow.initialize(root)
    if action == "start":
        return flow.start(root, manual_guard=True, **kwargs)
    if action in {"agenda", "assignments"}:
        output = kwargs.pop("format")
        agenda = action == "agenda"
        result = next_tools.project(root, agenda=agenda, **kwargs)
        return next_tools.markdown(result, agenda) if output == "markdown" else result
    if action == "search":
        return history_index.search(root, **kwargs)
    if action == "verify":
        return publication.verify_project(root)
    if action == "index":
        flow.registry(root, save=True)
        return history_index.build(root)
    if action == "analytics":
        return history_index.analytics(root, **kwargs)
    if action == "dictionary":
        entry = vocabulary.confirm(root, **kwargs)
        current = local(root, ph.CURRENT_NAME)
        return {"entry": entry, "counts": vocabulary.build(root, current.read_bytes() if current.exists() else None,
                                                            flow.history(root))}
    if action == "status" and not args.get("case"):
        return {"cases": flow.registry(root)["meetings"],
                "pending_comparisons": [{"case_id": p.parent.parent.parent.name, "text_sha256": p.parent.name}
                    for p in (root / META).glob("*/*/supplemental-checks/*/input.json")
                    if not (p.parent / "result.json").exists() and not p.parent.name.startswith(".")],
                "pending": sorted(p.stem for p in (root / META / "recovery/pending-publications").glob("*.json"))}
    case = find_case(root, args.get("case"))
    if action == "status":
        return status(root, case)
    if action == "resume":
        return resume(root, case)
    if action != "refresh":
        require(not (case / "transition.json").exists(), "Завершите смену основания через resume")
    require(not (case / "transcript-pending.json").exists() and not (case / "date-pending.json").exists(),
            "Завершите смену версии через resume")
    if action == "duplicate":
        return flow.duplicate(root, case, args["of"], args["basis"], args["begin"], args["end"])
    if action == "settle":
        return publication.publish(root, case, keep_current=args["current_sha256"], basis=args["basis"])
    if action == "reopen":
        return flow.reopen(root, case, args["reason"])
    if action == "prepare":
        return listening.prepare(root, case)
    if action == "publish":
        return publication.publish(root, case)
    if action == "extract":
        info = load(case / "manifest.json")
        source = flow.audio_case(root, info)
        if args["parallel"] is not None:
            require(1 <= args["parallel"] <= len(info["parallel"]), "Нет параллельной записи")
            source = source / "parallel" / f"{args['parallel']:03}"
        return audio_tools.extract(root, source, args["start_ms"], args["end_ms"], args["variant"])
    if action == "correct":
        return flow.correction(root, case.name, manual_guard=True, **kwargs)
    if action == "refresh":
        return flow.refresh(root, case, args["workbook"], manual_guard=True)
    if action == "date":
        return set_day(root, case, None if args["date"] == "null" else args["date"], args["basis"])
    if action == "alias":
        return flow.alias(root, case.name, args["source"], args["basis"])
    if action == "notes":
        notes = local(root, args["file"]).read_text(encoding="utf-8-sig")
        doc = listening.from_notes(root, case, args["chunk"], args["agent"], notes)
        result = listening.record(root, case, "primary", doc)
        put(case / TEXT / "notes" / (args["chunk"] + ".txt"), notes, immutable=True)
        return result
    doc = load(local(root, args["file"]))
    if action == "compare":
        return comparisons.compare(root, case, doc)
    if action == "relisten":
        return comparisons.relisten(root, case, doc)
    if action == "revise":
        require(load(case / "processing-state.json")["stage"] == "transcript_ready"
                and not (case / "08-publication/transcript/publication-manifest.json").exists(),
                "Сначала создайте отдельную версию через correct либо вернитесь к тексту через reopen")
        return listening.revise(root, case, doc)
    if action == "record":
        return listening.record(root, case, args["kind"], doc)
    if action == "merge":
        return listening.merge(root, case, doc)
    if action == "independent":
        return review.independent(root, case, doc)
    if action == "draft":
        return review.prepare(root, case, doc)
    if action == "review":
        return review.report(root, case, args["role"], doc)
    if action == "decide":
        return review.decide(root, case, doc)
    raise ValueError(f"Неизвестная команда {action}")


def main():
    args = vars(add_arguments().parse_args())
    root = args["project"].resolve()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    try:
        require(root.is_dir(), "Не найдена папка проекта")
        meta = local(root, META)
        safe_tree(meta)
        if args["action"] in READ_ONLY:
            result = execute(root, args)
        else:
            meta.mkdir(exist_ok=True)
            with ph.output_lock(meta / "coordinator"):
                if args["action"] not in {"init", "start"}:
                    require((meta / "project.json").is_file(), "Сначала выполните start или init")
                    flow.upgrade_project_schema(root)
                if args["action"] == "resume":
                    publication.recover_create_only_link(root, find_case(root, args.get("case")))
                result = execute(root, args)
        print(result if isinstance(result, str) else dump(result).decode("utf-8"), end="")
    except (OSError, ValueError, KeyError, TypeError, IndexError, RuntimeError, zipfile.BadZipFile) as exc:
        error = {"command": args["action"], "type": type(exc).__name__, "error": str(exc)}
        if isinstance(exc, PermissionError):
            error["next"] = "Закройте книгу и продолжите через resume. Не изменяйте исходники."
        if isinstance(exc, KeyError):
            error["next"] = "Сверьте обязательные поля JSON и порядок этапов."
        if args["action"] not in READ_ONLY:
            try:
                if local(root, META + "/project.json").is_file():
                    event(root, "failure", log="errors", command=args["action"], error_type=type(exc).__name__,
                          case_id=args.get("case"))
            except (OSError, ValueError):
                pass
        print(json.dumps(error, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
