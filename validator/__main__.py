import argparse
import os
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Optional

from dotenv import load_dotenv
from pydantic import StrictStr, TypeAdapter

from .llm import Gemini
from .report import render
from .review import Review, audit, clarify, shorten_questions, validate_answers, validate_findings
from .source import FORMAT_LABEL, Document, read_document

PROJECT = Path(__file__).resolve().parent.parent
DEFAULT_MODEL = "gemini-3.6-flash"
ANSWER_MAP = TypeAdapter(dict[str, StrictStr])


def agent_version() -> str:
    if (PROJECT / ".git").exists():
        try:
            return subprocess.check_output(
                ["git", "-C", str(PROJECT), "rev-parse", "--short", "HEAD"],
                text=True, stderr=subprocess.DEVNULL,
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            pass
    return "0.1.0"


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    ) as handle:
        temp = Path(handle.name)
        try:
            handle.write(content)
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def save(document: Document, review: Review, report_path: Path, state_path: Path) -> None:
    contents = render(document, review)
    atomic_write(state_path, review.model_dump_json(indent=2) + "\n")
    atomic_write(report_path, contents)


def load_review(path: Path, document: Document) -> Review:
    review = Review.model_validate_json(path.read_text(encoding="utf-8"))
    if review.digest != document.digest:
        raise ValueError("Исходный файл изменился. Запустите новый аудит без --resume")
    ids = {item.id for item in review.requirements}
    if len(ids) != len(review.requirements) or len({
        item.id for item in review.findings
    }) != len(review.findings):
        raise ValueError("В сессии есть повторяющиеся идентификаторы")
    for item in review.requirements:
        document.quote(item.span.start, item.span.end)
    validate_findings(document, review.findings, ids)
    return review


def prompt_answers(review: Review) -> dict[str, str]:
    answers = {}
    for finding in review.findings:
        if finding.clarified:
            continue
        print(f"\n{finding.id} · {finding.current_question}")
        print(f"Контекст — {finding.problem}")
        if finding.answers:
            print(f"Предыдущий ответ — {finding.answers[-1]}")
        try:
            answer = input("Ответ (Enter — пропуск, /выход — завершить ввод) > ").strip()
        except EOFError:
            break
        if answer == "/выход":
            break
        if answer:
            answers[finding.id] = answer
    return answers


def check_paths(
    source: Path, report: Path, state: Path, resume: Optional[Path], answers: Optional[Path],
) -> None:
    source = source.resolve()
    report = report.resolve()
    state = state.resolve()
    protected = {source}
    if answers:
        protected.add(answers.resolve())
    if report == state or report in protected or state in protected:
        raise ValueError("Пути документа, отчёта, состояния и ответов должны отличаться")
    if resume and report == resume.resolve():
        raise ValueError("Путь отчёта совпадает с путём исходной сессии")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка требований с уточняющими вопросами")
    parser.add_argument("source", type=Path, help=f"Исходный документ — {FORMAT_LABEL}")
    parser.add_argument("report", type=Path, help="Путь для отчёта Markdown")
    parser.add_argument("--state", type=Path, help="Куда записать состояние в JSON")
    parser.add_argument("--resume", type=Path, help="Возобновить сохранённую сессию")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--interactive", action="store_true", help="Ввести ответы в терминале")
    mode.add_argument("--answers", type=Path, help="JSON с ответами по идентификаторам из сессии")
    mode.add_argument("--shorten-questions", action="store_true", help="Сократить открытые вопросы")
    args = parser.parse_args(argv)
    if args.answers and not args.resume:
        parser.error("--answers требует --resume")
    if args.shorten_questions and not args.resume:
        parser.error("--shorten-questions требует --resume")

    load_dotenv(PROJECT / ".env")
    state_path = args.state or args.report.with_suffix(".review.json")
    try:
        check_paths(args.source, args.report, state_path, args.resume, args.answers)
        document = read_document(args.source)
        key = os.getenv("GEMINI_API_KEY", "").strip()
        if args.resume:
            review = load_review(args.resume, document)
        else:
            model = Gemini(key, os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_MODEL)
            print("Извлекаю требования и проверяю документ…", file=sys.stderr)
            review = audit(document, model, agent_version())
            save(document, review, args.report, state_path)

        if args.shorten_questions:
            count = shorten_questions(review, Gemini(key, review.model), agent_version())
            print(f"Переформулировано вопросов — {count}")

        if args.interactive:
            print(f"Открытых вопросов — {sum(not item.clarified for item in review.findings)}")
            answers = prompt_answers(review)
        elif args.answers:
            answers = ANSWER_MAP.validate_json(args.answers.read_text(encoding="utf-8"))
        else:
            answers = {}

        if answers:
            validate_answers(review, answers)
            print("Повторно проверяю уточнённые требования…", file=sys.stderr)
            clarify(document, review, answers, Gemini(key, review.model))
        if args.resume or answers:
            save(document, review, args.report, state_path)
    except (ValueError, OSError) as exc:
        print(f"Ошибка — {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nПрогон прерван", file=sys.stderr)
        return 130

    print(f"Отчёт — {args.report}")
    print(f"Сессия — {state_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
