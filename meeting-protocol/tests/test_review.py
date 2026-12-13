from pathlib import Path
import tempfile
import shutil
import sys
import unittest
from copy import deepcopy

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import project_flow as flow
import review
from mp_io import put, load, META, INPUT, TEXT, ITEMS, REVIEWS, DECISIONS, digest, sha256


def new_case(root, text="Проверить комплектность завтра.\n\nБез согласования не начинать."):
    if not (root / flow.ph.CURRENT_NAME).exists() and not (root / "План.xlsx").exists():
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", root / "План.xlsx")
    path = root / "Входящие/Текст.txt"
    put(path, text)
    action = flow.start(root, sources=["Входящие/Текст.txt"])
    return flow.meeting_path(root, action["case_id"])


def basic_inputs(case):
    info = load(case / "manifest.json")
    rows = load(case / TEXT / "merged-transcript.json")
    e = [[1, rows[0]["text"].strip()]]
    blind = {"source_sha256": info["source_sha256"], "agent": "B", "blind": True,
             "items": [{"id": "N1", "title": "Проверка", "evidence": e}]}
    draft = {"agent": "author", "summary": "Проверка при согласовании.", "workbook_sha256": info["workbook_sha256"],
             "source_sha256": info["source_sha256"],
             "items": [{"id": "T1", "title": "Проверить комплектность", "kind": "поручение",
                        "owner": None, "owner_basis": "Не назван", "due_raw": "завтра",
                        "state": None, "conditions": ["После согласования"], "evidence": e}],
             "coverage": [{"first": 1, "last": 1, "items": ["T1"]}],
             "context": [], "exceptions": [], "constraints": [],
             "operations": [{"op": "ADD", "items": ["T1"], "reason": "Уникальный результат",
                             "values": {"C": "Не установлен", "D": "Проверить комплектность", "I": "-",
                                        "J": "Срок: завтра.\nУсловия: после согласования."}}]}
    if len(rows) == 2:
        draft["constraints"].append({"id": "L1", "kind": "запрет", "linked_items": ["T1"],
                                     "text": rows[1]["text"], "evidence": [[2, rows[1]["text"].strip()]]})
        draft["coverage"].append({"first": 2, "last": 2, "items": ["L1"]})
    return blind, draft


def submit(root, case, blind, draft, *, findings=None):
    review.independent(root, case, blind)
    result = review.prepare(root, case, draft)
    ids = [x["id"] for x in draft["items"]]
    docs = {
        "completeness": {"agent": "B", "independent_sha256": digest(blind),
                         "matches": {item["id"]: ids for item in blind["items"]},
                         "checked": list(range(1, result["paragraphs"] + 1))},
        "grounding": {"agent": "G", "checked": ids},
        "matching": {"agent": "M", "checked": ids, "rows": [op["row"] for op in draft["operations"] if "row" in op],
                     "book_sha256": draft["workbook_sha256"], "chronology": "Сверены даты книги и речи"},
    }
    for role, doc in docs.items():
        doc.update(version=result["version"], findings=(findings or []) if role == "grounding" else [],
                   conclusion="Синтетическая проверка контракта")
        review.report(root, case, role, doc)
    return {"version": result["version"], "adjudication": []}


def decide_basic(root, case, change=None):
    blind, draft = basic_inputs(case)
    if change:
        change(draft)
    judgement = submit(root, case, blind, draft)
    return review.decide(root, case, judgement)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.case = new_case(self.root)
        self.blind, self.draft = basic_inputs(self.case)

    def test_requires_independent_first_and_source_quotes(self):
        self.assertRaises(ValueError, review.prepare, self.root, self.case, self.draft)
        review.independent(self.root, self.case, self.blind)
        for key in ("missing", "quote", "result", "constraint", "hash"):
            bad = deepcopy(self.draft)
            if key == "missing":
                bad["coverage"].pop()
            elif key == "quote":
                bad["items"][0]["evidence"][0][1] = "Приступить сейчас"
            elif key == "result":
                bad["operations"] = []
            elif key == "constraint":
                bad["constraints"][0]["linked_items"] = ["unknown"]
            else:
                bad["source_sha256"] = "0"*64
            with self.subTest(key=key):
                self.assertRaises(ValueError, review.prepare, self.root, self.case, bad)
        review.prepare(self.root, self.case, self.draft)
        self.assertRaises(ValueError, review.independent, self.root, self.case, self.blind)

    def test_three_distinct_checks_targeted_recheck_and_seal(self):
        finding = {"id": "G1", "item_ids": ["T1"], "finding": "Не уточнено условие", "proposal": "Уточнить",
                   "evidence": [[2, "Без согласования не начинать."]]}
        end = submit(self.root, self.case, self.blind, self.draft, findings=[finding])
        self.assertRaises(ValueError, review.decide, self.root, self.case, end)
        end["adjudication"].append({"finding_id": "G1", "decision": "ACCEPT", "affected_items": ["T1"],
                                    "reason": "Сохранён явный запрет"})
        end["corrected"] = deepcopy(self.draft)
        end["corrected"]["operations"][0]["values"]["J"] = "Срок: завтра.\nУсловия: без согласования не начинать."
        self.assertRaises(ValueError, review.decide, self.root, self.case, end)
        end["recheck"] = {"T1": "Отрицание сохранено дословно."}
        result = review.decide(self.root, self.case, end)
        self.assertEqual({"APPLIED": 1}, result["outcomes"])
        plan = review.verified_plan(self.root, self.case)
        self.assertEqual("1", plan["protocol_contract"])
        self.assertEqual(2, len(plan["operations"][0]["evidence"]))
        self.assertEqual("Дата не установлена", plan["operations"][0]["values"]["K"])
        self.assertFalse(load(self.case / REVIEWS / "review-audio.json")["audio"])
        put(self.case / ITEMS / "items.json", [])
        self.assertRaises(ValueError, review.verified_plan, self.root, self.case)

    def test_incomplete_or_same_agent_blocked(self):
        review.independent(self.root, self.case, self.blind)
        result = review.prepare(self.root, self.case, self.draft)
        doc = {"version": result["version"], "checked": ["T1"], "agent": "author",
               "conclusion": "Проверено", "findings": []}
        self.assertRaises(ValueError, review.report, self.root, self.case, "grounding", doc)
        doc.update(agent="G")
        review.report(self.root, self.case, "grounding", doc)
        doc.update(rows=[], book_sha256=self.draft["workbook_sha256"], chronology="Проверены даты")
        self.assertRaises(ValueError, review.report, self.root, self.case, "matching", doc)
        self.assertRaises(ValueError, review.decide, self.root, self.case,
                          {"version": result["version"], "adjudication": []})

    def test_unresolved_cannot_be_applied_and_exception_requires_reason(self):
        put(self.case / TEXT / "unresolved.json", [{"paragraph": 1}])
        review.independent(self.root, self.case, self.blind)
        self.assertRaises(ValueError, review.prepare, self.root, self.case, self.draft)
        self.draft["operations"] = []
        self.draft["exceptions"] = [{"id": "T1", "reason": "Неясное поручение"}]
        self.assertRaises(ValueError, review.prepare, self.root, self.case, self.draft)
        self.draft["exceptions"][0].update(risk="Ложное назначение", recommendation="Запросить основание")
        review.prepare(self.root, self.case, self.draft)
