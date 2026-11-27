import argparse
import json
import os
import re
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock, Timer

from dotenv import load_dotenv
from pydantic import create_model

from validator.__main__ import PROJECT, agent_version, atomic_write, save
from validator.llm import Gemini, ModelRequestError
from validator.review import audit
from validator.source import read_document

from .benchmark_cases import CASES, Case


class PacedGemini(Gemini):
    def __init__(self, key: str, name: str, rpm: int):
        super().__init__(key, name)
        self.interval = 60 / rpm
        self.next_request = 0.0
        self.lock = Lock()
        self.batch_size = 1

    def ask(self, instruction, data, schema, thinking_level=None):
        with self.lock:
            slot = max(self.next_request, time.monotonic())
            self.next_request = slot + self.interval
        time.sleep(max(0.0, slot - time.monotonic()))
        return super().ask(instruction, data, schema, thinking_level)


class GroupedGemini(PacedGemini):
    def __init__(self, key, name, rpm, size):
        super().__init__(key, name, rpm)
        self.batch_size = size
        self.pending = {}
        self.group_lock = Lock()

    def ask(self, instruction, data, schema, thinking_level=None):
        group = (instruction, schema, thinking_level)
        result: Future = Future()
        with self.group_lock:
            if group not in self.pending:
                jobs = []
                timer = Timer(1.5, self.flush, args=(group, jobs))
                self.pending[group] = (timer, jobs)
                timer.start()
            timer, jobs = self.pending[group]
            jobs.append((data, result))
            full = len(jobs) == self.batch_size
            if full:
                del self.pending[group]
                timer.cancel()
        if full:
            self.send(group, jobs)
        return result.result()

    def flush(self, group, jobs):
        with self.group_lock:
            pending = self.pending.get(group)
            if not pending or pending[1] is not jobs:
                return
            del self.pending[group]
        self.send(group, jobs)

    def send(self, group, jobs):
        instruction, schema, thinking = group
        if len(jobs) > 1:
            entry = create_model(f"{schema.__name__}Result", job=(int, ...), result=(schema, ...))
            response_type = create_model(f"Grouped{schema.__name__}", results=(list[entry], ...))
            try:
                reply = super().ask(
                    instruction + " Переданы независимые задания. Примени инструкции отдельно "
                    "к данным каждого задания. Номера строк относятся только к его документу. "
                    "Верни один результат для каждого поля job без пропусков и повторов.",
                    {"jobs": [{"job": i, "data": data} for i, (data, _) in enumerate(jobs, 1)]},
                    response_type, thinking,
                )
                by_job = {item.job: item.result for item in reply.results}
                if len(reply.results) != len(jobs) or set(by_job) != set(range(1, len(jobs) + 1)):
                    raise ValueError("Количество ответов не совпадает с количеством документов")
            except ModelRequestError as exc:
                for _, result in jobs:
                    result.set_exception(exc)
                return
            except ValueError:
                pass
            except Exception as exc:
                for _, result in jobs:
                    result.set_exception(exc)
                return
            else:
                for index, (_, result) in enumerate(jobs, 1):
                    result.set_result(by_job[index])
                return
        for data, result in jobs:
            try:
                result.set_result(super().ask(instruction, data, schema, thinking))
            except Exception as exc:
                result.set_exception(exc)


def specification(case: Case) -> str:
    rules = [f"- **Ф-{i}.** {rule}" for i, rule in enumerate(case.rules, 1)]
    acceptance = " | ".join(("П-1", *case.acceptance))
    return "\n".join([
        f"# {case.title}", "", "## Функциональные требования", "", *rules,
        "", "## Критерии приёмки", "",
        "| ID | Условия | Действие | Ожидаемый результат |",
        "| --- | --- | --- | --- |", f"| {acceptance} |", "",
    ])


def score(case, document, review):
    target = {
        number for number, line in enumerate(document.lines, 1)
        if any(re.search(rf"(?<!\w){re.escape(anchor)}(?!\w)", line.text) for anchor in case.anchors)
    }
    if len(target) != len(case.anchors):
        raise ValueError("Не удалось сопоставить эталонные ссылки с синтетическим ТЗ")
    matched = [
        item.id for item in review.findings
        if item.criterion in case.criteria and all(
            any(span.start <= line <= span.end for span in item.evidence) for line in target
        )
    ]
    blockers = sum(item.severity == "blocker" for item in review.findings)
    return {
        "requirements": len(review.requirements),
        "findings": len(review.findings),
        "blockers": blockers,
        "matched": matched,
        "outcome": ("hit" if matched else "miss") if case.criteria else (
            "false_blocker" if blockers else "control_pass"
        ),
        "long_questions": sum(len(item.question.split()) > 18 for item in review.findings),
        "unverified_findings": review.unverified_findings,
    }


def summarize(output, results, total):
    outcomes = Counter(item["outcome"] for item in results)
    lines = [
        "# Живой тест валидатора на синтетических ТЗ", "",
        f"- Обработано — {len(results)} из {total}",
        f"- Прогонов без ошибки — {len(results) - outcomes['error']}",
        f"- Заложенные дефекты найдены — {outcomes['hit']}",
        f"- Заложенные дефекты пропущены — {outcomes['miss']}",
        f"- Контрольные ТЗ без блокирующих замечаний — {outcomes['control_pass']}",
        f"- Контрольные ТЗ с лишним блокирующим замечанием — {outcomes['false_blocker']}",
        f"- Ошибки прогона — {outcomes['error']}", "",
        "Заложенный дефект засчитывается, если совпали критерий и ссылки на заданные строки. "
        "В контрольных ТЗ проверяется отсутствие критичных находок. Дополнительные замечания "
        "требуют вычитки. Короткие синтетические документы позволяют проверить отдельные сценарии.",
        "", "## По моделям", "",
        "| Модель | Заложенные дефекты найдены | Пропущены | Контроль без блокера | Лишний блокер | Ошибка |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for model in sorted({item["model"] for item in results}):
        stats = Counter(item["outcome"] for item in results if item["model"] == model)
        values = [stats[key] for key in ("hit", "miss", "control_pass", "false_blocker", "error")]
        lines.append(f"| {model} | " + " | ".join(map(str, values)) + " |")
    lines += ["", "## По документам", "",
              "| ТЗ | Модель | Пакет | Результат | Замечаний | Длинных вопросов | Отчёт |",
              "| --- | --- | ---: | --- | ---: | ---: | --- |"]
    labels = {"hit": "Найдено", "miss": "Пропущено", "control_pass": "Без блокера",
              "false_blocker": "Лишний блокер", "error": "Ошибка"}
    for item in results:
        code = item["id"]
        report_link = f"[Отчёт](reports/{code}.md)" if item["outcome"] != "error" else "—"
        lines.append(
            f"| [{item['title']}](documents/{code}.md) "
            f"| {item['model']} | {item.get('batch_size', 1)} | {labels[item['outcome']]} "
            f"| {item.get('findings', '—')} | {item.get('long_questions', '—')} | {report_link} |"
        )
    atomic_write(output / "summary.md", "\n".join(lines) + "\n")
    atomic_write(output / "summary.json", json.dumps(results, ensure_ascii=False, indent=2) + "\n")


def run_case(index, case, model, output, version):
    code = f"spec-{index:02}"
    source = output / "documents" / f"{code}.md"
    atomic_write(source, specification(case))
    document = read_document(source)
    result = {
        "id": code, "title": case.title, "model": model.name, "agent_version": version,
        "criteria": case.criteria, "expected_anchors": case.anchors,
        "batch_size": model.batch_size,
    }
    report = output / "reports" / f"{code}.md"
    started = time.monotonic()
    try:
        review = audit(document, model, version)
        save(document, review, report, report.with_suffix(".review.json"))
        result.update(score(case, document, review))
    except (ValueError, OSError) as exc:
        result.update(outcome="error", error=str(exc))
    result["seconds"] = round(time.monotonic() - started, 1)
    return result


def main():
    parser = argparse.ArgumentParser(description="Живой прогон валидатора на 50 синтетических ТЗ")
    parser.add_argument("--output", type=Path, default=Path("output/benchmark"))
    parser.add_argument("--models", nargs="+", default=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
    parser.add_argument("--rpm", type=int, default=12, help="Запросов в минуту на модель")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--batch-size", type=int, default=1, help="Сколько ТЗ объединять в запросе одной стадии")
    args = parser.parse_args()
    if args.rpm < 1 or args.workers < 1 or args.batch_size < 1:
        parser.error("--rpm, --workers и --batch-size должны быть больше нуля")
    load_dotenv(PROJECT / ".env")
    key = os.getenv("GEMINI_API_KEY", "").strip()
    try:
        models = [
            GroupedGemini(key, name, args.rpm, args.batch_size)
            if args.batch_size > 1 else PacedGemini(key, name, args.rpm)
            for name in dict.fromkeys(args.models)
        ]
    except ValueError as exc:
        parser.error(str(exc))
    version = agent_version()
    cache = args.output / "summary.json"
    existing = json.loads(cache.read_text(encoding="utf-8")) if cache.is_file() else []
    completed = {
        item["id"]: item for item in existing
        if item["outcome"] != "error" and item["agent_version"] == version
        and (args.output / "reports" / f"{item['id']}.md").is_file()
    }
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [
            pool.submit(run_case, i, case, models[(i - 1) % len(models)], args.output, version)
            for i, case in enumerate(CASES, 1) if f"spec-{i:02}" not in completed
        ]
        for future in as_completed(futures):
            result = future.result()
            completed[result["id"]] = result
            summarize(args.output, sorted(completed.values(), key=lambda item: item["id"]), len(CASES))
            print(f"{len(completed):02}/{len(CASES)} {result['id']} {result['model']} {result['outcome']}", flush=True)
    print(f"Сводка — {args.output / 'summary.md'}")
    return int(any(item["outcome"] == "error" for item in completed.values()))


if __name__ == "__main__":
    raise SystemExit(main())
