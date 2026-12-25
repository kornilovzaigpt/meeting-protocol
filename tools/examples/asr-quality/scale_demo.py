"""Искусственная нагрузочная проверка оценщика, не тест модели распознавания."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def stamp(ms):
    sec, ms = divmod(ms, 1000)
    return f"{sec // 3600:02d}:{(sec // 60) % 60:02d}:{sec % 60:02d},{ms:03d}"


def main():
    scorer = Path(__file__).resolve().parents[2] / "asr_quality.py"
    with tempfile.TemporaryDirectory(prefix="asr-quality-scale-") as directory:
        root = Path(directory)
        variants = {name: [] for name in ("gold", "exact", "changed", "missing")}
        speakers = ("A", "B", "C", "D")
        fields = []
        # 960 cues, every five seconds, 9,600 reference words, no real audio.
        for i in range(960):
            start = i * 5000
            end = start + 4000
            speaker = speakers[i % len(speakers)]
            n = 1000 + i
            text = f"проверить комплектность материала номер {n} до начала монтажа по согласованию"
            wrong = text.replace(str(n), str(n + 10000)) if i % 10 == 0 else text
            for name, rendered in (("gold", text), ("exact", text), ("changed", wrong), ("missing", text)):
                if name == "missing" and i % 20 == 0:
                    continue
                rows = variants[name]
                rows.append(f"{len(rows) + 1}\n{stamp(start)} --> {stamp(end)}\n{speaker}: {rendered}\n")
            if i % 10 == 0:
                fields.append({"id": f"number-{n}", "start_ms": start, "end_ms": end,
                               "expected": [f"номер {n}"], "forbidden": [f"номер {n + 10000}"]})
        for name, rows in variants.items():
            (root / f"{name}.srt").write_text("\n".join(rows), encoding="utf-8")
        names = ("exact", "changed", "missing")
        (root / "facts.json").write_text(json.dumps(fields, ensure_ascii=False), encoding="utf-8")
        (root / "map.json").write_text(json.dumps({name: {s: s for s in speakers} for name in names}),
                                       encoding="utf-8")
        command = [sys.executable, "-B", "-X", "utf8", str(scorer), "--reference", str(root / "gold.srt")]
        for name in names:
            command += ["--candidate", f"{name}={root / (name + '.srt')}"]
        command += ["--critical-fields", str(root / "facts.json"), "--speaker-map", str(root / "map.json"),
                    "--out", str(root / "report.json")]
        started = time.perf_counter()
        subprocess.run(command, check=True)
        elapsed = time.perf_counter() - started
        report = json.loads((root / "report.json").read_text(encoding="utf-8"))["candidates"]
        result = {name: {"word_errors": value["wer"]["errors"], "wer": value["wer"]["rate"],
                         "coverage": value["coverage"]["rate"],
                         "passed": value["critical_fields"]["passed"],
                         "conflict": value["critical_fields"]["conflict"],
                         "uncovered": value["critical_fields"]["uncovered"]}
                  for name, value in report.items()}
        expected = {"exact": {"word_errors": 0, "wer": 0, "coverage": 1, "passed": 96, "conflict": 0, "uncovered": 0},
                    "changed": {"word_errors": 96, "wer": .01, "coverage": 1, "passed": 0, "conflict": 96, "uncovered": 0},
                    "missing": {"word_errors": 480, "wer": .05, "coverage": .95, "passed": 48, "conflict": 0, "uncovered": 48}}
        if result != expected:
            raise RuntimeError(f"Unexpected metrics: {result!r}")
        print(json.dumps({"synthetic": True, "timeline_minutes": 80, "elapsed_seconds": round(elapsed, 3),
                          "candidates": result}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
