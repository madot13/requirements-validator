import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from scripts.benchmark import GroupedGemini, score, specification
from scripts.benchmark_cases import CASES
from validator.review import Check, Finding, Review, Span
from validator.source import Document, Line


def document(case):
    return Document(
        case.title, "test.md", "test", [
            Line(f"строка {index}", line)
            for index, line in enumerate(specification(case).splitlines(), 1)
        ], [],
    )


class BenchmarkTest(unittest.TestCase):
    def test_contains_50_unique_documents_with_valid_anchors(self):
        self.assertEqual(50, len(CASES))
        self.assertEqual(50, len({case.title for case in CASES}))
        self.assertEqual(35, sum(bool(case.criteria) for case in CASES))
        for case in CASES:
            an_empty_review = Review(
                digest="test", model="test", agent_version="test", requirements=[], findings=[],
            )
            expected = "miss" if case.criteria else "control_pass"
            self.assertEqual(expected, score(case, document(case), an_empty_review)["outcome"])

    def test_mismatch_requires_both_citations(self):
        case = CASES[0]
        source = document(case)
        finding = Finding(
            id="Q-001", scope="set", criterion="consistency", severity="blocker",
            requirement_ids=["R-001"], evidence=[Span(start=5, end=5)],
            problem="Противоречивый срок", impact="Неоднозначная приёмка",
            question="Принимать ли отчёт через 11 дней?",
        )
        review = Review(digest="test", model="test", agent_version="test", requirements=[], findings=[finding])
        self.assertEqual("miss", score(case, source, review)["outcome"])
        finding.evidence.append(Span(start=12, end=12))
        self.assertEqual("hit", score(case, source, review)["outcome"])

    def test_grouped_requests_keep_results_separate(self):
        def answer(instruction, data, schema, thinking_level):
            return schema.model_validate({"results": [
                {"job": job["job"], "result": {"checked_ids": [job["data"]["id"]], "findings": []}}
                for job in reversed(data["jobs"])
            ]})

        gemini = GroupedGemini("test-key", "test-model", 12, 2)
        with patch("scripts.benchmark.Gemini.ask", side_effect=answer) as api:
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = [
                    pool.submit(gemini.ask, "Проверь требования.", {"id": name}, Check)
                    for name in ("R-001", "R-002")
                ]
                self.assertEqual([["R-001"], ["R-002"]], [f.result().checked_ids for f in replies])
        api.assert_called_once()
