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
  try {
    await Promise.all([loadCore(), loadOperatorPayments()]);
    $("#api-error").hidden = true;
  } catch (e) {
    const b = $("#api-error");
    b.textContent = `Сервер недоступен или вернул ошибку (${e.message}). Проверьте, что бэкенд запущен.`;
    b.hidden = false;
    return;
  }
  renderHeader();
  const view = currentView();
  if (view === "checkout") renderCheckout();
  if (view === "history") renderHistory();
  if (view === "demo") await renderDemo();
}

function renderHeader() {
  $("#balance").textContent = state.balance === null ? "—" : money(state.balance);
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
    if (i >= 0) state.topups[i] = r.data;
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

// ---------- Демо для проверяющего ----------

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const clock = (ms) => { const s = Math.max(0, Math.round(ms / 1000)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };
const hhmmss = (iso) => (iso ? new Date(iso).toLocaleTimeString("ru-RU") : "—");
const reqWord = (n) => {
  const m10 = n % 10, m100 = n % 100;
  const w = m10 === 1 && m100 !== 11 ? "параллельный запрос" : m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14) ? "параллельных запроса" : "параллельных запросов";
  return `${n} ${w}`;
};
const spinnerEl = () => el("span", { class: "spinner", "aria-hidden": "true" });

async function renderDemo() {
  await Promise.all([renderSchedule(), renderDiagnostics()]);
}

// --- Расписание сверки ---
let schedule = null;
async function renderSchedule() {
  const r = await api("GET", "/api/reconcile/schedule");
  const p = $("#sched");
  if (!r.ok) { schedule = null; p.textContent = "Расписание сверки недоступно."; return; }
  schedule = r.data;
  const last = schedule.last_run_at ? `Последняя: ${hhmmss(schedule.last_run_at)}${schedule.last_trigger === "manual" ? " (вручную)" : ""}.` : "Сверок ещё не было.";
  if (schedule.interval_seconds && !schedule.next_run_at) {
    p.textContent = `Автосверка каждые ${schedule.interval_seconds} с. ${last} Сверка идёт прямо сейчас.`;
    return;
  }
  if (!schedule.interval_seconds) {
    p.textContent = `Плановая сверка выключена. ${last} Без неё потерянный вебхук восстановит только «Проверить сейчас» в диагностике.`;
    return;
  }
  const left = new Date(schedule.next_run_at).getTime() - Date.now();
  p.textContent = `Автосверка каждые ${schedule.interval_seconds} с. ${last} Следующая: ${hhmmss(schedule.next_run_at)}${left > 0 ? ` (через ${Math.ceil(left / 1000)} с)` : ", сейчас"}.`;
}
setInterval(() => { if (currentView() === "demo") renderSchedule(); }, 1000);

// --- Сценарий «Проверить потерянный вебхук» ---
function setStep(n, cls, text, sub) {
  const li = $(`#lw-steps li[data-step="${n}"]`);
  li.className = cls;
  const txt = li.querySelector(".txt");
  txt.replaceChildren(text, sub ? el("span", { class: "sub" }, sub) : "");
}

$("#lw-run").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  if (btn.disabled) return;
  btn.disabled = true; btn.textContent = "Сценарий идёт…";
  const res = $("#lw-result"); res.hidden = true;
  $("#lw-steps").hidden = false;
  [1, 2, 3, 4].forEach((n) => setStep(n, "", $(`#lw-steps li[data-step="${n}"] .txt`).firstChild.textContent));
  const fail = (n, text, why) => { setStep(n, "fail", text, why); res.hidden = false; res.className = "result-line err"; res.textContent = why; };
  try {
    setStep(1, "active", "Оператор подтверждает платёж $10.00…");
    const r = await api("POST", "/api/demo/lost-webhook");
    if (!r.ok) return fail(1, "Сценарий не запустился", `Сервер ответил: ${errText(r)}.`);
    const { customer_id, topup_id, operator_payment_id } = r.data;
    setStep(1, "done", "Оператор подтвердил платёж $10.00", `покупатель ${customer_id}, платёж ${operator_payment_id}`);

    // Ждём плановую сверку. Через интервал + 30 с без результата считаем сценарий проваленным.
    const started = Date.now();
    const limit = ((schedule?.interval_seconds || 0) + 30) * 1000;
    let t = null;
    while (true) {
      const g = await api("GET", `/api/topups/${enc(topup_id)}`);
      if (g.ok) t = g.data;
      if (t?.credited) break;
      const next = schedule?.next_run_at ? Math.ceil((new Date(schedule.next_run_at) - Date.now()) / 1000) : null;
      setStep(2, "active", "Вебхук не дошёл. Магазин ждёт: заявка «В обработке»",
        `ждём ${clock(Date.now() - started)}` + (next !== null && next > 0 ? `, автосверка через ${next} с` : schedule?.interval_seconds ? ", автосверка идёт" : ", плановая сверка выключена"));
      if (!schedule?.interval_seconds && Date.now() - started > 3000) {
        return fail(2, "Вебхук не дошёл, а плановая сверка выключена", "Включите RECONCILE_INTERVAL_SECONDS или нажмите «Проверить сейчас» в диагностике.");
      }
      if (Date.now() - started > limit) {
        return fail(2, "Автосверка не зачислила платёж вовремя", `Прошло ${clock(Date.now() - started)}. Проверьте журнал сверок в диагностике.`);
      }
      await sleep(1000);
    }
    setStep(2, "done", "Вебхук не дошёл. Магазин ждал", `${clock(Date.now() - started)} без уведомления`);
    const bal1 = (await api("GET", `/api/customers/${enc(customer_id)}`)).data?.balance_cents;
    setStep(3, "done",
      t.credited_via === "reconciliation" ? "Зачислено сверкой: автосверка нашла платёж" : `Зачислено (${VIA[t.credited_via] || t.credited_via})`,
      el("span", {}, el("span", { class: "amt-in" }, "+" + money(t.amount_cents)), `, ${hhmmss(t.credited_at)}, баланс ${money(bal1)}`));

    setStep(4, "active", "Оператор присылает тот же вебхук с опозданием…");
    const d = await api("POST", `/mock/operator/webhooks/${enc(operator_payment_id)}/redeliver`);
    if (!d.ok) return fail(4, "Поздний вебхук не отправлен", `Мок ответил: ${errText(d)}.`);
    await sleep(1200);
    const bal2 = (await api("GET", `/api/customers/${enc(customer_id)}`)).data?.balance_cents;
    const same = bal1 === bal2;
    setStep(4, same ? "done" : "fail", same ? "Поздний вебхук получен. Баланс не изменился" : "Поздний вебхук изменил баланс",
      `${money(bal1)} → ${money(bal2)}`);
    res.hidden = false;
    res.className = "result-line " + (same && t.credited_via === "reconciliation" ? "ok" : "err");
    res.textContent = same && t.credited_via === "reconciliation"
      ? "Пройдено: потерянный платёж зачислен автосверкой один раз, поздний вебхук ничего не задвоил."
      : "Не пройдено, см. шаги выше.";
  } finally {
    btn.disabled = false; btn.textContent = "Запустить сценарий";
    renderDiagnostics();
  }
});

// --- Фоновые задания (проверка сбоев, замер) ---
// Опрашивает задание раз в секунду; onTick получает последний ответ сервера и прошедшее время
async function runJob(startPath, body, statusPath, onTick) {
  const started = Date.now();
  let r = await api("POST", startPath, body);
  if (r.status === 409 && r.data?.job_id) r = { ok: true, data: r.data }; // уже идёт: подключаемся к нему
  if (!r.ok) return { error: `запуск не удался: ${errText(r)}` };
  const id = r.data.job_id;
  let job = null, misses = 0;
  while (true) {
    const g = await api("GET", statusPath(id));
    if (g.ok) { job = g.data; misses = 0; } else if (++misses >= 5) return { error: `сервер перестал отвечать о ходе задания (${errText(g)})`, job };
    onTick(job, Date.now() - started);
    if (job && job.status !== "running") return { job };
    await sleep(1000);
  }
}

// --- Проверка сбоев ---
$("#fc-run").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  if (btn.disabled) return;
  const fault = document.querySelector("input[name=fc-fault]:checked").value;
  const ratio = Number(document.querySelector("input[name=fc-ratio]:checked").value);
  btn.disabled = true;
  const prog = $("#fc-progress"), sum = $("#fc-summary"), res = $("#fc-result");
  sum.hidden = true; res.hidden = true; prog.hidden = false;
  const { job, error } = await runJob("/api/demo/fault-check", { fault, ratio, count: 20 }, (id) => `/api/demo/fault-check/${enc(id)}`,
    (j, ms) => prog.replaceChildren(spinnerEl(), `Проверка идёт · ${clock(ms)}` + (j?.phase ? ` · ${j.phase}` : ""))
  );
  prog.hidden = true;
  btn.disabled = false;
  if (error || job?.status === "failed") {
    res.hidden = false; res.className = "result-line err";
    res.textContent = `Не получилось: ${error || job.error || "неизвестная ошибка"}. Можно запустить ещё раз.`;
    btn.textContent = "Повторить проверку";
    return;
  }
  btn.textContent = "Запустить проверку";
  const cell = (dt, dd) => el("div", {}, el("dt", {}, dt), el("dd", {}, dd));
  sum.hidden = false;
  sum.replaceChildren(
    cell("Подтвердил оператор", job.confirmed),
    cell(fault === "drop" ? "Вебхук потерян" : "Вебхук задержан", job.faulted),
    cell("Дошло по вебхуку", job.via_webhook),
    cell("Восстановила сверка", job.recovered_by_reconciliation),
    cell("Дублей", job.duplicates));
  const lateOk = (job.balance_changed_by_late ?? 0) === 0;
  const pass = job.balance_ok && job.duplicates === 0 && lateOk && job.via_webhook + job.recovered_by_reconciliation === job.confirmed;
  res.hidden = false; res.className = "result-line " + (pass ? "ok" : "err");
  res.textContent = (pass ? "Пройдено. " : "Не пройдено. ") +
    `${job.confirmed} подтверждено, ${job.via_webhook} по вебхуку, ${job.recovered_by_reconciliation} восстановлено автоматически, ${job.duplicates} дублей.` +
    (job.late_webhooks_after_reconciliation ? ` Поздних вебхуков после сверки: ${job.late_webhooks_after_reconciliation}, баланс ${lateOk ? "не изменился" : `изменился на ${money(job.balance_changed_by_late)}`}.` : "");
});

// --- Замер нагрузки ---
$("#lt-run").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  if (btn.disabled) return;
  const preset = document.querySelector("input[name=lt-preset]:checked").value;
  btn.disabled = true;
  for (const r of document.querySelectorAll("input[name=lt-preset]")) r.disabled = true;
  const prog = $("#lt-progress"), err = $("#lt-error");
  err.hidden = true; prog.hidden = false;
  // Время завершения каждого этапа, как его увидел браузер: по нему считаем оценку остатка
  const doneAt = [];
  const { job, error } = await runJob("/api/demo/loadtest/jobs", { preset }, (id) => `/api/demo/loadtest/jobs/${enc(id)}`, (j, ms) => {
    if (!j || !Array.isArray(j.levels)) { prog.replaceChildren(spinnerEl(), `Замер идёт · ${clock(ms)}`); return; }
    const done = j.levels_done ?? (j.results || []).length;
    while (doneAt.length < done) doneAt.push(ms);
    const total = j.levels.length;
    const cur = j.current_level ?? j.levels[Math.min(done, total - 1)];
    let eta = "";
    if (done >= 1 && done < total) {
      // Этап занимает время примерно пропорционально числу запросов в нём
      const reqDone = j.levels.slice(0, done).reduce((a, b) => a + b, 0);
      const reqLeft = j.levels.slice(done).reduce((a, b) => a + b, 0);
      const perReq = doneAt[done - 1] / reqDone;
      eta = ` · осталось примерно ${clock(Math.max(0, perReq * reqLeft - (ms - doneAt[done - 1])))}`;
    }
    prog.replaceChildren(spinnerEl(), `Замер идёт · ${clock(ms)} · этап ${Math.min(done + 1, total)} из ${total} · ${reqWord(cur)}${eta}`);
    if (j.results?.length) renderLoad(j.results);
  });
  prog.hidden = true;
  btn.disabled = false;
  for (const r of document.querySelectorAll("input[name=lt-preset]")) r.disabled = false;
  if (error || job?.status === "failed") {
    err.hidden = false;
    err.textContent = `Замер не завершился: ${error || job.error || "неизвестная ошибка"}. Готовые этапы оставлены на графике. Можно запустить ещё раз.`;
    btn.textContent = "Повторить замер";
    return;
  }
  btn.textContent = "Запустить замер";
  renderLoad(job.results || []);
});

function renderLoad(rows) {
  $("#lt-out").hidden = false;
  $("#lt-table-wrap").hidden = false;
  renderChart(rows);
  const sumOf = (k) => rows.reduce((a, r) => a + (r[k] ?? 0), 0);
  const requests = rows.reduce((a, r) => a + (r.requests ?? r.concurrency), 0);
  const unexpected = sumOf("unexpected_errors");
  const rejected = sumOf("rejected_insufficient_funds");
  const balanceOk = rows.every((r) => r.balance_ok !== false);
  const stat = (dt, dd, small) => [el("dt", {}, dt), el("dd", {}, dd, small ? el("small", {}, small) : "")];
  $("#lt-stats").replaceChildren(
    ...stat("Запросов всего", requests, `на ${rows.length} уровнях`),
    ...stat("Неожиданные ошибки", unexpected, unexpected ? "см. таблицу значений" : "ни одной"),
    ...stat("Отказы по нехватке средств", rejected, "ожидаемые: денег на половину"),
    ...stat("Баланс сошёлся", balanceOk ? "да" : "нет", balanceOk ? "на всех уровнях" : "есть расхождение"));
  $("#load-body").replaceChildren(...rows.map((x) => el("tr", {},
    el("td", { class: "num" }, x.concurrency),
    el("td", { class: "num" }, Math.round(x.p50_ms)),
    el("td", { class: "num" }, Math.round(x.p95_ms)),
    el("td", { class: "num" }, Math.round(x.max_ms)),
    el("td", { class: "num" }, x.ok),
    el("td", { class: "num" }, x.rejected_insufficient_funds ?? x.rejected),
    el("td", { class: "num" }, x.unexpected_errors ?? x.errors),
    el("td", {}, x.balance_ok ? "да" : el("span", { class: "stage-failed" }, "нет")))));
}

// --- Диагностика ---
let demoSelected = null; // topup id

async function renderDiagnostics() {
  const tb = $("#d-payments");
  tb.replaceChildren(...(state.topups.length ? state.topups.map((t) => {
    const op = state.opPayments.get(t.operator_payment_id);
    const sel = t.id === demoSelected;
    const radio = el("input", { type: "radio", name: "d-pay", checked: sel, "aria-label": "Выбрать " + t.id });
    const tr = el("tr", { class: sel ? "sel" : "" },
      el("td", {}, radio),
      el("td", {}, el("code", {}, t.id)),
      el("td", {}, el("code", {}, t.operator_payment_id || "—")),
      el("td", { class: "num" }, money(t.amount_cents)),
      el("td", {}, el("span", { class: "tag" }, op ? (TOPUP_STATUS[op.status] || op.status) : "—")),
      el("td", {}, el("span", { class: "stage-" + topupStage(t) }, STAGE_RU[topupStage(t)])),
      el("td", {}, t.credited ? el("span", { class: "tag" + (t.credited_via === "reconciliation" ? " recovered" : "") }, VIA[t.credited_via]) : el("span", { class: "tag" }, "нет")));
    tr.addEventListener("click", () => { demoSelected = t.id; renderDiagnostics(); });
    return tr;
  }) : [emptyRow(7, "Заявок нет")]));

  const t = state.topups.find((x) => x.id === demoSelected);
  const op = t && state.opPayments.get(t.operator_payment_id);
  $("#d-selected").textContent = t ? `Выбрана ${t.id} (${money(t.amount_cents)}), у оператора: ${op ? (TOPUP_STATUS[op.status] || op.status) : "—"}` : "Заявка не выбрана";
  $("#d-complete").disabled = !t || !op || op.status !== "pending";
  $("#d-redeliver").disabled = !t || !op || op.status === "pending";

  const [runs, hooks] = await Promise.all([api("GET", "/api/reconciliations?limit=10"), api("GET", "/api/webhooks/events?limit=30")]);
  const rr = runs.ok ? runs.data : [];
  $("#d-runs").replaceChildren(...(rr.length ? rr.map((x) => el("tr", {},
    el("td", {}, time(x.started_at)),
    el("td", {}, x.trigger === "scheduled" ? "по расписанию" : x.trigger === "manual" ? "вручную" : x.trigger),
    el("td", { class: "num" }, x.checked ?? "—"),
    el("td", {}, (x.recovered || []).length ? (x.recovered || []).map((id) => el("code", {}, id + " ")) : "—"),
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

$("#d-complete").addEventListener("click", async (ev) => {
  const t = state.topups.find((x) => x.id === demoSelected);
  if (!t) return;
  ev.currentTarget.disabled = true;
  const webhook = $("#d-webhook").value, outcome = $("#d-outcome").value;
  const r = await api("POST", `/mock/operator/payments/${enc(t.operator_payment_id)}/complete`, { outcome, webhook });
  const hint = { deliver: "", drop: " Вебхук потерян: зачислит только сверка.", delay: " Вебхук придёт примерно через 30 секунд.", duplicate: " Вебхук отправлен дважды, зачисление должно быть одно." };
  setStatus($("#d-pay-result"), r.ok ? "" : "err", r.ok ? `Оператор: ${outcome === "succeeded" ? "успех" : "отказ"}.${hint[webhook]}` : `Ошибка: ${errText(r)}.`);
  await refresh();
});

$("#d-redeliver").addEventListener("click", async (ev) => {
  const t = state.topups.find((x) => x.id === demoSelected);
  if (!t) return;
  ev.currentTarget.disabled = true;
  const before = state.balance;
  const r = await api("POST", `/mock/operator/webhooks/${enc(t.operator_payment_id)}/redeliver`);
  await sleep(800);
  await refresh();
  setStatus($("#d-pay-result"), r.ok ? "" : "err", r.ok
    ? `Поздний вебхук получен. Баланс ${before === state.balance ? "не изменился" : "изменился"}: ${money(before)} → ${money(state.balance)}.`
    : `Ошибка: ${errText(r)}.`);
});

$("#d-reconcile").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget; btn.disabled = true;
  const before = state.balance;
  const r = await api("POST", "/api/reconcile");
  btn.disabled = false;
  await refresh();
  if (!r.ok) { setStatus($("#d-recon-result"), "err", `Сверка не выполнена: ${errText(r)}.`); return; }
  const rec = r.data.recovered || [];
  setStatus($("#d-recon-result"), "",
    `Проверено у оператора: ${r.data.checked}. Восстановлено пополнений: ${rec.length}. Баланс покупателя ${money(before)} → ${money(state.balance)}.`,
    rec.length ? el("ul", {}, rec.map((id) => el("li", {}, el("code", {}, id)))) : null);
});

$("#d-reset").addEventListener("click", async (ev) => {
  if (!confirm("Стереть все данные и вернуть демо-состояние?")) return;
  const btn = ev.currentTarget; btn.disabled = true;
  await api("POST", "/api/demo/reset");
  btn.disabled = false;
  demoSelected = null; state.lastConfirmedId = null; sessionStorage.removeItem("lastConfirmed");
  sessionStorage.removeItem("selectedOrder"); state.selectedOrderId = null;
  await refresh();
});

// ---------- График ----------

const SVG = "http://www.w3.org/2000/svg";
function s(tag, attrs = {}, text) {
  const n = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (text !== undefined) n.textContent = text;
  return n;
}

function niceMax(v) {
  if (v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  return [1, 2, 2.5, 5, 10].map((m) => m * p).find((m) => m >= v);
}

// Линейный график: x = параллельность (равные шаги по уровням), y = мс; p50 и p95
function renderChart(rows) {
  const box = $("#chart");
  box.replaceChildren();
  if (!rows.length) return;
  const W = 880, H = 310, m = { l: 48, r: 64, t: 24, b: 36 };
  const iw = W - m.l - m.r, ih = H - m.t - m.b;
  const ymax = niceMax(Math.max(...rows.map((x) => x.p95_ms)) * 1.1);
  const x = (i) => m.l + (rows.length === 1 ? iw / 2 : (i * iw) / (rows.length - 1));
  const y = (v) => m.t + ih - (v / ymax) * ih;

  const legend = el("div", { class: "legend" },
    el("span", {}, el("i", { style: "background:var(--series-1)" }), "p50, медиана"),
    el("span", {}, el("i", { style: "background:var(--series-2)" }), "p95"));
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Время ответа оплаты в зависимости от числа параллельных запросов" });

  const grid = s("g", { class: "grid" }), axis = s("g", { class: "axis" });
  for (let k = 0; k <= 4; k++) {
    const v = (ymax * k) / 4;
    grid.append(s("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v) }));
    axis.append(s("text", { x: m.l - 8, y: y(v) + 4, "text-anchor": "end" }, Math.round(v)));
  }
  axis.append(s("line", { class: "base", x1: m.l, x2: W - m.r, y1: y(0), y2: y(0) }));
  rows.forEach((r, i) => axis.append(s("text", { x: x(i), y: H - m.b + 18, "text-anchor": "middle" }, r.concurrency)));
  axis.append(s("text", { x: m.l + iw / 2, y: H - 2, "text-anchor": "middle" }, "параллельных запросов"));
  axis.append(s("text", { x: m.l - 8, y: m.t - 2, "text-anchor": "start", dy: "-10", dx: "-40" }, "время ответа, мс"));
  svg.append(grid, axis);

  const line = (key, cls) => s("path", { class: "series " + cls, d: rows.map((r, i) => `${i ? "L" : "M"}${x(i)},${y(r[key])}`).join(" ") });
  svg.append(line("p50_ms", "s1"), line("p95_ms", "s2"));
  rows.forEach((r, i) => {
    svg.append(s("circle", { class: "dot1", cx: x(i), cy: y(r.p50_ms), r: 4 }));
    svg.append(s("circle", { class: "dot2", cx: x(i), cy: y(r.p95_ms), r: 4 }));
  });
  const last = rows.length - 1;
  let ly1 = y(rows[last].p50_ms) + 4, ly2 = y(rows[last].p95_ms) + 4;
  if (Math.abs(ly1 - ly2) < 14) { if (ly1 > ly2) ly1 = ly2 + 14; else ly2 = ly1 + 14; }
  svg.append(s("text", { class: "end-label", x: x(last) + 10, y: ly1 }, "p50"));
  svg.append(s("text", { class: "end-label", x: x(last) + 10, y: ly2 }, "p95"));

  // Наведение: вертикальная линия и подсказка по ближайшему уровню
  const cross = s("line", { class: "cross", y1: m.t, y2: m.t + ih, visibility: "hidden" });
  const hit = s("rect", { x: m.l - 20, y: m.t, width: iw + 40, height: ih, fill: "transparent" });
  svg.append(cross, hit);
  const tip = el("div", { class: "tip", hidden: true });
  hit.addEventListener("mousemove", (ev) => {
    const pt = svg.getBoundingClientRect();
    const sx = ((ev.clientX - pt.left) / pt.width) * W;
    let best = 0;
    rows.forEach((_, i) => { if (Math.abs(x(i) - sx) < Math.abs(x(best) - sx)) best = i; });
    const r = rows[best];
    cross.setAttribute("x1", x(best)); cross.setAttribute("x2", x(best)); cross.setAttribute("visibility", "visible");
    tip.replaceChildren(el("strong", {}, `${r.concurrency} параллельно`), el("br"),
      `p50 ${Math.round(r.p50_ms)} мс · p95 ${Math.round(r.p95_ms)} мс · max ${Math.round(r.max_ms)} мс`, el("br"),
      `принято ${r.ok}, отказ по нехватке средств ${r.rejected_insufficient_funds ?? r.rejected}, неожиданных ошибок ${r.unexpected_errors ?? r.errors}`);
    tip.hidden = false;
    const px = (x(best) / W) * pt.width;
    // Подсказка не выходит за правый край графика
    tip.style.left = Math.max(0, Math.min(px + 12, pt.width - tip.offsetWidth - 4)) + "px";
    if (px + 12 + tip.offsetWidth > pt.width) tip.style.left = Math.max(0, px - tip.offsetWidth - 12) + "px";
    tip.style.top = "36px";
  });
  hit.addEventListener("mouseleave", () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); });
  box.append(legend, svg, tip);
}

// ---------- Навигация ----------

function currentView() {
  const v = location.hash.replace("#", "");
  return ["checkout", "history", "demo"].includes(v) ? v : "checkout";
}

function showView() {
  const v = currentView();
  for (const name of ["checkout", "history", "demo"]) $("#view-" + name).hidden = name !== v;
  for (const a of document.querySelectorAll("nav a[data-view]")) a.classList.toggle("active", a.dataset.view === v);
  document.title = { checkout: "Оформление заказа", history: "История", demo: "Демо для проверяющего" }[v];
  refresh();
}

window.addEventListener("hashchange", showView);
showView();
setInterval(() => { if (!dialog.open) refresh(); }, REFRESH_MS);
