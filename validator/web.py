import argparse
import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import uuid4

from dotenv import load_dotenv
from flask import Flask, abort, jsonify, request, send_file
from pydantic import BaseModel, Field, ValidationError

from .__main__ import DEFAULT_MODEL, PROJECT, agent_version, atomic_write, load_review, save
from .llm import Gemini
from .report import CRITERIA, SEVERITY, status
from .review import audit, clarify, validate_answers
from .source import FORMAT_LABEL, FORMATS, read_document

FILE_LIMIT = 12 * 1024 * 1024
STATIC = Path(__file__).parent / "static"


class Answer(BaseModel):
    question_id: str = Field(pattern=r"^Q-\d+$", max_length=24)
    answer: str = Field(min_length=1, max_length=4000)


def create_app(storage: Path = PROJECT / "output" / "web") -> Flask:
    load_dotenv(PROJECT / ".env")
    app = Flask(__name__, static_folder=str(STATIC), static_url_path="/assets")
    app.config.update(
        MAX_CONTENT_LENGTH=FILE_LIMIT + 128 * 1024,
        TRUSTED_HOSTS=["127.0.0.1", "localhost"],
    )
    pool = ThreadPoolExecutor(max_workers=2)
    active = {}
    guard = Lock()
    example_source = PROJECT / "output" / "requirements.md"
    example_report = PROJECT / "output" / "final-audit.md"
    example_state = PROJECT / "output" / "final-audit.review.json"

    def error(message: str, code: int):
        return jsonify(error=message), code

    @app.before_request
    def verify_local_write():
        if request.method == "POST" and request.headers.get("X-Review-Request") != "1":
            return error("Откройте интерфейс валидатора, чтобы выполнить запрос.", 403)

    @app.after_request
    def response_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; frame-ancestors 'self'; base-uri 'none'"
        )
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(413)
    def too_large(_):
        return error("Размер файла должен быть не больше 12 МБ.", 413)

    def init_session(filename: str):
        key = uuid4().hex
        folder = storage / key
        folder.mkdir(parents=True)
        atomic_write(folder / "meta.json", json.dumps({"filename": filename}, ensure_ascii=False))
        return key, folder

    def session_paths(key: str):
        if len(key) != 32 or any(character not in "0123456789abcdef" for character in key):
            abort(404)
        folder = storage / key
        metadata = folder / "meta.json"
        if not metadata.is_file():
            abort(404)
        filename = json.loads(metadata.read_text(encoding="utf-8"))["filename"]
        return folder, filename, folder / ("document" + Path(filename).suffix.lower())

    def session_document(path: Path, original_name: str):
        document = read_document(path)
        title = Path(original_name).stem if document.title == path.stem else document.title
        return replace(document, title=title, filename=original_name)

    def report_paths(folder: Path):
        return folder / "report.md", folder / "review.json"

    def job_error(folder):
        message_file = folder / "error.txt"
        return message_file.read_text(encoding="utf-8") if message_file.is_file() else None

    def public_review(key, document, review, warning=None):
        records = []
        for finding in review.findings:
            public = finding.model_dump()
            public.update(
                criterion_label=CRITERIA[finding.criterion],
                severity_label=SEVERITY[finding.severity],
                clarified=finding.clarified,
                status_label=status(finding),
                current_question=finding.current_question,
                evidence=[
                    {**span.model_dump(), "location": location, "quote": quote}
                    for span in finding.evidence
                    for location, quote in [document.quote(span.start, span.end)]
                ],
            )
            records.append(public)
        return jsonify(
            id=key, state="ready", title=document.title, filename=document.filename,
            model=review.model, agent_version=review.agent_version, findings=records,
            warnings=[warning] if warning else [],
            requirements=[item.model_dump() for item in review.requirements],
            lines=[
                {"number": i, "text": line.text, "location": line.coordinate}
                for i, line in enumerate(document.lines, 1)
            ],
            unverified_findings=review.unverified_findings, blank_pages=document.blank_pages,
        )

    def example():
        if not example_source.is_file() or not example_state.is_file():
            abort(404)
        document = read_document(example_source)
        return document, load_review(example_state, document)

    def launch(key, folder, mode, operation):
        def run():
            try:
                operation()
            except (ValueError, OSError) as exc:
                atomic_write(folder / "error.txt", str(exc))
            except Exception:
                app.logger.exception("Review job failed")
                atomic_write(folder / "error.txt", "Сбой проверки. Повторите попытку.")
            finally:
                with guard:
                    active.pop(key, None)

        with guard:
            if key in active:
                return False
            (folder / "error.txt").unlink(missing_ok=True)
            active[key] = mode
            pool.submit(run)
        return True

    def model_client(name=None):
        return Gemini(
            os.getenv("GEMINI_API_KEY", "").strip(),
            name or os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_MODEL,
        )

    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.get("/api/example")
    def example_review():
        document, review = example()
        return public_review("example", document, review)

    @app.get("/api/reviews/<key>")
    def review_state(key):
        folder, filename, source = session_paths(key)
        with guard:
            running = active.get(key)
        if running:
            return jsonify(id=key, state=running, filename=filename)
        _, state_path = report_paths(folder)
        warning = job_error(folder)
        if not state_path.is_file():
            return jsonify(
                id=key, state="failed", filename=filename,
                error=warning or "Прогон прерван. Загрузите документ ещё раз.",
            )
        document = session_document(source, filename)
        return public_review(key, document, load_review(state_path, document), warning)

    @app.post("/api/reviews")
    def start_review():
        attachment = request.files.get("document")
        if not attachment or not attachment.filename:
            return error("Выберите документ для проверки.", 400)
        filename = Path(attachment.filename.replace("\\", "/")).name
        suffix = Path(filename).suffix.lower()
        if suffix not in FORMATS:
            return error(f"Выберите один из поддерживаемых форматов — {FORMAT_LABEL}.", 400)
        content = attachment.read(FILE_LIMIT + 1)
        if not content or len(content) > FILE_LIMIT:
            return error("Загрузите непустой файл размером до 12 МБ.", 400)
        try:
            model = model_client()
        except ValueError as exc:
            return error(str(exc), 503)
        key, folder = init_session(filename)
        source = folder / ("document" + suffix)
        source.write_bytes(content)

        def perform():
            document = session_document(source, filename)
            review = audit(document, model, agent_version())
            save(document, review, *report_paths(folder))

        launch(key, folder, "auditing", perform)
        return jsonify(id=key, state="auditing", filename=filename), 202

    @app.post("/api/reviews/<key>/answers")
    def submit_answer(key):
        try:
            payload = Answer.model_validate(request.get_json(silent=True))
        except ValidationError:
            return error("Введите ответ длиной до 4000 символов.", 400)
        updates = {payload.question_id: payload.answer}
        try:
            if key == "example":
                document, review = example()
            else:
                folder, filename, source = session_paths(key)
                _, state = report_paths(folder)
                if not state.is_file():
                    return error("Дождитесь завершения первого прогона.", 409)
                document = session_document(source, filename)
                review = load_review(state, document)
            validate_answers(review, updates)
            model = model_client(review.model)
        except (ValueError, OSError) as exc:
            return error(str(exc), 400)
        if key == "example":
            key, folder = init_session(document.filename)
            shutil.copyfile(example_source, folder / "document.md")
            save(document, review, *report_paths(folder))
        _, state = report_paths(folder)

        def perform():
            current = load_review(state, document)
            clarify(document, current, updates, model)
            save(document, current, *report_paths(folder))

        if not launch(key, folder, "clarifying", perform):
            return error("Дождитесь ответа на предыдущее уточнение.", 409)
        return jsonify(id=key, state="clarifying"), 202

    @app.get("/api/reviews/<key>/report")
    def download_report(key):
        if key == "example":
            path = example_report
        else:
            folder, _, _ = session_paths(key)
            path, _ = report_paths(folder)
        if not path.is_file():
            abort(404)
        return send_file(path.resolve(), mimetype="text/markdown", as_attachment=True, download_name="review.md")

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Веб-интерфейс валидатора")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    create_app().run(host="127.0.0.1", port=args.port, threaded=True)


if __name__ == "__main__":
    main()
