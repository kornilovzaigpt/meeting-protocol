#!/usr/bin/env python3
"""Offline, literal comparison of SRT exports against a human-checked reference."""
import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sys
import unicodedata


TIMESTAMP = r"(\d{2,}):([0-5]\d):([0-5]\d)[,.](\d{3})"
TIMELINE = re.compile(rf"^{TIMESTAMP}\s*-->\s*{TIMESTAMP}$")
TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
STANDARD_LABEL = re.compile(r"(?:[A-Z]|(?i:speaker_\d+|спикер[ \t]+\d+))")
# Preserve signs, decimals, grouped thousands and numeric compounds in
# critical fields only. An operator is part of the literal, not a word break.
NUMERIC_SPACE = r"[ \t\u00a0\u202f]"
SIGNED_NUMBER = (
    rf"(?:[+−–—-]{NUMERIC_SPACE}*)?"
    rf"(?:\d{{1,3}}(?:{NUMERIC_SPACE}+\d{{3}})+|\d+)(?:[,.]\d+)?"
)
# Date-like strings are literal tokens, not arithmetic or validated dates.
# Put them before numbers/ranges so ISO dates keep their own punctuation.
DATE_LITERAL = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})(?:[^\W\d_][^\W_]*)?(?![^\W_])"
CRITICAL_TOKEN = re.compile(
    rf"(?P<date>{DATE_LITERAL})"
    rf"|(?P<number>{SIGNED_NUMBER}(?:{NUMERIC_SPACE}*[/:×–—-]{NUMERIC_SPACE}*{SIGNED_NUMBER})*"
    rf"(?:{NUMERIC_SPACE}*%)?(?:[^\W\d_][^\W_]*)?(?![^\W_]))"
    r"|(?P<word>[^\W_]+)|(?P<boundary>[.!?…])"
)


@dataclass(frozen=True)
class Cue:
    start: int
    end: int
    label: str | None
    words: tuple[str, ...]
    critical_words: tuple[str | None, ...]


def words(text):
    return tuple(TOKEN.findall(unicodedata.normalize("NFC", text).casefold()))


def critical_words(text):
    result = []
    for match in CRITICAL_TOKEN.finditer(unicodedata.normalize("NFC", text).casefold()):
        if match.lastgroup == "boundary":
            result.append(None)
        elif match.lastgroup == "number":
            token = re.sub(rf"{NUMERIC_SPACE}+", " ", match.group())
            # A dash between numeric endpoints is a range separator, whereas
            # a leading dash (also after another separator) is a sign.
            token = re.sub(r"(?<=\d) *[-–—] *(?=[+−–—-]? *\d)", "–", token)
            token = re.sub(r" *([/:×]) *", r"\1", token)
            token = re.sub(r"(^|[/:×–])([+−–—-]) *",
                           lambda m: m[1] + ("+" if m[2] == "+" else "-"), token)
            token = token.replace(" %", "%")
            result.append(token)
        else:
            result.append(match.group())
    return tuple(result)


def phrase_words(text):
    tokens = critical_words(text)
    start, end = 0, len(tokens)
    while start < end and tokens[start] is None:
        start += 1
    while end > start and tokens[end - 1] is None:
        end -= 1
    return tokens[start:end]


def read_text(raw):
    return raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")


def parse_srt(raw, known_labels=()):
    text = read_text(raw).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    cues = []
    for block in re.split(r"\n[ \t]*\n+", text):
        lines = block.splitlines()
        if len(lines) < 3 or not re.fullmatch(r"[0-9]+", lines[0].strip()):
            raise ValueError("Malformed SRT cue")
        time = TIMELINE.fullmatch(lines[1].strip())
        if not time:
            raise ValueError("Malformed SRT timestamp")
        def millis(parts):
            h, m, s, ms = map(int, parts)
            return ((h * 60 + m) * 60 + s) * 1000 + ms
        start, end = millis(time.groups()[:4]), millis(time.groups()[4:])
        if not start < end or (cues and start < cues[-1].start):
            raise ValueError("Invalid or decreasing SRT interval")
        labels = set()
        speech = []
        for line in lines[2:]:
            line = line.strip()
            prefix, sep, remainder = line.partition(":")
            name = prefix.strip()
            if sep and (name in known_labels or STANDARD_LABEL.fullmatch(name)):
                labels.add(name)
                line = remainder.strip()
            speech.append(line)
        if not labels and len(speech) == 1 and re.fullmatch(r"[^\W_]+:", speech[0]):
            # A bare single-word prefix could be an unrecognised speaker label,
            # not a transcript. Multi-line speech with a colon is preserved.
            raise ValueError("SRT cue has no transcript words after prefix")
        if len(labels) > 1:
            raise ValueError("SRT cue contains different speaker labels")
        body = " ".join(speech)
        tokens = words(body)
        if not tokens:
            raise ValueError("SRT cue has no transcript words")
        cues.append(Cue(start, end, next(iter(labels), None), tokens,
                        critical_words(body)))
    return cues


def distance(a, b):
    """Exact unit Levenshtein distance via bit-parallel DP, over words or chars."""
    if len(a) > len(b):
        a, b = b, a
    if not a:
        return len(b)
    masks = {}
    for i, unit in enumerate(a):
        masks[unit] = masks.get(unit, 0) | (1 << i)
    width = (1 << len(a)) - 1
    high = 1 << (len(a) - 1)
    pv, mv, score = width, 0, len(a)
    for unit in b:
        eq = masks.get(unit, 0)
        xv = eq | mv
        xh = (((eq & pv) + pv) ^ pv) | eq
        ph = mv | ~(xh | pv)
        mh = pv & xh
        score += bool(ph & high) - bool(mh & high)
        ph = ((ph << 1) | 1) & width
        mh = (mh << 1) & width
        pv = (mh | ~(xv | ph)) & width
        mv = ph & xv
    return score


def metric(reference, candidate):
    errors = distance(reference, candidate)
    return {"errors": errors, "reference_units": len(reference),
            "candidate_units": len(candidate), "rate": errors / len(reference)}


def intervals(cues):
    result = []
    for cue in cues:
        if result and cue.start <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], cue.end))
        else:
            result.append((cue.start, cue.end))
    return result


def duration(ranges):
    return sum(b - a for a, b in ranges)


def overlap(left, right):
    i = j = total = 0
    while i < len(left) and j < len(right):
        a, b = left[i]
        c, d = right[j]
        total += max(0, min(b, d) - max(a, c))
        if b <= d:
            i += 1
        else:
            j += 1
    return total


def coverage(reference, candidate):
    ref = intervals(reference)
    cand = intervals(candidate)
    covered = overlap(ref, cand)
    total = duration(ref)
    return {"reference_ms": total, "covered_ms": covered, "missed_ms": total - covered,
            "extra_ms": duration(cand) - covered, "rate": covered / total}


def segments(cues, start, end, *, full_only=False):
    """Join only exactly adjacent, explicitly same-speaker cues in the window."""
    result = []
    previous = None
    for cue in cues:
        if cue.start >= end:
            break
        if cue.end <= start:
            continue
        if full_only and (cue.start < start or cue.end > end):
            previous = None
            continue
        if (previous and previous.end == cue.start and cue.label is not None
                and previous.label == cue.label):
            result[-1] += cue.critical_words
        else:
            result.append(cue.critical_words)
        previous = cue
    return result


def contains(tokens, phrase):
    return any(tokens[i:i + len(phrase)] == phrase
               for i in range(len(tokens) - len(phrase) + 1))


def field_status(cues, field):
    parts = segments(cues, field["start_ms"], field["end_ms"])
    if not parts:
        return "uncovered"
    full = segments(cues, field["start_ms"], field["end_ms"], full_only=True)

    def has_match(parts, kind):
        return any(contains(part, phrase) for part in parts for phrase in field[kind])

    if has_match(full, "forbidden"):
        return "conflict"
    if has_match(parts, "forbidden"):
        return "ambiguous"
    if has_match(full, "expected"):
        return "pass"
    if has_match(parts, "expected"):
        return "ambiguous"
    return "missing"


def parse_fields(value, reference):
    if not isinstance(value, list):
        raise ValueError("Critical fields must be a JSON list")
    result = []
    ids = set()
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError("Each critical field must be an object")
        key = entry.get("id")
        a, b = entry.get("start_ms"), entry.get("end_ms")
        if (not isinstance(key, str) or not key.strip() or key in ids
                or type(a) is not int or type(b) is not int or not 0 <= a < b):
            raise ValueError("Invalid critical field id or time window")
        ids.add(key)
        field = {"id": key, "start_ms": a, "end_ms": b}
        if "category" in entry:
            if not isinstance(entry["category"], str):
                raise ValueError("Invalid critical field category")
            field["category"] = entry["category"]
        for label in ("expected", "forbidden"):
            values = entry.get(label, [] if label == "forbidden" else None)
            if (not isinstance(values, list) or (label == "expected" and not values)
                    or any(not isinstance(v, str) or not phrase_words(v) for v in values)):
                raise ValueError(f"Invalid {label} phrases for {key}")
            field[label] = [phrase_words(v) for v in values]
        if field_status(reference, field) != "pass":
            raise ValueError(f"Reference does not pass critical field {key}")
        result.append(field)
    return result


def critical(cues, fields):
    if fields is None:
        return None
    results = [{"id": f["id"], "start_ms": f["start_ms"], "end_ms": f["end_ms"],
                **({"category": f["category"]} if "category" in f else {}),
                "status": field_status(cues, f)} for f in fields]
    counts = Counter(r["status"] for r in results)
    return {"total": len(results), "passed": counts["pass"], "missing": counts["missing"],
            "conflict": counts["conflict"], "uncovered": counts["uncovered"],
            "ambiguous": counts["ambiguous"],
            "results": results}


def speaker_score(reference, candidate, mapping):
    if mapping is None:
        return None
    # Sweep interval endpoints; overlapping identical labels are counted once.
    events = defaultdict(list)
    for side, cues in enumerate((reference, candidate)):
        for cue in cues:
            events[cue.start].append((side, cue.label, 1))
            events[cue.end].append((side, cue.label, -1))
    active = [Counter(), Counter()]
    output = dict.fromkeys(("reference_ms", "correct_ms", "wrong_ms", "missing_ms",
                            "unmapped_ms", "ambiguous_ms", "excluded_reference_ms"), 0)
    previous = None
    for t, changes in sorted(events.items()):
        r, c = active
        if previous is not None and r:
            dt = t - previous
            if len(r) != 1 or None in r:
                output["excluded_reference_ms"] += dt
            else:
                output["reference_ms"] += dt
                if not c:
                    bucket = "missing_ms"
                elif len(c) != 1:
                    bucket = "ambiguous_ms"
                elif next(iter(c)) not in mapping:
                    bucket = "unmapped_ms"
                elif mapping[next(iter(c))] == next(iter(r)):
                    bucket = "correct_ms"
                else:
                    bucket = "wrong_ms"
                output[bucket] += dt
        for side, label, delta in changes:
            active[side][label] += delta
            if active[side][label] == 0:
                del active[side][label]
        previous = t
    output["rate"] = (output["correct_ms"] / output["reference_ms"]
                      if output["reference_ms"] else None)
    return output


def parse_maps(value, names):
    if not isinstance(value, dict) or set(value) - names:
        raise ValueError("Speaker map must be an object keyed by candidate name")
    for mapping in value.values():
        if not isinstance(mapping, dict) or any(
                not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
                for k, v in mapping.items()):
            raise ValueError("Invalid speaker map")
    return value


def json_input(raw):
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError(f"Duplicate JSON key: {k}")
            result[k] = v
        return result
    return json.loads(read_text(raw), object_pairs_hook=unique)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def all_words(cues):
    return tuple(word for cue in cues for word in cue.words)


def output_safe(output, inputs):
    if output is None:
        return
    resolved = output.resolve()
    for source in inputs:
        if resolved == source.resolve() or (output.exists() and source.samefile(output)):
            raise ValueError("Output must not overwrite an input file")


def run(args):
    candidates = {}
    for spec in args.candidate:
        name, sep, path = spec.partition("=")
        if not sep or not name.strip() or not path or name in candidates:
            raise ValueError("Expected distinct candidates in name=path form")
        candidates[name] = Path(path)
    sources = [args.reference, *candidates.values()]
    sources.extend(p for p in (args.critical_fields, args.speaker_map) if p is not None)
    output_safe(args.out, sources)
    fields_raw = args.critical_fields.read_bytes() if args.critical_fields is not None else None
    maps_raw = args.speaker_map.read_bytes() if args.speaker_map is not None else None
    maps = parse_maps(json_input(maps_raw), set(candidates)) if maps_raw is not None else {}
    reference_labels = {label for mapping in maps.values() for label in mapping.values()}
    reference_raw = args.reference.read_bytes()
    reference = parse_srt(reference_raw, reference_labels)
    ref_words = all_words(reference)
    if not ref_words:
        raise ValueError("Reference must contain transcript words")
    ref_chars = "".join(ref_words)
    fields = parse_fields(json_input(fields_raw), reference) if fields_raw is not None else None
    report = {"schema_version": 1, "reference_sha256": sha(reference_raw),
              "critical_fields_sha256": sha(fields_raw) if fields_raw is not None else None,
              "speaker_map_sha256": sha(maps_raw) if maps_raw is not None else None,
              "normalization": "Unicode NFC + casefold; alphanumeric words; CER excludes spaces and punctuation",
              "candidates": {}}
    for name, path in candidates.items():
        raw = path.read_bytes()
        cues = parse_srt(raw, maps.get(name, {}))
        cand_words = all_words(cues)
        report["candidates"][name] = {
            "sha256": sha(raw), "wer": metric(ref_words, cand_words),
            "cer": metric(ref_chars, "".join(cand_words)), "coverage": coverage(reference, cues),
            "critical_fields": critical(cues, fields), "speakers": speaker_score(reference, cues, maps.get(name))}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--candidate", action="append", required=True, metavar="NAME=PATH")
    parser.add_argument("--critical-fields", type=Path)
    parser.add_argument("--speaker-map", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        report = run(args)
        result = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        if args.out:
            with args.out.open("xb") as output:
                output.write(result.encode("utf-8"))
        else:
            sys.stdout.write(result)
    except (OSError, ValueError, UnicodeError) as error:
        parser.exit(2, f"error: {error}\n")


if __name__ == "__main__":
    main()
