#!/usr/bin/env python3
"""Run real process-crash recovery checks in disposable synthetic projects."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

WORKER = Path(__file__).with_name("worker.py")
META = ".meeting-protocol"
PUBLICATION = [
    "p01-pending-intent", "p02-pending-case-checkpoint", "p03-staging-file", "p04-staging-manifest",
    "p05-run-rename", "p06-current-before-replace", "p07-current-after", "p08-workbook-validation",
    "p09-index-mid", "p10-history-validation", "p11-task-registry", "p12-vocabulary-mid",
    "p13-visible-intent", "p14-visible-file", "p15-visible-manifest", "p16-latest",
    "p17-final-report", "p18-published-case-checkpoint", "p19-pending-unlink", "p20-registry-meetings",
]
START = [
    "s01-audio-raw-copy", "s02-audio-case-rename", "s03-audio-book-snapshot", "s04-audio-attach-manifest",
    "s05-audio-inputs-ready", "s06-audio-registry", "s07-srt-stage-selection", "s08-srt-transcript",
    "s09-srt-map", "s10-srt-seal-manifest", "s11-srt-checkpoint", "s12-srt-registry",
    "s13-transition-copy", "s14-transition-active", "s15-transition-origin", "s16-transition-folder",
    "s17-transition-attach", "s18-transition-checkpoint", "s19-transition-receipt", "s20-transition-successor",
]


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def invoke(script, *args):
    return subprocess.run([sys.executable, "-B", str(script), *map(str, args)],
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


def checked(process):
    require(process.returncode == 0, f"rc={process.returncode}: {process.stderr.strip()[:2000]}")
    return json.loads(process.stdout)


def hashes(root, paths):
    return {path.relative_to(root).as_posix(): sha256(path.read_bytes()).hexdigest() for path in paths if path.is_file()}


def immutable(root):
    history = root / META / "history"
    paths = [p for run in history.glob("run-*") for p in run.rglob("*")]
    for folder in (history / "external-edits", history / "baseline", root / "Архив совещаний"):
        paths.extend(folder.rglob("*"))
    return hashes(root, paths)


def assert_unchanged(root, expected):
    differences = [name for name, digest in expected.items()
                   if not (root / name).is_file() or sha256((root / name).read_bytes()).hexdigest() != digest]
    require(not differences, "Immutable files changed: " + ", ".join(differences))


def leftovers(root, current, case):
    folders = [*(root / META / "history").glob(".pending-*"),
               *root.glob("." + current + ".*"),
               *(root / META / "meetings").glob(".input-*")]
    folders.extend(p for p in (case / "previous-bases").glob("*") if not (p / "completed.json").is_file())
    return [{"path": p.relative_to(root).as_posix(),
             "bytes": p.stat().st_size if p.is_file() else sum(f.stat().st_size for f in p.rglob("*") if f.is_file())}
            for p in folders]


class Sweep:
    def __init__(self, source, temp, group):
        self.temp = temp
        self.frozen = temp / "frozen"
        shutil.copytree(source, self.frozen, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"))
        self.code_sha256 = sha256(json.dumps(hashes(self.frozen, self.frozen.rglob("*")),
                                               sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.cli = self.frozen / "scripts" / "meeting.py"
        self.group = group

    def command(self, root, *args):
        return invoke(self.cli, "--project", root, *args)

    def worker(self, action, root, *args):
        return invoke(WORKER, action, self.frozen, root, *args)

    def clone(self, source, name):
        destination = self.temp / name
        shutil.copytree(source, destination)
        return destination

    def prepare(self):
        if self.group in {"publication", "all"}:
            self.pub_base = self.temp / "publication-base"
            meta = checked(self.worker("fixture", self.pub_base, "publication"))
            self.pub_case, self.target, self.current = meta["case"], meta["run"], meta["current"]
            self.pub_before = (self.pub_base / self.current).read_bytes()
            self.pub_protected = immutable(self.pub_base)
            clean = self.clone(self.pub_base, "publication-clean-reference")
            checked(self.command(clean, "publish", "--case", self.pub_case))
            report = checked(self.command(clean, "verify"))
            h = report["history"]
            require((h["runs"], h["tasks"], h["current_state"]) == (2, 5, "match"), "Unexpected reference publication")
            self.pub_after = (clean / self.current).read_bytes()
            self.pub_expected = hashes(clean, [clean/META/"history"/self.target/name
                                               for name in ("before.xlsx", "after.xlsx", "source.txt", "decisions.json")])
            require(len(self.pub_expected) == 4, "Clean archive is incomplete")
            self.clean_manual_summaries = len(list((clean/META/"history/manual-summaries").glob("*.md")))

        if self.group in {"start", "all"}:
            self.start_base = self.temp / "start-base"
            meta = checked(self.worker("fixture", self.start_base, "start"))
            self.start_case, self.current = meta["case"], meta["current"]
            self.transition_base = self.clone(self.start_base, "transition-base")
            checked(self.worker("fixture", self.transition_base, "transition"))

    def fault(self, root, point, kind, case, result):
        process = self.worker("inject", root, point, kind, case)
        result["fault_rc"] = process.returncode
        require(process.returncode == 79, "Fault not reached: " + process.stderr.strip()[:2000])
        event = json.loads(process.stdout)
        require(event["point"] == point, "Wrong fault point")
        result["fault_path"] = event["path"]

    def recovery(self, root, case, result):
        for retry in (1, 2):
            process = self.command(root, "resume", "--case", case)
            result[f"resume_{retry}_rc"] = process.returncode
            yield checked(process)

    def publication(self, point, result):
        root = self.clone(self.pub_base, point)
        case = root / META / "meetings" / self.pub_case
        self.fault(root, point, "publication", self.pub_case, result)
        result["stage_at_fault"] = read_json(case / "processing-state.json")["stage"]
        current = (root / self.current).read_bytes()
        require(current in (self.pub_before, self.pub_after), "Workbook changed beyond known states")
        result["workbook_at_fault"] = "after" if current == self.pub_after else "before"
        assert_unchanged(root, self.pub_protected)
        at_fault = immutable(root)
        for value in self.recovery(root, self.pub_case, result):
            require(value["run"] == self.target, "Wrong run after resume")
            assert_unchanged(root, self.pub_protected)
            assert_unchanged(root, at_fault)
            assert_unchanged(root, self.pub_expected)
            require((root / self.current).read_bytes() == self.pub_after, "Workbook not equal to clean publication")
            require(len(list((root / META / "history").glob("run-*"))) == 2, "Duplicate run")
        verify = self.command(root, "verify")
        result["verify_rc"] = verify.returncode
        summary = checked(verify)
        h = summary["history"]
        require((h["runs"], h["tasks"], h["current_state"]) == (2, 5, "match"), "Incorrect history after replay")
        require(not summary["unfinished"], "Published case remains unfinished")
        registry = read_json(root / META / "registry/meetings.json")
        require(registry[self.pub_case]["stage"] == "published", "Terminal registry stale")
        result["verified_runs"], result["verified_tasks"] = h["runs"], h["tasks"]
        if len(list((root/META/"history/manual-summaries").glob("*.md"))) > self.clean_manual_summaries:
            result.setdefault("warnings", []).append("extra_manual_summary")
        self.finish_observations(root, case, result)

    def start(self, point, result):
        kind = point.split("-")[1]
        root = self.clone(self.transition_base if kind == "transition" else self.start_base, point)
        case = root / META / "meetings" / self.start_case
        protected = immutable(root)
        source_paths = [root / p for p in ("new.wav", "new.srt", "План.xlsx")]
        raw = hashes(root, source_paths)
        require(len(raw) == 3, "Synthetic fixture incomplete")
        if point == "s20-transition-successor":
            self.fault(root, "s14-transition-active", "transition", self.start_case, {})
            checked(self.worker("fixture", root, "second-revision"))
        current = (root / self.current).read_bytes()
        old_review = {}
        if kind == "transition":
            for folder in ("04-extraction", "05-review", "06-decisions"):
                old_review.update(hashes(case, (case / folder).rglob("*")))
        self.fault(root, point, kind, self.start_case, result)
        require((root / self.current).read_bytes() == current, "Workbook changed before publication")
        assert_unchanged(root, protected)
        result["pre_case_exists"] = case.exists()
        if kind == "transition":
            if not (case / "transition.json").exists() and read_json(case/"processing-state.json")["stage"] == "decided":
                retry = self.command(root, "refresh", "--case", self.start_case, "--workbook", self.current)
                result["refresh_retry_rc"] = retry.returncode
                checked(retry)
        else:
            retry = self.command(root, "start", "--source", "new.wav" if kind == "audio" else "new.srt",
                                 "--date", "2030-01-02", "--date-basis", "Учебная дата")
            result["start_retry_rc"] = retry.returncode
            if retry.returncode:
                require(case.exists(), retry.stderr.strip())
                result.setdefault("warnings", []).append("repeat_start_failed: " + retry.stderr.strip()[:500])
            else:
                require(checked(retry).get("case_id") == self.start_case, "Duplicate or incorrect case")
        for _ in self.recovery(root, self.start_case, result):
            assert_unchanged(root, protected)
            require((root / self.current).read_bytes() == current, "Workbook changed during recovery")
        verify = self.command(root, "verify")
        result["verify_rc"] = verify.returncode
        report = checked(verify)
        require(report["history"]["runs"] == 1, "Duplicate publication")
        require(report["unfinished"] == [self.start_case] and len(report["cases"]) == 2, "Duplicate or lost case")
        stage = read_json(case / "processing-state.json")["stage"]
        require(stage == ("listening" if kind == "audio" else "transcript_ready"), "Unexpected recovered stage")
        info = read_json(case / "manifest.json")
        require(info == read_json(case / "source-manifest.json"), "Manifest copies diverged")
        require((root / info["workbook_copy"]).read_bytes() == current, "Wrong selected snapshot")
        expected_source = "new.wav" if kind == "audio" else "new.srt"
        require(sha256((root / info["sources"][0]["path"]).read_bytes()).hexdigest() == raw[expected_source],
                "Incorrect source snapshot")
        if kind != "audio":
            require(bool(info["source_sha256"]), "Canonical text not sealed")
            rows = read_json(case / "03-transcription/merged-transcript.json")
            actual = [(x["start_ms"], x["end_ms"], x["speaker"]) for x in rows]
            require(actual == [(2420, 4000, "A"), (5000, 8020, "Б")], "SRT time or speakers changed")
        if kind == "transition":
            require(not (case / "transition.json").exists(), "Transition remains pending")
            complete = [p.parent for p in (case / "previous-bases").glob("*/completed.json")]
            require(len(complete) == 1, "Missing or duplicate completed transition")
            assert_unchanged(complete[0], old_review)
        assert_unchanged(root, raw)
        assert_unchanged(root, protected)
        result["verified_runs"] = 1
        self.finish_observations(root, case, result)

    def finish_observations(self, root, case, result):
        result["leftovers"] = leftovers(root, self.current, case)
        if result["leftovers"]:
            result.setdefault("warnings", []).append("abandoned_temporary_files")
        case_state = read_json(case / "processing-state.json")["stage"]
        global_state = read_json(root / META / "state.json")["stage"]
        result["case_stage"], result["global_stage"] = case_state, global_state
        if case_state != global_state:
            result.setdefault("warnings", []).append("stale_global_state")

    def test(self, point):
        result = {"point": point}
        try:
            if point.startswith("p"):
                self.publication(point, result)
            else:
                self.start(point, result)
            result["result"] = "PASS"
        except Exception as exc:
            result["result"] = "FAIL"
            result["error"] = str(exc).replace(str(self.temp), "<temporary>")
        return result

    def run(self):
        self.prepare()
        points = ([] if self.group == "start" else PUBLICATION) + ([] if self.group == "publication" else START)
        results = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.test, point) for point in points]
            for completed in as_completed(jobs):
                result = completed.result()
                results.append(result)
                print(f"{result['point']}: {result['result']}", file=sys.stderr, flush=True)
        results.sort(key=lambda result: result["point"])
        return {"schema_version": 1, "group": self.group, "frozen_sha256": self.code_sha256,
                "passed": sum(r["result"] == "PASS" for r in results),
                "failed": sum(r["result"] == "FAIL" for r in results),
                "results": results}


def main():
    parser = argparse.ArgumentParser(description="Синтетическая проверка восстановления после аварийных остановок.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2],
                        help="Корень репозитория или каталог meeting-protocol; по умолчанию текущий репозиторий")
    parser.add_argument("--group", choices=("publication", "start", "all"), default="all",
                        help="Какие проверки запускать; по умолчанию все 40")
    parser.add_argument("--report", type=Path, help="Сохранить JSON в новый файл; существующие файлы не заменяются")
    args = parser.parse_args()
    if args.report and args.report.exists():
        parser.error("Файл отчёта уже существует")
    source = args.root.resolve()
    if (source / "meeting-protocol" / "scripts" / "meeting.py").is_file():
        source /= "meeting-protocol"
    for required in ("scripts/meeting.py", "tests/test_review.py", "assets/demo/input.xlsx"):
        if not (source / required).is_file():
            parser.error(f"Нет исходного файла: {required}")
    try:
        with tempfile.TemporaryDirectory(prefix="recovery-sweep-") as directory:
            report = Sweep(source, Path(directory), args.group).run()
    except Exception as exc:
        print(f"Не удалось выполнить проверки: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.report:
        try:
            with args.report.open("x", encoding="utf-8") as file:
                file.write(text)
        except OSError as exc:
            print(f"Не удалось записать новый отчёт: {exc}", file=sys.stderr)
            return 2
    else:
        sys.stdout.write(text)
    print(f"PASS {report['passed']}, FAIL {report['failed']}", file=sys.stderr)
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
