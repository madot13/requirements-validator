import unittest
from pathlib import Path
from unittest.mock import Mock

from validator.report import render
from validator.review import Check, Decision, Extraction, ProposedFinding, SetCheck, Span, audit, clarify
from validator.source import read_document

FIXTURES = Path(__file__).parent / "fixtures"


class SyntheticDocuments(unittest.TestCase):
    def run_case(self, filename, expected):
        document = read_document(FIXTURES / filename)
        rule = Span(start=5, end=5)
        deadline = Span(start=6, end=6)
        acceptance = Span(start=12, end=12)
        requirements = [
            {"source_id": "Ф-1", "span": rule, "summary": "Бронь до 90 минут"},
            {"source_id": "Ф-2", "span": deadline, "summary": "Письмо для принятой брони"},
            {"source_id": "" if expected else "П-1", "span": acceptance, "summary": "Результат бронирования"},
        ]
        if not expected:
            requirements.extend([
                {"source_id": "П-2", "span": Span(start=13, end=13), "summary": "Бронь на 120 минут отклонена"},
                {"source_id": "П-3", "span": Span(start=14, end=14), "summary": "Занятую переговорную нельзя бронировать"},
            ])
        extraction = Extraction(requirements=requirements)
        individual = Check(
            checked_ids=[f"R-{i:03}" for i in range(1, len(requirements) + 1)], findings=[],
        )
        acceptance_check = SetCheck(evaluated_scenarios=["Разобрана приёмка бронирования."], findings=[])
        if expected:
            individual.findings.append(ProposedFinding(
                criterion="verifiability", severity="major", requirement_ids=["R-002"],
                evidence=[deadline], problem="Срок отправки письма не задан.",
                impact="Тестировщик не может проверить скорость.", question="За сколько секунд отправлять письмо?",
            ))
            acceptance_check.findings.append(ProposedFinding(
                criterion="consistency", severity="major", requirement_ids=["R-001", "R-003"],
                evidence=[rule, acceptance], problem="Ожидается подтверждение брони дольше 90 минут.",
                impact="Для 120 минут указаны разные результаты.", question="Можно ли забронировать комнату на 120 минут?",
            ))
            acceptance_check.findings.append(individual.findings[0].model_copy(update={
                "problem": "В требовании использована неизмеримая скорость.",
            }))
        clean = SetCheck(evaluated_scenarios=["Сопоставлены правила и примеры."], findings=[])
        model = Mock(name="model")
        model.name = "test-model"
        model.ask.side_effect = [extraction, individual, clean, acceptance_check, clean]
        result = audit(document, model, "test-version")
        return result, render(document, result)

    def test_conflicting_acceptance_and_vague_deadline(self):
        review, report = self.run_case("booking_conflict.md", expected=True)
        blocker, deadline = review.findings
        self.assertEqual(("consistency", "blocker"), (blocker.criterion, blocker.severity))
        self.assertEqual(("verifiability", "item"), (deadline.criterion, deadline.scope))
        self.assertEqual([5, 12], [span.start for span in blocker.evidence])
        self.assertIn("на 120 минут", report)
        self.assertIn("За сколько секунд отправлять письмо?", report)

    def test_consistent_control_has_no_findings(self):
        review, report = self.run_case("booking_clean.md", expected=False)
        self.assertEqual(5, len(review.requirements))
        self.assertEqual([], review.findings)
        self.assertIn("Открытых вопросов нет.", report)

    def test_new_answer_rechecks_linked_findings_and_preserves_unrelated_decisions(self):
        review, _ = self.run_case("booking_conflict.md", expected=True)
        changed, unrelated = review.findings
        linked = changed.model_copy(update={"id": "Q-003", "requirement_ids": ["R-003"]}, deep=True)
        review.findings.append(linked)
        confirmed = Decision(
            sufficient=True, rationale="Ответ достаточен.", proposed_change="Уточнить правило.",
            acceptance_case="Проверить действие.", follow_up_question="Лишний вопрос?",
        )
        for item in (unrelated, linked):
            item.answers = ["Решение уже согласовано."]
            item.decision = confirmed.model_copy()
        followup = Decision(
            sufficient=False, rationale="Нужен ответ о лимите.", proposed_change="Преждевременная правка.",
            acceptance_case="Преждевременный тест.", follow_up_question="Какой лимит принять?",
        )
        model = Mock(name="model")
        model.ask.side_effect = [confirmed.model_copy(), followup]
        doc = read_document(FIXTURES / "booking_conflict.md")

        clarify(doc, review, {changed.id: "Лимит 90 минут."}, model)

        call_ids = [call.args[1]["finding"]["id"] for call in model.ask.call_args_list]
        self.assertEqual([changed.id, linked.id], call_ids)
        self.assertEqual(confirmed, unrelated.decision)
        self.assertTrue(changed.clarified)
        self.assertEqual("", changed.decision.follow_up_question)
        self.assertFalse(linked.clarified)
        self.assertEqual("Какой лимит принять?", linked.current_question)
        self.assertEqual("", linked.decision.proposed_change)
        self.assertEqual("", linked.decision.acceptance_case)


if __name__ == "__main__":
    unittest.main()
