import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from socket import timeout as SocketTimeout
from tempfile import TemporaryDirectory
from unittest.mock import patch

from validator.__main__ import main
from validator.review import review_sections, source_identifier
from validator.source import read_document

SOURCE = "# Push\n\nФ-3. Один push на карту в месяц.\nФ-4. При новом пороге снова отправить push.\n"
EXTRACTION = {"requirements": [
    {"source_id": "Ф-3", "span": {"start": 3, "end": 3}, "summary": "Один push в месяц"},
    {"source_id": "Ф-4", "span": {"start": 4, "end": 4}, "summary": "Push при новом пороге"},
]}
INDIVIDUAL = {"checked_ids": ["R-001", "R-002"], "findings": []}
EMPTY_SET = {"evaluated_scenarios": ["Проверено повторное достижение порога."], "findings": []}
SET = {**EMPTY_SET, "findings": [{
    "criterion": "consistency", "severity": "blocker", "requirement_ids": ["R-001", "R-002"],
    "evidence": [{"start": 3, "end": 3}, {"start": 4, "end": 4}],
    "problem": "Смена порога после первого push даёт два ожидаемых результата.",
    "impact": "Тестировщик не сможет выбрать ожидаемое поведение.",
    "question": "Разрешён ли второй push после смены порога?",
}]}
INCOMPLETE = {
    "sufficient": False, "rationale": "Из ответа неясен предел на карту.",
    "proposed_change": "", "acceptance_case": "",
    "follow_up_question": "Какой предел действует на одну карту?",
}
SUFFICIENT = {
    "sufficient": True, "rationale": "Ответ определяет единый месячный предел.",
    "proposed_change": "В Ф-4 запретить повторный push за тот же месяц.",
    "acceptance_case": "Клиент уже получил push, поднял порог и достиг его. Второй push отсутствует.",
    "follow_up_question": "",
}


def wire(payload):
    return io.BytesIO(json.dumps({"candidates": [{
        "content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]},
        "finishReason": "STOP",
    }]}).encode())


class ClarificationFlow(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.source = self.root / "source.md"
        self.source.write_text(SOURCE, encoding="utf-8")
        self.report = self.root / "report.md"
        self.state = self.root / "report.review.json"
        self.answer_file = self.root / "answers.json"
        self.env = patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GEMINI_MODEL": "test-model"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_cli(self, *args):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as stderr:
            code = main([str(self.source), str(self.report), *args])
        return code, stderr.getvalue()

    def first_run(self):
        responses = map(wire, [EXTRACTION, INDIVIDUAL, SET, EMPTY_SET, EMPTY_SET])
        with patch("validator.llm.urlopen", side_effect=responses) as api:
            result, error = self.run_cli()
        self.assertEqual(0, result, error)
        self.assertEqual(5, api.call_count)
        request = api.call_args.args[0]
        self.assertEqual("test-key", request.get_header("X-goog-api-key"))
        request_json = json.loads(request.data)
        self.assertEqual("application/json", request_json["generationConfig"]["responseMimeType"])
        self.assertIn("responseJsonSchema", request_json["generationConfig"])
        self.assertIn(
            "Проверь полноту и согласованность интеграции",
            request_json["systemInstruction"]["parts"][0]["text"],
        )
        acceptance_check = json.loads(api.call_args_list[3].args[0].data)
        self.assertIn(
            "выбрать результат именно для спорного примера приёмки",
            acceptance_check["systemInstruction"]["parts"][0]["text"],
        )
        report = self.report.read_text(encoding="utf-8")
        self.assertIn("строка 3", report)
        self.assertIn("строка 4", report)
        self.assertIn("Q-001", report)

    def test_incomplete_answer_followed_by_confirmation(self):
        self.first_run()
        self.answer_file.write_text('{"Q-001": "Зависит от карты."}', encoding="utf-8")
        with patch("validator.llm.urlopen", return_value=wire(INCOMPLETE)):
            result, error = self.run_cli("--resume", str(self.state), "--answers", str(self.answer_file))
        self.assertEqual(0, result, error)
        self.assertIn(INCOMPLETE["follow_up_question"], self.report.read_text(encoding="utf-8"))

        self.answer_file.write_text('{"Q-001": "Один push на карту за месяц."}', encoding="utf-8")
        with patch("validator.llm.urlopen", return_value=wire(SUFFICIENT)) as api:
            result, error = self.run_cli("--resume", str(self.state), "--answers", str(self.answer_file))
        self.assertEqual(0, result, error)
        payload = json.loads(json.loads(api.call_args.args[0].data)["contents"][0]["parts"][0]["text"])
        self.assertEqual(["Зависит от карты.", "Один push на карту за месяц."], payload["answers"])
        report = self.report.read_text(encoding="utf-8")
        self.assertIn("Уточнено, требуется правка ТЗ", report)
        self.assertIn(SUFFICIENT["acceptance_case"], report)
        self.assertIn("Открытых вопросов нет.", report)
        self.assertEqual(SOURCE, self.source.read_text(encoding="utf-8"))

    def test_changed_document_blocks_resume(self):
        self.first_run()
        self.source.write_text(SOURCE + "\nИзменение", encoding="utf-8")
        with patch("validator.llm.urlopen") as api:
            result, error = self.run_cli("--resume", str(self.state))
        self.assertEqual(1, result)
        self.assertIn("Исходный файл изменился", error)
        api.assert_not_called()

    def test_answers_in_terminal_during_initial_run(self):
        responses = map(wire, [EXTRACTION, INDIVIDUAL, SET, EMPTY_SET, EMPTY_SET, SUFFICIENT])
        with patch("validator.llm.urlopen", side_effect=responses), patch(
            "builtins.input", return_value="Один push в месяц.",
        ):
            result, error = self.run_cli("--interactive")
        self.assertEqual(0, result, error)
        self.assertIn("Открытых вопросов нет.", self.report.read_text(encoding="utf-8"))

    def test_shorten_questions_retries_bad_format_and_preserves_evidence(self):
        self.first_run()
        short_question = "Посылать второй push после смены порога?"
        responses = map(wire, [
            {"questions": [{"id": "Q-001", "question": "Можно отправить второй push через 5 минут?"}]},
            {"questions": [{"id": "Q-001", "question": short_question}]},
        ])
        with patch("validator.llm.urlopen", side_effect=responses) as api:
            result, error = self.run_cli("--resume", str(self.state), "--shorten-questions")
        self.assertEqual(0, result, error)
        self.assertEqual(2, api.call_count)
        record = json.loads(self.state.read_text())["findings"][0]
        self.assertEqual(short_question, record["question"])
        self.assertEqual(SET["findings"][0]["evidence"], record["evidence"])

    def test_missing_evidence_retries_with_correction(self):
        invalid = json.loads(json.dumps(SET))
        invalid["findings"][0]["evidence"][0] = {"start": 90, "end": 90}
        responses = map(wire, [EXTRACTION, INDIVIDUAL, invalid, SET, EMPTY_SET, EMPTY_SET])
        with patch("validator.llm.urlopen", side_effect=responses) as api:
            result, error = self.run_cli()
        self.assertEqual(0, result, error)
        self.assertEqual(6, api.call_count)
        self.assertIn("вне документа", api.call_args_list[3].args[0].data.decode())

    def test_gemini_read_timeout_is_retried(self):
        responses = [SocketTimeout("read timed out"), *map(
            wire, [EXTRACTION, INDIVIDUAL, SET, EMPTY_SET, EMPTY_SET],
        )]
        with patch("validator.llm.urlopen", side_effect=responses) as api, patch(
            "validator.llm.time.sleep",
        ) as backoff:
            result, error = self.run_cli()
        self.assertEqual(0, result, error)
        self.assertEqual(6, api.call_count)
        backoff.assert_called_once_with(2)

    def test_source_identifier_is_grounded_in_original_text(self):
        self.assertEqual("Ф-3", source_identifier("* **Ф-3.** Отправить push.", "Ф-9"))
        self.assertEqual("REQ_02", source_identifier("| REQ_02 | Сохранить лимит |", ""))
        self.assertEqual("", source_identifier("Лимит записывается после проверки.", "API-02"))

    def test_cross_document_finding_uses_verified_requirement_spans(self):
        set_check = json.loads(json.dumps(SET))
        set_check["findings"][0]["evidence"].pop()
        set_check["findings"][0]["requirement_ids"] = ["Ф-3", "Ф-4"]
        set_check["findings"][0]["severity"] = "major"
        responses = map(wire, [EXTRACTION, INDIVIDUAL, set_check, EMPTY_SET, EMPTY_SET])
        with patch("validator.llm.urlopen", side_effect=responses):
            result, error = self.run_cli()
        self.assertEqual(0, result, error)
        state = json.loads(self.state.read_text())
        self.assertEqual(SET["findings"][0]["evidence"], state["findings"][0]["evidence"])
        self.assertEqual(["R-001", "R-002"], state["findings"][0]["requirement_ids"])
        self.assertEqual("blocker", state["findings"][0]["severity"])

    def test_cross_finding_from_item_check_is_placed_in_set_review(self):
        item_check = {**INDIVIDUAL, "findings": SET["findings"]}
        responses = map(wire, [EXTRACTION, item_check, EMPTY_SET, EMPTY_SET, EMPTY_SET])
        with patch("validator.llm.urlopen", side_effect=responses):
            result, error = self.run_cli()
        self.assertEqual(0, result, error)
        state = json.loads(self.state.read_text())
        self.assertEqual("set", state["findings"][0]["scope"])

    def test_review_sections_preserve_original_line_numbers(self):
        self.source.write_text(
            "# Сервис\n### Функциональные требования\nФ-1. Отправить push.\n"
            "### Критерии приёмки\nПокупка приводит к push.\n### Архитектура\nФон.\n",
            encoding="utf-8",
        )
        business, acceptance = review_sections(read_document(self.source))
        self.assertEqual([(2, 3)], [(span.start, span.end) for span in business])
        self.assertEqual([(4, 5)], [(span.start, span.end) for span in acceptance])

    def test_document_path_cannot_be_overwritten(self):
        self.report = self.source
        with patch("validator.llm.urlopen") as api:
            result, error = self.run_cli()
        self.assertEqual(1, result)
        self.assertIn("должны отличаться", error)
        self.assertEqual(SOURCE, self.source.read_text(encoding="utf-8"))
        api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
