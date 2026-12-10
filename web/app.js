"use strict";

const DRAFT_KEY = "sam15-draft-v1";
const TOTAL_PAGES = 8;
const SCALES = [
  {name: "pl", title: "Удовольствие", lo: "1 — крайне неприятно", hi: "9 — крайне приятно"},
  {name: "ar", title: "Возбуждение", lo: "1 — полное спокойствие", hi: "9 — сильнейшее возбуждение"},
  {name: "dm", title: "Доминирование", lo: "1 — беспомощность", hi: "9 — полный контроль"},
];
const TERMINAL_STATES = {
  finished: {
    title: "Спасибо за участие!",
    message: "Все страницы отправлены. Ваши ответы сохранены, теперь вкладку можно закрыть.",
  },
  blocked: {
    title: "Участие завершено",
    message: "Эта сессия остановлена. Повторная отправка ответов недоступна.",
  },
  expired: {
    title: "Срок страницы истёк",
    message: "Бронирование этой страницы завершилось. Нажмите «Повторить», чтобы проверить сессию и получить доступную страницу.",
  },
  network: {
    title: "Не удалось связаться с сервером",
    message: "Проверьте подключение и нажмите «Повторить». Незавершённые ответы сохранены в этой вкладке.",
  },
  error: {
    title: "Не удалось продолжить",
    message: "Сервер не принял запрос. Нажмите «Повторить», чтобы проверить состояние сессии. Черновик не удалён.",
  },
};

let currentPage = null;
let pagesSubmitted = 0;
let retryAction = null;
let submitting = false;
const elements = {};

async function api(path, options = {}) {
  const response = await fetch(path, {credentials: "same-origin", headers: {"Content-Type": "application/json"}, ...options});
  const body = await response.json();
  if (!response.ok) {
    const error = new Error(body.error || "Request failed");
    error.status = response.status;
    throw error;
  }
  return body;
}

function selectedRatings(items) {
  return items.map(item => {
    const value = name => document.querySelector(`input[name="${name}-${item.text_id}"]:checked`)?.value;
    return {text_id: item.text_id, p: Number(value("pl")), a: Number(value("ar")), d: Number(value("dm"))};
  });
}

function requireCompleteRatings(ratings) {
  if (ratings.length !== 15 || ratings.some(v => !Number.isInteger(v) || v < 1 || v > 9)) {
    throw new Error("Заполните все три шкалы для каждого текста");
  }
}

async function submitPage(page) {
  const ratings = selectedRatings(page.items);
  requireCompleteRatings(ratings.flatMap(r => [r.p, r.a, r.d]));
  return api(`/api/pages/${encodeURIComponent(page.page_id)}/submit`, {method: "POST", body: JSON.stringify({ratings})});
}

function pythonFixed(value, digits) {
  if (!Number.isFinite(value)) return Number.isNaN(value) ? "nan" : value < 0 ? "-inf" : "inf";
  const view = new DataView(new ArrayBuffer(8));
  view.setFloat64(0, value);
  const bits = view.getBigUint64(0);
  const negative = (bits >> 63n) === 1n;
  const biased = Number((bits >> 52n) & 0x7ffn);
  const fraction = bits & ((1n << 52n) - 1n);
  const mantissa = biased === 0 ? fraction : fraction | (1n << 52n);
  const exponent = biased === 0 ? -1074 : biased - 1075;
  const scaled = mantissa * 5n ** BigInt(digits);
  const shift = exponent + digits;
  let rounded;
  if (shift >= 0) {
    rounded = scaled << BigInt(shift);
  } else {
    const divisor = 1n << BigInt(-shift);
    const quotient = scaled / divisor;
    const remainder = scaled % divisor;
    const twice = remainder * 2n;
    rounded = twice > divisor || (twice === divisor && quotient % 2n === 1n) ? quotient + 1n : quotient;
  }
  const text = rounded.toString().padStart(digits + 1, "0");
  const formatted = digits ? `${text.slice(0, -digits)}.${text.slice(-digits)}` : text;
  return negative ? `-${formatted}` : formatted;
}

function manikin(scale, t) {
  const parts = [];
  const s = scale === "dm" ? 0.55 + 0.5 * t : 1.0;
  parts.push(`<g fill="none" stroke="#333" stroke-width="3.4" stroke-linecap="round" transform="translate(50 58) scale(${pythonFixed(s, 3)}) translate(-50 -58)">`);
  parts.push('<circle cx="50" cy="26" r="17"/>');
  parts.push('<rect x="31" y="47" width="38" height="44" rx="9"/>');
  parts.push('<line x1="50" y1="43" x2="50" y2="47"/>');
  const er = scale === "ar" ? 1.2 + 2.6 * t : 2.2;
  parts.push(`<circle cx="43" cy="23" r="${pythonFixed(er, 2)}" fill="#333" stroke="none"/>`);
  parts.push(`<circle cx="57" cy="23" r="${pythonFixed(er, 2)}" fill="#333" stroke="none"/>`);
  if (scale === "pl") {
    const bend = (t - 0.5) * 22;
    parts.push(`<path d="M40 32 Q50 ${pythonFixed(32 + bend, 1)} 60 32"/>`);
    if (t < 0.45) {
      const tilt = (0.45 - t) * 7;
      parts.push(`<line x1="38" y1="${pythonFixed(15 + tilt, 1)}" x2="46" y2="${pythonFixed(15 - tilt * 0.6, 1)}"/>`);
      parts.push(`<line x1="54" y1="${pythonFixed(15 - tilt * 0.6, 1)}" x2="62" y2="${pythonFixed(15 + tilt, 1)}"/>`);
    }
  } else {
    parts.push('<line x1="44" y1="33" x2="56" y2="33"/>');
  }
  if (scale === "ar") {
    if (t < 0.05) {
      parts.push('<path d="M40 69 q5 -3 10 0 q5 3 10 0"/>');
    } else {
      const cycles = 1 + [0, 0, 1, 2, 2][Math.round(t * 4)];
      const amp = 3 + 11 * t;
      const x0 = 37.0;
      const x1 = 63.0;
      const w = (x1 - x0) / cycles;
      let d = `M${pythonFixed(x0, 1)} 69`;
      for (let i = 0; i < cycles; i += 1) {
        const a = x0 + i * w;
        d += ` L${pythonFixed(a + w * 0.30, 1)} 69 L${pythonFixed(a + w * 0.45, 1)} ${pythonFixed(69 - amp, 1)} L${pythonFixed(a + w * 0.60, 1)} ${pythonFixed(69 + amp * 0.5, 1)} L${pythonFixed(a + w * 0.75, 1)} 69`;
      }
      parts.push(`<path d="${d} L${pythonFixed(x1, 1)} 69"/>`);
    }
  }
  parts.push("</g>");
  return `<svg viewBox="0 0 100 110" class="sam-fig" aria-hidden="true" focusable="false">${parts.join("")}</svg>`;
}

function positionLabel(scale, value) {
  if (value === 1) return `${scale.title}: 1, ${scale.lo.slice(4)}`;
  if (value === 9) return `${scale.title}: 9, ${scale.hi.slice(4)}`;
  if (value === 5) return `${scale.title}: 5, нейтральная позиция`;
  return `${scale.title}: позиция ${value} из 9`;
}

function renderScale(scale, item, storyIndex) {
  const fieldset = document.createElement("fieldset");
  fieldset.className = "sam-scale";
  const legend = document.createElement("legend");
  legend.textContent = scale.title;
  fieldset.append(legend);

  const scroll = document.createElement("div");
  scroll.className = "scale-scroll";
  const options = document.createElement("div");
  options.className = "scale-options";
  for (let value = 1; value <= 9; value += 1) {
    const label = document.createElement("label");
    label.className = "scale-option";
    const figure = document.createElement("span");
    figure.className = "figure-slot";
    figure.setAttribute("aria-hidden", "true");
    if (value % 2 === 1) {
      const t = [0, 0.25, 0.5, 0.75, 1][(value - 1) / 2];
      figure.innerHTML = manikin(scale.name, t);
    }
    const position = document.createElement("span");
    position.className = "radio-position";
    const input = document.createElement("input");
    input.type = "radio";
    input.name = `${scale.name}-${item.text_id}`;
    input.value = String(value);
    input.required = true;
    input.setAttribute("aria-label", `История ${storyIndex + 1}, ${positionLabel(scale, value)}`);
    const number = document.createElement("span");
    number.className = "position-value";
    number.setAttribute("aria-hidden", "true");
    number.textContent = String(value);
    position.append(input, number);
    label.append(figure, position);
    options.append(label);
  }
  scroll.append(options);
  const ends = document.createElement("div");
  ends.className = "ends";
  const low = document.createElement("span");
  low.textContent = scale.lo;
  const high = document.createElement("span");
  high.textContent = scale.hi;
  ends.append(low, high);
  scroll.append(ends);
  fieldset.append(scroll);
  return fieldset;
}

function renderPage(page) {
  currentPage = page;
  elements.stories.replaceChildren();
  page.items.forEach((item, storyIndex) => {
    const card = document.createElement("fieldset");
    card.className = "story-card";
    const legend = document.createElement("legend");
    legend.textContent = `История ${storyIndex + 1} из ${page.items.length}`;
    const story = document.createElement("p");
    story.className = "story";
    story.textContent = item.text;
    const ask = document.createElement("p");
    ask.className = "ask";
    ask.textContent = "Какое состояние эта история вызвала лично у вас?";
    card.append(legend, story, ask);
    SCALES.forEach(scale => card.append(renderScale(scale, item, storyIndex)));
    elements.stories.append(card);
  });
  elements.ratingsForm.hidden = false;
  elements.finalState.hidden = true;
  elements.formError.hidden = true;
  elements.nextPage.disabled = false;
  elements.nextPage.textContent = pagesSubmitted >= TOTAL_PAGES - 1
    ? "Отправить и завершить"
    : "Отправить и перейти к следующей странице";
}

function isPage(page) {
  return page && typeof page.page_id === "string" && page.page_id.length > 0
    && Array.isArray(page.items) && page.items.length === 5
    && page.items.every(item => item && typeof item.text_id === "string" && item.text_id && typeof item.text === "string");
}

function saveDraft() {
  if (!currentPage) return;
  const ratings = selectedRatings(currentPage.items);
  try {
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify({page: currentPage, ratings}));
  } catch {
    setStatus("Браузер не позволяет сохранить черновик. Не закрывайте вкладку до отправки.");
  }
}

function readDraft() {
  try {
    const raw = sessionStorage.getItem(DRAFT_KEY);
    if (!raw) return null;
    const draft = JSON.parse(raw);
    if (!isPage(draft.page) || !Array.isArray(draft.ratings) || draft.ratings.length !== 5) return null;
    const valid = draft.ratings.every((rating, index) => rating && rating.text_id === draft.page.items[index].text_id);
    return valid ? draft : null;
  } catch {
    return null;
  }
}

function applyRatings(ratings) {
  ratings.forEach(rating => {
    [["pl", rating.p], ["ar", rating.a], ["dm", rating.d]].forEach(([name, value]) => {
      if (!Number.isInteger(value) || value < 1 || value > 9) return;
      const input = document.querySelector(`input[name="${name}-${rating.text_id}"][value="${value}"]`);
      if (input) input.checked = true;
    });
  });
}

function restoreDraft() {
  const draft = readDraft();
  if (!draft) return false;
  renderPage(draft.page);
  applyRatings(draft.ratings);
  setStatus("Черновик восстановлен. Проверьте ответы и продолжите.");
  return true;
}

function clearDraft() {
  try {
    sessionStorage.removeItem(DRAFT_KEY);
  } catch {
  }
}

function updateProgress(value) {
  pagesSubmitted = Number.isInteger(value) ? Math.max(0, Math.min(TOTAL_PAGES, value)) : pagesSubmitted;
  elements.progress.value = pagesSubmitted;
  elements.progress.textContent = `${pagesSubmitted} / ${TOTAL_PAGES}`;
  elements.progressText.value = `${pagesSubmitted} / ${TOTAL_PAGES}`;
  elements.progressText.textContent = `${pagesSubmitted} / ${TOTAL_PAGES}`;
}

function setStatus(message = "") {
  elements.status.textContent = message;
}

function showConsent() {
  currentPage = null;
  elements.task.hidden = true;
  elements.consent.hidden = false;
  elements.consentSubmit.disabled = false;
}

function showTask() {
  elements.consent.hidden = true;
  elements.task.hidden = false;
}

function showTerminal(kind) {
  const state = TERMINAL_STATES[kind] || TERMINAL_STATES.error;
  showTask();
  elements.ratingsForm.hidden = true;
  elements.finalState.hidden = false;
  elements.finalState.dataset.state = kind;
  elements.finalTitle.textContent = state.title;
  elements.finalMessage.textContent = state.message;
  if (kind === "finished" && pagesSubmitted < TOTAL_PAGES) {
    const label = `${pagesSubmitted} — все тексты пройдены`;
    elements.progress.value = pagesSubmitted;
    elements.progress.textContent = label;
    elements.progressText.value = label;
    elements.progressText.textContent = label;
    elements.finalMessage.textContent = `Вы оценили все доступные тексты — отправлено страниц: ${pagesSubmitted}. Ваши ответы сохранены, теперь вкладку можно закрыть.`;
  }
  elements.retry.hidden = kind === "finished" || kind === "blocked";
  retryAction = elements.retry.hidden ? null : async () => {
    currentPage = null;
    if (kind === "expired" || kind === "error") {
      await loadNextPage();
    } else {
      await resume();
    }
  };
  setStatus("");
  elements.finalState.focus();
}

function handleError(error) {
  if (error.status === 410) {
    showTerminal("expired");
  } else if (error.status === 403) {
    showTerminal("blocked");
  } else if (!error.status || error.status >= 500) {
    showTerminal("network");
  } else {
    showTerminal("error");
  }
}

async function loadNextPage(notice = "") {
  showTask();
  elements.ratingsForm.hidden = true;
  elements.finalState.hidden = true;
  setStatus("Загрузка страницы…");
  try {
    const page = await api("/api/pages", {method: "POST", body: JSON.stringify({})});
    if (page.finished) {
      showTerminal("finished");
      return;
    }
    if (!isPage(page)) throw new Error("Invalid page response");
    renderPage(page);
    saveDraft();
    setStatus(notice);
  } catch (error) {
    handleError(error);
  }
}

async function enterSession(session, allowDraft = true) {
  updateProgress(session.pages_submitted);
  showTask();
  if (session.status === "blocked") {
    showTerminal("blocked");
    return;
  }
  if (session.status === "finished") {
    showTerminal("finished");
    return;
  }
  if (allowDraft && restoreDraft()) return;
  await loadNextPage();
}

async function resume() {
  elements.retry.disabled = true;
  try {
    const session = await api("/api/session");
    await enterSession(session);
  } catch (error) {
    if (error.status === 404) {
      showConsent();
    } else {
      handleError(error);
    }
  } finally {
    elements.retry.disabled = false;
  }
}

async function startSession(event) {
  event.preventDefault();
  elements.consentError.hidden = true;
  if (!elements.adultConsent.checked) {
    elements.consentError.textContent = "Подтвердите, что вам есть 18 лет, и согласие на участие";
    elements.consentError.hidden = false;
    return;
  }
  elements.consentSubmit.disabled = true;
  try {
    const session = await api("/api/session", {method: "POST", body: JSON.stringify({consent: true})});
    await enterSession(session, false);
  } catch (error) {
    showTask();
    handleError(error);
  } finally {
    elements.consentSubmit.disabled = false;
  }
}

async function handleSubmit(event) {
  event.preventDefault();
  if (!currentPage || submitting) return;
  elements.formError.hidden = true;
  submitting = true;
  elements.nextPage.disabled = true;
  setStatus("Отправка ответов…");
  try {
    const result = await submitPage(currentPage);
    clearDraft();
    currentPage = null;
    updateProgress(result.pages_submitted);
    if (result.finished) {
      showTerminal("finished");
    } else {
      await loadNextPage(result.duplicate ? "Повторная отправка подтверждена. Открыта следующая страница." : "");
    }
  } catch (error) {
    if (!error.status) {
      elements.ratingsForm.hidden = false;
      elements.finalState.hidden = true;
      elements.formError.textContent = error.message === "Заполните все три шкалы для каждого текста"
        ? error.message
        : "Нет соединения. Ответы сохранены в черновике; проверьте подключение и отправьте страницу ещё раз.";
      elements.formError.hidden = false;
      elements.nextPage.disabled = false;
      setStatus("Страница не отправлена.");
      if (error.message !== "Заполните все три шкалы для каждого текста") saveDraft();
    } else {
      handleError(error);
    }
  } finally {
    submitting = false;
    if (!elements.ratingsForm.hidden) elements.nextPage.disabled = false;
  }
}

function bindElements() {
  const ids = [
    "consent", "task", "consent-form", "adult-consent", "consent-submit", "consent-error",
    "progress", "progress-text", "status", "ratings-form", "stories", "form-error", "next-page",
    "final-state", "final-title", "final-message", "retry",
  ];
  ids.forEach(id => {
    const key = id.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
    elements[key] = document.getElementById(id);
  });
}

function initialize() {
  bindElements();
  elements.consentForm.addEventListener("submit", startSession);
  elements.ratingsForm.addEventListener("change", saveDraft);
  elements.ratingsForm.addEventListener("change", () => {
    elements.formError.hidden = true;
  });
  elements.ratingsForm.addEventListener("submit", handleSubmit);
  elements.retry.addEventListener("click", () => {
    if (retryAction) retryAction();
  });
  resume();
}

window.addEventListener("DOMContentLoaded", initialize);
