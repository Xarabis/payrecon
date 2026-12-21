// UI магазина: оформление заказа, история, демо для проверяющего.
// Статика без сборки, говорит с бэкендом по JSON API (контракт в README).
"use strict";

const params = new URLSearchParams(location.search);
const CUSTOMER_ID = params.get("customer") || "cust_1";
const API = params.get("api") || "";
const POLL_MS = 1000;
const REFRESH_MS = 5000;

// ---------- Утилиты ----------

const $ = (sel) => document.querySelector(sel);
const money = (cents) => (cents < 0 ? "−" : "") + "$" + (Math.abs(cents) / 100).toFixed(2);
// "$80" для целых сумм на кнопках, иначе "$80.50"
const moneyShort = (cents) => (cents % 100 === 0 ? "$" + Math.abs(cents) / 100 : money(cents));
const time = (iso) => (iso ? new Date(iso).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "medium" }) : "—");
const enc = encodeURIComponent;
const newKey = () => (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));

// Всё, что пришло с сервера, вставляется только как текст.
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("data-") || k.startsWith("aria-") || k === "role") node.setAttribute(k, v);
    else node[k] = v;
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

async function api(method, path, body, headers = {}) {
  const t0 = performance.now();
  let res;
  try {
    res = await fetch(API + path, {
      method,
      headers: { ...(body ? { "Content-Type": "application/json" } : {}), ...headers },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    return { ok: false, status: 0, data: { error: "network_error" }, ms: performance.now() - t0 };
  }
  let data = null;
  try { data = await res.json(); } catch { /* пустой ответ */ }
  return { ok: res.ok, status: res.status, data, ms: performance.now() - t0 };
}

const errText = (r) => r.data?.error || r.data?.detail || (r.status ? "HTTP " + r.status : "сервер недоступен");

function setStatus(box, kind, ...children) {
  box.hidden = false;
  box.className = "status" + (kind ? " " + kind : "");
  box.replaceChildren(...children.flat().filter(Boolean).map((c) => (c instanceof Node ? c : document.createTextNode(c))));
}

function emptyRow(cols, text) {
  return el("tr", { class: "empty" }, el("td", { colSpan: cols }, text));
}

const byNewest = (a, b) => (b.created_at || "").localeCompare(a.created_at || "");

// ---------- Состояние ----------

const PROCESSING_AFTER_MS = 6000;   // столько ждём «обычного» подтверждения, дальше показываем «В обработке»

const state = {
  balance: null,
  orders: [],
  topups: [],
  opPayments: new Map(),          // operator_payment_id -> платёж у оператора
  selectedOrderId: sessionStorage.getItem("selectedOrder") || null,
  busy: false,                    // идёт запрос создания заявки или оплаты
  dialog: null,                   // {mode: "amount"|"topup", topup?, orderId?}
  lastConfirmedId: sessionStorage.getItem("lastConfirmed") || null, // заявка, подтверждённая в этой вкладке
};
// Когда покупатель нажал «Подтвердить пополнение» (topup id -> ms), переживает перезагрузку вкладки
const confirmedAt = JSON.parse(sessionStorage.getItem("confirmedAt") || "{}");

function selectOrder(id) {
  state.selectedOrderId = id;
  sessionStorage.setItem("selectedOrder", id);
  $("#sum-status").hidden = true;
  renderCheckout();
}

const selectedOrder = () => state.orders.find((o) => o.id === state.selectedOrderId) || null;
// Для какого заказа создана заявка: сервер отдаёт order_id, локальная память на случай старого бэкенда
const topupOrderMemo = JSON.parse(localStorage.getItem("topupOrder") || "{}");
const orderOfTopup = (t) => t.order_id || topupOrderMemo[t.id] || null;
const orderTitle = (id) => state.orders.find((o) => o.id === id)?.title || id;

// Стадия заявки с точки зрения покупателя
//   draft      — создана, но оператору ещё не отправлена (нет подтверждения)
//   awaiting   — подтверждена, ждём зачисления (первые секунды)
//   processing — подтверждена давно, а зачисления всё нет: «В обработке»
//   credited   — деньги на балансе
//   failed     — явный отказ
function topupStage(t) {
  if (!t) return null;
  if (t.credited) return "credited";
  if (t.status === "failed") return "failed";
  const op = state.opPayments.get(t.operator_payment_id);
  const sentToOperator = (op && op.status !== "pending") || confirmedAt[t.id];
  if (!sentToOperator) return "draft";
  const since = confirmedAt[t.id];
  return since && Date.now() - since < PROCESSING_AFTER_MS ? "awaiting" : "processing";
}

// Заявка, статус которой показываем справа: подтверждённая в этой вкладке (если она без заказа
// или для выбранного заказа), иначе последняя отправленная оператору заявка выбранного заказа
function focusTopup(o) {
  const last = state.topups.find((t) => t.id === state.lastConfirmedId);
  if (last && (!orderOfTopup(last) || orderOfTopup(last) === o?.id)) return last;
  if (!o) return null;
  return state.topups.find((t) => orderOfTopup(t) === o.id && topupStage(t) !== "draft") || null;
}

// Неотправленная заявка этого заказа на нужную сумму: её и продолжаем, а не создаём новую
const draftFor = (o, cents) =>
  state.topups.find((t) => orderOfTopup(t) === o.id && t.amount_cents === cents && topupStage(t) === "draft");

// ---------- Загрузка ----------

async function loadCore() {
  const [c, o, t] = await Promise.all([
    api("GET", `/api/customers/${enc(CUSTOMER_ID)}`),
    api("GET", `/api/orders?customer_id=${enc(CUSTOMER_ID)}`),
    api("GET", `/api/topups?customer_id=${enc(CUSTOMER_ID)}`),
  ]);
  if (!c.ok || !o.ok || !t.ok) {
    const bad = [c, o, t].find((x) => !x.ok);
    throw new Error(errText(bad));
  }
  state.balance = c.data.balance_cents;
  state.orders = o.data;
  state.topups = [...t.data].sort(byNewest);
  if (!selectedOrder()) {
    const firstUnpaid = state.orders.find((x) => x.status !== "paid") || state.orders[0];
    if (firstUnpaid) { state.selectedOrderId = firstUnpaid.id; sessionStorage.setItem("selectedOrder", firstUnpaid.id); }
  }
}

async function loadOperatorPayments() {
  // Pull API оператора отдаёт платежи по возрастанию version, страницами
  const map = new Map();
  let after = 0;
  for (let i = 0; i < 20; i++) {
    const r = await api("GET", `/mock/operator/payments?after_version=${after}&limit=500`);
    if (!r.ok) break;
    for (const p of r.data.items) map.set(p.id, p);
    if (!r.data.has_more) break;
    after = r.data.next_after_version;
  }
  state.opPayments = map;
}

async function refresh() {
  // Заявка, которую покупатель подтвердил в этой вкладке: была ли она уже зачислена до этого опроса
  const watched = state.topups.find((t) => t.id === state.lastConfirmedId);
  const wasCredited = watched ? watched.credited : true;
  const before = state.balance;
  try {
    await Promise.all([loadCore(), loadOperatorPayments()]);
    $("#api-error").hidden = true;
  } catch (e) {
    const b = $("#api-error");
    b.textContent = `Сервер недоступен или вернул ошибку (${e.message}). Проверьте, что бэкенд запущен.`;
    b.hidden = false;
    return;
  }
  const nowWatched = state.topups.find((t) => t.id === state.lastConfirmedId);
  if (!wasCredited && nowWatched?.credited && state.balance > before) animateBalance(before, state.balance);
  else renderHeader();
  const view = currentView();
  if (view === "checkout") renderCheckout();
  if (view === "history") renderHistory();
  if (view === "demo") await renderDemo();
}

let balanceAnim = null; // идёт анимация: шапку не перезаписываем
function renderHeader() {
  if (balanceAnim) return;
  $("#balance").textContent = state.balance === null ? "—" : money(state.balance);
}

// Перебор цифр от старого баланса к новому, ~450 мс с замедлением в конце.
// Зовётся только после подтверждённого зачисления конкретной заявки.
function animateBalance(from, to) {
  const out = $("#balance");
  if (from === null || to === null || to <= from || matchMedia("(prefers-reduced-motion: reduce)").matches) {
    out.textContent = money(to); return;
  }
  cancelAnimationFrame(balanceAnim);
  const start = performance.now(), D = 450;
  const step = (now) => {
    const k = Math.min(1, (now - start) / D);
    const eased = 1 - Math.pow(1 - k, 3);
    out.textContent = money(Math.round(from + (to - from) * eased));
    if (k < 1) balanceAnim = requestAnimationFrame(step);
    else { balanceAnim = null; out.textContent = money(state.balance ?? to); }
  };
  balanceAnim = requestAnimationFrame(step);
}

// ---------- Оформление заказа ----------

const ORDER_STATUS = { unpaid: "не оплачен", paid: "оплачен" };

function renderCheckout() {
  const list = $("#orders");
  if (!state.orders.length) {
    list.replaceChildren(el("li", { class: "muted" }, "Заказов нет"));
  } else {
    list.replaceChildren(...state.orders.map((o) => {
      const checked = o.id === state.selectedOrderId;
      const li = el("li", { role: "radio", "aria-checked": String(checked), tabIndex: checked ? 0 : -1, "data-id": o.id },
        el("span", { class: "radio", "aria-hidden": "true" }),
        el("span", {}, o.title || o.id, el("span", { class: "id" }, o.id)),
        el("span", { class: "st " + o.status }, ORDER_STATUS[o.status] || o.status),
        el("span", { class: "pr" }, money(o.amount_cents)));
      li.addEventListener("click", () => selectOrder(o.id));
      li.addEventListener("keydown", (ev) => {
        if (ev.key === " " || ev.key === "Enter") { ev.preventDefault(); selectOrder(o.id); }
        if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
          ev.preventDefault();
          const i = state.orders.findIndex((x) => x.id === o.id) + (ev.key === "ArrowDown" ? 1 : -1);
          const next = state.orders[(i + state.orders.length) % state.orders.length];
          selectOrder(next.id);
          list.querySelector(`[data-id="${CSS.escape(next.id)}"]`)?.focus();
        }
      });
      return li;
    }));
  }

  const o = selectedOrder();
  const btn = $("#main-btn");
  const note = $("#sum-note");
  $("#sum-balance").textContent = state.balance === null ? "—" : money(state.balance);
  delete btn.dataset.action;
  if (!o) {
    $("#sum-title").textContent = "Выберите заказ";
    $("#sum-amount").textContent = $("#sum-due").textContent = "—";
    btn.disabled = true; btn.textContent = "Оплатить"; note.textContent = "";
    renderTopupStatus(null);
    return;
  }
  $("#sum-title").textContent = o.title || o.id;
  $("#sum-amount").textContent = money(o.amount_cents);
  $("#sum-due").textContent = o.status === "paid" ? money(0) : money(o.amount_cents);

  const t = focusTopup(o);
  const stage = topupStage(t);
  const shortfall = o.amount_cents - (state.balance ?? 0);
  note.replaceChildren();
  if (o.status === "paid") {
    btn.textContent = "Заказ оплачен"; btn.disabled = true;
  } else if (stage === "awaiting" || stage === "processing") {
    // Деньги уже ушли оператору: второй раз платить не предлагаем
    btn.textContent = stage === "awaiting" ? "Ожидаем подтверждения…" : "В обработке…";
    btn.disabled = true;
  } else if (shortfall <= 0) {
    btn.textContent = `Оплатить ${moneyShort(o.amount_cents)}`;
    btn.disabled = state.busy;
    btn.dataset.action = "pay";
    note.textContent = "Спишется с внутреннего баланса.";
  } else if (stage === "failed" && orderOfTopup(t) === o.id) {
    btn.textContent = "Попробовать снова";
    btn.disabled = state.busy;
    btn.dataset.action = "topup";
    btn.dataset.amount = String(shortfall);
    note.append(el("span", { class: "warn" }, `Не хватает ${money(shortfall)}.`), ` Будет создано новое пополнение на ${money(shortfall)}.`);
  } else {
    btn.textContent = `Пополнить на ${moneyShort(shortfall)}`;
    btn.disabled = state.busy;
    btn.dataset.action = "topup";
    btn.dataset.amount = String(shortfall);
    note.append(el("span", { class: "warn" }, `Не хватает ${money(shortfall)}.`), " После пополнения заказ останется выбранным.");
  }
  renderTopupStatus(t, o);
  schedulePoll(t);
}

// Статус заявки под кнопкой: спиннер, пока ждём; итог, когда он есть
function renderTopupStatus(t, o) {
  const box = $("#topup-status");
  const stage = topupStage(t);
  const show = (kind, spinner, ...text) => {
    // Не пересобираем блок без изменений, иначе спиннер дёргается при каждом опросе
    const key = [t.id, stage, kind, text.map((x) => (x instanceof Node ? x.textContent : x)).join("")].join("|");
    if (!box.hidden && box.dataset.key === key) return;
    box.dataset.key = key;
    box.hidden = false;
    box.className = "topup-status" + (kind ? " " + kind : "");
    box.replaceChildren(...(spinner ? [el("span", { class: "spinner", "aria-hidden": "true" })] : []), el("span", {}, ...text));
  };
  if (!t || stage === "draft") { box.hidden = true; return; }
  const amount = money(t.amount_cents);
  if (stage === "awaiting") {
    show("pending", true, `Ожидаем подтверждения пополнения на ${amount}…`);
  } else if (stage === "processing") {
    show("pending", true, el("strong", {}, "В обработке. "), `Оплата ${amount} отправлена оператору, ждём подтверждения. Повторно платить не нужно, статус обновится сам.`);
  } else if (stage === "credited") {
    // Итог показываем только для заявки, подтверждённой в этой вкладке
    if (t.id !== state.lastConfirmedId) { box.hidden = true; return; }
    const tail = o && o.status !== "paid" && orderOfTopup(t) === o.id ? ` Заказ «${o.title}» можно оплатить.` : "";
    show("done", false, el("span", { class: "amt-in" }, "+" + amount), ` зачислено${t.credited_via === "reconciliation" ? " (восстановлено сверкой)" : ""}.${tail}`);
  } else if (stage === "failed") {
    show("", false, el("span", { class: "stage-failed" }, "Отклонено. "), `Оператор не принял пополнение на ${amount}, деньги не списаны.`);
  }
}

// Автопроверка конкретной заявки, пока она ждёт зачисления
let pollTimer = null, pollingId = null;
function schedulePoll(t) {
  const stage = topupStage(t);
  if (!t || !(stage === "awaiting" || stage === "processing")) {
    clearTimeout(pollTimer); pollTimer = null; pollingId = null;
    return;
  }
  if (pollingId === t.id && pollTimer) return;
  pollingId = t.id;
  clearTimeout(pollTimer);
  pollTimer = setTimeout(() => pollTopup(t.id), POLL_MS);
}

async function pollTopup(id) {
  pollTimer = null;
  const r = await api("GET", `/api/topups/${enc(id)}`);
  if (r.ok) {
    const i = state.topups.findIndex((x) => x.id === id);
    // Зачисленную заявку не подменяем здесь: переход «не зачислена → зачислена» ловит refresh()
    if (i >= 0 && !r.data.credited) state.topups[i] = r.data;
    // Итог пришёл: перечитываем баланс и заказы
    if (r.data.credited || r.data.status === "failed") { await refresh(); return; }
  }
  if (currentView() === "checkout") renderCheckout(); // «Ожидаем» → «В обработке» по времени
  else schedulePoll(state.topups.find((x) => x.id === id));
}

$("#main-btn").addEventListener("click", () => {
  const btn = $("#main-btn");
  const o = selectedOrder();
  if (!o || btn.disabled) return;
  if (btn.dataset.action === "pay") payOrder(o);
  else if (btn.dataset.action === "topup") topupForOrder(o, Number(btn.dataset.amount));
});

async function payOrder(o) {
  if (state.busy) return;
  state.busy = true; renderCheckout();
  $("#main-btn").textContent = "Оплачиваем…";
  const r = await api("POST", `/api/orders/${enc(o.id)}/pay`, { customer_id: CUSTOMER_ID });
  state.busy = false;
  const box = $("#sum-status");
  if (r.ok) {
    setStatus(box, "paid", checkmark(), el("span", {}, el("strong", {}, "Заказ оплачен. "),
      `«${o.title}»: `, el("span", { class: "amt-out" }, money(-o.amount_cents)), `, остаток ${money(r.data.balance_cents)}.`));
    state.lastConfirmedId = null; sessionStorage.removeItem("lastConfirmed");
  } else if (r.data?.error === "insufficient_funds") {
    setStatus(box, "err", `Недостаточно средств: нужно ${money(o.amount_cents)}, доступно ${money(r.data.balance_cents)}.`);
  } else if (r.data?.error === "already_paid") {
    setStatus(box, "err", "Заказ уже оплачен, повторного списания нет.");
  } else {
    setStatus(box, "err", `Оплата не прошла: ${errText(r)}.`);
  }
  await refresh();
}

// Галочка рисуется один раз: элемент создаётся только после ответа сервера на оплату
function checkmark() {
  const SVGNS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(SVGNS, "svg");
  svg.setAttribute("class", "check"); svg.setAttribute("viewBox", "0 0 20 20"); svg.setAttribute("aria-hidden", "true");
  const c = document.createElementNS(SVGNS, "circle");
  c.setAttribute("cx", "10"); c.setAttribute("cy", "10"); c.setAttribute("r", "9");
  const path = document.createElementNS(SVGNS, "path");
  path.setAttribute("d", "M5.5 10.5l3 3 6-7");
  svg.append(c, path);
  return svg;
}

// Создание заявки: одна на клик, повтор с тем же ключом сервер не дублирует
async function createTopup(amountCents, orderId, idemKey) {
  const body = { customer_id: CUSTOMER_ID, amount_cents: amountCents };
  if (orderId) body.order_id = orderId;
  return api("POST", "/api/topups", body, { "Idempotency-Key": idemKey });
}

async function topupForOrder(o, amountCents) {
  if (state.busy) return;              // второй клик, пока первый запрос в пути
  $("#sum-status").hidden = true;
  // Уже есть неотправленная заявка на эту сумму: открываем её, вторую не создаём
  const draft = draftFor(o, amountCents);
  if (draft) { openDialog({ mode: "topup", topup: draft, orderId: o.id }); return; }
  state.busy = true; renderCheckout();
  $("#main-btn").textContent = "Создаём заявку…";
  const r = await createTopup(amountCents, o.id, newKey());
  state.busy = false;
  if (!r.ok) {
    setStatus($("#sum-status"), "err", `Не удалось создать пополнение: ${errText(r)}.`);
    renderCheckout();
    return;
  }
  topupOrderMemo[r.data.id] = o.id;
  localStorage.setItem("topupOrder", JSON.stringify(topupOrderMemo));
  await refresh();
  openDialog({ mode: "topup", topup: r.data, orderId: o.id });
}

// «Завершить пополнение» из истории: конкретная неотправленная заявка
function finishTopup(t) {
  openDialog({ mode: "topup", topup: t, orderId: orderOfTopup(t) });
}

// ---------- Форма мок-оператора ----------

const dialog = $("#pay-dialog");

function openDialog(d) {
  state.dialog = d;
  $("#pay-error").hidden = true;
  const confirm = $("#pay-confirm");
  confirm.disabled = false; confirm.textContent = "Подтвердить пополнение";
  if (d.mode === "amount") {
    $("#pay-title").textContent = "Пополнение баланса";
    $("#pay-amount-wrap").hidden = false;
    $("#pay-amount").required = true;
    $("#pay-amount").value = d.amount ? (d.amount / 100).toFixed(2) : "";
    $("#pay-fixed").hidden = true;
  } else {
    $("#pay-title").textContent = d.orderId ? `Пополнение для заказа «${orderTitle(d.orderId)}»` : "Пополнение баланса";
    $("#pay-amount-wrap").hidden = true;
    $("#pay-amount").required = false;
    const fixed = $("#pay-fixed");
    fixed.textContent = money(d.topup.amount_cents);
    fixed.hidden = false;
  }
  dialog.showModal();
  if (d.mode === "amount") $("#pay-amount").focus(); else confirm.focus();
}

$("#topup-link").addEventListener("click", () => openDialog({ mode: "amount", amount: 2000 }));
$("#pay-cancel").addEventListener("click", () => { dialog.close(); state.dialog = null; refresh(); });

$("#pay-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const d = state.dialog;
  const confirm = $("#pay-confirm");
  if (!d || confirm.disabled) return;
  const showErr = (msg) => { const e = $("#pay-error"); e.textContent = msg; e.hidden = false; confirm.disabled = false; confirm.textContent = "Подтвердить пополнение"; };
  confirm.disabled = true;

  let topup = d.topup;
  if (d.mode === "amount") {
    const cents = Math.round(Number($("#pay-amount").value) * 100);
    if (!Number.isFinite(cents) || cents <= 0 || cents > 1000000) { showErr("Введите сумму от $0.01 до $10 000."); return; }
    confirm.textContent = "Создаём заявку…";
    d.idemKey ||= newKey();             // повторное нажатие после ошибки не создаёт вторую заявку
    const r = await createTopup(cents, null, d.idemKey);
    if (!r.ok) { showErr(`Не удалось создать заявку: ${errText(r)}.`); return; }
    topup = d.topup = r.data;
    d.mode = "topup";
  }

  confirm.textContent = "Подтверждаем…";
  const r = await api("POST", `/mock/operator/payments/${enc(topup.operator_payment_id)}/complete`,
    { outcome: "succeeded", webhook: "deliver" });
  // Уже завершённый у оператора платёж второй раз не оплачиваем: просто показываем его статус
  const alreadyDone = !r.ok && (r.status === 409 || /already|not_pending/.test(r.data?.error || ""));
  if (!r.ok && !alreadyDone) { showErr(`Оператор не принял подтверждение: ${errText(r)}.`); return; }

  dialog.close();
  state.dialog = null;
  confirmedAt[topup.id] ||= Date.now();
  sessionStorage.setItem("confirmedAt", JSON.stringify(confirmedAt));
  state.lastConfirmedId = topup.id;
  sessionStorage.setItem("lastConfirmed", topup.id);
  const oid = orderOfTopup(topup) || d.orderId;
  if (oid && state.orders.some((o) => o.id === oid)) {
    state.selectedOrderId = oid; sessionStorage.setItem("selectedOrder", oid);
  }
  $("#sum-status").hidden = true;
  if (!state.topups.some((x) => x.id === topup.id)) state.topups.unshift(topup);
  if (currentView() !== "checkout") { location.hash = "#checkout"; return; } // из истории возвращаемся к заказу
  // Сразу показываем «Ожидаем подтверждения», дальше статус этой заявки проверяет опрос
  renderCheckout();
});

// ---------- История ----------

const VIA = { webhook: "вебхук", reconciliation: "восстановлено сверкой", order: "оплата заказа" };
const TOPUP_STATUS = { pending: "ожидает", succeeded: "успешно", failed: "отклонено" };
const STAGE_RU = { draft: "Не отправлена оператору", awaiting: "Ожидаем подтверждения", processing: "В обработке", credited: "Зачислено", failed: "Отклонено" };

async function renderHistory() {
  $("#h-balance").textContent = money(state.balance ?? 0);
  const r = await api("GET", `/api/customers/${enc(CUSTOMER_ID)}/ledger`);
  const rows = r.ok ? [...r.data].sort(byNewest) : [];
  $("#ledger").replaceChildren(...(rows.length ? rows.map((e) => el("tr", {},
    el("td", {}, time(e.created_at)),
    el("td", {}, e.kind === "topup" ? "Пополнение " : `Оплата заказа «${orderTitle(e.ref_id)}» `, el("code", {}, e.ref_id)),
    el("td", {}, el("span", { class: "tag" + (e.source === "reconciliation" ? " recovered" : "") }, VIA[e.source] || e.source)),
    el("td", { class: "num " + (e.amount_cents > 0 ? "amt-in" : "amt-out") }, (e.amount_cents > 0 ? "+" : "") + money(e.amount_cents)),
    el("td", { class: "num" }, money(e.balance_after_cents)))) : [emptyRow(5, "Баланс ещё не менялся")]));

  const open = state.topups.filter((t) => !t.credited);
  $("#h-topups").replaceChildren(...(open.length ? open.map((t) => {
    const stage = topupStage(t);
    let action = null;
    if (stage === "draft") {
      action = el("button", { type: "button" }, "Завершить пополнение");
      action.addEventListener("click", () => finishTopup(t));
    }
    return el("tr", {},
      el("td", {}, time(t.created_at)),
      el("td", { class: "num" }, money(t.amount_cents)),
      el("td", {}, orderOfTopup(t) ? orderTitle(orderOfTopup(t)) : "—"),
      el("td", {}, el("span", { class: "stage-" + stage }, STAGE_RU[stage] || stage)),
      el("td", {}, action));
  }) : [emptyRow(5, "Ожидающих и отклонённых заявок нет")]));

  $("#h-orders").replaceChildren(...(state.orders.length ? state.orders.map((o) => el("tr", {},
    el("td", {}, o.title, " ", el("code", {}, o.id)),
    el("td", { class: "num" }, money(o.amount_cents)),
    el("td", {}, el("span", { class: "tag" + (o.status === "paid" ? " ok" : "") }, ORDER_STATUS[o.status] || o.status)))) : [emptyRow(3, "Заказов нет")]));
}

// ---------- Тест операций ----------

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const clock = (ms) => { const s = Math.max(0, Math.round(ms / 1000)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };
const hhmmss = (iso) => (iso ? new Date(iso).toLocaleTimeString("ru-RU") : "—");

async function renderDemo() {
  await Promise.all([renderSchedule(), renderTech()]);
}

// --- Расписание автосверки ---
let schedule = null;
async function renderSchedule() {
  const r = await api("GET", "/api/reconcile/schedule");
  const p = $("#sched");
  if (!r.ok) { schedule = null; p.textContent = "Расписание сверки недоступно."; return; }
  schedule = r.data;
  const last = schedule.last_run_at ? `Последняя: ${hhmmss(schedule.last_run_at)}${schedule.last_trigger === "manual" ? " (вручную)" : ""}.` : "Сверок ещё не было.";
  if (schedule.interval_seconds && !schedule.next_run_at) { p.textContent = `Автосверка каждые ${schedule.interval_seconds} с. ${last} Сверка идёт прямо сейчас.`; return; }
  if (!schedule.interval_seconds) { p.textContent = `Плановая сверка выключена (RECONCILE_INTERVAL_SECONDS=0): потерянные вебхуки не восстановятся. ${last}`; return; }
  const left = new Date(schedule.next_run_at).getTime() - Date.now();
  p.textContent = `Автосверка каждые ${schedule.interval_seconds} с, без ручного запуска. ${last} Следующая: ${hhmmss(schedule.next_run_at)}${left > 0 ? ` (через ${Math.ceil(left / 1000)} с)` : ", сейчас"}.`;
}
setInterval(() => { if (currentView() === "demo") renderSchedule(); }, 1000);

// --- Форма и план ---
const FAULT_RU = {
  none: "без сбоя",
  transient_before_debit: "временный сбой до списания",
  lost_response_after_debit: "потеря ответа после списания",
  webhook_lost: "потеря вебхука",
  webhook_delay: "задержка вебхука",
  webhook_duplicate: "повторная доставка вебхука",
};
const KIND_RU = { purchase: "Покупка", topup: "Пополнение" };
const STEP_RU = {
  pay_first: "1. оплата первого заказа",
  pay_second_rejected: "2. второй заказ: не хватает денег",
  topup: "3. пополнение",
  pay_second: "4. оплата второго заказа",
};
const CHAIN_RU = { queued: "в очереди", setup: "готовим кошелёк", ready: "кошелёк готов, ждёт старта", running: "выполняет шаги", waiting_credit: "ждёт зачисления", done: "завершил", stopped: "остановлен", failed: "ошибка" };
// cust_op_e0352efb32bcd13f_0001 -> «покупатель 0001»; полный id в подсказке и в списке
const whoShort = (cid) => { const m = /_(\d+)$/.exec(cid || ""); return m ? `покупатель ${m[1]}` : cid; };
const signed = (c) => (c > 0 ? "+" : c < 0 ? "−" : "") + money(Math.abs(c));
const intVal = (id) => { const v = $(id).value.trim(); return /^\d+$/.test(v) ? Number(v) : NaN; };
const mode = () => document.querySelector("input[name=ot-mode]:checked").value;

function readForm() {
  const m = mode();
  let purchases = 0, topups = 0;
  if (m === "purchases") purchases = intVal("#ot-total");
  else if (m === "topups") topups = intVal("#ot-total");
  else { purchases = intVal("#ot-purchases"); topups = intVal("#ot-topups"); }
  const pinText = $("#f-pin-delay").value.trim();
  const pins = m === "mixed" && pinText ? pinText.split(/[\s,;]+/).filter(Boolean).map((x) => (/^\d+$/.test(x) ? Number(x) : NaN)) : [];
  return {
    ...(pins.length ? { fault_pins: { webhook_delay: pins } } : {}),
    mode: m, purchases, topups, concurrency: intVal("#ot-concurrency"),
    faults: {
      purchase: { transient_before_debit: intVal("#f-transient"), lost_response_after_debit: intVal("#f-lostresp") },
      topup: { webhook_lost: intVal("#f-wlost"), webhook_delay: intVal("#f-wdelay"), delay_seconds: intVal("#f-wdelay-s"), webhook_duplicate: intVal("#f-wdup") },
    },
  };
}

// Проверки в браузере дублируют серверные, чтобы ошибка была видна до запуска; окончательно решает сервер
function localErrors(f) {
  const e = [];
  const total = f.purchases + f.topups;
  const nums = [f.purchases, f.topups, f.concurrency, ...Object.values(f.faults.purchase), ...Object.values(f.faults.topup)];
  if (nums.some((n) => !Number.isInteger(n))) e.push("Все поля должны быть целыми неотрицательными числами.");
  if (total < 1) e.push("Нужна хотя бы одна операция.");
  if (total > 5000) e.push(`Всего операций ${total}, максимум 5 000.`);
  if (f.concurrency < 1 || f.concurrency > 500) e.push("«Одновременно» от 1 до 500.");
  if (f.concurrency > total) e.push(`«Одновременно» (${f.concurrency}) не может быть больше общего количества (${total}).`);
  const ps = f.faults.purchase.transient_before_debit + f.faults.purchase.lost_response_after_debit;
  const ts = f.faults.topup.webhook_lost + f.faults.topup.webhook_delay + f.faults.topup.webhook_duplicate;
  if (f.purchases > 0 && ps > 100) e.push(`Сумма процентов сбоев покупок ${ps}% больше 100%.`);
  if (f.topups > 0 && ts > 100) e.push(`Сумма процентов сбоев пополнений ${ts}% больше 100%.`);
  const pins = f.fault_pins?.webhook_delay || [];
  if (pins.some((n) => !Number.isInteger(n) || n < 1)) e.push("Номера покупателей для задержки вебхука: целые числа от 1, через запятую.");
  if (f.topups > 0 && (f.faults.topup.webhook_delay > 0 || pins.length) && !(f.faults.topup.delay_seconds >= 1 && f.faults.topup.delay_seconds <= 60)) e.push("Задержка вебхука от 1 до 60 секунд.");
  return e;
}

function syncFormVisibility() {
  const m = mode();
  $("#ot-total-wrap").hidden = m === "mixed";
  $("#ot-purchases-wrap").hidden = $("#ot-topups-wrap").hidden = m !== "mixed";
  $("#ot-f-purchase").hidden = m === "topups";
  $("#ot-f-topup").hidden = m === "purchases";
  $("#ot-chain-hint").hidden = m !== "mixed";
  $("#ot-pins-wrap").hidden = m !== "mixed";
  const f = readForm();
  $("#ot-total-note").textContent = m === "mixed" && Number.isInteger(f.purchases + f.topups) ? `Всего операций: ${f.purchases + f.topups}` : "";
}

let plan = null, planTimer = null, planSeq = 0;
function schedulePlan() {
  syncFormVisibility();
  clearTimeout(planTimer);
  planTimer = setTimeout(loadPlan, 250);
}

async function loadPlan() {
  const f = readForm();
  const box = $("#ot-plan");
  const errs = localErrors(f);
  const my = ++planSeq;
  plan = null;
  if (errs.length) {
    box.replaceChildren(...errs.map((x) => el("p", { class: "err" }, x)));
    updateRunButton();
    return;
  }
  const r = await api("POST", "/api/optest/plan", f);
  if (my !== planSeq) return;           // пришёл ответ на устаревшую форму
  if (!r.ok) {
    const reasons = r.data?.reasons || (Array.isArray(r.data?.detail) ? r.data.detail.map((d) => d.msg || JSON.stringify(d)) : [errText(r)]);
    box.replaceChildren(...reasons.map((x) => el("p", { class: "err" }, `Сервер не принял настройки: ${x}`)));
    updateRunButton();
    return;
  }
  plan = r.data.plan || r.data;
  const totals = { purchase: plan.purchases, topup: plan.topups };
  const blocks = ["purchase", "topup"].filter((k) => totals[k] > 0).map((k) => {
    const rows = Object.entries(plan.faults[k]).filter(([key]) => key !== "delay_seconds").sort(([a], [b]) => (a === "none") - (b === "none"));
    return el("div", {},
      el("table", {},
        el("thead", {}, el("tr", {}, el("th", {}, k === "purchase" ? `Покупки: ${totals[k]} по ${money(plan.purchase_amount_cents)}` : `Пополнения: ${totals[k]} по ${money(plan.topup_amount_cents)}`), el("th", { class: "num" }, "операций"))),
        el("tbody", {}, rows.map(([key, n]) => el("tr", {}, el("td", {}, FAULT_RU[key] || key), el("td", { class: "num" }, n))))));
  });
  const notes = [];
  if (plan.chains) {
    blocks.unshift(el("p", { style: "grid-column:1/-1;margin:0" },
      el("strong", {}, `Покупателей: ${plan.chains}, у каждого свой кошелёк ${money(plan.chain.initial_balance_cents)}. `),
      `Шаги каждого по порядку: оплата первого заказа ${money(plan.chain.order_cents)} → второй заказ ${money(plan.chain.order_cents)}, штатный отказ → пополнение ${money(plan.chain.topup_cents)} → после зачисления оплата второго заказа. Ожидаемый журнал кошелька: ${plan.chain.expected_ledger_cents.map(signed).join(", ")}, баланс в конце $0.00.`));
    notes.push(`Ожидаемых штатных отказов по нехватке средств: ${plan.expected_rejections} (по одному на покупателя).`);
  } else if (plan.purchases) notes.push(`Стартовый баланс тестового покупателя ${money(plan.initial_balance_cents)}, ожидаемых штатных отказов по нехватке средств: ${plan.expected_rejections ?? 0}.`);
  if (plan.topups) notes.push(`Потерянный вебхук восстанавливает только плановая сверка (каждые ${plan.reconcile_interval_seconds} с); срок ожидания восстановления ${plan.recovery_timeout_seconds} с.`);
  box.replaceChildren(...blocks, ...notes.map((x) => el("p", { class: "muted small", style: "grid-column:1/-1;margin:0" }, x)),
    ...(plan.warnings || []).map((w) => el("p", { class: "err" }, w)));
  updateRunButton();
}

function updateRunButton() {
  $("#ot-run").disabled = !plan || running;
}

$("#ot-form").addEventListener("input", schedulePlan);
$("#ot-form").addEventListener("change", schedulePlan);

// --- Прогон ---
let running = false, runId = null, cursor = 0, runPlan = null;
const faultSeen = {};           // тип сбоя -> множество op_id, которые реально прошли через «Сбой»
const ops = new Map();          // op_id -> последнее событие
const COLS = [
  ["sent", "Отправлены"], ["processing", "В обработке"], ["fault", "Сбой"], ["recovering", "Восстановление"],
  ["done", "Выполнены"], ["not_recovered", "Не восстановлены"], ["rejected", "Штатные отказы"],
];
let CARDS_PER_COL = 8;           // в небольших прогонах (до 200 операций) в колонке видны все карточки
let colOrder = {};              // state -> массив op_id, новые в конце
// Карточки переиспользуются: перерисовывается только карточка, у которой пришло новое событие
const cardEls = new Map();      // op_id -> {seq, node}
// Когда карточка реально появилась в новой колонке на экране: op_id -> {state: время отрисовки, Date.now()}
const cardMoved = new Map();
const evInfo = new Map();       // op_id -> {state: {ts: серверное время события, recv: когда браузер его получил}}
let clockOffset = null;         // {ms: серверные часы минус часы браузера, rtt}
// События читаются длинным опросом: сервер держит запрос до первого нового события (не дольше 1 с).
// После ответа с событиями короткая пауза, чтобы большой прогон не превращался в поток запросов по одному событию.
const EVENTS_WAIT_MS = 1000, EVENTS_GAP_MS = 50;

function resetBoard() {
  for (const k of Object.keys(faultSeen)) delete faultSeen[k];
  ops.clear(); cardEls.clear(); cardMoved.clear(); evInfo.clear(); clockOffset = null; colOrder = Object.fromEntries(COLS.map(([k]) => [k, []]));
  $("#ot-board").replaceChildren(...COLS.map(([k, title]) =>
    el("div", { class: "col c-" + k, "data-col": k }, el("h3", {}, title, el("b", { "data-count": k }, "0")), el("div", { class: "cards" }))));
  $("#ot-summary").hidden = true;
  $("#ot-list").replaceChildren(); $("#ot-list-count").textContent = "";
  $("#ot-chains").hidden = true; $("#ot-chains-wrap").hidden = true; $("#ot-timeline-wrap").hidden = true; tl = null;
  $("#ot-chains-list").replaceChildren(); $("#ot-chains-count").textContent = "";
}

function resultText(e) {
  if (e.result) return e.result;
  if (e.credited_via) return e.credited_via === "reconciliation" ? "зачислено плановой сверкой" : "зачислено вебхуком";
  return "";
}

function card(e, fresh) {
  return el("div", { class: "card" + (fresh ? " fresh" : "") },
    el("span", { class: "id" }, e.op_id),
    e.customer_id && e.chain_id ? el("span", { class: "who", title: e.customer_id }, whoShort(e.customer_id)) : null,
    el("span", { class: "kind" }, `${KIND_RU[e.kind] || e.kind} ${money(e.amount_cents)}`),
    e.step && STEP_RU[e.step] ? el("span", { class: "step" }, STEP_RU[e.step]) : null,
    e.fault && e.fault !== "none" ? el("span", { class: "fault" }, FAULT_RU[e.fault] || e.fault) : null,
    resultText(e) ? el("span", { class: "res" }, resultText(e)) : null);
}

function applyEvents(events, counters, recvLocal) {
  const touched = new Set();
  for (const e of events) {
    const info = evInfo.get(e.op_id) || {};
    if (!(e.state in info)) info[e.state] = { ts: e.ts, recv: recvLocal };
    evInfo.set(e.op_id, info);
    if (e.state === "fault" && e.fault && e.fault !== "none") (faultSeen[e.fault] ||= new Set()).add(e.op_id);
    const prev = ops.get(e.op_id);
    if (prev && prev.state !== e.state) {
      const arr = colOrder[prev.state]; const i = arr ? arr.indexOf(e.op_id) : -1;
      if (i >= 0) arr.splice(i, 1);
      touched.add(prev.state);
    }
    ops.set(e.op_id, { ...prev, ...e });
    const arr = colOrder[e.state] || (colOrder[e.state] = []);
    const j = arr.indexOf(e.op_id); if (j >= 0) arr.splice(j, 1);
    arr.push(e.op_id);
    if (arr.length > 400) arr.splice(0, arr.length - 400);
    touched.add(e.state);
  }
  const placed = [];
  for (const k of touched) {
    const col = document.querySelector(`[data-col="${k}"] .cards`);
    if (!col) continue;
    const last = (colOrder[k] || []).slice(-CARDS_PER_COL).reverse();
    const nodes = last.map((id) => {
      const e = ops.get(id);
      let c = cardEls.get(id);
      if (!c || c.seq !== e.seq) {            // новое событие: только эту карточку строим заново
        c = { seq: e.seq, node: card(e, true) };
        cardEls.set(id, c);
        placed.push([id, e.state]);
      }
      return c.node;
    });
    // Меняем детей колонки, только если список действительно изменился
    const same = nodes.length === col.children.length && nodes.every((n, i) => col.children[i] === n);
    if (!same) col.replaceChildren(...nodes);
  }
  // Ушедшие с доски карточки больше не держим
  if (cardEls.size > COLS.length * CARDS_PER_COL * 4) {
    const visible = new Set(COLS.flatMap(([k]) => (colOrder[k] || []).slice(-CARDS_PER_COL)));
    for (const id of cardEls.keys()) if (!visible.has(id)) cardEls.delete(id);
  }
  // Время, когда карточка реально видна в новой колонке: после ближайшей отрисовки кадра
  if (placed.length) requestAnimationFrame(() => {
    const t = Date.now();
    for (const [id, st] of placed) { const m = cardMoved.get(id) || {}; if (!(st in m)) m[st] = t; cardMoved.set(id, m); }
  });
  // Счётчики берём с сервера: он знает про все операции, а не только про пришедшие события
  for (const [k] of COLS) {
    const n = counters?.[k] ?? (colOrder[k] || []).length;
    document.querySelector(`[data-count="${k}"]`).textContent = n;
  }
  renderChainCounters(counters);
}

// Строка над доской: где сейчас покупатели (только смешанный запуск)
function renderChainCounters(c) {
  const box = $("#ot-chains");
  const ch = c?.chains;
  if (!ch || !ch.planned) { box.hidden = true; return; }
  box.hidden = false;
  box.replaceChildren(
    el("strong", {}, `Покупателей ${ch.planned}`),
    ` · кошельков подготовлено: ${c.wallets_prepared ?? 0} из ${ch.planned}` +
    ` · сейчас внутри цепочки: ${c.wallets_active ?? 0}` +
    (ch.setup ? ` · готовим кошелёк: ${ch.setup}` : "") + (ch.ready ? ` · готовы и ждут старта: ${ch.ready}` : "") +
    ` · выполняют шаги: ${ch.running ?? 0} · ждут зачисления: ${ch.waiting_credit ?? 0}` +
    ` · завершили: ${ch.done ?? 0}` + (ch.queued ? ` · в очереди: ${ch.queued}` : "") +
    (ch.stopped ? ` · остановлены: ${ch.stopped}` : "") + (ch.failed ? ` · ошибка: ${ch.failed}` : ""));
}

$("#ot-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  if (running || !plan) return;
  const f = readForm();
  running = true; updateRunButton();
  $("#ot-status").textContent = "Запускаем…";
  const r = await api("POST", "/api/optest/runs", f);
  if (!r.ok && !(r.status === 409 && r.data?.run_id)) {
    running = false; updateRunButton();
    $("#ot-status").textContent = `Прогон не запущен: ${(r.data?.reasons || []).join("; ") || errText(r)}.`;
    return;
  }
  // Уже идёт другой прогон: показываем его, а не запускаем второй
  if (!r.ok) $("#ot-status").textContent = "Уже идёт другой прогон, показываем его.";
  runId = r.data.run_id; cursor = 0;
  runPlan = r.ok ? r.data.plan : null;
  $("#ot-board-wrap").hidden = false;
  const plannedOps = runPlan?.total ?? (f.purchases + f.topups);
  CARDS_PER_COL = plannedOps <= 200 ? Infinity : 8;
  resetBoard();
  document.querySelectorAll("#ot-board .cards").forEach((c) => c.classList.toggle("all", CARDS_PER_COL === Infinity));
  $("#ot-stop").disabled = false;
  const started = Date.now();
  let st = null, misses = 0;
  while (true) {
    const tReq = Date.now();
    const g = await api("GET", `/api/optest/runs/${enc(runId)}/events?after=${cursor}&limit=1000&wait_ms=${EVENTS_WAIT_MS}`);
    const tResp = Date.now();
    if (g.ok) {
      misses = 0;
      st = g.data;
      // Сдвиг часов: server_now против середины запроса, берём замер с самым коротким запросом
      if (st.server_now) {
        const sample = { ms: parseTs(st.server_now) - (tReq + tResp) / 2, rtt: tResp - tReq };
        if (!clockOffset || sample.rtt < clockOffset.rtt) clockOffset = sample;
      }
      applyEvents(st.events || [], st.counters, tResp);
      cursor = st.next_after ?? (st.events?.length ? st.events[st.events.length - 1].seq : cursor);
      const c = st.counters || {};
      const label = { running: "идёт", stopping: "отправка остановлена, досчитываем отправленные", done: "завершён", stopped: "остановлен", failed: "ошибка" }[st.status] || st.status;
      $("#ot-status").textContent = `Прогон ${label} · ${clock(Date.now() - started)} · отправлено ${c.sent_total ?? 0} из ${c.planned ?? "—"}` +
        (c.not_sent ? `, не отправлено ${c.not_sent}` : "") +
        (st.status === "running" && st.summary?.submit_duration_ms != null ? ` · все заявки отправлены за ${secs(st.summary.submit_duration_ms)}, ждём вебхуки и сверку` : "") +
        (st.phase ? ` · ${st.phase}` : "");
      // Ждём, пока сервер закончит и события догоним до конца
      if (!["running", "stopping"].includes(st.status) && !st.has_more) break;
    } else if (++misses >= 10) {
      $("#ot-status").textContent = `Сервер перестал отвечать о ходе прогона (${errText(g)}). Результат можно посмотреть позже по списку.`;
      break;
    }
    if (!g.ok) await sleep(500); else if (!st?.has_more && st?.events?.length) await sleep(EVENTS_GAP_MS);
  }
  running = false; updateRunButton();
  $("#ot-stop").disabled = true;
  if (st) renderSummary(st);
  if (st?.summary?.chains_planned) { $("#ot-chains-wrap").hidden = false; loadChains(false); }
  loadTimeline();
  refresh();
});

$("#ot-stop").addEventListener("click", async (ev) => {
  if (!runId) return;
  ev.currentTarget.disabled = true;
  const r = await api("POST", `/api/optest/runs/${enc(runId)}/stop`);
  if (!r.ok) { ev.currentTarget.disabled = false; $("#ot-status").textContent = `Остановить не удалось: ${errText(r)}.`; }
});

// Время операций отдельно без сбоев и со сбоями: от занятия слота до конечного состояния,
// включая повторы, ожидание вебхука и плановой сверки; подготовка кошельков не входит
function latencyTable(s) {
  const groups = [["без сбоев", s.latency_no_fault], ["со сбоями", s.latency_with_fault]];
  if (!groups.some(([, g]) => g)) return null;
  const ms = (v) => (v == null ? "—" : `${Math.round(v).toLocaleString("ru-RU")} мс`);
  const part = (g) => (g && g.count ? `${g.count}: ${ms(g.p50_ms)} / ${ms(g.p95_ms)}` : "—");
  return el("table", { class: "latency" },
    el("caption", {}, "Время операций: от отправки до конечного состояния, включая повторы, ожидание вебхука и сверки"),
    el("thead", {}, el("tr", {},
      el("th", {}, "Операции"), el("th", { class: "num" }, "Количество"), el("th", { class: "num" }, "p50"), el("th", { class: "num" }, "p95"),
      el("th", { class: "num" }, "Покупки: шт., p50 / p95"), el("th", { class: "num" }, "Пополнения: шт., p50 / p95"))),
    el("tbody", {}, groups.map(([name, g]) => el("tr", {},
      el("td", {}, name), el("td", { class: "num" }, g?.count ?? 0), el("td", { class: "num" }, ms(g?.p50_ms)), el("td", { class: "num" }, ms(g?.p95_ms)),
      el("td", { class: "num" }, part(g?.purchase)), el("td", { class: "num" }, part(g?.topup))))));
}

// Длительность в секундах с одной цифрой после запятой: 3,5 с
const secs = (ms) => (ms == null ? null : `${(ms / 1000).toLocaleString("ru-RU", { minimumFractionDigits: 1, maximumFractionDigits: 1 })} с`);

function renderSummary(st) {
  const s = st.summary || {};
  const box = $("#ot-summary");
  box.hidden = false;
  const cell = (dt, dd) => el("div", {}, el("dt", {}, dt), el("dd", {}, dd ?? "—"));
  // Назначено: план сервера. Фактически: операции, которые сервер реально провёл через состояние «Сбой»
  const fa = {}, fx = {};
  const p = runPlan || st.plan;
  const stopped = st.status === "stopped";
  for (const k of ["purchase", "topup"]) for (const [f, n] of Object.entries(p?.faults?.[k] || {})) if (f !== "none" && f !== "delay_seconds" && n > 0) fa[f] = 0;
  // После остановки сравниваем только отправленные операции: у неотправленных сбой не мог случиться
  if (stopped) { for (const o of ops.values()) if (o.fault in fa) fa[o.fault]++; }
  else for (const k of ["purchase", "topup"]) for (const [f, n] of Object.entries(p?.faults?.[k] || {})) if (f in fa) fa[f] = n;
  for (const f of Object.keys(fa)) fx[f] = faultSeen[f]?.size ?? 0;
  const faultRows = Object.keys(fa);
  const faultsMatch = faultRows.every((k) => fa[k] === fx[k]);
  const ok = s.balance_ok && s.ledger_ok && !s.double_charges && !s.double_credits && !s.not_recovered;
  box.replaceChildren(
    el("h2", {}, st.status === "stopped" ? "Итог (отправка была остановлена)" : "Итог"),
    el("dl", { class: "grid" },
      cell("Прошли сразу", s.done_immediately),
      cell("Восстановились", s.recovered),
      cell("Не восстановлены", s.not_recovered),
      cell("Штатные отказы", s.rejected_expected),
      cell("Двойных списаний / зачислений", `${s.double_charges ?? "—"} / ${s.double_credits ?? "—"}`),
      cell("Зачислено: вебхук / сверка", `${s.credited_by_webhook ?? "—"} / ${s.credited_by_reconciliation ?? "—"}`),
      cell("Все заявки отправлены и получили ответ API за", secs(s.submit_duration_ms)),
      cell("Последняя операция завершилась через", secs(s.complete_duration_ms)),
      ...(s.chains_planned ? [
        cell("Разных кошельков участвовало", s.wallets_used),
        cell("Кошельки подготовлены заранее за", secs(s.prepare_duration_ms)),
        cell("Пик: покупателей внутри цепочки одновременно", s.max_wallets_active),
        cell("Цепочки сошлись: −80, +60, −80, баланс 0", `${s.chains_ok ?? "—"} из ${s.chains_planned}`),
        cell("Цепочки не сошлись", s.chains_mismatch),
      ] : [])),
    s.chains_planned ? el("p", { class: s.chains_mismatch ? "chain-bad" : "" },
      s.chains_mismatch
        ? `Не сошлись цепочки: ${(s.chains_mismatch_ids || []).slice(0, 20).join(", ")}${(s.chains_mismatch_ids || []).length > 20 ? " и другие" : ""}. Подробно в списке «Покупатели и их цепочки».`
        : `У всех ${s.chains_ok} покупателей${s.chains_stopped ? ", прошедших цепочку до конца," : ""} журнал кошелька ровно −$80.00, +$60.00, −$80.00 и баланс $0.00.` +
          (s.chains_stopped ? ` Остановлено до конца цепочки: ${s.chains_stopped}.` : "")) : null,
    faultRows.length ? el("table", {},
      el("thead", {}, el("tr", {}, el("th", {}, "Сбой"), el("th", { class: "num" }, stopped ? "Назначено среди отправленных" : "Назначено"), el("th", { class: "num" }, "Фактически"))),
      el("tbody", {}, faultRows.map((k) => el("tr", {}, el("td", {}, FAULT_RU[k] || k), el("td", { class: "num" }, fa[k] ?? "—"), el("td", { class: "num" }, fx[k] ?? "—"))))) : null,
    latencyTable(s),
    el("p", {}, el("strong", {}, ok ? "Баланс и журнал сошлись. " : "Есть расхождение. "),
      `Баланс ${money(s.balance_cents ?? 0)} при ожидаемом ${money(s.expected_balance_cents ?? 0)}: ${s.balance_ok ? "сошёлся" : "не сошёлся"}, журнал: ${s.ledger_ok ? "сошёлся" : "не сошёлся"}` +
      (s.recovered_late ? `, восстановлено после срока ожидания: ${s.recovered_late}` : "") +
      (faultRows.length ? `, назначенные и фактические сбои ${faultsMatch ? "совпали" : "не совпали"}` : "") +
      (s.p50_ms != null ? `. Время операций в целом: p50 ${Math.round(s.p50_ms)} мс, p95 ${Math.round(s.p95_ms)} мс.` : ".")));
}

// --- Полный список по фильтру ---
let listOffset = 0;
async function loadList(append) {
  if (!runId) return;
  if (!append) listOffset = 0;
  const q = new URLSearchParams({ limit: "100", offset: String(listOffset) });
  if ($("#ot-filter-state").value) q.set("state", $("#ot-filter-state").value);
  if ($("#ot-filter-kind").value) q.set("kind", $("#ot-filter-kind").value);
  if ($("#ot-filter-customer").value.trim()) q.set("customer_id", $("#ot-filter-customer").value.trim());
  const r = await api("GET", `/api/optest/runs/${enc(runId)}/ops?${q}`);
  if (!r.ok) { $("#ot-list-count").textContent = `Не загрузилось: ${errText(r)}.`; return; }
  const items = r.data.items || r.data;
  const total = r.data.total ?? items.length;
  const STATE_RU = Object.fromEntries(COLS);
  const rows = items.map((o) => el("tr", {},
    el("td", {}, el("code", {}, o.op_id)),
    el("td", {}, o.customer_id ? el("code", {}, o.customer_id) : "—"),
    el("td", {}, (KIND_RU[o.kind] || o.kind) + (o.step && STEP_RU[o.step] ? `, ${STEP_RU[o.step]}` : "")),
    el("td", { class: "num" }, money(o.amount_cents)),
    el("td", {}, FAULT_RU[o.fault] || o.fault || "—"),
    el("td", {}, STATE_RU[o.state] || o.state),
    el("td", {}, resultText(o) || "—")));
  if (append) $("#ot-list").append(...rows); else $("#ot-list").replaceChildren(...rows);
  listOffset += items.length;
  $("#ot-list-count").textContent = `Показано ${listOffset} из ${total}`;
  $("#ot-list-more").hidden = listOffset >= total;
}
$("#ot-list-load").addEventListener("click", () => loadList(false));

// --- Покупатели и их цепочки (смешанный запуск) ---
let chainsOffset = 0;
async function loadChains(append) {
  if (!runId) return;
  if (!append) chainsOffset = 0;
  const q = new URLSearchParams({ limit: "100", offset: String(chainsOffset) });
  const f = $("#ot-chains-filter").value;
  if (f) { const [k, v] = f.split("="); q.set(k, v); }
  const r = await api("GET", `/api/optest/runs/${enc(runId)}/chains?${q}`);
  if (!r.ok) { $("#ot-chains-count").textContent = `Не загрузилось: ${errText(r)}.`; return; }
  const items = r.data.items || [];
  const rows = items.map((c) => el("tr", {},
    el("td", {}, el("code", {}, c.customer_id)),
    el("td", {}, c.chain_id),
    el("td", {}, (CHAIN_RU[c.status] || c.status) + (c.step && c.status !== "done" ? `, шаг: ${STEP_RU[c.step] || c.step}` : "") + (c.reason ? ` (${c.reason})` : "")),
    el("td", {}, c.ledger_cents ? c.ledger_cents.map(signed).join(", ") : "—"),
    el("td", { class: "num" }, c.balance_cents == null ? "—" : money(c.balance_cents)),
    el("td", { class: c.ok === false ? "chain-bad" : "" }, c.ok == null ? "—" : c.ok ? "да" : "нет")));
  if (append) $("#ot-chains-list").append(...rows); else $("#ot-chains-list").replaceChildren(...rows);
  chainsOffset += items.length;
  $("#ot-chains-count").textContent = `Показано ${chainsOffset} из ${r.data.total ?? items.length}`;
  $("#ot-chains-more").hidden = chainsOffset >= (r.data.total ?? 0);
}
$("#ot-chains-load").addEventListener("click", () => loadChains(false));
$("#ot-chains-more").addEventListener("click", () => loadChains(true));
$("#ot-list-more").addEventListener("click", () => loadList(true));

// --- Хронология прогона: запросы в полёте, дорожки покупателей, четыре момента ---
// Серверное время ISO с микросекундами -> миллисекунды (дробная часть сохраняется)
function parseTs(iso) {
  if (!iso) return null;
  const m = /^(.*T\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$/.exec(iso);
  if (!m) return Date.parse(iso);
  return Date.parse(m[1] + m[3]) + (m[2] ? Number(m[2]) * 1000 : 0);
}
const SVGNS = "http://www.w3.org/2000/svg";
function svg(tag, attrs = {}, ...children) {
  const n = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) n.setAttribute(k, v);
  for (const c of children.flat()) if (c != null) n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return n;
}
const fmtMs = (v) => (v == null || Number.isNaN(v) ? "—" : Math.round(v).toLocaleString("ru-RU"));
const custNo = (cid) => { const m = /_(\d+)$/.exec(cid || ""); return m ? Number(m[1]) : null; };

let tl = null;   // {timeline, ops, base, end}
async function loadTimeline() {
  if (!runId) return;
  const t = await api("GET", `/api/optest/runs/${enc(runId)}/timeline?max_points=5000`);
  if (!t.ok) return;
  const all = [];
  for (let off = 0; off < 5000; off += 1000) {
    const r = await api("GET", `/api/optest/runs/${enc(runId)}/ops?limit=1000&offset=${off}`);
    if (!r.ok) break;
    all.push(...(r.data.items || []));
    if (all.length >= (r.data.total ?? 0)) break;
  }
  const base = parseTs(t.data.sending_started_at);
  let end = 0;
  for (const s of ["inflight", "waiting_credit", "active_chains"]) for (const p of t.data[s] || []) end = Math.max(end, p.t_ms);
  for (const o of all) if (o.finished_at) end = Math.max(end, parseTs(o.finished_at) - base);
  tl = { timeline: t.data, ops: all, base, end: Math.max(end, 1) };
  $("#ot-timeline-wrap").hidden = false;
  // По умолчанию в таблице моментов: первый покупатель, закреплённые сбои и первый из второй «пачки»
  const pins = runPlan?.fault_pins ? Object.values(runPlan.fault_pins).flat() : [];
  const conc = t.data.concurrency || 1;
  const chains = runPlan?.chains || 0;
  const who = [...new Set([1, ...pins, ...(chains > conc ? [conc + 1] : [])])];
  if (!$("#ot-tl-who").value) $("#ot-tl-who").value = chains ? who.join(", ") : "";
  renderTimeline();
}

function tlRange() { const v = Number($("#ot-tl-range").value); return v > 0 ? Math.min(v, tl.end) : tl.end; }

function renderTimeline() {
  if (!tl) return;
  const maxT = tlRange();
  const d = tl.timeline;
  $("#ot-tl-note").textContent = `Прогон длился ${fmtMs(tl.end)} мс, лимит одновременных запросов ${d.concurrency}, пик в полёте ${d.max_inflight}` + (d.thinned ? " (точки графика прорежены, пики сохранены)" : "");
  renderInflightChart(d, maxT);
  renderLanes(maxT);
  renderMoments();
}

// Ступенчатый график: n держится до следующего изменения
function stepPath(points, x, y, maxT) {
  if (!points?.length) return "";
  let dd = `M${x(0)},${y(0)}`; let prev = 0;
  for (const p of points) {
    if (p.t_ms > maxT) break;
    dd += `H${x(p.t_ms)}V${y(p.n)}`; prev = p.n;
  }
  return dd + `H${x(maxT)}`;
}
function valueAt(points, t) { let n = 0; for (const p of points || []) { if (p.t_ms > t) break; n = p.n; } return n; }

const SERIES = [
  ["inflight", "запросов в полёте", "#111111", null],
  ["waiting_credit", "пополнений ждут зачисления", "#2563eb", null],
  ["active_chains", "покупателей внутри цепочки", "#a3a3a3", "4 3"],
];
function renderInflightChart(d, maxT) {
  const W = 1000, H = 220, L = 40, R = 10, T = 10, B = 26;
  const series = SERIES.filter(([k]) => d[k]);
  let yMax = d.concurrency || 1;
  for (const [k] of series) for (const p of d[k]) if (p.t_ms <= maxT) yMax = Math.max(yMax, p.n);
  const x = (t) => L + (t / maxT) * (W - L - R);
  const y = (n) => T + (1 - n / yMax) * (H - T - B);
  const ticks = niceTicks(maxT, 8), yTicks = niceTicks(yMax, 4);
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Запросы в полёте по времени" },
    yTicks.map((v) => [svg("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: "#f0f0f0" }), svg("text", { x: L - 6, y: y(v) + 4, "text-anchor": "end", fill: "#737373" }, v)]),
    ticks.map((v) => svg("text", { x: x(v), y: H - 8, "text-anchor": "middle", fill: "#737373" }, v >= 1000 ? `${(v / 1000).toLocaleString("ru-RU")} с` : `${v} мс`)),
    svg("line", { x1: L, x2: W - R, y1: y(d.concurrency), y2: y(d.concurrency), stroke: "#b91c1c", "stroke-dasharray": "2 3" }),
    svg("text", { x: W - R, y: y(d.concurrency) - 4, "text-anchor": "end", fill: "#b91c1c" }, `лимит ${d.concurrency}`),
    series.map(([k, , color, dash]) => svg("path", { d: stepPath(d[k], x, y, maxT), fill: "none", stroke: color, "stroke-width": 2, "stroke-dasharray": dash })));
  const cross = svg("line", { y1: T, y2: H - B, stroke: "#d4d4d4", visibility: "hidden" });
  root.append(cross);
  const box = $("#ot-tl-chart");
  const tip = el("div", { class: "tl-tip", hidden: true });
  box.replaceChildren(root, tip);
  $("#ot-tl-legend").replaceChildren(...series.map(([, name, color]) => el("span", {}, el("i", { style: `background:${color}` }), name)));
  root.addEventListener("mousemove", (ev) => {
    const r = root.getBoundingClientRect();
    const px = ((ev.clientX - r.left) / r.width) * W;
    if (px < L || px > W - R) { tip.hidden = true; cross.setAttribute("visibility", "hidden"); return; }
    const t = ((px - L) / (W - L - R)) * maxT;
    cross.setAttribute("x1", px); cross.setAttribute("x2", px); cross.setAttribute("visibility", "visible");
    tip.hidden = false;
    tip.replaceChildren(el("div", {}, el("strong", {}, `${fmtMs(t)} мс`)), ...series.map(([k, name]) => el("div", {}, `${name}: ${valueAt(d[k], t)}`)));
    tip.style.left = Math.min(ev.clientX - r.left + 12, r.width - 220) + "px"; tip.style.top = "8px";
  });
  root.addEventListener("mouseleave", () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); });
}
function niceTicks(max, n) {
  const raw = max / n, mag = 10 ** Math.floor(Math.log10(raw || 1));
  const step = [1, 2, 5, 10].map((k) => k * mag).find((s) => s >= raw) || mag;
  const out = []; for (let v = 0; v <= max + 1e-9; v += step) out.push(Math.round(v)); return out;
}

// Дорожки: строка на покупателя (до 60), полосы запросов и ожидание зачисления
function renderLanes(maxT) {
  const byCust = new Map();
  for (const o of tl.ops) { if (!o.customer_id) continue; (byCust.get(o.customer_id) || byCust.set(o.customer_id, []).get(o.customer_id)).push(o); }
  const box = $("#ot-tl-lanes");
  if (!byCust.size) { box.replaceChildren(el("p", { class: "muted small" }, "Дорожки есть только в смешанном запуске: там у каждого покупателя свой кошелёк.")); return; }
  const custs = [...byCust.keys()].sort((a, b) => custNo(a) - custNo(b)).slice(0, 60);
  const W = 1000, L = 40, R = 10, ROW = 12, T = 4;
  const H = T + custs.length * ROW + 22;
  const x = (t) => L + (Math.min(t, maxT) / maxT) * (W - L - R);
  const rel = (iso) => parseTs(iso) - tl.base;
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Шаги покупателей по времени" });
  const tip = el("div", { class: "tl-tip", hidden: true });
  custs.forEach((cid, i) => {
    const yy = T + i * ROW;
    root.append(svg("text", { x: L - 6, y: yy + 9, "text-anchor": "end", fill: "#737373" }, custNo(cid)));
    root.append(svg("line", { x1: L, x2: W - R, y1: yy + ROW / 2, y2: yy + ROW / 2, stroke: "#f5f5f5" }));
    for (const o of byCust.get(cid)) {
      const log = o.attempts_log || [];
      // Ожидание зачисления: от последнего ответа запросов пополнения до конца операции
      if (o.kind === "topup" && log.length && o.finished_at) {
        const a = rel(log[log.length - 1].response_at), b = rel(o.finished_at);
        if (a < maxT && b - a > 1) root.append(svg("line", { x1: x(a), x2: x(b), y1: yy + ROW / 2, y2: yy + ROW / 2, stroke: "#93c5fd", "stroke-width": 2 }));
      }
      for (const at of log) {
        const a = rel(at.sent_at), b = rel(at.response_at ?? o.finished_at);
        if (a > maxT) continue;
        const color = o.state === "rejected" && o.kind === "purchase" ? "#a3a3a3" : at.step_request === "pay" ? "#111111" : "#2563eb";
        const r = svg("rect", { x: x(a), y: yy + 2, width: Math.max(x(b) - x(a), 1.5), height: ROW - 4, rx: 2, fill: color });
        r.addEventListener("mousemove", (ev) => {
          const bb = box.getBoundingClientRect();
          tip.hidden = false;
          tip.replaceChildren(el("div", {}, el("strong", {}, `покупатель ${custNo(cid)}`), ` · ${STEP_RU[o.step] || o.step}`),
            el("div", {}, `${o.op_id}, ${at.step_request}: ушёл ${fmtMs(a)} мс, ответ ${fmtMs(b)} мс, HTTP ${at.http_status}`));
          tip.style.left = Math.min(ev.clientX - bb.left + 12, bb.width - 380) + "px"; tip.style.top = (ev.clientY - bb.top + 12) + "px";
        });
        r.addEventListener("mouseleave", () => { tip.hidden = true; });
        root.append(r);
      }
    }
  });
  for (const v of niceTicks(maxT, 8)) root.append(svg("text", { x: x(v), y: H - 6, "text-anchor": "middle", fill: "#737373" }, v >= 1000 ? `${(v / 1000).toLocaleString("ru-RU")} с` : `${v} мс`));
  box.replaceChildren(root, tip);
  if (byCust.size > 60) box.append(el("p", { class: "muted small" }, `Показаны первые 60 покупателей из ${byCust.size}.`));
}

// Четыре момента по операциям выбранных покупателей
function renderMoments() {
  const want = new Set($("#ot-tl-who").value.split(/[\s,;]+/).filter((x) => /^\d+$/.test(x)).map(Number));
  const rows = tl.ops.filter((o) => (want.size ? want.has(custNo(o.customer_id)) : true)).slice(0, want.size ? 400 : 20);
  const off = clockOffset?.ms ?? 0;
  $("#ot-tl-clock").textContent = clockOffset
    ? `Часы браузера сдвинуты относительно сервера на ${fmtMs(off)} мс (замер по запросу ${fmtMs(clockOffset.rtt)} мс, точность ±${fmtMs(clockOffset.rtt / 2)} мс).`
    : "Сервер не прислал своё время, считаем часы браузера и сервера одинаковыми.";
  const rel = (iso) => (iso ? parseTs(iso) - tl.base : null);
  const relLocal = (t) => (t == null ? null : t + off - tl.base);
  const order = { pay_first: 0, pay_second_rejected: 1, topup: 2, pay_second: 3 };
  rows.sort((a, b) => (custNo(a.customer_id) - custNo(b.customer_id)) || ((order[a.step] ?? 0) - (order[b.step] ?? 0)) || (a.index - b.index));
  $("#ot-tl-moments").replaceChildren(...rows.map((o) => {
    const log = o.attempts_log || [];
    const first = log[0], last = log[log.length - 1];
    const fin = evInfo.get(o.op_id)?.[o.state];
    const status = rel(fin?.ts ?? o.finished_at);
    const recv = relLocal(fin?.recv);
    const moved = relLocal(cardMoved.get(o.op_id)?.[o.state]);
    const lag = moved != null && status != null ? moved - status : null;
    return el("tr", {},
      el("td", {}, o.customer_id ? `№ ${custNo(o.customer_id)}` : "—"),
      el("td", {}, (STEP_RU[o.step] || KIND_RU[o.kind] || o.kind) + (o.fault && o.fault !== "none" ? `, ${FAULT_RU[o.fault] || o.fault}` : "") + (log.length > 1 ? `, запросов: ${log.length}` : "")),
      el("td", { class: "num" }, fmtMs(rel(first?.sent_at))),
      el("td", { class: "num" }, fmtMs(rel(last?.response_at))),
      el("td", { class: "num" }, fmtMs(status)),
      el("td", { class: "num" }, fmtMs(rel(o.db_recorded_at))),
      el("td", { class: "num" }, fmtMs(recv)),
      el("td", { class: "num" }, moved == null ? "не показана" : fmtMs(moved)),
      el("td", { class: "num" + (lag > 1000 ? " slow" : "") }, lag == null ? "—" : `${fmtMs(lag)}`));
  }));
}
$("#ot-tl-range").addEventListener("change", renderTimeline);
$("#ot-tl-show").addEventListener("click", () => tl && renderMoments());

// --- Технические детали (только чтение) ---
async function renderTech() {
  const [runs, hooks] = await Promise.all([api("GET", "/api/reconciliations?limit=10"), api("GET", "/api/webhooks/events?limit=30")]);
  const rr = runs.ok ? runs.data : [];
  $("#d-runs").replaceChildren(...(rr.length ? rr.map((x) => el("tr", {},
    el("td", {}, time(x.started_at)),
    el("td", {}, x.trigger === "scheduled" ? "по расписанию" : x.trigger === "manual" ? "вручную" : x.trigger),
    el("td", { class: "num" }, x.checked ?? "—"),
    el("td", { class: "num" }, (x.recovered || []).length),
    el("td", {}, (x.anomalies || []).length ? JSON.stringify(x.anomalies) : "—"))) : [emptyRow(5, "Сверок ещё не было")]));
  const RESULT_RU = { credited: "зачислено", already_credited: "уже зачислено, баланс не изменился", failed: "отказ учтён", invalid_signature: "подпись неверна, отклонено" };
  const hh = hooks.ok ? hooks.data : [];
  $("#d-webhooks").replaceChildren(...(hh.length ? hh.map((w) => el("tr", {},
    el("td", {}, time(w.received_at)),
    el("td", {}, el("code", {}, w.operator_payment_id || "—")),
    el("td", {}, w.event_type || "—"),
    el("td", {}, w.signature_valid ? "верна" : el("span", { class: "stage-failed" }, "неверна")),
    el("td", {}, RESULT_RU[w.result] ? `${RESULT_RU[w.result]} (${w.result})` : w.result))) : [emptyRow(5, "Вебхуков ещё не было")]));
}

$("#d-reset").addEventListener("click", async (ev) => {
  if (!confirm("Стереть все данные и вернуть демо-состояние?")) return;
  const btn = ev.currentTarget; btn.disabled = true;
  await api("POST", "/api/demo/reset");
  btn.disabled = false;
  state.lastConfirmedId = null; sessionStorage.removeItem("lastConfirmed");
  sessionStorage.removeItem("selectedOrder"); state.selectedOrderId = null;
  await refresh();
});

syncFormVisibility();
schedulePlan();

// ---------- Навигация ----------

function currentView() {
  const v = location.hash.replace("#", "");
  return ["checkout", "history", "demo"].includes(v) ? v : "checkout";
}

function showView() {
  const v = currentView();
  for (const name of ["checkout", "history", "demo"]) $("#view-" + name).hidden = name !== v;
  for (const a of document.querySelectorAll("nav a[data-view]")) a.classList.toggle("active", a.dataset.view === v);
  document.title = { checkout: "Оформление заказа", history: "История", demo: "Тест операций" }[v];
  refresh();
}

window.addEventListener("hashchange", showView);
showView();
setInterval(() => { if (!dialog.open) refresh(); }, REFRESH_MS);
