"""Supplemental evidence is append-only, outside the sealed input of an existing decision."""
from pathlib import Path
import tempfile

import listening
import project_flow as flow
import source_text
from mp_io import (TEXT, put, digest, sha256, local, relative, load, require, filled, event,
                   clean_id, copy_checked, moment, optional)


def open_check(root, case, path, basis):
    info = flow.ensure_inputs(root, case)
    require(filled(basis) and info["kind"] == "audio", "Нужны запись и основание сопоставления")
    listening.verify(root, case)
    path = flow.check_explicit(root, path, {"transcript"})
    h = sha256(root / path)
    folder = case / "supplemental-checks" / h
    if not folder.exists():
        folder.parent.mkdir(exist_ok=True)
        stage = Path(tempfile.mkdtemp(dir=folder.parent, prefix=".input-"))
        name = "original/" + Path(path).name
        copy_checked(root / path, stage / name, h)
        stored = relative(root, folder / name)
        canonical = source_text.save_text(stage, stage / name, stored, info["meeting_date"])
        record = {"case_id": case.name, "meeting_id": info["meeting_id"], "source_sha256": info["source_sha256"],
                  "original": path, "path": stored, "sha256": h, "canonical_sha256": canonical, "basis": basis,
                  "map_sha256": sha256(stage / TEXT / "merged-transcript.json")}
        put(stage / "input.json", record, immutable=True)
        stage.rename(folder)
    result = verify_check(root, case, folder, info)
    flow.registry(root, save=True)
    return result


def _input(root, case, folder, info):
    item = load(folder / "input.json")
    original = local(root, item["path"])
    require(original.parent == folder / "original" and folder.name == item["sha256"]
            and sha256(original) == item["sha256"] and item["case_id"] == case.name
            and item["meeting_id"] == info["meeting_id"] and item["source_sha256"] == info["source_sha256"],
            "Сменился источник дополнительной сверки")
    data, entries = source_text.canonical_export(original)
    for row in entries:
        row["original"] = item["path"]
    require(data == (folder / TEXT / "transcript.txt").read_bytes()
            and sha256(folder / TEXT / "transcript.txt") == item["canonical_sha256"]
            and entries == load(folder / TEXT / "merged-transcript.json")
            and sha256(folder / TEXT / "merged-transcript.json") == item["map_sha256"],
            "Дополнительная расшифровка изменилась")
    return entries


def _interval(root, case, row, detail):
    a, b = detail.get("interval", [row["start_ms"], row["end_ms"]])
    require(type(a) is type(b) is int and row["start_ms"] <= a < b <= row["end_ms"],
            "Уточните границы реплики")
    return listening.clip_proofs(root, case, detail["clips"], a, b)


def _report(root, case, info, folder, doc, entries):
    require(filled(doc["agent"]) and doc["source_sha256"] == info["source_sha256"]
            and doc["text_sha256"] == folder.name and filled(doc["conclusion"]),
            "Нужны исполнитель, хеши записи текста и экспорта, вывод")
    incoming = doc["reference"]
    require(set(incoming) == {str(row["paragraph"]) for row in entries},
            "Сверьте каждый абзац дополнительной расшифровки")
    rows = load(case / TEXT / "merged-transcript.json")
    audio = flow.audio_case(root, info)
    lines = ["# Сверка готового текста с записью", "", doc["conclusion"], "",
             "Книга и исходная расшифровка сохранены без изменений.", ""]
    seen, proof = set(), []
    for row in entries:
        n = row["paragraph"]
        entry = incoming[str(n)]
        require(entry["result"] in {"match", "difference", "uncertain", "absent"} and filled(entry["reason"]),
                "Для каждого абзаца нужен результат и основание")
        targets = entry["paragraphs"]
        require(isinstance(targets, list) and len(targets) == len(set(targets))
                and all(type(i) is int and 1 <= i <= len(rows) for i in targets)
                and bool(targets) == (entry["result"] != "absent"), "Нужны номера сопоставленных реплик")
        lines.extend([f"## Абзац {n}", "", "> " + row["text"].replace("\n", "\n> "), "",
                      {"match": "Совпадает", "difference": "Расхождение", "uncertain": "Под вопросом",
                       "absent": "В записи не найдено"}[entry["result"]] + ". " + entry["reason"], ""])
        heard = entry.get("proofs", [])
        require(isinstance(heard, list) and all(type(x.get("paragraph")) is int
                and x["paragraph"] in targets for x in heard), "Свидетельство относится к другой реплике")
        if entry["result"] in {"difference", "uncertain"}:
            require({x["paragraph"] for x in heard} == set(targets), "Переслушайте все спорные места")
        for item in heard:
            proof.extend(_interval(root, audio, rows[item["paragraph"]-1], item))
        for i in targets:
            matched = rows[i-1]
            seen.add(i)
            lines.extend([f"Запись · {i} · {moment(matched['start_ms'])}–{moment(matched['end_ms'])}",
                          "", "> " + matched["text"].replace("\n", "\n> "), ""])
    missing = doc.get("extra_audio", {})
    require(set(missing) == {str(i) for i in range(1, len(rows) + 1) if i not in seen}
            and all(filled(v) for v in missing.values()), "Объясните все пропуски готового текста")
    if missing:
        lines.extend(["## Дополнительно в звуке", ""])
    for n in sorted(missing, key=int):
        lines.append(f"- Абзац {n} · {moment(rows[int(n)-1]['start_ms'])} · {missing[n]}")
    return "\n".join(lines).rstrip() + "\n", proof


def compare(root, case, doc):
    info = flow.ensure_inputs(root, case)
    listening.verify(root, case)
    folder = case / "supplemental-checks" / clean_id(doc["text_sha256"], r"[0-9a-f]{64}")
    entries = _input(root, case, folder, info)
    report, evidence = _report(root, case, info, folder, doc, entries)
    base = f"Архив совещаний/Дополнительные сверки/{case.name}/{folder.name[:16]}"
    path = local(root, base + "/Сверка с аудио.md")
    put(folder / "request.json", doc, immutable=True)
    put(path, report, immutable=True)
    result = {"case_id": case.name, "report": relative(root, path), "sha256": sha256(path),
              "proofs": evidence, "request_sha256": sha256(folder / "request.json"),
              "input_sha256": sha256(folder / "input.json")}
    put(folder / "result.json", result, immutable=True)
    event(root, "additional_comparison", case_id=case.name, report=result["sha256"])
    return verify_check(root, case, folder, info)


def verify_check(root, case, folder, info):
    entries = _input(root, case, folder, info)
    result = optional(folder / "result.json")
    detail = {"case_id": case.name, "text_sha256": folder.name, "source_sha256": info["source_sha256"],
              "reference": relative(root, folder / TEXT / "merged-transcript.json"),
              "audio_map": relative(root, case / TEXT / "merged-transcript.json")}
    if not result:
        return {**detail, "action": "compare"}
    report, evidence = _report(root, case, info, folder, load(folder / "request.json"), entries)
    visible = local(root, result["report"])
    require(result["request_sha256"] == sha256(folder / "request.json")
            and result["input_sha256"] == sha256(folder / "input.json")
            and result["case_id"] == case.name and visible.read_bytes() == report.encode()
            and sha256(visible) == result["sha256"] and result["proofs"] == evidence,
            "Нарушена дополнительная сверка")
    return {**detail, "action": "compared", "report": result["report"]}


def _heard(root, case, info, doc):
    require(info["kind"] == "audio" and info["source_sha256"] == doc["source_sha256"]
            and all(filled(doc[k]) for k in ("agent", "question", "conclusion"))
            and doc["outcome"] in {"confirmed", "uncertain", "revision"}, "Неполная проверка звука")
    rows = load(case / TEXT / "merged-transcript.json")
    n = doc["paragraph"]
    require(type(n) is int and 1 <= n <= len(rows), "Нет указанной реплики")
    row = rows[n - 1]
    proof = _interval(root, flow.audio_case(root, info), row, doc)
    return {"case_id": case.name, "check": doc, "proofs": proof,
            "evidence": source_text.evidence(row, doc["quote"])}


def relisten(root, case, doc):
    info = flow.ensure_inputs(root, case)
    require(load(case / "processing-state.json")["stage"] in flow.FINISHED - {"duplicate"},
            "Для незавершённой обработки внесите результат в merge либо revise")
    listening.verify(root, case)
    record = _heard(root, case, info, doc)
    path = case / "supplemental-listening" / (digest(record) + ".json")
    put(path, record, immutable=True)
    event(root, "relistened", case_id=case.name, receipt=path.stem)
    return {"outcome": doc["outcome"], "path": relative(root, path), "sha256": sha256(path)}


def verify(root, case, info):
    pending = []
    for folder in sorted((case / "supplemental-checks").glob("*")):
        if not folder.name.startswith("."):
            item = verify_check(root, case, folder, info)
            if item["action"] == "compare":
                pending.append(item)
    for path in (case / "supplemental-listening").glob("*.json"):
        record = load(path)
        require(digest(record) == path.stem and record == _heard(root, case, info, record["check"]),
                "Изменена дополнительная проверка звука")
    return pending
