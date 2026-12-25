"""Private subprocess entry point for recovery-sweep; never run on user projects."""
from pathlib import Path
import json
import os
import sys


def fixture(skill, root, kind):
    sys.path.insert(0, str(skill / "tests"))
    from test_review import new_case, decide_basic
    from test_transitions import changed, signal
    from mp_io import put, digest
    import publication
    import meeting
    import protocol_history as ph
    import project_flow as flow
    import review

    if kind == "second-revision":
        book = root / ph.CURRENT_NAME
        put(book, changed(book.read_bytes(), "Ручной отдел 2"))
        return {}

    if kind == "transition":
        result = flow.start(root, sources=["new.srt"], meeting_date="2030-01-02", date_basis="Учебная дата")
        case = flow.meeting_path(root, result["case_id"])
        decide_basic(root, case)
        book = root / ph.CURRENT_NAME
        put(book, changed(book.read_bytes(), "Ручной отдел 1"))
        return {"case": case.name}

    root.mkdir()
    first = new_case(root, "Проверить комплектность завтра.\n\nБез согласования не начинать.")
    meeting.set_day(root, first, "2030-01-01", "Учебная дата")
    decide_basic(root, first)
    publication.publish(root, first)

    if kind == "publication":
        second = new_case(root, "Проверить дополнительный комплект документов.")
        meeting.set_day(root, second, "2030-01-02", "Учебная дата")
        decide_basic(root, second)
        return {"case": second.name,
                "run": "run-" + digest(review.verified_plan(root, second))[:20],
                "current": ph.CURRENT_NAME}
    if kind != "start":
        raise ValueError(f"Unknown fixture: {kind}")
    signal(root / "new.wav")
    put(root / "new.srt", "1\n00:00:02,420 --> 00:00:04,000\nA: Проверить новый комплект.\n\n"
        "2\n00:00:05,000 --> 00:00:08,020\nБ: Уточнить расход.\n")
    return {"case": "M-000002", "current": ph.CURRENT_NAME}


def inject(skill, root, point, kind, case):
    sys.path.insert(0, str(skill / "scripts"))
    import meeting
    import protocol_history as ph
    import publication

    if kind == "publication":
        args = ["publish", "--case", case]
    elif kind in {"audio", "srt"}:
        args = ["start", "--source", "new.wav" if kind == "audio" else "new.srt",
                "--date", "2030-01-02", "--date-basis", "Учебная дата"]
    elif kind == "transition":
        args = ["refresh", "--case", case, "--workbook", ph.CURRENT_NAME]
    else:
        raise ValueError(f"Unknown recovery group: {kind}")
    sys.argv = [str(skill / "scripts/meeting.py"), "--project", str(root), *args]

    def key(path):
        path = Path(path)
        return path.relative_to(root).as_posix() if path.is_relative_to(root) else path.name

    def stop(path):
        print(json.dumps({"point": point, "path": key(path)}, ensure_ascii=False), flush=True)
        os._exit(79)  # Deliberately skip finally/cleanup, just as a terminated process does.

    def document(data):
        try:
            value = json.loads(data)
            return value if isinstance(value, dict) else {}
        except (ValueError, TypeError, UnicodeError):
            return {}

    original_atomic = ph.atomic_write

    def atomic(path, data, **kwargs):
        path = Path(path)
        relative = key(path)
        original_atomic(path, data, **kwargs)  # Let the real write and validation complete.
        actual_case = f"/{case}/" in relative
        is_case_manifest = relative.endswith(f"/{case}/manifest.json")
        is_case_state = relative.endswith(f"/{case}/processing-state.json")
        v = document(data)
        checks = {
            "p01-pending-intent": relative.endswith(f"pending-publications/{case}.json"),
            "p02-pending-case-checkpoint": is_case_state and v.get("stage") == "pending",
            "p07-current-after": path == root / ph.CURRENT_NAME,
            "p08-workbook-validation": path.name == "workbook-validation.json",
            "p09-index-mid": relative.endswith("/indexes/task-history.json"),
            "p10-history-validation": path.name == "history-validation.json",
            "p11-task-registry": relative.endswith("/registry/tasks.json"),
            "p12-vocabulary-mid": relative.endswith("/context/people.json"),
            "p13-visible-intent": relative.endswith("/08-publication/intent.json") and actual_case,
            "p14-visible-file": path.name == "Протокол до совещания.xlsx" and "Архив совещаний" in relative,
            "p15-visible-manifest": path.name == "publication-manifest.json" and actual_case,
            "p16-latest": path == root / publication.LATEST,
            "p17-final-report": path.name == "final-report.json" and actual_case,
            "p18-published-case-checkpoint": is_case_state and v.get("stage") == "published",
            "p20-registry-meetings": relative.endswith("/registry/meetings.json"),
            "s03-audio-book-snapshot": actual_case and "/01-input/books/" in relative,
            "s04-audio-attach-manifest": is_case_manifest and bool(v.get("workbook_copy")),
            "s05-audio-inputs-ready": is_case_state and v.get("stage") == "inputs_ready",
            "s06-audio-registry": relative.endswith("/registry/meetings.json"),
            "s07-srt-stage-selection": "/meetings/.input-" in relative and relative.endswith("/01-input/selection.json"),
            "s08-srt-transcript": actual_case and path.name == "transcript.txt",
            "s09-srt-map": actual_case and path.name == "merged-transcript.json",
            "s10-srt-seal-manifest": is_case_manifest and bool(v.get("source_sha256")),
            "s11-srt-checkpoint": is_case_state and v.get("stage") == "transcript_ready",
            "s12-srt-registry": relative.endswith("/registry/meetings.json"),
            "s14-transition-active": relative.endswith(f"/{case}/transition.json") and "initial_sha256" in v,
            "s15-transition-origin": actual_case and "/previous-bases/" in relative and path.name == "transition.json",
            "s17-transition-attach": is_case_manifest and bool(v.get("workbook_copy")),
            "s18-transition-checkpoint": is_case_state and bool(v.get("transition_tip_sha256")),
            "s19-transition-receipt": actual_case and "/previous-bases/" in relative and path.name == "completed.json",
            "s20-transition-successor": actual_case and "/previous-bases/" in relative and path.name.startswith("successor-")
        }
        if checks.get(point):
            stop(path)

    ph.atomic_write = atomic
    original_write = ph._write_new

    def write_new(path, data):
        original_write(path, data)
        path = Path(path)
        if path.parent.name.startswith(".pending-"):
            if ((point == "p03-staging-file" and path.name == "before.xlsx") or
                    (point == "p04-staging-manifest" and path.name == "manifest.json")):
                stop(path)

    ph._write_new = write_new
    original_rename = Path.rename

    def rename(self, target):
        result = original_rename(self, target)
        relative = key(target)
        if point == "p05-run-rename" and self.name.startswith(".pending-") and Path(target).name.startswith("run-"):
            stop(target)
        if point == "s02-audio-case-rename" and self.name.startswith(".input-") and Path(target).name == case:
            stop(target)
        if point == "s16-transition-folder" and f"/{case}/previous-bases/" in relative and self.parent.name == case and self.name == "04-extraction":
            stop(target)
        return result

    Path.rename = rename
    original_replace = os.replace

    def replace(src, dest, *args, **kwargs):
        if point == "p06-current-before-replace" and Path(dest) == root / ph.CURRENT_NAME:
            stop(dest)  # Immediately before the real workbook replacement.
        result = original_replace(src, dest, *args, **kwargs)
        relative = key(dest)
        if point == "s01-audio-raw-copy" and "/meetings/.input-" in relative and relative.endswith("/new.wav"):
            stop(dest)
        if point == "s13-transition-copy" and f"/{case}/previous-bases/" in relative and relative.endswith("/manifest.json"):
            stop(dest)
        return result

    os.replace = replace
    original_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        result = original_unlink(self, *args, **kwargs)
        if point == "p19-pending-unlink" and self.name == case + ".json" and self.parent.name == "pending-publications":
            stop(self)
        return result

    Path.unlink = unlink
    sys.exit(meeting.main())


if __name__ == "__main__":
    action, skill_path, project_path, *rest = sys.argv[1:]
    skill = Path(skill_path).resolve()
    root = Path(project_path).resolve()
    if action == "fixture":
        print(json.dumps(fixture(skill, root, rest[0]), ensure_ascii=False))
    elif action == "inject":
        inject(skill, root, *rest)
    else:
        raise SystemExit("Internal worker: unknown action")
