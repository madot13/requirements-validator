"use strict";

const $ = (id) => document.getElementById(id);
const tabs = ["findings", "requirements", "source"];
const limit = 12 * 1024 * 1024;
let review = null;
let selectedId = null;
let activeTab = "findings";
let exampleAvailable = false;
let busy = false;
let attachment = null;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function request(path, options = {}) {
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || (response.status === 404 ? "Проверка не найдена." : "Не удалось выполнить запрос."));
    error.status = response.status;
    throw error;
  }
  return data;
}

function savedId(value) {
  try {
    if (value === null) localStorage.removeItem("review-tz:last");
    else if (value !== undefined) localStorage.setItem("review-tz:last", value);
    return localStorage.getItem("review-tz:last");
  } catch {
    return null;
  }
}

function feedback(message = "", isError = false) {
  const notices = $("notice");
  notices.textContent = message;
  notices.classList.toggle("error", isError);
  notices.hidden = !message;
}

function show(view) {
  for (const id of ["empty", "loading", "review"]) $(id).hidden = id !== view;
  $("download").hidden = view !== "review";
}

function setBusy(value) {
  busy = value;
  $("open-upload").disabled = value;
  $("empty-upload").disabled = value;
}

async function waitForReview(id) {
  let result;
  do {
    result = await request(`/api/reviews/${encodeURIComponent(id)}`);
    if (result.state === "failed") throw new Error(result.error);
    if (result.state !== "ready") await new Promise((resolve) => setTimeout(resolve, 1100));
  } while (result.state !== "ready");
  return result;
}

function labelFor(item) {
  return item.clarified ? "Уточнено" : item.severity_label;
}

function severityFor(item) {
  return element("span", `severity ${item.clarified ? "clarified" : item.severity}`, labelFor(item));
}

function headline(value) {
  return value.split(/(?<=[.!?])\s+(?!Successful\b|Unsuccessful\b)/u, 1)[0].replace(/\.$/u, "");
}

function plainQuote(value) {
  return value.replace(/^\s*[-*]\s+/gmu, "").replaceAll("**", "").replaceAll("`", "")
    .split("\n").map((line) => line.startsWith("|") && line.trimEnd().endsWith("|")
      ? line.trim().slice(1, -1).split("|").map((cell) => cell.trim()).join(" · ")
      : line).join("\n");
}

function setTab(name, focus = false) {
  activeTab = name;
  for (const tab of tabs) {
    const button = $(`tab-${tab}`);
    const selected = tab === name;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
    $(`${tab}-panel`).hidden = !selected;
    if (focus && selected) button.focus();
  }
  if (name === "requirements") renderRequirements();
}

function toSource(start, end) {
  setTab("source");
  const source = $("source-lines");
  source.querySelectorAll(".marked").forEach((row) => row.classList.remove("marked"));
  for (let line = start; line <= end; line += 1) $(`line-${line}`)?.classList.add("marked");
  const first = $(`line-${start}`);
  if (first) {
    source.scrollTop += first.getBoundingClientRect().top - source.getBoundingClientRect().top - 12;
  }
  source.focus({ preventScroll: true });
}

function sourceButton(text, span) {
  const button = element("button", "text-link", text);
  button.type = "button";
  button.addEventListener("click", () => toSource(span.start, span.end));
  return button;
}

function filteredFindings() {
  const filter = $("filter").value;
  return review.findings.filter((item) => {
    if (filter === "blocker") return item.severity === "blocker";
    if (filter === "open") return !item.clarified;
    if (filter === "clarified") return item.clarified;
    return true;
  });
}

function renderFindingList(restoreFocus = false) {
  const findings = filteredFindings();
  if (!findings.some((item) => item.id === selectedId)) selectedId = findings[0]?.id ?? null;
  const list = $("finding-list");
  const rows = document.createDocumentFragment();
  for (const item of findings) {
    const li = element("li");
    const row = element("button", "finding-row");
    row.type = "button";
    row.setAttribute("aria-current", String(item.id === selectedId));
    const meta = element("span", "finding-meta");
    meta.append(severityFor(item), element("span", "", item.id));
    row.append(meta, element("span", "finding-title", headline(item.problem)));
    row.addEventListener("click", () => {
      selectedId = item.id;
      renderFindingList(true);
    });
    li.append(row);
    rows.append(li);
  }
  if (!findings.length) rows.append(element("li", "list-empty", "В этом списке ничего нет."));
  list.replaceChildren(rows);
  const compact = $("mobile-finding");
  compact.replaceChildren(...findings.map((item) => new Option(
    `${item.id} · ${headline(item.problem)}`, item.id,
  )));
  if (!findings.length) compact.add(new Option("Замечаний нет", ""));
  compact.value = selectedId || "";
  compact.disabled = busy || !findings.length;
  if (restoreFocus) {
    list.querySelector('[aria-current="true"]')?.focus({ preventScroll: true });
  }
  renderFindingDetail(findings.find((item) => item.id === selectedId));
}

function labelled(label, value) {
  const node = element("p");
  node.append(element("strong", "", `${label} — `), document.createTextNode(value));
  return node;
}

function renderFindingDetail(item) {
  const detail = $("finding-detail");
  detail.replaceChildren();
  if (!item) {
    detail.append(element("h2", "", review.findings.length ? "Нет замечаний в этом списке" : "Замечаний нет"));
    return;
  }
  const label = element("div", "detail-kicker");
  label.append(severityFor(item), element("span", "", `· ${item.id} · ${item.criterion_label}`));
  const title = headline(item.problem);
  detail.append(label, element("h2", "", title));
  const rest = item.problem.slice(title.length).replace(/^[.\s]+/u, "");
  const description = [rest, item.impact].filter(Boolean).join(" ");
  if (description) detail.append(element("p", "detail-copy", description));

  const section = element("section", "evidence-section");
  section.append(element("h3", "", "Фрагменты ТЗ"));
  const quotes = element("div", "quotes");
  for (const evidence of item.evidence) {
    const quote = element("blockquote", "quote");
    quote.append(sourceButton(evidence.location, evidence), element("p", "", plainQuote(evidence.quote)));
    quotes.append(quote);
  }
  section.append(quotes);
  detail.append(section, clarificationForm(item));
}

function clarificationForm(item) {
  const section = element("section", "clarification");
  section.append(element("h3", "", item.clarified ? "Ответ аналитика" : "Вопрос к аналитику"));
  if (!item.clarified) section.append(element("p", "question", item.current_question));
  if (item.answers.length) {
    const history = element("div", "answer-history");
    for (const answer of item.answers) history.append(labelled("Ответ", answer));
    section.append(history);
  }
  if (item.decision) {
    const decision = element("div", item.clarified ? "decision" : "decision followup");
    if (item.clarified) {
      decision.append(
        labelled("Предлагаемая правка", item.decision.proposed_change),
        labelled("Пример приёмки", item.decision.acceptance_case),
      );
    } else {
      decision.append(element("p", "", item.decision.rationale));
    }
    section.append(decision);
  }
  if (!item.clarified) {
    const form = element("form", "answer-form");
    const answer = element("textarea");
    const send = element("button", "button primary", "Проверить ответ");
    const actions = element("div", "answer-actions");
    const status = element("span", "form-error");
    status.setAttribute("role", "status");
    answer.setAttribute("aria-label", "Ваш ответ");
    answer.placeholder = "Введите уточнение";
    answer.maxLength = 4000;
    answer.rows = 2;
    answer.required = true;
    send.type = "submit";
    send.disabled = true;
    answer.addEventListener("input", () => {
      send.disabled = busy || !answer.value.trim();
    });
    actions.append(send, status);
    form.append(answer, actions);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const value = answer.value.trim();
      if (busy || !value) return;
      setBusy(true);
      const filter = $("filter");
      filter.disabled = true;
      $("mobile-finding").disabled = true;
      for (const button of $("finding-list").querySelectorAll("button")) button.disabled = true;
      answer.disabled = true;
      send.disabled = true;
      send.textContent = "Проверяем ответ…";
      status.textContent = "";
      try {
        const job = await request(`/api/reviews/${encodeURIComponent(review.id)}/answers`, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Review-Request": "1" },
          body: JSON.stringify({ question_id: item.id, answer: value }),
        });
        savedId(job.id);
        const updated = await waitForReview(job.id);
        if (updated.warnings.length) throw new Error(updated.warnings[0]);
        const changed = updated.findings.find((finding) => finding.id === item.id);
        if (changed?.clarified && filter.value === "open") filter.value = "all";
        renderReview(updated);
        feedback(changed?.clarified ? "Ответ принят. Правка и пример приёмки добавлены." : "Понадобится ещё одно уточнение.");
      } catch (error) {
        status.textContent = error.message;
        answer.disabled = false;
        answer.focus();
      } finally {
        setBusy(false);
        filter.disabled = false;
        for (const button of $("finding-list").querySelectorAll("button")) button.disabled = false;
        $("mobile-finding").disabled = !filteredFindings().length;
        send.textContent = "Проверить ответ";
        send.disabled = !answer.value.trim();
      }
    });
    section.append(form);
  }
  return section;
}

function renderRequirements() {
  if (!review) return;
  const search = $("requirement-search").value.trim().toLocaleLowerCase("ru");
  const rows = document.createDocumentFragment();
  for (const item of review.requirements) {
    const name = [item.id, item.source_id].filter(Boolean).join(" · ");
    if (search && !`${name} ${item.summary}`.toLocaleLowerCase("ru").includes(search)) continue;
    const tr = element("tr");
    const location = review.lines[item.span.start - 1].location;
    const cell = element("td");
    cell.append(sourceButton(location, item.span));
    tr.append(element("td", "", name), element("td", "", item.summary), cell);
    rows.append(tr);
  }
  if (!rows.childNodes.length) {
    const tr = element("tr");
    const cell = element("td", "", "По запросу ничего не найдено.");
    cell.colSpan = 3;
    tr.append(cell);
    rows.append(tr);
  }
  $("requirement-table").replaceChildren(rows);
}

function renderSource() {
  const lines = document.createDocumentFragment();
  for (const item of review.lines) {
    const line = element("div", "source-row");
    line.id = `line-${item.number}`;
    const number = element("span", "source-number", item.number);
    number.title = item.location;
    line.append(number, element("span", "source-code", item.text));
    lines.append(line);
  }
  $("source-lines").replaceChildren(lines);
  const count = review.lines.length;
  const noun = { one: "строка", few: "строки", many: "строк" }[new Intl.PluralRules("ru").select(count)] || "строки";
  $("source-count").textContent = `${new Intl.NumberFormat("ru-RU").format(count)} ${noun}`;
}

function modelName(name) {
  return name.replace(/^gemini-/i, "Gemini ").replace(/-flash(-lite)?/i, (_, lite) => lite ? " Flash-Lite" : " Flash");
}

function renderReview(data) {
  review = data;
  if (review.id === "example") savedId(null);
  else savedId(review.id);
  $("document-type").textContent = review.id === "example" ? "Кейс хакатона" : "Проверенный документ";
  $("document-title").textContent = review.title;
  $("filename").textContent = review.filename;
  $("model").textContent = modelName(review.model);
  $("download").href = `/api/reviews/${encodeURIComponent(review.id)}/report`;
  const blockers = review.findings.filter((item) => item.severity === "blocker");
  const stats = [
    ["requirement-count", review.requirements.length],
    ["finding-count", review.findings.length],
    ["blocker-count", blockers.length],
  ];
  for (const [id, value] of stats) $(id).textContent = String(value);
  const outcome = $("outcome");
  const incomplete = review.unverified_findings || review.blank_pages.length;
  if (blockers.length) {
    outcome.textContent = "Приёмка заблокирована";
    outcome.className = "outcome blocker";
  } else if (incomplete) {
    outcome.textContent = "Проверка выполнена частично";
    outcome.className = "outcome";
  } else {
    outcome.textContent = "Блокирующих замечаний нет";
    outcome.className = "outcome clear";
  }
  const alerts = [...review.warnings];
  if (review.blank_pages.length) alerts.push(`Без извлечённого текста страницы ${review.blank_pages.join(", ")}.`);
  if (review.unverified_findings) alerts.push(`Без подтверждённой ссылки остались замечания: ${review.unverified_findings}.`);
  feedback(alerts.join(" "), Boolean(review.warnings.length));
  show("review");
  renderSource();
  renderFindingList();
  setTab(activeTab);
}

function chooseFile(file) {
  attachment = null;
  $("upload-error").hidden = true;
  $("drop-title").textContent = file?.name || "Выберите файл или перетащите сюда";
  if (file) {
    const filename = file.name.toLowerCase();
    const supported = $("file-input").accept.split(",").some(
      (extension) => filename.length > extension.length && filename.endsWith(extension)
    );
    if (!supported || !file.size || file.size > limit) {
      $("upload-error").textContent = supported
        ? "Загрузите непустой файл размером до 12 МБ."
        : "Выберите файл в одном из форматов, указанных выше.";
      $("upload-error").hidden = false;
    } else {
      attachment = file;
    }
  }
  $("upload-submit").disabled = !attachment;
}

function openUpload() {
  $("file-input").value = "";
  chooseFile(null);
  $("open-example").hidden = !exampleAvailable || review?.id === "example";
  $("upload-dialog").showModal();
}

for (const tab of tabs) {
  $(`tab-${tab}`).addEventListener("click", () => setTab(tab));
  $(`tab-${tab}`).addEventListener("keydown", (event) => {
    const steps = { ArrowLeft: -1, ArrowRight: 1 };
    if (event.key in steps || ["Home", "End"].includes(event.key)) {
      event.preventDefault();
      const index = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1
        : (tabs.indexOf(tab) + steps[event.key] + tabs.length) % tabs.length;
      setTab(tabs[index], true);
    }
  });
}
$("filter").addEventListener("change", () => renderFindingList());
$("mobile-finding").addEventListener("change", (event) => {
  selectedId = event.target.value;
  renderFindingList();
});
$("requirement-search").addEventListener("input", renderRequirements);
$("open-upload").addEventListener("click", openUpload);
$("empty-upload").addEventListener("click", openUpload);
$("file-input").addEventListener("change", (event) => chooseFile(event.target.files[0]));
$("dropzone").addEventListener("dragover", (event) => {
  event.preventDefault();
  event.currentTarget.classList.add("dragover");
});
$("dropzone").addEventListener("dragleave", (event) => event.currentTarget.classList.remove("dragover"));
$("dropzone").addEventListener("drop", (event) => {
  event.preventDefault();
  event.currentTarget.classList.remove("dragover");
  chooseFile(event.dataTransfer.files[0]);
});
$("open-example").addEventListener("click", async () => {
  try {
    const example = await request("/api/example");
    $("upload-dialog").close();
    activeTab = "findings";
    selectedId = null;
    $("filter").value = "all";
    $("requirement-search").value = "";
    renderReview(example);
  } catch (error) {
    $("upload-error").textContent = error.message;
    $("upload-error").hidden = false;
  }
});
$("upload-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!attachment || busy) return;
  const form = new FormData();
  form.append("document", attachment);
  $("upload-submit").disabled = true;
  $("upload-error").hidden = true;
  setBusy(true);
  try {
    const job = await request("/api/reviews", { method: "POST", body: form, headers: { "X-Review-Request": "1" } });
    savedId(job.id);
    $("upload-dialog").close();
    $("loading-title").textContent = "Проверяем требования";
    $("loading-text").textContent = job.filename;
    feedback();
    show("loading");
    const result = await waitForReview(job.id);
    activeTab = "findings";
    selectedId = null;
    $("filter").value = "all";
    $("requirement-search").value = "";
    renderReview(result);
  } catch (error) {
    if ($("upload-dialog").open) {
      $("upload-error").textContent = error.message;
      $("upload-error").hidden = false;
    } else {
      show(review ? "review" : "empty");
      feedback(error.message, true);
      savedId(review && review.id !== "example" ? review.id : null);
    }
  } finally {
    $("upload-submit").disabled = !attachment;
    setBusy(false);
  }
});

async function initialize() {
  const id = savedId();
  const exampleRequest = request("/api/example").then((data) => {
    exampleAvailable = true;
    return data;
  }).catch(() => null);
  if (id) {
    setBusy(true);
    try {
      $("loading-title").textContent = "Открываем последнюю проверку";
      renderReview(await waitForReview(id));
      return;
    } catch (error) {
      savedId(null);
      if (error.status !== 404) feedback(error.message, true);
    } finally {
      setBusy(false);
    }
  }
  const example = await exampleRequest;
  if (example) renderReview(example);
  else show("empty");
}

initialize();
