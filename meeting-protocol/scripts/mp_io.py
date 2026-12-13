"""Small, shared invariants for the on-disk project. All paths in records are relative."""
from datetime import datetime, timezone, date
import json
from pathlib import Path, PureWindowsPath
import os
import re
import shutil
import tempfile

import protocol_history as ph
from project.discover_inputs import is_link, sha256

VERSION = "2.0.0"
SCHEMA = 2
META = ".meeting-protocol"
MEETINGS = META + "/meetings"
INPUT = "01-input"
AUDIO = "02-audio"
TEXT = "03-transcription"
ITEMS = "04-extraction"
REVIEWS = "05-review"
DECISIONS = "06-decisions"
VALIDATION = "07-validation"
PUBLICATION = "08-publication"


def now():
    return datetime.now(timezone.utc).isoformat()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def filled(value):
    return isinstance(value, str) and bool(value.strip())


def check_date(value):
    if value is not None:
        require(filled(value) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), "Нужна дата ГГГГ-ММ-ДД")
        date.fromisoformat(value)
    return value


def local(root, name):
    """Reject absolute paths, streams, parent jumps and Windows junctions."""
    root = Path(root)
    path = Path(name)
    win = PureWindowsPath(name)
    require(path.parts and not path.anchor and not win.anchor and ".." not in path.parts and ".." not in win.parts
            and not any(":" in p or p.endswith((" ", ".")) for p in win.parts),
            f"Недопустимый путь проекта {name}")
    current = root
    for part in path.parts:
        current /= part
        try:
            require(not is_link(current.lstat()), f"Ссылка в проекте {name}")
        except FileNotFoundError:
            pass
    return current


def relative(root, path):
    return Path(path).relative_to(root).as_posix()


def safe_tree(folder):
    """Check links before traversing a managed area, including nested junctions."""
    if not folder.exists():
        return
    require(not is_link(folder.lstat()), f"Ссылка в служебном каталоге {folder.name}")
    def propagate(error):
        raise error
    for base, dirs, files in os.walk(folder, onerror=propagate):
        for name in dirs + files:
            path = Path(base) / name
            require(not is_link(path.lstat()), f"Ссылка в служебном каталоге {name}")


def load(path):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, f"Двойное поле {key} в {path.name}")
            result[key] = value
        return result

    def invalid(value):
        raise ValueError(f"Недопустимое число {value} в {path.name}")
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=pairs, parse_constant=invalid)
    except json.JSONDecodeError as error:
        raise ValueError(f"{path.name}, строка {error.lineno} — {error.msg}") from error


def optional(path, default=None):
    return load(path) if path.is_file() else default


def digest(value):
    return ph.sha256(ph.canonical(value).encode("utf-8"))


def dump(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def put(path, data, *, immutable=False):
    if isinstance(data, str):
        data = data.encode("utf-8")
    elif not isinstance(data, bytes):
        data = dump(data)
    if path.is_file():
        if path.read_bytes() == data:
            return
        require(not immutable, f"Не совпадает с сохранённой копией {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    ph.atomic_write(path, data)


def copy_checked(source, dest, expected):
    if dest.exists():
        require(sha256(dest) == expected, f"Повреждена сохранённая копия {dest.name}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False, prefix=".copy-") as tmp:
        staged = Path(tmp.name)
    try:
        shutil.copyfile(source, staged)
        require(sha256(staged) == expected and sha256(source) == expected,
                f"Изменён вход во время копирования {source.name}")
        os.replace(staged, dest)
    finally:
        staged.unlink(missing_ok=True)


def event(root, kind, *, log="processing", **data):
    folder = local(root, META + "/logs")
    folder.mkdir(parents=True, exist_ok=True)
    with local(root, f"{META}/logs/{log}.jsonl").open("a", encoding="utf-8", newline="\n") as out:
        out.write(ph.canonical({"time_utc": now(), "event": kind, **data}) + "\n")


def checkpoint(root, meeting, stage, **details):
    state = {"stage": stage, "updated_utc": now(), "path": relative(root, meeting), **details}
    put(meeting / "processing-state.json", state)
    put(root / META / "state.json", state)
    event(root, stage, meeting=state["path"])
    return state


def moment(ms):
    if ms is None:
        return "—"
    seconds, remain = divmod(ms, 1000)
    minutes, s = divmod(seconds, 60)
    hours, m = divmod(minutes, 60)
    return f"{hours:02}:{m:02}:{s:02}" + (f".{remain:03}" if remain else "")


def cell(value):
    return str(value if value is not None else "—").replace("|", r"\|").replace("\n", " ↵ ")


def clean_id(value, pattern):
    require(filled(value) and re.fullmatch(pattern, value), f"Недопустимый идентификатор {value}")
    return value
