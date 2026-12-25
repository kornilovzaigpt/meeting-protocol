"""Local, sample-counted audio preparation. The listening passes belong to GPT.

All time intervals use integer milliseconds [start, end). A part ends at the
ceiling of its last PCM sample. We never infer meeting dates or part order.
"""

import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid
import wave

from mp_io import AUDIO, digest, load, local as _inside, put
from protocol_history import _no_link


RATE = 16000
SAMPLES_MS = RATE // 1000
FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,mp3,wav,ogg,aac,flac,matroska,webm"
PCM_FILTER = "aresample=16000,asettb=1/16000,asetpts=N"
LEVEL = "measure_perchannel=none:measure_overall=Peak_level"
MONO = (f"astats@original={LEVEL},aformat=channel_layouts=mono,"
        f"astats@mono={LEVEL},{PCM_FILTER}")
PCM = ["-vn", "-sn", "-dn", "-map_metadata", "-1", "-ac", "1",
       "-ar", str(RATE), "-af", MONO, "-c:a", "pcm_s16le"]
MP3 = {"codec": "libmp3lame", "sample_rate": RATE, "channels": 1, "bitrate": "32k"}
CHUNKS = "chunks-manifest.json"
SOURCES = "audio-manifest.json"
COVERAGE = "coverage.json"


def _digest(stream):
    digest = hashlib.sha256()
    for data in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(data)
    return digest.hexdigest()


def _hash(path):
    _no_link(path, regular=True)
    with path.open("rb") as stream:
        return _digest(stream)


def _ordinary(path):
    return _inside(path.parent, path.name)


def _work(root, meeting):
    root = Path(root).resolve(strict=True)
    relative = Path(meeting)
    if relative.is_absolute():
        relative = relative.relative_to(root)
    return root, _inside(root, relative / AUDIO)


def _save(path, value):
    put(_ordinary(path), value)


def _load(path):
    if not _ordinary(path).is_file():
        raise ValueError(f"Нет контрольной точки {path.name}")
    result = load(path)
    if not isinstance(result, dict):
        raise ValueError(f"Ожидался объект в {path.name}")
    return result


def ffmpeg_path():
    """Resolve the supplied executable without persisting its absolute path."""
    override = os.getenv("MEETING_FFMPEG") or os.getenv("IMAGEIO_FFMPEG_EXE")
    if override:
        candidate = Path(override)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.resolve())
    else:
        # Older Windows Python also searches the current folder via shutil.which.
        # Avoid executing an attachment with the same name as FFmpeg.
        for directory in os.get_exec_path():
            folder = Path(directory.strip('"'))
            if not folder.is_absolute() or folder.resolve() == Path.cwd().resolve():
                continue
            candidate = folder / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate.resolve())
        # Optional bundled executable. No Python package or downloads required.
        spec = importlib.util.find_spec("imageio_ffmpeg")
        if spec and spec.origin:
            folder = Path(spec.origin).parent / "binaries"
            for path in sorted(folder.glob("ffmpeg*")):
                if path.is_file() and os.access(path, os.X_OK):
                    return str(path)
    raise ValueError("FFmpeg не найден. Проверьте PATH или задайте MEETING_FFMPEG.")


def _run(*args, data=None, stdout=subprocess.PIPE):
    command = [ffmpeg_path(), "-nostdin", "-hide_banner", "-nostats", "-xerror", *args]
    try:
        proc = subprocess.run(command, input=data, stdout=stdout, stderr=subprocess.PIPE,
                              timeout=3600, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Не удалось запустить FFmpeg: {exc}") from exc
    log = proc.stderr.decode("utf-8", "replace")
    if proc.returncode:
        raise ValueError(f"FFmpeg ({proc.returncode}): {log[-900:].strip()}")
    return (proc.stdout or b"").decode("utf-8", "replace"), log


def ffmpeg_version():
    output, _ = _run("-version")
    if not output.lower().startswith("ffmpeg version "):
        raise ValueError("Не удалось определить версию FFmpeg")
    return output.splitlines()[0].split(" Copyright")[0].strip()


def _input(path, *, known_mp3=False):
    _no_link(path, regular=True)
    # Prevent a renamed playlist from silently reading other files or URLs.
    # Known generated clips can be shorter than the MP3 auto-probe needs.
    return ["-protocol_whitelist", "file,pipe", "-format_whitelist", FORMATS,
            *(["-f", "mp3"] if known_mp3 else []),
            "-i", str(Path(path).resolve(strict=True)), "-map", "0:a:0"]


def _channel_count(layout):
    if layout in {"mono", "stereo", "quad", "quad(side)", "hexagonal", "octagonal"}:
        return {"mono": 1, "stereo": 2, "quad": 4, "quad(side)": 4,
                "hexagonal": 6, "octagonal": 8}[layout]
    match = re.match(r"(\d+) channels?\b", layout)
    if match:
        return int(match[1])
    match = re.match(r"(\d+\.\d+(?:\.\d+)?)", layout)
    if match:
        return sum(map(int, match[1].split(".")))
    raise ValueError(f"FFmpeg сообщил неизвестную схему каналов {layout!r}")


def probe(path, *, known_mp3=False):
    """Measure the fully decoded audio, even when a container has a longer video track."""
    # Progress timestamps describe muxing, not exact decoded sample counts.
    # Measure/hash the same 16-bit mono PCM that prepare() will decode again.
    # Spool to a seekable temporary file, not an unbounded stdout capture.
    with tempfile.TemporaryFile() as pcm:
        _, log = _run(*_input(path, known_mp3=known_mp3), *PCM, "-f", "s16le", "pipe:1", stdout=pcm)
        pcm.seek(0)
        pcm_sha256 = _digest(pcm)
        pcm_bytes = pcm.tell()
    if pcm_bytes % 2:
        raise ValueError("FFmpeg вернул неполный PCM-сэмпл")
    samples = pcm_bytes // 2
    details = log.split("Stream mapping:")[0]
    tracks = re.findall(r"^[ \t]+Stream #0:[^\n]*? Audio: ([^\n]+)", details, re.M)
    if len(tracks) != 1:
        raise ValueError("Нужна одна звуковая дорожка. Уточните дорожки и их связь.")
    layout = re.search(r"(\d+) Hz, ([^,\r\n]+)", tracks[0])
    if not layout:
        raise ValueError("FFmpeg не подтвердил полное декодирование аудио")
    if samples <= 0:
        raise ValueError("Звуковая дорожка пуста")
    metadata = {}
    for name, value in re.findall(r"^\s+([\w.-]+)\s*:\s*([^\r\n]+)", details, re.M):
        if name.lower() in {"creation_time", "date", "title", "encoder", "artist", "make",
                            "model", "com.apple.quicktime.creationdate"}:
            metadata.setdefault(name.lower(), value.strip())
    duration = re.search(r"Duration: (\d+):(\d+):(\d+)\.(\d+)", details)
    container_ms = None
    if duration:
        h, m, s, fraction = duration.groups()
        container_ms = (int(h) * 3600 + int(m) * 60 + int(s)) * 1000 + int((fraction + "000")[:3])
    duration_ms = (samples + SAMPLES_MS - 1) // SAMPLES_MS
    warnings = []
    if container_ms is not None and abs(container_ms - duration_ms) > 250:
        warnings.append(f"Контейнер {container_ms} мс, звук {duration_ms} мс. Сверьте начало и конец.")
    peaks = {name: float(level) for name, level in re.findall(
        r"\[astats@(original|mono) [^\]]*\] Peak level dB: (-?inf|-?\d+(?:\.\d+)?)", log)}
    if "original" in peaks and "mono" in peaks and peaks["original"] > peaks["mono"] + 20:
        warnings.append("При сведении в моно потеряно более 20 дБ. Прослушайте отдельные каналы.")
    if peaks.get("original") == float("-inf"):
        warnings.append("В декодированной дорожке тишина. Проверьте правильность источника.")
    # avcodec_string prints the descriptor, an optional decoder in parentheses,
    # then a comma. Native MP3 may omit the parenthesized decoder entirely.
    codec = tracks[0].split()[0].removesuffix(",")
    if codec == "mp3float":  # FFmpeg's floating-point decoder has AV_CODEC_ID_MP3.
        codec = "mp3"
    return {"duration_ms": duration_ms, "container_ms": container_ms, "warnings": warnings,
            "channels": _channel_count(layout[2].strip()), "sample_rate": int(layout[1]),
            "codec": codec, "metadata": metadata,
            "pcm_samples": samples, "pcm_sha256": pcm_sha256}


def similarity(current, prior):
    """Flag possible copies for listening. Never choose or merge meetings here."""
    first, second = current.get("duration_ms"), prior.get("duration_ms")
    if type(first) is not int or type(second) is not int or min(first, second) < 1:
        return None
    delta = abs(first - second)
    pcm = current.get("pcm_sha256")
    if isinstance(pcm, str) and re.fullmatch(r"[a-f0-9]{64}", pcm) and pcm == prior.get("pcm_sha256"):
        return {"kind": "same_pcm", "delta_ms": delta,
                "reason": "Совпадает декодированный звук моно 16 кГц. Сверьте каналы и исходные файлы."}
    if delta <= 250:
        return {"kind": "similar_duration", "delta_ms": delta,
                "reason": f"Разница длительности {delta} мс. Сравните начало и конец речи."}
    return None


def windows(duration_ms, chunk_ms, overlap_ms):
    if (any(type(n) is not int for n in (duration_ms, chunk_ms, overlap_ms))
            or duration_ms <= 0 or not 0 <= overlap_ms < chunk_ms):
        raise ValueError("Длительности целые, запись положительна, 0 ≤ перекрытие < фрагмент")
    start = 0
    while True:
        end = min(start + chunk_ms, duration_ms)
        yield start, end
        if end == duration_ms:
            return
        start = end - overlap_ms


def _originals(root, work, sources):
    if not isinstance(sources, list) or not sources:
        raise ValueError("Не выбраны последовательные части аудио")
    selected, seen = [], set()
    for source in sources:
        if not isinstance(source, dict) or not isinstance(source.get("path"), str):
            raise ValueError("Нет пути оригинала")
        path = _inside(root, source["path"])
        if not path.is_file() or path.is_relative_to(work):
            raise ValueError(f"Не найден отдельный оригинал {source['path']}")
        digest = _hash(path)
        if digest != source.get("sha256"):
            raise ValueError(f"Изменён оригинал {source['path']}")
        if digest in seen:
            raise ValueError("Побайтовая копия не может быть следующей частью")
        seen.add(digest)
        selected.append({"path": path.relative_to(root).as_posix(), "sha256": digest})
    return selected


def _timeline(root, sources, chunk_ms, overlap_ms):
    parts, offset = [], 0
    for source in sources:
        info = probe(root / source["path"])
        parts.append({**source, **info, "start_ms": offset, "end_ms": offset + info["duration_ms"]})
        offset += info["duration_ms"]
    hashes = [part["sha256"] for part in parts]
    return {"version": 1, "ffmpeg": ffmpeg_version(), "output": MP3, "sources": parts,
            "ordered_sha256": digest(hashes),
            "duration_ms": offset, "chunk_ms": chunk_ms, "overlap_ms": overlap_ms}


def _layout(root, work, timeline):
    count = 0
    for source in timeline["sources"]:
        for start, end in windows(source["duration_ms"], timeline["chunk_ms"], timeline["overlap_ms"]):
            count += 1
            name = f"chunk-{count:03d}"
            path = work / "chunks" / (name + ".mp3")
            yield {"id": name, "path": path.relative_to(root).as_posix(),
                   "source_sha256": source["sha256"], "local_start_ms": start, "local_end_ms": end,
                   "start_ms": start + source["start_ms"], "end_ms": end + source["start_ms"],
                   "samples": min(end * SAMPLES_MS, source["pcm_samples"]) - start * SAMPLES_MS}


def _check_timeline(timeline, selected):
    if (type(timeline["version"]) is not int or timeline["version"] != 1 or timeline["output"] != MP3
            or type(timeline["duration_ms"]) is not int):
        raise ValueError("Неподдерживаемая версия манифеста аудио")
    next(windows(1, timeline["chunk_ms"], timeline["overlap_ms"]))
    parts, cursor = timeline["sources"], 0
    if [{k: p[k] for k in ("path", "sha256")} for p in parts] != selected:
        raise ValueError("Изменились оригиналы или порядок частей")
    hashes = [p["sha256"] for p in parts]
    if timeline["ordered_sha256"] != digest(hashes):
        raise ValueError("Хеш набора частей не совпадает")
    for part in parts:
        if (any(type(part[k]) is not int or part[k] <= 0 for k in
                ("channels", "sample_rate", "duration_ms", "pcm_samples", "end_ms"))
                or type(part["start_ms"]) is not int
                or not re.fullmatch(r"[a-f0-9]{64}", part["pcm_sha256"])
                or not isinstance(part["warnings"], list)
                or not all(isinstance(s, str) for s in part["warnings"])):
            raise ValueError("Нарушена структура части записи")
        duration = (part["pcm_samples"] + SAMPLES_MS - 1) // SAMPLES_MS
        if (part["start_ms"], part["duration_ms"], part["end_ms"]) != (cursor, duration, cursor + duration):
            raise ValueError("Нарушена временная шкала частей")
        cursor += duration
    if timeline["duration_ms"] != cursor:
        raise ValueError("Общая длительность отличается от суммы частей")


def _read_timeline(root, work, selected=None):
    data = _load(work / SOURCES)
    try:
        if selected is None:
            selected = _originals(root, work, data["sources"])
        _check_timeline(data, selected)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Нарушена структура манифеста оригиналов") from exc
    return data


def _valid_mp3_sample_count(expected, decoded):
    if type(expected) is not int or expected <= 0 or type(decoded) is not int:
        return False
    if decoded == expected:
        return True
    # MPEG-2 Layer III at 16 kHz has 576-sample frames. FFmpeg/LAME may
    # cap gapless discard padding in the final frame: a remainder of 1..46
    # samples decodes to 47. No other excess or shortfall is permissible.
    remainder = expected % 576
    return 1 <= remainder <= 46 and decoded == expected + 47 - remainder


def _inspect_chunk(path, expected):
    info = probe(path, known_mp3=True)
    if not _valid_mp3_sample_count(expected["samples"], info["pcm_samples"]):
        raise ValueError(f"Длина аудио не совпадает с интервалом {expected['id']}: "
                         f"{info['pcm_samples']} отсчётов вместо {expected['samples']}; "
                         f"формат {info['codec']}, {info['channels']} канал(ов), {info['sample_rate']} Гц")
    actual = (info["codec"], info["channels"], info["sample_rate"])
    if actual != ("mp3", 1, RATE):
        raise ValueError(f"Изменились параметры {expected['id']}: {actual!r}, ожидается ('mp3', 1, {RATE})")
    return {**expected, "sha256": _hash(path), "size_bytes": path.stat().st_size,
            "decoded_ms": info["duration_ms"], "decoded_samples": info["pcm_samples"]}


def _encode_chunk(pcm, path, expected, saved):
    pcm.seek(expected["local_start_ms"] * SAMPLES_MS * 2)
    data = pcm.read(expected["samples"] * 2)
    if len(data) != expected["samples"] * 2:
        raise ValueError("Обрыв звука до последнего отсчёта")
    temp = path.with_name("." + uuid.uuid4().hex)
    try:
        _run("-v", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "pipe:0",
             "-map_metadata", "-1", "-c:a", MP3["codec"], "-b:a", MP3["bitrate"],
             "-write_xing", "1", "-f", "mp3", str(temp), data=data)
        result = _inspect_chunk(temp, expected)
        if saved is not None and saved != result:
            raise ValueError("Копия после восстановления отличается от зафиксированной")
        if path.exists() and _hash(path) != result["sha256"]:
            raise ValueError(f"Неизвестный файл на месте {path.name}")
        _no_link(path, regular=True)
        os.replace(temp, path)
        return result
    finally:
        temp.unlink(missing_ok=True)


def _check_progress(root, work, timeline):
    plan = list(_layout(root, work, timeline))
    progress = _load(work / CHUNKS)
    if _ordinary(work / COVERAGE).exists():
        if _hash(work / CHUNKS) != _load(work / COVERAGE).get("manifest_sha256"):
            raise ValueError("Хеш манифеста фрагментов не совпадает с отчётом")
    clips = progress.pop("chunks", None)
    if digest(progress) != digest(timeline) or not isinstance(clips, list) or len(clips) > len(plan):
        raise ValueError("Нарушена связь манифестов аудио")
    for actual, expected in zip(clips, plan):
        if any(type(actual.get(key)) is not type(value) or actual[key] != value for key, value in expected.items()):
            raise ValueError(f"Неверные границы или источник {expected['id']}")
        decoded = actual["decoded_samples"]
        if (not _valid_mp3_sample_count(expected["samples"], decoded)
                or type(actual["decoded_ms"]) is not int
                or actual["decoded_ms"] != (decoded + SAMPLES_MS - 1) // SAMPLES_MS
                or not re.fullmatch(r"[a-f0-9]{64}", actual["sha256"])
                or type(actual["size_bytes"]) is not int or actual["size_bytes"] < 1):
            raise ValueError(f"Неверные характеристики {expected['id']}")
        path = _inside(root, expected["path"])
        if path.exists() and (path.stat().st_size != actual["size_bytes"] or _hash(path) != actual["sha256"]):
            raise ValueError(f"Не совпадает SHA-256 {expected['id']}")
    return plan, clips


def prepare(root, meeting, sources, chunk_ms=300000, overlap_ms=30000):
    """Prepare confirmed sequential parts only. Resume verified checkpoints."""
    root, work = _work(root, meeting)
    next(windows(1, chunk_ms, overlap_ms))
    selected = _originals(root, work, sources)
    work.mkdir(parents=True, exist_ok=True)
    _ordinary(work / "chunks").mkdir(exist_ok=True)
    if _ordinary(work / SOURCES).exists():
        timeline = _read_timeline(root, work, selected)
        if timeline["chunk_ms"] != chunk_ms or timeline["overlap_ms"] != overlap_ms:
            raise ValueError("Параметры нарезки отличаются от сохранённых")
    else:
        if (work / CHUNKS).exists() or (work / COVERAGE).exists():
            raise ValueError("Нет исходного манифеста аудио")
        timeline = _timeline(root, selected, chunk_ms, overlap_ms)
        _save(work / SOURCES, timeline)
    if not _ordinary(work / CHUNKS).exists():
        if (work / COVERAGE).exists():
            raise ValueError("Нет манифеста зафиксированных фрагментов")
        _save(work / CHUNKS, {**timeline, "chunks": []})
    plan, clips = _check_progress(root, work, timeline)
    result = {**timeline, "chunks": clips}
    for part in timeline["sources"]:
        missing = [(i, c) for i, c in enumerate(plan) if c["source_sha256"] == part["sha256"]
                   and (i >= len(clips) or not _inside(root, c["path"]).is_file())]
        if not missing:
            continue
        # Decode once per unfinished part. One seekable mono file keeps memory
        # bounded and eliminates independent input-seek drift at overlaps.
        with tempfile.TemporaryFile(dir=work) as pcm:
            _run("-v", "error", *_input(root / part["path"]), *PCM, "-f", "s16le", "pipe:1", stdout=pcm)
            pcm.seek(0)
            if _digest(pcm) != part["pcm_sha256"] or pcm.tell() != 2 * part["pcm_samples"]:
                raise ValueError("Повторное декодирование отличается от проверки оригинала")
            for i, expected in missing:
                path = _inside(root, expected["path"])
                saved = clips[i] if i < len(clips) else None
                clip = _encode_chunk(pcm, path, expected, saved)
                if saved is None:
                    clips.append(clip)
                    _save(work / CHUNKS, result)
    coverage = _verify(root, work)
    if (work / COVERAGE).exists() and digest(_load(work / COVERAGE)) != digest(coverage):
        raise ValueError("Сохранённое покрытие изменилось")
    _save(work / COVERAGE, coverage)
    return result


def _verify(root, work, *, decode=True, allow_missing=False):
    timeline = _read_timeline(root, work)
    plan, clips = _check_progress(root, work, timeline)
    if len(clips) != len(plan):
        raise ValueError(f"Нарезка прервана перед {plan[len(clips)]['id']}")
    for clip, expected in zip(clips, plan):
        path = _inside(root, expected["path"])
        if not path.exists() and allow_missing:
            continue
        if not path.is_file() or (decode and _inspect_chunk(path, expected) != clip):
            raise ValueError(f"Фрагмент отсутствует или изменён: {expected['id']}")
    parts, total = [], 0
    for source in timeline["sources"]:
        group = [c for c in clips if c["source_sha256"] == source["sha256"]]
        end, covered = 0, 0
        for clip in group:
            start = clip["local_start_ms"]
            if start > end:
                raise ValueError(f"Пропуск до {clip['id']}: {start - end} мс")
            covered += max(0, clip["local_end_ms"] - end)
            end = max(end, clip["local_end_ms"])
        if not group or covered != source["duration_ms"] or end != source["duration_ms"]:
            raise ValueError("Обрыв покрытия в конце части")
        parts.append({"source_sha256": source["sha256"], "chunk_count": len(group),
                      "duration_ms": source["duration_ms"], "covered_ms": covered,
                      "last_chunk": group[-1]["id"], "gaps": []})
        total += covered
    warnings = [f"{source['path']} — {warning}" for source in timeline["sources"]
                for warning in source.get("warnings", [])]
    return {"duration_ms": timeline["duration_ms"], "covered_ms": total, "warnings": warnings,
            "chunk_count": len(clips), "gaps": [], "parts": parts,
            "manifest_sha256": _hash(work / CHUNKS), "scope": "technical_intervals_only"}


def _validate(root, meeting, *, decode, allow_missing=False):
    root, work = _work(root, meeting)
    try:
        result = _verify(root, work, decode=decode, allow_missing=allow_missing)
        if digest(_load(work / COVERAGE)) != digest(result):
            raise ValueError("Расхождение с отчётом технического покрытия")
        return result
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Нарушена структура манифеста аудио") from exc


def validate(root, meeting):
    """Re-decode every chunk and verify the full technical report."""
    return _validate(root, meeting, decode=True)


def saved_coverage(root, meeting, *, allow_missing=False):
    """Check stored lengths, coverage and file hashes before resume, without decoding.

    Only prepare may tolerate absent MP3 files. It then rebuilds those files and
    compares the result byte for byte with their accepted manifest entries.
    """
    return _validate(root, meeting, decode=False, allow_missing=allow_missing)


FILTERS = {
    "original": "",
    "normalized": "loudnorm=I=-16:LRA=11:TP=-1.5",
    "gain": "volume=6dB,alimiter=limit=0.95:latency=1",
    "denoised": "afftdn=nr=12:nf=-35",
    "slow": "atempo=0.8",
}


def _variant(variant, channels):
    if variant in FILTERS:
        return FILTERS[variant]
    selectors = {"left": "channel-1", "right": "channel-2"}
    match = re.fullmatch(r"channel-([1-9]\d*)", selectors.get(variant, variant))
    if match and int(match[1]) <= channels:
        return f"pan=mono|c0=c{int(match[1]) - 1}"
    raise ValueError(f"Вариант {variant!r} недоступен при числе каналов {channels}")


def _fragment_properties(root, folder, part, left, right, variant):
    path = _ordinary(folder / f"fragment-{left:09d}-{right:09d}-{variant}.wav")
    return {"source_sha256": part["sha256"], "path": path.relative_to(root).as_posix(),
            "local_start_ms": left - part["start_ms"], "local_end_ms": right - part["start_ms"],
            "start_ms": left, "end_ms": right, "variant": variant, "speed": 0.8 if variant == "slow" else 1}


def _wave_info(path):
    _no_link(path, regular=True)
    try:
        with wave.open(str(path), "rb") as stream:
            if stream.getsampwidth() != 2 or stream.getframerate() != RATE:
                raise ValueError("Ожидался PCM 16 бит, 16 кГц")
            return (stream.getnframes() + SAMPLES_MS - 1) // SAMPLES_MS, stream.getnchannels()
    except (wave.Error, EOFError):
        # Older Python lacks WAVE_FORMAT_EXTENSIBLE support for >2 channels.
        info = probe(path)
        if info["codec"] != "pcm_s16le" or info["sample_rate"] != RATE:
            raise ValueError("Повреждён фрагмент WAV")
        return info["duration_ms"], info["channels"]


def validate_fragment(root, meeting, path):
    """Verify a saved relistening clip against the original and its time map."""
    root, work = _work(root, meeting)
    audio = _inside(root, path)
    if audio.parent != work / "enhanced" or audio.suffix != ".wav" or not audio.is_file():
        raise ValueError("Требуется сохранённый фрагмент этой встречи")
    meta = _load(audio.with_suffix(".json"))
    timeline = _read_timeline(root, work)
    left, right, variant = (meta.get(k) for k in ("start_ms", "end_ms", "variant"))
    if (type(left) is not int or type(right) is not int or not isinstance(variant, str)
            or not 0 < right - left <= 60000):
        raise ValueError("Неверные границы переслушивания")
    part = next((p for p in timeline["sources"] if p["start_ms"] <= left < right <= p["end_ms"]), None)
    if not part:
        raise ValueError("Материал переслушивания не принадлежит одной части")
    _variant(variant, part["channels"])
    expected = _fragment_properties(root, audio.parent, part, left, right, variant)
    if expected["path"] != audio.relative_to(root).as_posix():
        raise ValueError("Имя файла не соответствует интервалу и варианту")
    playback, channels = _wave_info(audio)
    if (channels != (part["channels"] if variant in FILTERS else 1)
            or abs(playback - (right - left) / expected["speed"]) > 120):
        raise ValueError("Не совпадают каналы или длительность WAV")
    expected.update(sha256=_hash(audio), size_bytes=audio.stat().st_size,
                    playback_ms=playback, channels=channels)
    if expected != meta:
        raise ValueError(f"Не совпадают метаданные или SHA-256 {audio.name}")
    return meta


def extract(root, meeting, start_ms, end_ms, variant="original"):
    """Create review clips from the originals. A very short cue gains context."""
    root, work = _work(root, meeting)
    timeline = _read_timeline(root, work)
    duration = timeline["duration_ms"]
    if (type(start_ms) is not int or type(end_ms) is not int
            or not 0 <= start_ms < end_ms <= duration or end_ms - start_ms > 60000):
        raise ValueError("Нужен интервал внутри встречи, не более 60 секунд")
    length = min(duration, max(15000, end_ms - start_ms))
    begin = max(0, min((start_ms + end_ms - length) // 2, duration - length))
    stop = begin + length
    spans = [(p, max(begin, p["start_ms"]), min(stop, p["end_ms"]), _variant(variant, p["channels"]))
             for p in timeline["sources"] if p["start_ms"] < stop and p["end_ms"] > begin]
    folder = _ordinary(work / "enhanced")
    folder.mkdir(exist_ok=True)
    results = []
    for part, left, right, effect in spans:
        source = root / part["path"]
        parameters = _fragment_properties(root, folder, part, left, right, variant)
        start, end = parameters["local_start_ms"], parameters["local_end_ms"]
        path = root / parameters["path"]
        manifest = _ordinary(path.with_suffix(".json"))
        if manifest.exists():
            saved = _load(manifest)
            if any(saved.get(k) != v for k, v in parameters.items()):
                raise ValueError(f"Изменены параметры для {path.name}")
            if path.exists():
                results.append(validate_fragment(root, meeting, parameters["path"]))
                continue
        filters = [PCM_FILTER, f"atrim=start_sample={start * SAMPLES_MS}:end_sample={end * SAMPLES_MS}",
                   "asetpts=N", effect]
        temp = folder / ("." + uuid.uuid4().hex)
        try:
            _run("-v", "error", *_input(source), "-vn", "-sn", "-dn", "-map_metadata", "-1",
                 "-af", ",".join(filter(None, filters)), "-c:a", "pcm_s16le", "-ar", str(RATE),
                 "-f", "wav", str(temp))
            playback, channels = _wave_info(temp)
            if abs(playback - (end - start) / parameters["speed"]) > 120:
                raise ValueError(f"Расходится длительность {path.name}")
            result = {**parameters, "sha256": _hash(temp), "size_bytes": temp.stat().st_size,
                      "playback_ms": playback, "channels": channels}
            if ((path.exists() and _hash(path) != result["sha256"]) or
                    (manifest.exists() and _load(manifest) != result) or _hash(source) != part["sha256"]):
                raise ValueError(f"Расходятся данные переслушивания {path.name}")
            _no_link(path, regular=True)
            os.replace(temp, path)
            _save(manifest, result)
            results.append(result)
        finally:
            temp.unlink(missing_ok=True)
    return results


def packet(path, offset=0, size=48000, sha256=None):
    """Return one concatenable Base64 block. Only the last one may use padding."""
    if offset < 0 or not 0 < size <= 384000 or offset % 3 or size % 3:
        raise ValueError("Смещение и размер должны быть кратны 3, размер от 3 до 384000 байт")
    path = _ordinary(Path(path))
    with path.open("rb") as stream:
        if sha256 is not None and _digest(stream) != sha256:
            raise ValueError("Не совпадает SHA-256 передаваемого аудио")
        stream.seek(offset)
        return base64.b64encode(stream.read(size)).decode("ascii")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("version")
    commands.add_parser("probe").add_argument("path", type=Path)
    send = commands.add_parser("packet")
    send.add_argument("path", type=Path)
    send.add_argument("--offset", type=int, default=0)
    send.add_argument("--size", type=int, default=48000)
    send.add_argument("--sha256")
    for action in ("validate", "extract"):
        sub = commands.add_parser(action)
        sub.add_argument("root", type=Path)
        sub.add_argument("meeting", type=Path)
        if action == "extract":
            sub.add_argument("start_ms", type=int)
            sub.add_argument("end_ms", type=int)
            sub.add_argument("--variant", default="original")
    args = vars(parser.parse_args())
    action = args.pop("action")
    try:
        if action == "packet":
            sys.stdout.write(packet(**args))
        else:
            run = {"version": ffmpeg_version, "probe": probe, "extract": extract, "validate": validate}
            print(json.dumps(run[action](**args), indent=2))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
