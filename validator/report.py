import re
from datetime import datetime
from html import escape

from .review import Finding, Review
from .source import Document

CRITERIA = {
    "ambiguity": "Двусмысленность",
    "verifiability": "Проверяемость",
    "completeness": "Полнота",
    "consistency": "Согласованность",
    "atomicity": "Атомарность",
    "traceability": "Прослеживаемость",
    "implementation_constraint": "Ограничение реализации",
}
SEVERITY = {"blocker": "Критично", "major": "Существенно", "minor": "Незначительно"}


def text(value: str) -> str:
    value = escape(" ".join(value.split()), quote=False)
    return re.sub(r"([\\`*_\[\]|~])", r"\\\1", value)


def status(item: Finding) -> str:
    if item.clarified:
        return "Уточнено, требуется правка ТЗ"
    return "Нужно дополнение к ответу" if item.answers else "Ожидает ответа"


def render(document: Document, review: Review) -> str:
    open_items = [item for item in review.findings if not item.clarified]
    blockers = [item for item in review.findings if item.severity == "blocker"]
    clarified = len(review.findings) - len(open_items)
    if document.blank_pages:
        verdict = "Готовность оценена частично. Проверьте страницы без текстового слоя."
    elif blockers:
        verdict = (
            "По сценариям с критичными дефектами отложите реализацию и согласование приёмки "
            "до внесения правок в ТЗ. Остальные согласованные сценарии можно прорабатывать."
        )
    elif review.unverified_findings:
        verdict = "Готовность оценена частично. Некоторые замечания требуют ручной проверки ссылок."
    else:
        verdict = (
            "По результатам прогона разработку и подготовку тестов можно начинать. "
            "Учтите открытые замечания и внесите согласованные уточнения в ТЗ."
            if review.findings else
            "По результатам прогона разработку и подготовку тестов можно начинать."
        )

    lines = [
        "# Отчёт о проверке требований", "", "## Паспорт прогона", "",
        f"- Документ — {text(document.title)}",
        f"- Файл — {text(document.filename)}",
        f"- Дата — {datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"- Модель — {text(review.model)}",
        f"- Версия агента — {text(review.agent_version)}",
        f"- SHA-256 документа — `{document.digest}`", "",
    ]
    if review.question_version and review.question_version != review.agent_version:
        lines += [f"- Версия редакции вопросов — {text(review.question_version)}", ""]
    if document.blank_pages:
        lines += [
            "- Страницы PDF без извлечённого текста — "
            + ", ".join(map(str, document.blank_pages)), "",
        ]
    lines += [
        "## Реестр требований", "",
        "| ID отчёта | ID документа | Место | Краткая формулировка | Цитата |",
        "| --- | --- | --- | --- | --- |",
    ]
    for requirement in review.requirements:
        location, quote = document.quote(requirement.span.start, requirement.span.end)
        lines.append(
            f"| {requirement.id} | {text(requirement.source_id) or '—'} | {text(location)} | "
            f"{text(requirement.summary)} | {text(quote)} |"
        )

    def add_finding(item: Finding) -> None:
        references = ", ".join(item.requirement_ids)
        lines.extend([
            f"#### {item.id} · {CRITERIA[item.criterion]} · {SEVERITY[item.severity]}", "",
            f"- Статус — {status(item)}",
            f"- Дефект — {text(item.problem)}",
            f"- Последствие — {text(item.impact)}",
        ])
        if references:
            lines.append(f"- Требования — {references}")
        for span in item.evidence:
            location, quote = document.quote(span.start, span.end)
            lines.append(f"- Источник ({text(location)}) — «{text(quote)}»")
        lines.append(f"- Исходный вопрос — {text(item.question)}")
        for answer in item.answers:
            lines.append(f"- Ответ аналитика — {text(answer)}")
        if item.decision:
            lines.append(f"- Повторная проверка — {text(item.decision.rationale)}")
            if item.clarified:
                lines.append(f"- Предлагаемая правка — {text(item.decision.proposed_change)}")
                lines.append(f"- Пример приёмки — {text(item.decision.acceptance_case)}")
            else:
                lines.append(f"- Следующий вопрос — {text(item.current_question)}")
        lines.append("")

    lines.extend(["", "## Проверка каждого требования", ""])
    for requirement in review.requirements:
        lines.extend([f"### {requirement.id} · {text(requirement.summary)}", ""])
        findings = [
            item for item in review.findings
            if item.scope == "item" and requirement.id in item.requirement_ids
        ]
        if not findings:
            lines.extend(["Индивидуальных замечаний не выявлено.", ""])
        for item in findings:
            add_finding(item)

    lines.extend(["## Проверка набора требований", ""])
    set_findings = [item for item in review.findings if item.scope == "set"]
    if not set_findings:
        lines.extend(["Замечаний к набору не выявлено.", ""])
    for item in set_findings:
        add_finding(item)

    lines.extend([
        "## Сводка", "",
        f"- Требований — {len(review.requirements)}",
        f"- Дефектов — {len(review.findings)}",
        f"- Критичных — {len(blockers)}",
        f"- Ожидают ответа или дополнения — {len(open_items)}",
        f"- Уточнено, требуется правка ТЗ — {clarified}",
    ])
    if review.unverified_findings:
        lines.append(f"- Замечаний без подтверждённой привязки к источнику — {review.unverified_findings}")
    lines.extend(["", "### Критичные дефекты", ""])
    lines.extend(
        f"- {item.id} · {status(item)} · {text(item.problem)}" for item in blockers
    )
    if not blockers:
        lines.append("Критичных дефектов не выявлено.")

    lines.extend(["", "## Вопросы к аналитику", ""])
    lines.extend(
        f"- **{item.id}** ({SEVERITY[item.severity]}) — {text(item.current_question)}"
        for item in open_items
    )
    if not open_items:
        lines.append("Открытых вопросов нет.")

    lines.extend(["", "## Готовность к разработке и тестированию", "", verdict])
    if review.findings:
        order = blockers or review.findings
        lines.extend([
            "",
            "Первыми разберите " + ", ".join(item.id for item in order[:3])
            + ". Ответьте на открытые вопросы и внесите согласованные правки перед повторным аудитом.",
        ])
    return "\n".join(lines) + "\n"
