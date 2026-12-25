"""Установка одного локального скилла из распакованной поставки. Python 3.10+."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import sys
import tempfile
import uuid

NAME = "meeting-protocol"
VERSION = "2.1.0"
ROOT = Path(__file__).resolve().parent
TOP = {"INSTALL.md", "README.md", "USER-GUIDE.md", "TECHNICAL.md", "CHANGELOG.md", "install.py"}


def require(ok, text):
    if not ok:
        raise ValueError(text)


def regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    require(not stat.S_ISLNK(info.st_mode) and not
            (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT),
            f"Ссылка или точка подключения недопустима — {path}")
    require(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode), f"Особый файл — {path}")


def check_path(path):
    for part in reversed([path, *path.parents]):
        regular(part)


def checksum(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def inventory(folder):
    regular(folder)
    require(folder.is_dir(), f"Отсутствует каталог {folder}")
    files = {}

    def onerror(exc):
        raise exc
    for base, dirs, names in os.walk(folder, onerror=onerror):
        for name in dirs + names:
            regular(Path(base) / name)
        for name in names:
            path = Path(base) / name
            files[path.relative_to(folder).as_posix()] = checksum(path)
    return files


def manifest(root):
    path = root / "SHA256SUMS"
    regular(path)
    files, keys = {}, set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        require(match, "Неверная строка SHA256SUMS")
        sha, name = match.groups()
        p = PurePosixPath(name)
        win = PureWindowsPath(name)
        require(p.parts and not p.anchor and not win.anchor and name == p.as_posix()
                and "\\" not in name and ":" not in name and ".." not in p.parts
                and all(part and not part.endswith((".", " ")) and not part.startswith(".")
                        and not PureWindowsPath(part).is_reserved() for part in p.parts)
                and (name in TOP or (p.parts[0] == NAME and len(p.parts) > 1)),
                f"Недопустимый путь {name}")
        require(name.casefold() not in keys, f"Двойное имя {name}")
        keys.add(name.casefold())
        files[name] = sha
    require(TOP | {NAME + "/SKILL.md", NAME + "/scripts/meeting.py", NAME + "/agents/openai.yaml"} <= files.keys(),
            "В поставке отсутствуют обязательные файлы")
    for name in TOP:
        regular(root / name)
        require(checksum(root / name) == files[name], f"Контрольная сумма не совпадает — {name}")
    skill = {k[len(NAME)+1:]: v for k, v in files.items() if k.startswith(NAME + "/")}
    require(inventory(root / NAME) == skill, "Состав скилла или SHA-256 не совпадает с поставкой")
    return skill


def install(skills, *, update=False, check_only=False):
    expected = manifest(ROOT)
    if check_only:
        return {"result": "verified", "version": VERSION, "skill_files": len(expected)}
    skills = Path(os.path.abspath(os.path.expanduser(skills)))
    target = skills / NAME
    check_path(target)
    source = ROOT / NAME
    require(target != source and not target.is_relative_to(source) and not ROOT.is_relative_to(target),
            "Распакуйте выпуск отдельно от каталога установки")
    skills.mkdir(parents=True, exist_ok=True)
    backup = None
    lock = skills.parent / (".install-" + NAME + ".lock")
    try:
        handle = lock.open("x", encoding="utf-8")
    except FileExistsError as exc:
        raise ValueError(f"Другая установка или след прерывания — {lock}. Проверьте резервные копии.") from exc
    try:
        with handle:
            handle.write(f"{os.getpid()}\n")
        if target.exists():
            old = inventory(target)
            if old == expected:
                return {"result": "unchanged", "version": VERSION, "path": str(target)}
            require(update, "Скилл уже существует. Для обновления с резервной копией укажите --update.")
            require((target / "SKILL.md").is_file(), "Целевой каталог не похож на установленный скилл")
            archive = skills.parent / "meeting-protocol-backups"
            check_path(archive)
            archive.mkdir(exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = archive / (stamp + "-" + uuid.uuid4().hex[:8])
        # Prepare on the same volume. The replacement becomes visible only after a full copy.
        with tempfile.TemporaryDirectory(dir=skills, prefix=".meeting-protocol-install-") as temp:
            staged = Path(temp) / NAME
            staged.mkdir()
            for name in sorted(expected):
                out = staged / name
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / name, out)
            require(inventory(staged) == expected, "Ошибка при копировании. Действующая версия сохранена")
            if backup:
                require(inventory(target) == old, "Установленная версия изменилась во время обновления")
                target.rename(backup)
            try:
                require(not target.exists(), "Занято место установки")
                staged.rename(target)
                require(inventory(target) == expected, "Установленные файлы отличаются от поставки")
            except BaseException:
                if backup and backup.exists():
                    if not target.exists():
                        backup.rename(target)
                    else:
                        print("Прежняя версия сохранена в " + str(backup), file=sys.stderr)
                raise
        return {"result": "updated" if backup else "installed", "version": VERSION, "path": str(target),
                "backup": str(backup) if backup else None, "skill_files": len(expected)}
    finally:
        lock.unlink(missing_ok=True)


def main():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills-dir", type=Path, default=home / "skills", help="Каталог скиллов Codex")
    parser.add_argument("--update", action="store_true", help="Обновить, сохранив прежнюю версию целиком")
    parser.add_argument("--check-only", action="store_true", help="Только проверить контрольные суммы поставки")
    args = parser.parse_args()
    for stream in (sys.stderr, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    try:
        require(sys.version_info >= (3, 10), "Нужен Python 3.10+")
        result = install(args.skills_dir, update=args.update, check_only=args.check_only)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
