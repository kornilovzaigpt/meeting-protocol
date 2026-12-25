#!/usr/bin/env python3
"""Compare independently annotated protocol gold with human-mapped decisions."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys


RESULTS = {"APPLIED", "CONTEXT", "EXCEPTION"}
OPERATIONS = {"ADD", "UPDATE", "DELETE"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def filled(value):
    return isinstance(value, str) and bool(value.strip())


def object_value(value, name):
    require(isinstance(value, dict), f"{name}: expected an object")
    return value


def list_value(value, name):
    require(isinstance(value, list), f"{name}: expected a list")
    return value


def unique_strings(value, name, *, nonempty=False):
    values = list_value(value, name)
    require((not nonempty or values) and all(filled(v) for v in values)
            and len(set(values)) == len(values), f"{name}: expected unique nonempty strings")
    return values


def allowed(value, choices, name):
    require(isinstance(value, str) and value in choices, f"{name}: invalid value")
    return value


def index(values, key, name):
    result = {}
    for value in list_value(values, name):
        object_value(value, name)
        ident = value.get(key)
        require(filled(ident) and ident not in result, f"{name}: absent or duplicate {key}")
        result[ident] = value
    return result


def workbook_hash(doc):
    value = doc.get("workbook_sha256")
    require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value),
            "Expected workbook_sha256 (SHA-256)")
    return value


def read_json(path):
    raw = path.read_bytes()

    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"Duplicate JSON key {key} in {path.name}")
            result[key] = value
        return result

    def invalid(value):
        raise ValueError(f"Invalid JSON number {value} in {path.name}")

    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    data = json.loads(raw.decode(encoding), object_pairs_hook=unique, parse_constant=invalid)
    return data, hashlib.sha256(raw).hexdigest()


def validate_row(op, name):
    if "row" in op:
        require(type(op["row"]) is int and op["row"] > 0, f"{name}: row must be a positive integer")


def validate_gold(doc):
    object_value(doc, "gold")
    items = index(doc.get("items"), "id", "gold items")
    for ident, item in items.items():
        result = allowed(item.get("result"), RESULTS, f"gold {ident} result")
        object_value(item.get("item_fields", {}), f"gold {ident} item_fields")
        if result != "APPLIED":
            require("operation" not in item, f"gold {ident}: non-applied item has an operation")
            continue
        op = object_value(item.get("operation"), f"gold {ident} operation")
        kind = allowed(op.get("op"), OPERATIONS, f"gold {ident} operation kind")
        validate_row(op, f"gold {ident}")
        if kind != "ADD" or "task_id" in op:
            require(filled(op.get("task_id")), f"gold {ident}: expected task identity")
        values = object_value(op.get("values", {}), f"gold {ident} values")
        unchanged = unique_strings(op.get("unchanged", []), f"gold {ident} unchanged")
        extra = unique_strings(op.get("allowed_extra", []), f"gold {ident} allowed_extra")
        require(not set(unchanged) & (set(values) | set(extra)),
                f"gold {ident}: expected and unchanged fields conflict")
        if kind == "DELETE":
            require(not (values or unchanged or extra), f"gold {ident}: DELETE has no cell writes")
    return items


def validate_decisions(doc):
    object_value(doc, "decisions")
    items = index(doc.get("items"), "id", "candidate items")
    dispositions = index(doc.get("dispositions"), "item", "candidate dispositions")
    require(set(items) == set(dispositions), "Every candidate item must have exactly one disposition")
    for ident, disposition in dispositions.items():
        result = allowed(disposition.get("result"), RESULTS, f"candidate {ident} result")
        if result == "APPLIED":
            allowed(disposition.get("operation"), OPERATIONS, f"candidate {ident} operation")
            require(filled(disposition.get("task_id")), f"candidate {ident}: missing task identity")
        else:
            require("task_id" not in disposition and "operation" not in disposition,
                    f"candidate {ident}: non-applied item links an operation")

    linked = {}
    tasks = set()
    for op in list_value(doc.get("operations"), "candidate operations"):
        object_value(op, "candidate operation")
        kind = allowed(op.get("op"), OPERATIONS, "candidate operation kind")
        validate_row(op, "candidate operation")
        task = op.get("task_id")
        require(filled(task) and task not in tasks, "Duplicate or missing candidate operation task identity")
        tasks.add(task)
        if kind == "DELETE":
            require(not object_value(op.get("values", {}), "DELETE values"), "DELETE has cell writes")
        else:
            object_value(op.get("values"), "candidate operation values")
        ids = unique_strings(op.get("items"), "candidate operation items", nonempty=True)
        for ident in ids:
            require(ident in dispositions and ident not in linked,
                    f"Unknown or multiply linked candidate item {ident}")
            disposition = dispositions[ident]
            require(disposition["result"] == "APPLIED" and disposition["task_id"] == task
                    and disposition["operation"] == kind, f"Conflicting operation link for {ident}")
            linked[ident] = op
    require(set(linked) == {i for i, d in dispositions.items() if d["result"] == "APPLIED"},
            "Every APPLIED candidate item must link exactly one operation")
    return items, dispositions, linked


def validate_mapping(mapping, gold, candidates):
    object_value(mapping, "mapping")
    used = set()
    for key, group in mapping.items():
        require(key in gold, f"Unknown gold item {key}")
        object_value(group, f"mapping {key}")
        ids = unique_strings(group.get("candidate_ids"), f"mapping {key} candidate_ids", nonempty=True)
        require((len(ids) == 1 and "basis" not in group) or filled(group.get("basis")),
                f"mapping {key}: human basis is required for grouped mapping")
        require(set(ids) <= set(candidates) and not (set(ids) & used),
                f"mapping {key}: unknown or already assigned candidate")
        used.update(ids)
    return used


def literal(value):
    # JSON encoding distinguishes booleans, numbers, null, strings and structured values.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def field_scores(expected, observed):
    result = {}
    for key, value in expected.items():
        present = {literal(candidate[key]) for candidate in observed if key in candidate}
        if not present:
            state = "missing"
        elif len(present) > 1:
            state = "ambiguous"
        else:
            state = "correct" if literal(value) in present else "wrong"
        result[key] = state
    return result


def grade_item(ident, gold, mapping, candidates, dispositions, linked, shared_adds, dangerous):
    ids = mapping.get(ident, {}).get("candidate_ids", [])
    observed = [candidates[i] for i in ids]
    results = [dispositions[i]["result"] for i in ids]
    disposition_ok = bool(ids) and all(result == gold["result"] for result in results)
    ops_by_task = {linked[i]["task_id"]: linked[i] for i in ids if i in linked}
    ops = list(ops_by_task.values())
    fields = field_scores(gold.get("item_fields", {}), observed)
    op_fields = {}
    unchanged_violations = []
    unexpected_fields = []
    op_ok = None
    row_status = None

    def flag(kind, **detail):
        dangerous.append({"id": ident, "kind": kind, "candidate_ids": ids, **detail})

    if gold["result"] != "APPLIED":
        if ops:
            flag("unsupported_application", expected_result=gold["result"])
    else:
        expected = gold["operation"]
        op_ok = bool(ids) and len(ops) == 1 and disposition_ok
        op_ok = op_ok and all(op["op"] == expected["op"]
                              and ("task_id" not in expected or op["task_id"] == expected["task_id"])
                              for op in ops)
        actual_values = [op.get("values", {}) for op in ops]
        op_fields = field_scores(expected.get("values", {}), actual_values)
        columns = {key for values in actual_values for key in values}
        unchanged = set(expected.get("unchanged", []))
        allowed_extra = set(expected.get("allowed_extra", []))
        unchanged_violations = sorted(columns & unchanged)
        unexpected_fields = sorted(columns - set(expected.get("values", {})) - allowed_extra - unchanged)
        if not ops:
            flag("missing_operation", expected=expected["op"])
        elif not op_ok:
            flag("wrong_or_duplicate_operation", expected=expected["op"],
                 candidate_operations=[{"op": op["op"], "task_id": op["task_id"]} for op in ops])
        shared = sorted(op["task_id"] for op in ops if expected["op"] == "ADD"
                        and op["op"] == "ADD" and op["task_id"] in shared_adds)
        if shared:
            flag("shared_add", task_ids=shared)
        incorrect = sorted(k for k, v in op_fields.items() if v in {"wrong", "ambiguous"})
        missing = sorted(k for k, v in op_fields.items() if v == "missing")
        if incorrect:
            flag("wrong_operation_fields", fields=incorrect)
        if missing:
            flag("missing_operation_fields", fields=missing)
        if unchanged_violations:
            flag("violated_unchanged_fields", fields=unchanged_violations)
        if unexpected_fields:
            flag("unexpected_operation_fields", fields=unexpected_fields)
        if "row" in expected:
            row_status = field_scores({"row": expected["row"]}, ops)["row"]
            if row_status != "correct":
                flag("wrong_operation_row", status=row_status, expected_row=expected["row"])
        op_ok = bool(op_ok and not shared and not incorrect and not missing
                     and not unchanged_violations and not unexpected_fields
                     and row_status in {None, "correct"})

    fully_correct = bool(disposition_ok and op_ok is not False
                         and all(value == "correct" for value in fields.values()))
    return {"id": ident, "candidate_ids": ids, "matched": bool(ids),
            "expected_result": gold["result"], "candidate_results": results,
            "disposition_ok": disposition_ok, "operation_ok": op_ok, "fully_correct": fully_correct,
            "item_fields": fields, "operation_fields": op_fields, "row_status": row_status,
            "unchanged_violations": unchanged_violations, "unexpected_fields": unexpected_fields}


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def evaluate(gold_doc, decisions, mapping):
    gold = validate_gold(gold_doc)
    items, dispositions, linked = validate_decisions(decisions)
    reference_hash = workbook_hash(gold_doc)
    require(reference_hash == workbook_hash(decisions), "Gold and decisions use different workbook bases")
    used = validate_mapping(mapping, gold, items)
    extra = sorted(set(items) - used)
    missed = sorted(set(gold) - set(mapping))
    # An independently annotated ADD denotes one new task. Human grouping
    # may join fragments of that task, but cannot collapse separate gold ADDs.
    add_targets = {}
    for ident, group in mapping.items():
        expected = gold[ident].get("operation")
        if expected is not None and expected["op"] == "ADD":
            for candidate_id in group["candidate_ids"]:
                actual = linked.get(candidate_id)
                if actual is not None and actual["op"] == "ADD":
                    add_targets.setdefault(actual["task_id"], set()).add(ident)
    shared_adds = {task for task, ids in add_targets.items() if len(ids) > 1}
    dangerous = []
    scores = [grade_item(ident, gold[ident], mapping, items, dispositions, linked, shared_adds, dangerous)
              for ident in sorted(gold)]
    for ident in extra:
        if ident in linked:
            dangerous.append({"id": ident, "kind": "unmapped_application",
                              "task_id": linked[ident]["task_id"], "op": linked[ident]["op"]})
    matched = len(mapping)
    return {"schema_version": 1, "scope": "decision_projection_only",
            "precision_unit": "mapped_gold_groups_and_unmapped_candidate_items",
            "workbook_sha256": reference_hash, "mapping": mapping,
            "extraction": {"matched": matched, "missed": len(missed), "extra": len(extra),
                           "precision": ratio(matched, matched + len(extra)),
                           "recall": ratio(matched, len(gold))},
            "missed_gold_ids": missed, "extra_candidate_ids": extra,
            "items": scores, "dangerous": dangerous}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gold", type=Path, required=True)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--mapping", type=Path, required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        gold, gold_sha = read_json(args.gold)
        decisions, decisions_sha = read_json(args.decisions)
        mapping, mapping_sha = read_json(args.mapping)
        report = evaluate(gold, decisions, mapping)
        report["input_sha256"] = {"gold": gold_sha, "decisions": decisions_sha, "mapping": mapping_sha}
        payload = (json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        if args.out is not None:
            # Exclusive create rejects existing files, including all source files and aliases.
            with args.out.open("xb") as output:
                output.write(payload)
        else:
            sys.stdout.buffer.write(payload)
    except (OSError, ValueError, UnicodeError) as error:
        parser.exit(2, f"error: {error}\n")


if __name__ == "__main__":
    main()
