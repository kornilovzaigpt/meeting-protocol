"""Build the customer ZIP from an explicit list. This program does not run the skill."""
import argparse
import hashlib
import os
from pathlib import Path
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NAME = "meeting-protocol"
VERSION = "2.1.0"
DOCS = ("INSTALL.md", "README.md", "USER-GUIDE.md", "TECHNICAL.md", "CHANGELOG.md", "install.py")
CONTENTS = (
    "SKILL.md", "agents/openai.yaml", "assets/defaults/settings.json",
    "assets/demo/expected.md", "assets/demo/input.xlsx", "assets/demo/transcript.txt",
    *("scripts/" + name + ".py" for name in (
        "audio_tools", "comparisons", "display_markdown", "history_index", "listening", "meeting", "mp_io", "next_tools",
        "project/discover_inputs", "project_flow", "protocol_history", "publication", "review",
        "source_text", "vocabulary")),
    *("references/" + name + ".md" for name in (
        "application", "audio-preparation", "history-search", "project", "protocol-format",
        "recovery", "review", "transcription", "workbook-safety", "workflow")),
    *("prompts/" + name + ".md" for name in (
        "primary-transcription", "independent-audio-review", "discrepancy-resolution", "speaker-review",
        "critical-fields-review", "completeness-review", "grounding-review", "matching-review")),
    *("schemas/" + name + ".schema.json" for name in (
        "audio-manifest", "comparison", "decisions", "evidence", "history", "listening-pass", "meeting",
        "project", "review", "settings", "speaker", "supplement", "transcript")),
    *("tests/test_" + name + ".py" for name in (
        "audio_codec_log_format", "audio_codec_padding", "audio_probe_exact_samples", "audio_tools", "chronology_unknown", "cli", "create_link_recovery", "display_markdown", "distinct_meeting_identity", "end_to_end", "history_extended", "history_index", "input_selection",
        "listening", "listening_extended", "m4a_full_recovery", "managed_node_boundary", "managed_selection_guard", "manual_guard", "manual_guard_direct", "new_write_logical_guard", "next_tools", "owner_export", "project_flow", "protocol_history", "recovery_finalization",
        "recovery_finalization_replay", "recovery_successor", "recovery_successor_integrity",
        "recovery_verify_integrity", "review", "review_completeness_strict", "review_extended",
        "selection_read_errors", "source_export_safety", "source_identity", "source_time_order", "summary_versioned", "task_match_versions", "terminal_checkpoint_recovery", "transcript_checkpoint_pointer", "transitions", "upgrade_version_guard", "workbook_safety"))
)


def entries():
    for name in DOCS:
        yield name, ROOT / name
    for name in CONTENTS:
        yield NAME + "/" + name, ROOT / NAME / name


def write(archive, name, data):
    info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    info.compress_type = zipfile.ZIP_STORED
    archive.writestr(info, data)


def build(directory):
    directory.mkdir(exist_ok=True, parents=True)
    package = directory / f"{NAME}-{VERSION}.zip"
    with tempfile.TemporaryDirectory(dir=directory, prefix=".assemble-") as working:
        candidate = Path(working) / package.name
        sums = []
        with zipfile.ZipFile(candidate, "w") as archive:
            for name, path in sorted(entries()):
                # Only normal files in their designated source tree can be included.
                if path.resolve(strict=True) != path or not path.is_file():
                    raise ValueError(f"Недоступен штатный файл {name}")
                data = path.read_bytes()
                write(archive, name, data)
                sums.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
            write(archive, "SHA256SUMS", "".join(sums).encode())
        side = candidate.with_suffix(".zip.sha256")
        calculated = hashlib.sha256(candidate.read_bytes()).hexdigest()
        side.write_bytes(f"{calculated}  {candidate.name}\n".encode("ascii"))
        os.replace(candidate, package)
        os.replace(side, package.with_suffix(".zip.sha256"))
    return {"package": str(package), "sha256": calculated, "files": len(sums) + 1}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    default = ROOT / "release" / ("candidate" if args.candidate else "")
    print(build(args.output or default))
