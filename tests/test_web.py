import io
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from validator.review import Decision, Finding, Requirement, Review, Span
from validator.web import create_app


class WebReview(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.storage = Path(workspace.name)
        self.client = create_app(self.storage).test_client()
        self.headers = {"X-Review-Request": "1"}

    def wait(self, key):
        for _ in range(100):
            response = self.client.get(f"/api/reviews/{key}")
            result = response.get_json()
            if result["state"] in {"ready", "failed"}:
                return result
            time.sleep(0.01)
        self.fail("Review job did not finish")

    def test_upload_clarify_download_and_restore(self):
        span = Span(start=2, end=2)

        def fake_audit(document, model, version):
            return Review(
                digest=document.digest, model="test-model", agent_version=version,
                requirements=[Requirement(id="R-001", source_id="", span=span, summary="Показать уведомление")],
                findings=[Finding(
                    id="Q-001", scope="item", criterion="verifiability", severity="major",
                    requirement_ids=["R-001"], evidence=[span], problem="Срок не определён",
                    impact="Нельзя измерить задержку", question="Какой срок допустим?",
                )],
            )

        def fake_clarify(_, review, updates, model):
            finding = review.findings[0]
            finding.answers = [updates[finding.id]]
            finding.decision = Decision(
                sufficient=True, rationale="Срок определён",
                proposed_change="Уведомлять в течение минуты",
                acceptance_case="Регистрируется задержка до 60 секунд", follow_up_question="",
            )

        with patch("validator.web.Gemini"), patch("validator.web.audit", side_effect=fake_audit), patch(
            "validator.web.clarify", side_effect=fake_clarify,
        ):
            upload = self.client.post(
                "/api/reviews", headers=self.headers,
                data={"document": (io.BytesIO("# Уведомления\nПоказать уведомление.\n".encode()), "ТЗ.md")},
            )
            self.assertEqual(202, upload.status_code)
            key = upload.get_json()["id"]
            review = self.wait(key)
            self.assertEqual("ТЗ.md", review["filename"])
            self.assertEqual("Показать уведомление.", review["findings"][0]["evidence"][0]["quote"])
            self.assertEqual(202, self.client.post(
                f"/api/reviews/{key}/answers", headers=self.headers,
                json={"question_id": "Q-001", "answer": "Не больше минуты"},
            ).status_code)
            self.assertTrue(self.wait(key)["findings"][0]["clarified"])

        reopened = create_app(self.storage).test_client()
        self.assertTrue(reopened.get(f"/api/reviews/{key}").get_json()["findings"][0]["clarified"])
        with reopened.get(f"/api/reviews/{key}/report") as download:
            self.assertIn("attachment", download.headers["Content-Disposition"])
            self.assertIn("Регистрируется задержка до 60 секунд", download.get_data(as_text=True))

    def test_upload_validation_and_local_write_header(self):
        self.assertEqual(403, self.client.post("/api/reviews").status_code)
        response = self.client.post(
            "/api/reviews", headers=self.headers,
            data={"document": (io.BytesIO(b"external"), "invalid.html")},
        )
        self.assertEqual(400, response.status_code)
        self.assertIn("Markdown", response.get_json()["error"])
