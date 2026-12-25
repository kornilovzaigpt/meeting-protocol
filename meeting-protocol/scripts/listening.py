"""Record actual GPT passes, reconcile overlaps and keep original audio coordinates.

No recognition is performed by Python. The reports attest what an agent heard.
Intervals and hashes can be verified mechanically; the meaning of speech cannot.
"""
from copy import deepcopy
from hashlib import sha256 as byte_hash
import re

import audio_tools
import project_flow as flow
from mp_io import (AUDIO, INPUT, META, TEXT, ITEMS, REVIEWS, DECISIONS, local, relative, load,
                   optional, put, digest, dump, filled, require, sha256, checkpoint, clean_id)
from source_text import (render, paragraphs, UNCLEAR, canonical_export, speakers, text_questions,
                         unique_span)

FLAGS = {"unclear", "overlap", "quiet", "cut", "intonation", "correction", "negation"}
PASSED = ("primary", "independent")
PENDING = "transcript-pending.json"


def _parallel(root, case, info, metadata, *, decode=False, allow_missing=False):
    results = {}
    require(len(metadata["parallel"]) == len(info["parallel"]), "Изменился состав параллельных записей")
    for i, (record, saved) in enumerate(zip(info["parallel"], metadata["parallel"]), 1):
        track = case / "parallel" / f"{i:03}"
        path = track / AUDIO / audio_tools.CHUNKS
        data = load(path)
        require(saved["folder"] == relative(root, track) and saved["sha256"] == record["sha256"]
                and len(data["sources"]) == 1 and data["sources"][0]["path"] == record["path"]
                and data["sources"][0]["sha256"] == record["sha256"]
                and data["duration_ms"] == saved["duration_ms"] and len(data["chunks"]) == saved["chunks"]
                and ("manifest_sha256" not in saved or saved["manifest_sha256"] == sha256(path)),
                "Нарушена привязка параллельной записи")
        if decode:
            audio_tools.validate(root, track)
        else:
            audio_tools.saved_coverage(root, track, allow_missing=allow_missing)
        results[record["sha256"]] = data
    return results


def _metadata(case, info, main):
    file = case / INPUT / "audio-metadata.json"
    if "audio_metadata_sha256" in info:
        require(sha256(file) == info["audio_metadata_sha256"], "Изменены результаты подготовки звука")
    metadata = load(file)
    require(digest(main["sources"]) == digest(metadata["sources"])
            and isinstance(metadata["possible_duplicates"], list), "Изменены сведения об источниках звука")
    return metadata


def _candidate_copies(root, case, main):
    possible = []
    for previous, older, state in flow.all_cases(root):
        if (previous == case or older["kind"] != "audio" or state["stage"] == "duplicate"
                or (older.get("recording_case") or older["meeting_id"]) != previous.name):
            continue
        meta = optional(previous / INPUT / "audio-metadata.json", {})
        for current in main["sources"]:
            for prior in meta.get("sources", []):
                reason = audio_tools.similarity(current, prior)
                if reason:
                    possible.append({**reason, "meeting_id": older["meeting_id"], "current": current["path"],
                                     "prior": prior["path"]})
    return possible


def prepare(root, case):
    info = flow.ensure_inputs(root, case)
    require(info["kind"] == "audio" and flow.audio_case(root, info) == case,
            "Ожидается обработка, в которой принята запись")
    state = load(case / "processing-state.json")
    require(state["stage"] in {"inputs_ready", "listening"} and not info.get("source_sha256"),
            "Подготовку можно продолжить только до принятия текста")
    pinned = info.get("audio_manifest_sha256")
    if state["stage"] == "listening":
        require(pinned, "У сохранённых проходов нет манифеста звука")
    if pinned:
        # Verify seals before any recovery write. Never adopt a different timeline.
        original = chunks(root, case)
        metadata = _metadata(case, info, original)
        audio_tools.saved_coverage(root, case, allow_missing=True)
        _parallel(root, case, info, metadata, allow_missing=True)
        _accepted(case, original)
    defaults = load(root / META / "settings.json")
    saved = optional(case / AUDIO / "audio-manifest.json", defaults)
    options = {k: saved[k] for k in ("chunk_ms", "overlap_ms")}
    main = audio_tools.prepare(root, case, info["sources"], **options)
    require(main["ordered_sha256"] == info["set_sha256"], "Нарушена последовательность частей")
    summaries = []
    derived = set(flow.derived_hashes(root))
    for index, record in enumerate(info["parallel"], 1):
        sibling = case / "parallel" / f"{index:03}"
        sibling.mkdir(parents=True, exist_ok=True)
        other = audio_tools.prepare(root, sibling, [record], **options)
        summaries.append({"folder": relative(root, sibling), "duration_ms": other["duration_ms"],
                          "sha256": record["sha256"], "chunks": len(other["chunks"]),
                          "manifest_sha256": sha256(sibling / AUDIO / audio_tools.CHUNKS)})
        derived.update(c["sha256"] for c in other["chunks"])
    derived.update(c["sha256"] for c in main["chunks"])
    put(root / META / "registry/derived-audio.json", sorted(derived))
    file = case / INPUT / "audio-metadata.json"
    if not pinned:
        put(file, {"sources": main["sources"], "parallel": summaries,
                   "possible_duplicates": _candidate_copies(root, case, main)}, immutable=True)
    metadata = _metadata(case, info, main)
    # Older audio cases had a main manifest seal but no separate metadata seal.
    # Adopting that metadata never edits the accepted reports or their checksums.
    info.update(duration_ms=main["duration_ms"], chunk_count=len(main["chunks"]),
                audio_manifest_sha256=sha256(case / AUDIO / audio_tools.CHUNKS),
                audio_metadata_sha256=sha256(file))
    flow.save_manifest(case, info)
    if state["stage"] == "inputs_ready":
        checkpoint(root, case, "listening")
    return {**progress(root, case), "possible_duplicates": metadata["possible_duplicates"]}


def chunks(root, case):
    info = load(case / "manifest.json")
    file = case / AUDIO / "chunks-manifest.json"
    require(sha256(file) == info["audio_manifest_sha256"], "Изменён манифест фрагментов")
    data = load(file)
    require(data["ordered_sha256"] == info["set_sha256"]
            and [(s["path"], s["sha256"]) for s in data["sources"]]
            == [(s["path"], s["sha256"]) for s in info["sources"]]
            and len(data["chunks"]) == info["chunk_count"] and data["duration_ms"] == info["duration_ms"],
            "Несовпадение частей или длительности")
    return data


def _window(item, chunk):
    a, b = item["start_ms"], item["end_ms"]
    require(type(a) is type(b) is int and chunk["start_ms"] <= a < b <= chunk["end_ms"],
            f"Метка за границей {chunk['id']} ({a}, {b})")


def _single(text):
    return filled(text) and "\n" not in text and "\r" not in text and "\x00" not in text


def _speaker(line):
    status = line.get("speaker_status", "unknown")
    require(status in {"unknown", "tentative", "confirmed"}, "Неизвестный статус спикера")
    if status == "unknown":
        require(not line.get("speaker"), "Не приписывайте неизвестному спикеру имя")
    else:
        require(_single(line.get("speaker")) and filled(line.get("speaker_basis")),
                "Нет основания для идентификации спикера")


def _line(line, chunk):
    _window(line, chunk)
    require(_single(line["text"]), "Одна реплика на строку")
    flags = line.get("flags", [])
    require(isinstance(flags, list) and set(flags) <= FLAGS, "Неизвестный признак реплики")
    _speaker(line)
    if line.get("topic") is not None:
        require(_single(line["topic"]), "Заголовок должен занимать одну строку")
    if "unclear" in flags:
        require(UNCLEAR.search(line["text"]), "Неразборчивую речь надо пометить в тексте")


def validate_pass(kind, chunk, doc):
    require(kind in PASSED and filled(doc.get("agent")), "Проверьте проход и идентификатор агента")
    require(doc["audio_sha256"] == chunk["sha256"] and doc["chunk"] == chunk["id"],
            "Отчёт не соответствует прослушанному файлу")
    require(doc.get("heard") == [chunk["start_ms"], chunk["end_ms"]]
            and all(type(v) is int for v in doc["heard"]) and filled(doc.get("begin"))
            and filled(doc.get("end")), "Нужны границы и наблюдения о начале и конце прослушанного фрагмента")
    if kind == "primary":
        rows = doc["segments"]
        require(isinstance(rows, list) and bool(rows) != filled(doc.get("no_speech")),
                "Нужны реплики либо объяснение отсутствия речи")
        if "notes" in doc:
            require(filled(doc["notes"]) and _parse_notes(chunk, doc["agent"], doc["notes"]) == doc,
                    "Заметки расходятся с сохранёнными репликами")
        last = -1
        for line in rows:
            _line(line, chunk)
            require(line["start_ms"] >= last, "Реплики должны быть в порядке начала")
            last = line["start_ms"]
    else:
        require(doc.get("blind") is True, "Ожидается независимый проход без первичного текста")
        require(isinstance(doc["findings"], list) and bool(doc["findings"]) != filled(doc.get("no_findings")),
                "Нужны находки либо объяснение их отсутствия")
        for finding in doc["findings"]:
            _window(finding, chunk)
            require(filled(finding["finding"]) and filled(finding["kind"]), "Неполная находка по аудио")
            if "disputed" in finding:
                require(type(finding["disputed"]) is bool, "Признак сомнения должен быть логическим")


def _get_pass(case, kind, chunk):
    file = case / TEXT / kind / (chunk["id"] + ".json")
    seal = file.with_suffix(".sha256")
    if not file.exists() and not seal.exists():
        return None
    require(file.is_file() and seal.is_file() and sha256(file) == seal.read_text(encoding="ascii").strip(),
            f"Неполный или изменённый отчёт {kind}/{chunk['id']}")
    item = load(file)
    validate_pass(kind, chunk, item)
    return item


def record(root, case, kind, doc):
    require(load(case / "processing-state.json")["stage"] == "listening", "Сначала подготовьте запись")
    data = chunks(root, case)
    chunk = next((c for c in data["chunks"] if c["id"] == doc["chunk"]), None)
    require(chunk is not None, "Фрагмента нет в манифесте")
    require(sha256(local(root, chunk["path"])) == chunk["sha256"], "Изменён прослушанный файл")
    validate_pass(kind, chunk, doc)
    for c in data["chunks"]:
        other = _get_pass(case, PASSED[1 - PASSED.index(kind)], c)
        require(not other or _agent(other) != _agent(doc), "Нужны два независимых контекста")
    file = case / TEXT / kind / (chunk["id"] + ".json")
    seal = file.with_suffix(".sha256")
    if seal.exists():
        if file.is_file() and "notes" in doc:
            accepted = _get_pass(case, kind, chunk)
            if accepted == {k: v for k, v in doc.items() if k != "notes"}:
                # Older notes were kept separately. Their accepted JSON stays byte-identical.
                return {"recorded": relative(root, file), "sha256": sha256(file)}
        require(seal.read_text(encoding="ascii").strip() == byte_hash(dump(doc)).hexdigest(),
                "Отчёт отличается от принятой версии")
    put(file, doc, immutable=True)
    put(seal, sha256(file) + "\n", immutable=True)
    return {"recorded": relative(root, file), "sha256": sha256(file)}


def _agent(doc):
    return doc["agent"].strip().casefold()


def _accepted(case, manifest):
    missing = {k: [] for k in PASSED}
    agents = {k: set() for k in PASSED}
    known = {c["id"] for c in manifest["chunks"]}
    for kind in PASSED:
        folder = case / TEXT / kind
        for path in folder.glob("*"):
            if path.suffix in {".json", ".sha256"}:
                require(path.stem in known, "Отчёт без фрагмента " + path.name)
    for chunk in manifest["chunks"]:
        for kind in PASSED:
            doc = _get_pass(case, kind, chunk)
            if doc is None:
                missing[kind].append(chunk["id"])
            else:
                agents[kind].add(_agent(doc))
    require(agents["primary"].isdisjoint(agents["independent"]), "Первичный агент не может проверять сам себя")
    return missing


def progress(root, case):
    manifest = chunks(root, case)
    info = load(case / "manifest.json")
    metadata = _metadata(case, info, manifest)
    audio_tools.saved_coverage(root, case)
    _parallel(root, case, info, metadata)
    missing = _accepted(case, manifest)
    return {"duration_ms": manifest["duration_ms"], "chunks": len(manifest["chunks"]), "missing": missing,
            "parallel": metadata["parallel"], "possible_duplicates": metadata["possible_duplicates"],
            "manifest": relative(root, case / AUDIO / "chunks-manifest.json")}


def _passes(case, manifest):
    lines, findings = {}, {}
    agents = {k: set() for k in PASSED}
    covered = {k: 0 for k in PASSED}
    checks = {}
    for c in manifest["chunks"]:
        for kind, field in (("primary", "segments"), ("independent", "findings")):
            doc = _get_pass(case, kind, c)
            require(doc, f"Нет прохода {kind} для {c['id']}")
            agents[kind].add(_agent(doc))
            start, end = doc["heard"]
            require(start <= covered[kind], f"Пропущен интервал прохода {kind}")
            covered[kind] = max(covered[kind], end)
            checks[f"{kind}/{c['id']}"] = digest(doc)
            for i, item in enumerate(doc[field], 1):
                key = f"{c['id']}:{i}"
                if kind == "primary":
                    lines[key] = {**item, "chunk": c["id"], "source_sha256": c["source_sha256"]}
                else:
                    findings["F-" + key] = {**item, "chunk": c["id"], "source_sha256": c["source_sha256"]}
    require(agents["primary"].isdisjoint(agents["independent"]), "Первичный агент не может проверять сам себя")
    require(all(end == manifest["duration_ms"] for end in covered.values()), "Пропущен конец записи")
    return lines, findings, checks, covered


def _overlap(a, b):
    return max(a["start_ms"], b["start_ms"]) < min(a["end_ms"], b["end_ms"])


def _boundaries(manifest, lines, report):
    clips = manifest["chunks"]
    expected = {b["id"] for b in clips[1:]}
    boundaries = report["boundaries"]
    require(isinstance(boundaries, dict) and set(boundaries) == expected, "Не проверены все стыки записи")
    dropped = {}
    for left, right in zip(clips, clips[1:]):
        item = boundaries[right["id"]]
        require(filled(item["review"]), f"Опишите проверку стыка {right['id']}")
        if "interval" in item:
            require(item["interval"] == [right["start_ms"], left["end_ms"]],
                    "Неверно указан общий интервал соседних фрагментов")
        for remove, keep in item.get("duplicates", {}).items():
            require(remove in lines and keep in lines and remove not in dropped, "Неизвестная или повторная склейка")
            a, b = lines[remove], lines[keep]
            require({a["chunk"], b["chunk"]} == {left["id"], right["id"]}, "Дубли должны быть на соседних отрезках")
            require(a["start_ms"] < left["end_ms"] and a["end_ms"] > right["start_ms"]
                    and b["start_ms"] < left["end_ms"] and b["end_ms"] > right["start_ms"],
                    "Реплика вне перекрытия")
            require(a["source_sha256"] == b["source_sha256"] and left["end_ms"] > right["start_ms"]
                    and _overlap(a, b), "Не совпадают время или исходники предполагаемого повтора")
            dropped[remove] = keep
    require(not set(dropped) & set(dropped.values()), "Цепочка удалений может потерять реплику")
    return dropped


def _repetitions(lines, dropped, report, changes):
    seen = {}
    distinct = report.get("distinct_repetitions", {})
    require(isinstance(distinct, dict) and set(distinct) <= set(lines) - set(dropped)
            and all(filled(v) for v in distinct.values()), "Объясните самостоятельные повторы")
    for k, row in lines.items():
        if k in dropped:
            continue
        key = " ".join(changes.get(k, row["text"]).casefold().split()).strip(" .!?…")
        for prev in seen.get(key, []):
            prior = lines[prev]
            if prior["chunk"] != row["chunk"] and _overlap(prior, row):
                require(k in distinct, f"Вероятное задвоение на границе {prev}, {k}")
        seen.setdefault(key, []).append(k)


def clip_proofs(root, case, paths, start, end):
    require(type(start) is type(end) is int and 0 <= start < end, "Неверные границы переслушивания")
    require(isinstance(paths, list) and paths and all(filled(path) for path in paths)
            and len(paths) == len(set(paths)), "Нужны разные файлы переслушивания")
    proofs = []
    for path in paths:
        file = local(root, path)
        require(file.parent == case / AUDIO / "enhanced" and file.suffix == ".wav",
                "Для переслушивания нужен фрагмент этой записи")
        meta = audio_tools.validate_fragment(root, case, path)
        require(meta["path"] == path and sha256(file) == meta["sha256"] and
                meta["start_ms"] < end and start < meta["end_ms"], "Фрагмент не совпадает с проверяемой репликой")
        proofs.append(meta)
    cursor = start
    for meta in sorted(proofs, key=lambda x: x["start_ms"]):
        require(meta["start_ms"] <= cursor, "Пропуск в интервалах переслушивания")
        cursor = max(cursor, meta["end_ms"])
    require(cursor >= end, "Переслушана только часть спорного интервала")
    return proofs


def _supplements(root, case, data, report, lines):
    """A missing utterance has no primary ID. Its source must be a checked WAV."""
    proofs = {}
    chunks_by_id = {c["id"]: c for c in data["chunks"]}
    for key, row in report.get("supplements", {}).items():
        clean_id(key, r"S-[0-9]+")
        require(row["chunk"] in chunks_by_id and filled(row["reason"]), "Уточните источник пропущенной реплики")
        chunk = chunks_by_id[row["chunk"]]
        _line(row, chunk)
        proofs[key] = clip_proofs(root, case, row["clips"], row["start_ms"], row["end_ms"])
        lines[key] = {**row, "source_sha256": chunk["source_sha256"]}
    return proofs


def _localize(question, text):
    """Allow separate use of a clear passage only when the disputed text is delimited."""
    if "uncertain_quote" not in question:
        require("span" not in question, "Для позиции в тексте нужна спорная цитата")
        return
    require("interval" in question and _single(question["uncertain_quote"]),
            "Для спорной цитаты укажите её время")
    quote = question["uncertain_quote"]
    if "span" not in question:
        question["span"] = unique_span(text, quote)
    span = question["span"]
    require(isinstance(span, list) and len(span) == 2 and all(type(n) is int for n in span)
            and 0 <= span[0] < span[1] <= len(text) and text[span[0]:span[1]] == quote,
            "Позиция спорного отрывка не совпадает с цитатой")


def _markers(text, questions, key):
    for match in UNCLEAR.finditer(text):
        require(any("span" not in q or q["span"][0] <= match.start() < match.end() <= q["span"][1]
                    for q in questions), f"Не учтено неразборчивое место {key}")


def _issues(root, case, report, lines, dropped):
    unresolved, proofs, changes, issues = [], {}, {}, {}
    edits = {}
    for q in report["issues"]:
        key = clean_id(q["id"], r"Q-[0-9]+")
        require(key not in issues and q["segment"] in lines, "Проверьте идентификаторы расхождения")
        require(filled(q["question"]) and isinstance(q["variants"], list)
                and all(filled(v) for v in q["variants"]) and filled(q["reason"]), "Нет описания расхождения")
        ref = dropped.get(q["segment"], q["segment"])
        e = lines[ref]
        start, end = q.get("interval", [e["start_ms"], e["end_ms"]])
        _window({"start_ms": start, "end_ms": end}, dict(e, id=ref))
        proofs[key] = clip_proofs(root, case, q["clips"], start, end)
        require(q["status"] in {"resolved", "unresolved"}, "Не указан итог переслушивания")
        if q["status"] == "unresolved":
            require(filled(q.get("risk")) and filled(q.get("recommendation")), "Нужны риск и рекомендация")
            require("replacement" not in q, "Догадка не может стать репликой")
            unresolved.append({**q, "segment": ref, "start_ms": start, "end_ms": end})
        elif "replacement" in q:
            before = q.get("before", e["text"])
            a, b = unique_span(e["text"], before)
            require(_single(q["replacement"]) and not UNCLEAR.search(q["replacement"]),
                    "Замена должна содержать подтверждённые слова")
            require(before != e["text"] or (start, end) == (e["start_ms"], e["end_ms"]),
                    "Нельзя заменить всю реплику по проверке короткого интервала")
            edits.setdefault(ref, []).append((a, b, q["replacement"]))
        issues[key] = {**q, "segment": ref, "start_ms": start, "end_ms": end}
    for ref, parts in edits.items():
        text = lines[ref]["text"]
        cursor = len(text)
        for a, b, value in sorted(parts, reverse=True):
            require(b <= cursor, "Нельзя дважды заменить одни слова")
            text = text[:a] + value + text[b:]
            cursor = a
        changes[ref] = text
    for question in unresolved:
        ref = question["segment"]
        _localize(question, changes.get(ref, lines[ref]["text"]))
    for k, line in lines.items():
        if k in dropped:
            continue
        if UNCLEAR.search(line["text"]) or "cut" in line.get("flags", []):
            require(any(q["segment"] == k for q in issues.values()), f"Не разобрано спорное место {k}")
        _markers(changes.get(k, line["text"]), [q for q in unresolved if q["segment"] == k], k)
    return issues, unresolved, proofs, changes


def _boundary_proofs(root, case, data, report, lines, dropped, issues):
    proofs = {}
    clips = data["chunks"]
    for left, right in zip(clips, clips[1:]):
        boundary = report["boundaries"][right["id"]]
        if "clips" in boundary:
            a, b = right["start_ms"], left["end_ms"]
            if a == b:
                # At a file boundary there is no overlap. Check both sides.
                a, b = max(left["start_ms"], a - 1), min(right["end_ms"], b + 1)
            proofs["B-" + right["id"]] = clip_proofs(root, case, boundary["clips"], a, b)
        for removed, kept in boundary.get("duplicates", {}).items():
            a, b = lines[removed], lines[kept]
            if (a["text"].strip().casefold() == b["text"].strip().casefold()
                    and not (set(a.get("flags", [])) & {"unclear", "cut"})
                    and a.get("speaker") == b.get("speaker")):
                continue
            require("clips" in boundary or any(q["segment"] == dropped[removed] and _overlap(a, q)
                                                for q in issues.values()),
                    f"Разночтение при склейке {removed} и {kept} требует адресного переслушивания")
    return proofs


def _matches(root, case, report, lines, findings, dropped, issues, changes, proofs):
    matches = report["matches"]
    require(isinstance(matches, dict) and set(matches) == set(findings),
            "Не сопоставлены все находки независимого прохода")
    for key, finding in findings.items():
        match = matches[key]
        if isinstance(match, dict):
            target = match["target"]
            require(filled(match["reason"]), f"Нет объяснения сопоставления {key}")
        else:
            target = match
        require(isinstance(target, str) and (target in lines or target in issues),
                f"Нет реплики или расхождения для {key}")
        ref = dropped.get(target, target) if target in lines else issues[target]["segment"]
        row = lines[ref]
        require(row["source_sha256"] == finding["source_sha256"], f"Находка привязана к другой части {key}")
        verified = issues.get(target, row)
        disputed = finding.get("disputed") or (isinstance(match, dict) and match.get("disputed"))
        if "exact_quote" in finding:
            quote = finding["exact_quote"]
            require(filled(quote), "Пустая дословная цитата независимого слушателя")
            disputed = disputed or quote not in changes.get(ref, row["text"])
        if disputed:
            require(target in issues, f"Нужен разбор разночтения {key} с переслушиванием")
        # A nearby timestamp is only a hypothesis. Require a WAV over both
        # intervals to accept imprecision in the listener's marks.
        if not _overlap(verified, finding) or (isinstance(match, dict) and "clips" in match):
            require(isinstance(match, dict) and "clips" in match
                    and verified["end_ms"] + 5000 >= finding["start_ms"]
                    and verified["start_ms"] <= finding["end_ms"] + 5000,
                    f"Находка и подтверждение в разных местах {key}")
            proofs[key] = clip_proofs(root, case, match["clips"], min(verified["start_ms"], finding["start_ms"]),
                                      max(verified["end_ms"], finding["end_ms"]))


def _alignments(root, case, data, tracks, report, issues, proofs):
    refs = report.get("parallel", {})
    require(isinstance(refs, dict) and set(refs) == set(tracks), "Проверьте состав параллельных источников")
    results = {}
    for index, (key, track) in enumerate(tracks.items(), 1):
        match = refs[key]
        require(filled(match["alignment"]) and filled(match["result"])
                and match["status"] in {"aligned", "unconfirmed"},
                "Нет проверки синхронизации и различий параллельной записи")
        require(set(match["checked"]) == {c["id"] for c in track["chunks"]}
                and all(filled(v) for v in match["checked"].values()),
                "Нужны наблюдения по каждому фрагменту параллельного источника")
        anchors = match.get("anchors", [])
        require(isinstance(anchors, list), "Опорные события должны быть списком")
        ids = match.get("issues", [])
        require(isinstance(ids, list) and set(ids) <= set(issues), "Неизвестный спор по параллельной записи")
        aligned = match["status"] == "aligned"
        require(not aligned or len(anchors) >= 2, "Для синхронизации нужны два разных опорных события")
        require(aligned or not ids, "Без синхронизации нельзя связывать реплики разных шкал")
        last_main = last_other = -1
        offsets = []
        for n, mark in enumerate(anchors, 1):
            a, b = mark["main_ms"], mark["parallel_ms"]
            require(type(a) is type(b) is int and last_main < a < data["duration_ms"]
                    and last_other < b < track["duration_ms"] and filled(mark["basis"]),
                    "Нарушена хронология опорных событий или нет слышимого основания")
            last_main, last_other = a, b
            offsets.append(a - b)
            if "main_clips" in mark or "parallel_clips" in mark:
                tag = f"P-{index}-{n}"
                other_case = case / "parallel" / f"{index:03}"
                proofs[tag + "-main"] = clip_proofs(root, case, mark["main_clips"], a, a + 1)
                proofs[tag + "-parallel"] = clip_proofs(root, other_case, mark["parallel_clips"], b, b + 1)
        results[key] = {"duration_ms": track["duration_ms"], "chunks": len(track["chunks"]),
                        "status": match["status"], "alignment": match["alignment"], "result": match["result"],
                        "main_minus_parallel_ms": offsets if aligned else [],
                        "manifest_sha256": sha256(case / "parallel" / f"{index:03}" / AUDIO / audio_tools.CHUNKS)}
    return results


def _reference(root, case, info, report, lines, issues, data, proofs):
    if not info["references"]:
        require(not report.get("reference"), "У встречи нет переданного текста для сверки")
        return
    require(len(info["references"]) == 1, "Нужен один исходный текст для сверки")
    ref = info["references"][0]
    supplied = case / INPUT / "reference" / TEXT
    exported, rows = canonical_export(local(root, ref["path"]))
    for row in rows:
        row["original"] = ref["path"]
    require(exported == (supplied / "transcript.txt").read_bytes()
            and rows == load(supplied / "merged-transcript.json"), "Изменена сверяемая расшифровка")
    mapping = report["reference"]
    require(set(mapping) == {str(e["paragraph"]) for e in rows}, "Не сверены все блоки переданного текста")
    chunks_by_id = {c["id"]: c for c in data["chunks"]}
    for paragraph, value in mapping.items():
        if value.get("status") == "not_heard":
            require(value["target"] in chunks_by_id and filled(value["result"]) and not value.get("disputed"),
                    "Для отсутствующей реплики укажите проверенный фрагмент и результат")
            start, end = value["interval"]
            _window({"start_ms": start, "end_ms": end}, chunks_by_id[value["target"]])
            proofs["T-" + paragraph] = clip_proofs(root, case, value["clips"], start, end)
            continue
        require(filled(value.get("result")) and (value["target"] in lines or value["target"] in issues),
                "Укажите проверяемую реплику и результат сверки")
        require(not value.get("disputed") or value["target"] in issues,
                "Укажите переслушанное расхождение с переданным текстом")


def reconcile(root, case, report):
    info = flow.ensure_inputs(root, case)
    data = chunks(root, case)
    metadata = _metadata(case, info, data)
    technical = audio_tools.validate(root, case)
    for candidate in metadata["possible_duplicates"]:
        require(filled(report.get("distinct_from", {}).get(candidate["meeting_id"])),
                "Сравните начало и конец с возможной копией " + candidate["meeting_id"])
    lines, findings, checks, covered = _passes(case, data)
    additions = _supplements(root, case, data, report, lines)
    dropped = _boundaries(data, lines, report)
    issues, unresolved, proofs, changes = _issues(root, case, report, lines, dropped)
    proofs.update(additions)
    proofs.update(_boundary_proofs(root, case, data, report, lines, dropped, issues))
    _repetitions(lines, dropped, report, changes)
    _matches(root, case, report, lines, findings, dropped, issues, changes, proofs)
    ids = {c["id"] for c in data["chunks"]}
    require(set(report["comparisons"]) == ids and all(filled(v) for v in report["comparisons"].values()),
            "Для каждого фрагмента запишите сравнение первичного текста и независимого прохода")
    tracks = _parallel(root, case, info, metadata, decode=True)
    parallel = _alignments(root, case, data, tracks, report, issues, proofs)
    _reference(root, case, info, report, lines, issues, data, proofs)
    sources = {source["sha256"]: source for source in data["sources"]}
    kept = sorted((k for k in lines if k not in dropped), key=lambda k: lines[k]["start_ms"])
    require(set(report.get("topics", {})) <= set(kept)
            and all(_single(v) for v in report.get("topics", {}).values()), "Некорректная привязка заголовка")
    for link in report.get("cross_references", []):
        require(link["earlier"] in kept and link["later"] in kept and filled(link["reason"])
                and lines[link["earlier"]]["start_ms"] < lines[link["later"]]["start_ms"],
                "Неверная связь с поздним уточнением")
    entries, topics = [], {}
    for n, k in enumerate(kept, 1):
        line = lines[k]
        source = sources[line["source_sha256"]]
        text = changes.get(k, line["text"])
        origin = {"segment": k, "local_start_ms": line["start_ms"] - source["start_ms"],
                  "local_end_ms": line["end_ms"] - source["start_ms"],
                  "duplicates": [x for x, y in dropped.items() if y == k]}
        if line.get("topic") or k in report.get("topics", {}):
            topics[str(n)] = report.get("topics", {}).get(k) or line["topic"]
        entries.append({"paragraph": n, "text": text, "speaker": line.get("speaker"),
                        "speaker_status": line.get("speaker_status", "unknown"), "speaker_basis": line.get("speaker_basis"),
                        "start_ms": line["start_ms"], "end_ms": line["end_ms"], "origin": origin,
                        "original": source["path"], "source_sha256": line["source_sha256"],
                        "flags": _flags(line.get("flags", []), text), "unclear": bool(UNCLEAR.search(text)),
                        "issues": [i for i, q in issues.items() if q["segment"] == k]})
    require(not entries or topics, "Нет заголовков тем для читаемой расшифровки")
    for q in unresolved:
        q["paragraph"] = kept.index(q["segment"]) + 1
    quality = {**technical, "audio": True, "primary_chunks": len(ids), "independent_chunks": len(ids),
               "boundaries": len(report["boundaries"]), "duplicates_removed": len(dropped),
               "independent_findings": len(findings), "discrepancies": len(issues), "resolved": len(issues) - len(unresolved),
               "unresolved": len(unresolved), "paragraphs": len(entries),
               "report_hashes": checks, "comparison_sha256": digest(report), "proofs_sha256": digest(proofs),
               "supplements": len(additions), "parallel": parallel,
               "reported_heard_ms": covered, "audio_metadata_sha256": sha256(case / INPUT / "audio-metadata.json")}
    return entries, topics, unresolved, proofs, quality


def _flags(flags, text):
    flags = list(dict.fromkeys(f for f in flags if f != "unclear"))
    if UNCLEAR.search(text):
        flags.append("unclear")
    return flags


MAP = "merged-transcript.json"
PLAIN = "transcript.txt"
MARKDOWN = "Расшифровка.md"
QUALITY = "transcription-coverage.json"
ISSUES = "discrepancies.json"
OPEN = "unresolved.json"
PROOFS = "relistening.json"
COMPARISON = "comparison.json"
TOPICS = "topics.json"
SPEAKERS = "speakers.json"
OUTPUTS = (MAP, PLAIN, MARKDOWN, QUALITY, ISSUES, OPEN, PROOFS, COMPARISON, TOPICS, SPEAKERS)


def markdown(case, day, *, literal=False):
    """Render a date change from accepted entries, without re-running a merge."""
    folder = case / TEXT
    audio = load(case / "manifest.json")["kind"] == "audio"
    topics = load(folder / TOPICS) if audio else None
    return render(load(folder / MAP), day, topics, audio=audio, literal=literal)


def _complete(bundle, day):
    entries = bundle[MAP]
    text = "\n\n".join(e["text"] for e in entries)
    require(paragraphs(text.encode()) == [e["text"] for e in entries], "Потеря абзаца при сборке")
    bundle[PLAIN] = text
    bundle[MARKDOWN] = render(entries, day, bundle[TOPICS], audio=True)
    bundle[SPEAKERS] = speakers(entries)
    quality = bundle[QUALITY]
    quality.update(paragraphs=len(entries), discrepancies=len(bundle[ISSUES]), unresolved=len(bundle[OPEN]),
                   resolved=len(bundle[ISSUES]) - len(bundle[OPEN]), proofs_sha256=digest(bundle[PROOFS]))
    return bundle


def _initial(root, source, report, day):
    entries, topics, unresolved, proofs, quality = reconcile(root, source, report)
    return _complete({MAP: entries, TOPICS: topics, COMPARISON: report, ISSUES: deepcopy(report["issues"]),
                      PROOFS: proofs, OPEN: unresolved, QUALITY: quality}, day)


def _encoded(item):
    return item.encode("utf-8") if isinstance(item, str) else dump(item)


def _hashes(bundle):
    return {name: byte_hash(_encoded(bundle[name])).hexdigest() for name in OUTPUTS}


def _require_files(folder, hashes):
    require(set(hashes) == set(OUTPUTS), "Неполный комплект расшифровки")
    for name in OUTPUTS:
        file = folder / name
        require(file.is_file() and sha256(file) == hashes[name], f"Изменён файл расшифровки {name}")


def _store(folder, bundle, *, immutable):
    if immutable:
        # Never leave half a new bundle when a prior attempt conflicts with it.
        for name in OUTPUTS:
            file = folder / name
            require(not file.exists() or file.read_bytes() == _encoded(bundle[name]),
                    f"Другое содержимое в сохранённой расшифровке {name}")
    for name in OUTPUTS:
        put(folder / name, bundle[name], immutable=immutable)


def _summary(quality):
    return {k: v for k, v in quality.items() if k != "report_hashes"}


def _unreviewed(case):
    require(load(case / "processing-state.json")["stage"] == "transcript_ready",
            "Новая версия возможна до извлечения и проверок или в отдельной корректировке")
    require(not (case / "08-publication/transcript/publication-manifest.json").exists(),
            "Для уже выданной расшифровки создайте отдельную корректировку")
    for folder in (ITEMS, REVIEWS, DECISIONS):
        require(not any(p.is_file() for p in (case / folder).rglob("*")),
                "Уже есть материалы проверки. Сохраните их и откройте следующий цикл.")


def _new_question(change, ref, number, a, b):
    require(all(filled(change.get(k)) for k in ("question", "risk", "recommendation", "uncertain_quote"))
            and isinstance(change.get("variants"), list) and all(filled(v) for v in change["variants"]),
            "Нужны спорная цитата, вопрос, варианты, риск и рекомендация")
    record = {k: change[k] for k in ("question", "risk", "recommendation", "uncertain_quote", "variants")}
    if "span" in change:
        record["span"] = change["span"]
    return {**record, "id": ref, "paragraph": number, "start_ms": a, "end_ms": b,
            "interval": [a, b], "status": "unresolved"}


def _resolve_prior(bundle, row, change, ref, start, end, left, right, delta):
    """Never clear another question by merely replacing neighbouring text."""
    requested = change.get("resolves", [])
    require(isinstance(requested, list) and len(set(requested)) == len(requested),
            "Нужны уникальные номера разрешённых вопросов")
    handled = set()
    for q in bundle[OPEN]:
        if q["paragraph"] != row["paragraph"]:
            continue
        a, b = q.get("span", (0, len(row["text"])))
        if q["id"] in requested:
            require(start <= q["start_ms"] < q["end_ms"] <= end and left <= a < b <= right,
                    "Для закрытия вопроса нужны вся спорная цитата и её звук")
            handled.add(q["id"])
        else:
            require((right <= a or left >= b) and (end <= q["start_ms"] or start >= q["end_ms"]),
                    "Затронут нерешённый вопрос. Укажите его в resolves или сузьте изменение.")
            if right <= a:
                q["span"] = [a + delta, b + delta]
    require(set(requested) == handled, "Вопрос не относится к этой реплике или уже был закрыт")
    bundle[OPEN] = [q for q in bundle[OPEN] if q["id"] not in handled]
    for q in bundle[ISSUES]:
        if q["id"] in handled:
            q.update(status="resolved", resolved_by=ref, resolution_reason=change["reason"])


def _change(root, source, bundle, change, ref):
    number = change["paragraph"]
    require(type(number) is int and 1 <= number <= len(bundle[MAP]), "Нет указанного абзаца")
    row = bundle[MAP][number - 1]
    require(filled(change["reason"]), "Нужно основание уточнения реплики")
    start, end = change.get("interval", [row["start_ms"], row["end_ms"]])
    _window({"start_ms": start, "end_ms": end}, dict(row, id=number))
    before = change["before"]
    left, right = unique_span(row["text"], before)
    value = change["replacement"]
    full = before == row["text"]
    require(_single(value) and (not full or (start, end) == (row["start_ms"], row["end_ms"])),
            "Всю реплику можно исправить только после переслушивания всей реплики")
    proofs = clip_proofs(root, source, change["clips"], start, end)
    require(all(p["source_sha256"] == row["source_sha256"] for p in proofs),
            "Исправление относится к другому источнику")
    bundle[PROOFS][ref] = proofs
    status = change.get("status", "resolved")
    require(status in {"resolved", "unresolved", "confirmed"}, "Неизвестный результат переслушивания")
    if status == "confirmed":
        require(value == before and not change.get("resolves") and "speaker_status" not in change
                and "speaker" not in change and "speaker_basis" not in change,
                "Подтверждение не может менять текст, спикера или состояние вопроса")
        return
    require(not change.get("resolves") or status == "resolved", "Нельзя закрыть вопрос догадкой")
    _resolve_prior(bundle, row, change, ref, start, end, left, right, len(value) - len(before))
    if any(k in change for k in ("speaker", "speaker_status", "speaker_basis")):
        require(full and "speaker_status" in change, "Для изменения спикера нужна полная реплика и статус")
        _speaker(change)
        row.update(speaker=change.get("speaker"), speaker_status=change["speaker_status"],
                   speaker_basis=change.get("speaker_basis"))
    row["text"] = row["text"][:left] + value + row["text"][right:]
    row.update(flags=_flags(row["flags"], row["text"]), unclear=bool(UNCLEAR.search(row["text"])))
    issue = {"id": ref, "segment": row["origin"]["segment"], "paragraph": number,
             "question": change.get("question", "Уточнение после переслушивания"),
             "variants": [before, value], "reason": change["reason"], "status": status,
             "interval": [start, end], "clips": list(change["clips"])}
    if status == "unresolved":
        issue.update(_new_question(change, ref, number, start, end))
        _localize(issue, row["text"])
        require(left <= issue["span"][0] < issue["span"][1] <= left + len(value)
                and UNCLEAR.search(issue["uncertain_quote"]),
                "В новой неясной части нужна пометка без догадки")
        bundle[OPEN].append(deepcopy(issue))
    else:
        require(not UNCLEAR.search(value), "Новая неясность требует отдельного вопроса")
        issue.update(before=before, replacement=value)
    if not change.get("resolves"):
        row["issues"].append(ref)
        bundle[ISSUES].append(issue)
    questions = [q for q in bundle[OPEN] if q["paragraph"] == number]
    for q in questions:
        _localize(q, row["text"])
    _markers(row["text"], questions, number)


def _revised(root, source, bundle, request, number, day):
    require(request["source_sha256"] == _hashes(bundle)[PLAIN], "Уточнение относится к другой версии текста")
    require(filled(request["reason"]) and (filled(request.get("agent")) or "legacy_merge" in request), "Нужны слушатель и причина новой версии")
    changes = request["changes"]
    require(isinstance(changes, list) and changes and len({c["paragraph"] for c in changes}) == len(changes),
            "Нужен список изменений с одной записью на абзац")
    result = deepcopy(bundle)
    for i, change in enumerate(changes, 1):
        _change(root, source, result, change, f"R-{number}-{i}")
    result[QUALITY].update(revision=number, revision_request_sha256=digest(request),
                           parent_source_sha256=request["source_sha256"])
    return _complete(result, day)


def _version(case, number):
    return case / TEXT / "versions" / f"V-{number:06}"


def _read_version(case, number):
    folder = _version(case, number)
    file = folder / "revision.json"
    data = load(file)
    require(type(data["number"]) is int and data["number"] == number, "Нарушена нумерация версий")
    return data, {"number": number, "sha256": sha256(file)}


def _head_number(head):
    if head is None:
        return 0
    number = head["number"]
    require(type(number) is int and number > 0, "Некорректный номер версии")
    return number


def _verify_copy(root, case, source, info):
    if case == source:
        return
    original = load(source / "manifest.json")
    require(all(info.get(k) == original.get(k) for k in
                ("meeting_id", "sources", "parallel", "references", "set_sha256", "audio_manifest_sha256")),
            "Копия не принадлежит исходной аудиовстрече")
    data = chunks(root, source)
    _accepted(case, data)
    for clip in data["chunks"]:
        for kind in PASSED:
            name = f"{kind}/{clip['id']}.json"
            require(sha256(case / TEXT / name) == sha256(source / TEXT / name), "Изменена копия прохода " + name)


def _check_parent(bundle, parent, head):
    hashes = _hashes(bundle)
    require(parent.get("transcript_revision") == head and parent["source_sha256"] == hashes[PLAIN]
            and parent["map_sha256"] == hashes[MAP] and parent["quality_sha256"] == digest(bundle[QUALITY]),
            "Расшифровка не совпадает с версией родительской обработки")


def _replay(root, case, info):
    """Prove the chain from the original passes and WAVs, without trusting a revised TXT."""
    source = flow.audio_case(root, info)
    _verify_copy(root, case, source, info)
    count = _head_number(info.get("transcript_revision"))
    base = _version(case, 1) if count else case / TEXT
    bundle = _initial(root, source, load(base / COMPARISON), info["meeting_date"])
    parent = None
    if case != source:
        owner = flow.meeting_path(root, info.get("parent_case") or source.name)
        parent = flow.ensure_inputs(root, owner)
        require(owner != case and flow.audio_case(root, parent) == source, "Не совпадает запись родителя")
    head = None
    for i in range(1, count + 1):
        record, next_head = _read_version(case, i)
        if parent and _head_number(parent.get("transcript_revision")) == i - 1:
            _check_parent(bundle, parent, head)
            parent = None
        day = record["meeting_date"]
        _complete(bundle, day)
        require(record["previous"] == head and record["meeting_id"] == info["meeting_id"]
                and record["recording_case"] == source.name and record["parent_files"] == _hashes(bundle)
                and (parent is not None or record["case_id"] == case.name),
                "Нарушена связь версии с предыдущей расшифровкой")
        _require_files(_version(case, i), record["parent_files"])
        bundle = _revised(root, source, bundle, record["request"], i, day)
        require(_hashes(bundle) == record["result_files"], "Версия не воспроизводится из доказательств")
        head = next_head
    if parent:
        _check_parent(bundle, parent, head)
    require(info.get("transcript_revision") == head, "Не совпадает хеш последней версии")
    return _complete(bundle, info["meeting_date"])


def _checked_audio(root, case, info):
    require(info["kind"] == "audio", "Нужна запись")
    bundle = _replay(root, case, info)
    _check_parent(bundle, info, info.get("transcript_revision"))
    _require_files(case / TEXT, _hashes(bundle))
    require(info["paragraphs"] == len(bundle[MAP]) and info["speakers_sha256"] == _hashes(bundle)[SPEAKERS],
            "Расходится карта спикеров или число абзацев")
    return bundle


def verify(root, case):
    require(not (case / PENDING).exists(), "Завершите запись расшифровки через resume")
    info = flow.ensure_inputs(root, case)
    folder = case / TEXT
    if info["kind"] == "audio":
        return _checked_audio(root, case, info)[QUALITY]
    require(sha256(folder / MAP) == info["map_sha256"] and sha256(folder / SPEAKERS) == info["speakers_sha256"],
            "Изменена карта реплик")
    supplied = info["sources"][0]
    data, rows = canonical_export(local(root, supplied["path"]))
    for row in rows:
        row["original"] = supplied["path"]
    require(data == (folder / PLAIN).read_bytes() and rows == load(folder / MAP) and info["paragraphs"] == len(rows)
            and speakers(rows) == load(folder / SPEAKERS), "Текст или карта изменены относительно экспорта")
    require((folder / MARKDOWN).read_bytes() == render(rows, info["meeting_date"]).encode("utf-8"),
            "Расшифровка Markdown расходится с исходным текстом")
    questions = load(folder / OPEN)
    legacy = [{"paragraph": e["paragraph"], "start_ms": e["start_ms"], "end_ms": e["end_ms"],
               "question": "Неразборчивая реплика в переданном тексте", "variants": []}
              for e in rows if e["unclear"]]
    require(questions in (text_questions(rows), legacy), "Изменены неразборчивые места в переданном тексте")
    coverage = load(folder / QUALITY)
    require(digest(coverage) == digest({"audio": False, "paragraphs": len(rows),
                                       "source_sha256": info["source_sha256"]}),
            "Изменена информация о текстовом источнике")
    return coverage

def _finish_commit(root, case, info, bundle, head=None):
    info.update(source_sha256=_hashes(bundle)[PLAIN], quality_sha256=digest(bundle[QUALITY]))
    if head is not None:
        info["transcript_revision"] = head
    flow.seal_text(case, info)
    checkpoint(root, case, "transcript_ready")
    flow.registry(root, save=True)
    (case / PENDING).unlink()


def _commit_revision(root, case, info, head, record, bundle):
    hashes = _hashes(bundle)
    require(hashes == record["result_files"], "Переслушивание дало другую версию")
    _require_files(_version(case, head["number"]), record["parent_files"])
    for name in OUTPUTS:
        path = case / TEXT / name
        require(path.is_file() and sha256(path) in {record["parent_files"][name], hashes[name]},
                "Посторонняя правка в ходе смены версии " + name)
    _store(case / TEXT, bundle, immutable=False)
    _finish_commit(root, case, info, bundle, head)


def recover(root, case):
    """Complete an interrupted commit under the coordinator lock, never adopt edited files."""
    path = case / PENDING
    if not path.is_file():
        return None
    pending = load(path)
    info = load(case / "manifest.json")
    require(info["case_id"] == pending["case_id"] == case.name and info["kind"] == "audio"
            and info["project_id"] == load(root / META / "project.json")["project_id"],
            "Незавершённая запись относится к другой обработке")
    source = flow.audio_case(root, info)
    if pending["operation"] == "merge":
        require(source == case and load(case / "processing-state.json")["stage"] in {"listening", "transcript_ready"}
                and not info.get("transcript_revision"), "Нельзя продолжить прежнюю сборку")
        bundle = _initial(root, source, pending["report"], info["meeting_date"])
        require(_hashes(bundle) == pending["result_files"], "Повторная сборка дала другой результат")
        _store(case / TEXT, bundle, immutable=True)
        info["audio_metadata_sha256"] = sha256(case / INPUT / "audio-metadata.json")
        _finish_commit(root, case, info, bundle)
    else:
        _unreviewed(case)
        require(pending["operation"] == "revise", "Неизвестный тип восстановления расшифровки")
        number = _head_number(pending["head"])
        record, head = _read_version(case, number)
        require(head == pending["head"] and record["case_id"] == case.name
                and record["recording_case"] == source.name and record["meeting_date"] == info["meeting_date"]
                and record["meeting_id"] == info["meeting_id"] and _head_number(record["previous"]) + 1 == number,
                "Незавершённая версия не соответствует обработке")
        require(info.get("transcript_revision") in (record["previous"], head), "Изменилась цепочка версий")
        folder = _version(case, number)
        _require_files(folder, record["parent_files"])
        old = {n: (folder / n).read_bytes().decode() if n in (PLAIN, MARKDOWN) else load(folder / n)
               for n in OUTPUTS}
        for group in ("sources", "parallel", "references", "materials"):
            for item in info.get(group, []):
                require(sha256(local(root, item["path"])) == item["sha256"], "Изменён вход при восстановлении")
        if info.get("workbook_copy"):
            require(sha256(local(root, info["workbook_copy"])) == info["workbook_sha256"], "Изменён снимок книги")
        bundle = _revised(root, source, old, record["request"], number, info["meeting_date"])
        _check_parent(bundle if info.get("transcript_revision") == head else old, info,
                      info.get("transcript_revision"))
        _commit_revision(root, case, info, head, record, bundle)
    return _summary(verify(root, case))


def _save_revision(root, case, info, old, request):
    number = _head_number(info.get("transcript_revision")) + 1
    source = flow.audio_case(root, info)
    day = info["meeting_date"]
    new = _revised(root, source, old, request, number, day)
    record = {"number": number, "case_id": case.name, "meeting_id": info["meeting_id"],
              "recording_case": source.name, "meeting_date": day, "previous": info.get("transcript_revision"),
              "parent_case": info.get("parent_case"), "parent_files": _hashes(old),
              "request": request, "result_files": _hashes(new)}
    folder = _version(case, number)
    _store(folder, old, immutable=True)
    put(folder / "revision.json", record, immutable=True)
    head = {"number": number, "sha256": sha256(folder / "revision.json")}
    put(case / PENDING, {"case_id": case.name, "operation": "revise", "head": head}, immutable=True)
    _commit_revision(root, case, info, head, record, new)
    return new


def revise(root, case, doc):
    """Apply new evidence as a replayable revision, preserving previous proof and paragraph IDs."""
    recover(root, case)
    _unreviewed(case)
    info = flow.ensure_inputs(root, case)
    old = _checked_audio(root, case, info)
    require(filled(doc.get("agent")) and "legacy_merge" not in doc, "Укажите слушателя новой версии")
    head = info.get("transcript_revision")
    if head and _read_version(case, head["number"])[0]["request"] == doc:
        return {"action": "already_revised", "case_id": case.name, "revision": head,
                "source_sha256": info["source_sha256"], "unresolved": old[QUALITY]["unresolved"]}
    new = _save_revision(root, case, info, old, doc)
    return {"action": "revised", "case_id": case.name, "revision": info["transcript_revision"],
            "parent_source_sha256": doc["source_sha256"], "source_sha256": info["source_sha256"],
            "unresolved": new[QUALITY]["unresolved"], "paragraphs": len(new[MAP])}


def _close_issues(bundle, report):
    """Compatibility for an old merge that only resolves existing WAV-backed questions."""
    original = bundle[COMPARISON]
    require(not bundle[QUALITY].get("revision") and {**report, "issues": original["issues"]} == original
            and len(report["issues"]) == len(original["issues"]),
            "Нельзя изменять принятое сведение. Используйте revise с WAV.")
    questions = {q["id"]: q for q in bundle[OPEN]}
    changes = []
    for old, new in zip(original["issues"], report["issues"]):
        if new == old:
            continue
        mutable = {"status", "replacement", "before", "reason", "clips", "risk", "recommendation"}
        require(old["id"] in questions and new["status"] == "resolved" and
                {k: v for k, v in old.items() if k not in mutable} == {k: v for k, v in new.items() if k not in mutable},
                "Повторное сведение может только закрыть прежний вопрос по WAV")
        q = questions[old["id"]]
        text = bundle[MAP][q["paragraph"] - 1]["text"]
        before = new.get("before", q.get("uncertain_quote", text))
        changes.append({"paragraph": q["paragraph"], "before": before, "replacement": new["replacement"],
                        "interval": [q["start_ms"], q["end_ms"]], "reason": new["reason"],
                        "resolves": [q["id"]], "clips": new["clips"]})
    require(changes, "Нет разрешённых вопросов")
    return {"source_sha256": _hashes(bundle)[PLAIN], "changes": changes,
            "reason": "Повторное сведение после переслушивания", "legacy_merge": report}


def merge(root, case, report):
    recover(root, case)
    stage = load(case / "processing-state.json")["stage"]
    require(stage in {"listening", "transcript_ready"}, "Нельзя менять принятую расшифровку")
    info = flow.ensure_inputs(root, case)
    require(info["kind"] == "audio" and flow.audio_case(root, info) == case,
            "Для уже принятой расшифровки используйте revise")
    if stage == "transcript_ready":
        current = _checked_audio(root, case, info)
        if current[COMPARISON] == report:
            return _summary(current[QUALITY])
        _unreviewed(case)
        if info.get("transcript_revision"):
            last, _ = _read_version(case, info["transcript_revision"]["number"])
            if last["request"].get("legacy_merge") == report:
                return _summary(current[QUALITY])
        request = _close_issues(current, report)
        return _summary(_save_revision(root, case, info, current, request)[QUALITY])
    require(not info.get("source_sha256"), "Уже существует принятый текст")
    bundle = _initial(root, case, report, info["meeting_date"])
    put(case / PENDING, {"case_id": case.name, "operation": "merge", "report": report,
                         "result_files": _hashes(bundle)}, immutable=True)
    _store(case / TEXT, bundle, immutable=True)
    info["audio_metadata_sha256"] = sha256(case / INPUT / "audio-metadata.json")
    _finish_commit(root, case, info, bundle)
    return _summary(bundle[QUALITY])


def from_notes(root, case, chunk_id, agent, notes):
    """Turn a GPT listener's compact, local time marks into the ordinary primary report."""
    clip = next((c for c in chunks(root, case)["chunks"] if c["id"] == chunk_id), None)
    require(clip is not None, "Неизвестный фрагмент")
    doc = _parse_notes(clip, agent, notes)
    validate_pass("primary", clip, doc)
    return doc


def _parse_notes(clip, agent, notes):
    rows = []
    title = None
    facts = {}
    for raw in notes.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        if raw.startswith("# "):
            require(not title, "Не задана реплика предыдущей темы")
            title = raw[2:].strip()
            continue
        if raw.startswith(("!begin ", "!end ", "!no_speech ")):
            key, text = raw.split(" ", 1)
            require(key[1:] not in facts, "Повторяется служебная строка " + key)
            facts[key[1:]] = text.strip()
            continue
        mark = re.fullmatch(r"(\d+):([0-5]\d)(?:\.(\d{1,3}))?(?:\s+<([a-z,]+)>)?\s+(.+)", raw)
        require(mark, f"Нужна локальная минута:секунда и реплика — {raw[:55]}")
        minutes, seconds, fraction, flags, text = mark.groups()
        start = clip["start_ms"] + (int(minutes)*60 + int(seconds))*1000 + int((fraction or "").ljust(3, "0"))
        if rows:
            rows[-1]["end_ms"] = start
        row = {"start_ms": start, "end_ms": clip["end_ms"], "text": text}
        if flags:
            row["flags"] = flags.split(",")
        if UNCLEAR.search(text) and "unclear" not in row.get("flags", []):
            row.setdefault("flags", []).append("unclear")
        if title:
            row["topic"], title = title, None
        rows.append(row)
    require(not title, "В конце остался заголовок без реплики")
    return {"chunk": clip["id"], "audio_sha256": clip["sha256"], "agent": agent,
            "heard": [clip["start_ms"], clip["end_ms"]], **facts, "segments": rows, "notes": notes}

