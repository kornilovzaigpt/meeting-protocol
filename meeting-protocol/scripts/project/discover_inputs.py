"""Read-only inventory of candidate meeting files, grouped by exact content."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import stat


EXTENSIONS = {
    "workbook": {".xlsx"},
    "audio": {".m4a", ".mp3", ".wav", ".ogg", ".opus", ".aac", ".flac", ".webm", ".mp4"},
    "transcript": {".txt", ".md", ".srt", ".vtt", ".docx"},
}
SKIP_DIRS = {"архив совещаний", "справочники", "аналитика", "history", "output", "meeting-protocol",
             "demo", "дополнительные материалы"}
ROOT_DOCUMENTS = {"plan.md", "readme.md", "agents.md", "последняя сводка.md", "journal.md",
                  "install.md", "technical.md", "user-guide.md", "changelog.md", "report.md"}
DERIVED = Path(".meeting-protocol/registry/derived-audio.json")


def is_link(info):
    # Junctions on Windows can leave the project even when is_symlink() is false.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def derived_hashes(root):
    path = root
    for part in DERIVED.parts:
        path /= part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return set()
        if (is_link(info) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)):
            raise ValueError(f"Небезопасный путь реестра: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Ожидался файл реестра: {path}")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, list) or not all(
        isinstance(h, str) and re.fullmatch(r"[a-fA-F0-9]{64}", h) for h in data
    ):
        raise ValueError(f"Ожидался список SHA-256 в {path}")
    return {h.lower() for h in data}


def candidates(folder, *, in_inbox=False):
    for path in sorted(folder.iterdir(), key=lambda p: (p.name.casefold(), p.name)):
        name = path.name.casefold()
        if name.startswith((".", "~")):
            continue
        info = path.lstat()
        if is_link(info):
            continue
        if stat.S_ISDIR(info.st_mode):
            if name == "входящие" or (in_inbox and name not in SKIP_DIRS):
                yield from candidates(path, in_inbox=True)
        elif stat.S_ISREG(info.st_mode):
            if not in_inbox and name in ROOT_DOCUMENTS:
                continue
            for kind, extensions in EXTENSIONS.items():
                if path.suffix.casefold() in extensions:
                    yield kind, path
                    break


def sha256(path):
    info = path.lstat()
    if is_link(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Ожидался обычный файл для чтения: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def discover(root):
    root = Path(root).resolve(strict=True)
    derived = derived_hashes(root)
    groups = {}
    excluded = []
    for kind, path in candidates(root):
        relative = path.relative_to(root).as_posix()
        digest = sha256(path)
        if kind == "audio" and digest in derived:
            excluded.append(relative)
            continue
        group = groups.setdefault(
            (kind, digest), {"kind": kind, "sha256": digest, "paths": []}
        )
        group["paths"].append(relative)
    return {"candidates": list(groups.values()), "excluded_derived_audio": excluded}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path, help="Папка проекта")
    args = parser.parse_args()
    try:
        report = discover(args.project)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
