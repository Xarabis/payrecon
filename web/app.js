// UI магазина: пополнение, оплата заказов, сверка, история.
// Статика без сборки. Говорит с бэкендом по JSON API (контракт в README).
"use strict";

const params = new URLSearchParams(location.search);
const CUSTOMER_ID = params.get("customer") || "cust_1";
const API = params.get("api") || ""; // по умолчанию тот же origin
const POLL_MS = 1500;

const $ = (sel) => document.querySelector(sel);
const fmt = (cents) => {
  const sign = cents < 0 ? "−" : "";
  return sign + "$" + (Math.abs(cents) / 100).toFixed(2);
};
const fmtTime = (iso) => (iso ? new Date(iso).toLocaleString("ru-RU") : "—");

// Безопасная вставка текста: всё, что пришло с сервера, идёт через textContent.
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("data-")) node.setAttribute(k, v);
    else node[k] = v;
  }
  for (const c of children) node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return node;
}

async function api(method, path, body) {
  const res = await fetch(API + path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* пустой ответ */ }
  return { ok: res.ok, status: res.status, data };
}

function showApiError(msg) {
  const b = $("#api-error");
  if (msg) { b.textContent = msg; b.hidden = false; } else { b.hidden = true; }
}

function setResult(box, kind, ...children) {
  box.hidden = false;
  box.className = "result" + (kind ? " " + kind : "");
  box.replaceChildren(...children.map((c) => (c instanceof Node ? c : document.createTextNode(c))));
}

const STATUS_RU = { pending: "ожидает", succeeded: "успешно", failed: "отклонено", unpaid: "не оплачен", paid: "оплачен" };
const badge = (status) => el("span", { class: "badge " + status }, STATUS_RU[status] || status);

function sourceBadge(source) {
  if (source === "reconciliation") return el("span", { class: "badge recovered" }, "восстановлено сверкой");
  if (source === "webhook") return el("span", { class: "badge webhook" }, "вебхук");
  if (source === "order") return el("span", { class: "badge" }, "оплата заказа");
  return el("span", { class: "badge" }, source || "—");
}

// ---------- Загрузка данных ----------

async function loadBalance() {
  const r = await api("GET", `/api/customers/${encodeURIComponent(CUSTOMER_ID)}`);
  if (!r.ok) throw new Error(`баланс: HTTP ${r.status}`);
  $("#balance").textContent = fmt(r.data.balance_cents);
}

async function loadOrders() {
  const r = await api("GET", `/api/orders?customer_id=${encodeURIComponent(CUSTOMER_ID)}`);
  if (!r.ok) throw new Error(`заказы: HTTP ${r.status}`);
  const list = $("#orders-list");
  if (!r.data.length) { list.replaceChildren(el("li", { class: "muted" }, "Заказов нет")); return; }
  list.replaceChildren(...r.data.map((o) => {
    const btn = el("button", { class: "primary", disabled: o.status === "paid" }, "Оплатить с баланса");
    btn.addEventListener("click", () => payOrder(o, btn));
    return el("li", {},
      el("span", {}, o.title || o.id),
      el("span", { class: "amount" }, fmt(o.amount_cents)),
      badge(o.status),
      btn);
  }));
}

async function loadTopups() {
  const r = await api("GET", `/api/topups?customer_id=${encodeURIComponent(CUSTOMER_ID)}`);
  if (!r.ok) throw new Error(`пополнения: HTTP ${r.status}`);
  const body = $("#topups-body");
  const rows = [...r.data].sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""));
  if (!rows.length) { body.replaceChildren(el("tr", { class: "empty" }, el("td", { colSpan: 5 }, "Пополнений пока нет"))); return; }
  body.replaceChildren(...rows.map((t) => {
    const credited = t.credited
      ? el("span", {}, sourceBadge(t.credited_via), " ", el("span", { class: "muted small" }, fmtTime(t.credited_at)))
      : el("span", { class: "muted" }, "нет");
    const late = el("button", { title: "Оператор повторно шлёт вебхук: проверка, что баланс не задвоится" }, "Поздний вебхук");
    late.addEventListener("click", () => redeliver(t, late));
    return el("tr", {},
      el("td", {}, fmtTime(t.created_at)),
      el("td", {}, el("code", {}, t.operator_payment_id || t.id)),
      el("td", { class: "num" }, fmt(t.amount_cents)),
      el("td", {}, badge(t.status)),
      el("td", {}, credited, t.operator_payment_id && t.status !== "failed" ? el("span", {}, " ", late) : ""));
  }));
}

async function loadLedger() {
  const r = await api("GET", `/api/customers/${encodeURIComponent(CUSTOMER_ID)}/ledger`);
  if (!r.ok) throw new Error(`история: HTTP ${r.status}`);
  const body = $("#ledger-body");
  const rows = [...r.data].sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""));
  if (!rows.length) { body.replaceChildren(el("tr", { class: "empty" }, el("td", { colSpan: 5 }, "Баланс ещё не менялся"))); return; }
  body.replaceChildren(...rows.map((e) => el("tr", {},
    el("td", {}, fmtTime(e.created_at)),
    el("td", {}, e.kind === "topup" ? "Пополнение " : "Оплата заказа ", el("code", {}, e.ref_id)),
    el("td", {}, sourceBadge(e.source)),
    el("td", { class: "num " + (e.amount_cents >= 0 ? "plus" : "minus") }, (e.amount_cents > 0 ? "+" : "") + fmt(e.amount_cents)),
    el("td", { class: "num" }, fmt(e.balance_after_cents)))));
}

async function refreshAll() {
  try {
    await Promise.all([loadBalance(), loadOrders(), loadTopups(), loadLedger()]);
    showApiError(null);
  } catch (e) {
    showApiError(`Сервер недоступен или вернул ошибку (${e.message}). Проверьте, что бэкенд запущен.`);
  }
}

// ---------- Пополнение ----------

let currentTopup = null;
let pollTimer = null;

const HINTS = {
  pending: "Ждём подтверждения от оператора. Если вебхук потерян, пополнение зачислит сверка.",
  succeeded: "Оператор подтвердил платёж, деньги на балансе.",
  failed: "Оператор отклонил платёж, баланс не изменился.",
};

function renderCheckout(t) {
  $("#checkout").hidden = false;
  $("#checkout-id").textContent = t.operator_payment_id || t.id;
  const st = $("#checkout-status");
  st.className = "badge " + t.status;
  st.textContent = STATUS_RU[t.status] || t.status;
  let hint = HINTS[t.status] || "";
  if (t.status === "succeeded" && !t.credited) hint = "Оператор списал деньги, но магазин ещё не получил вебхук. Ждём вебхук или сверку.";
  if (t.credited && t.credited_via === "reconciliation") hint = "Вебхук не дошёл, пополнение восстановлено сверкой.";
  $("#checkout-hint").textContent = hint;
  // Форма оператора нужна, пока оператор не вынес решение
  $("#operator-panel").hidden = t.status !== "pending" || Boolean(t._completed);
}

async function pollTopup() {
  if (!currentTopup) return;
  const r = await api("GET", `/api/topups/${encodeURIComponent(currentTopup.id)}`);
  if (r.ok) {
    currentTopup = { ...r.data, _completed: currentTopup._completed };
    renderCheckout(currentTopup);
    const done = currentTopup.status === "failed" || currentTopup.credited;
    if (done) { stopPolling(); refreshAll(); }
  }
}
function startPolling() { stopPolling(); pollTimer = setInterval(pollTopup, POLL_MS); }
function stopPolling() { if (pollTimer) clearInterval(pollTimer); pollTimer = null; }

$("#topup-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const dollars = Number($("#topup-amount").value);
  const amount_cents = Math.round(dollars * 100);
  if (!Number.isFinite(dollars) || amount_cents <= 0) return;
  const btn = ev.submitter; btn.disabled = true;
  const r = await api("POST", "/api/topups", { customer_id: CUSTOMER_ID, amount_cents });
  btn.disabled = false;
  if (!r.ok) { showApiError(`Не удалось создать пополнение: ${r.data?.error || r.data?.detail || "HTTP " + r.status}`); return; }
  currentTopup = r.data;
  renderCheckout(currentTopup);
  refreshAll();
});

$("#operator-panel").addEventListener("click", async (ev) => {
  const b = ev.target.closest("button");
  if (!b || !currentTopup) return;
  const opId = currentTopup.operator_payment_id;
  for (const x of $("#operator-panel").querySelectorAll("button")) x.disabled = true;
  const r = await api("POST", `/mock/operator/payments/${encodeURIComponent(opId)}/complete`,
    { outcome: b.dataset.outcome, webhook: b.dataset.webhook });
  for (const x of $("#operator-panel").querySelectorAll("button")) x.disabled = false;
  if (!r.ok) { showApiError(`Мок оператора вернул ошибку: HTTP ${r.status}`); return; }
  currentTopup._completed = true;
  $("#operator-panel").hidden = true;
  const notes = {
    deliver: "", drop: " Вебхук «потерян»: запустите сверку.", delay: " Вебхук придёт примерно через 30 секунд.",
  };
  $("#checkout-hint").textContent = (b.dataset.outcome === "failed" ? "Оператор отклонил платёж." : "Оператор принял платёж.") + notes[b.dataset.webhook];
  startPolling();
});

async function redeliver(t, btn) {
  btn.disabled = true;
  const before = $("#balance").textContent;
  const r = await api("POST", `/mock/operator/webhooks/${encodeURIComponent(t.operator_payment_id)}/redeliver`);
  btn.disabled = false;
  if (!r.ok) { showApiError(`Повторный вебхук не отправлен: HTTP ${r.status}`); return; }
  // Вебхук асинхронный: даём магазину чуть времени и перечитываем
  setTimeout(async () => {
    await refreshAll();
    const after = $("#balance").textContent;
    setResult($("#late-result"), "",
      `Оператор повторно прислал вебхук по ${t.operator_payment_id}. Баланс до: ${before}, после: ${after}.`,
      before === after && t.credited ? " Повторного зачисления нет, как и должно быть." : "");
  }, 800);
}

// ---------- Оплата заказа ----------

async function payOrder(order, btn) {
  btn.disabled = true;
  const r = await api("POST", `/api/orders/${encodeURIComponent(order.id)}/pay`, { customer_id: CUSTOMER_ID });
  const box = $("#pay-result");
  if (r.ok) {
    setResult(box, "ok", `Заказ «${order.title || order.id}» оплачен: списано ${fmt(order.amount_cents)}, остаток ${fmt(r.data.balance_cents)}.`);
  } else if (r.data?.error === "insufficient_funds") {
    setResult(box, "err", `Недостаточно средств: нужно ${fmt(order.amount_cents)}, доступно ${fmt(r.data.balance_cents)}. Пополните баланс.`);
  } else if (r.data?.error === "already_paid") {
    setResult(box, "err", "Заказ уже оплачен, повторного списания не было.");
  } else {
    setResult(box, "err", `Оплата не прошла: ${r.data?.error || r.data?.detail || "HTTP " + r.status}`);
  }
  refreshAll();
}

// ---------- Сверка ----------

$("#reconcile-btn").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget; btn.disabled = true;
  const r = await api("POST", "/api/reconcile");
  btn.disabled = false;
  const box = $("#reconcile-result");
  if (!r.ok) { setResult(box, "err", `Сверка не выполнена: HTTP ${r.status}`); return; }
  const rec = r.data.recovered || [];
  if (!rec.length) {
    setResult(box, "ok", `Проверено операций у оператора: ${r.data.checked}. Пропущенных нет.`);
  } else {
    setResult(box, "ok",
      `Проверено: ${r.data.checked}. Восстановлено пополнений: ${rec.length}.`,
      el("ul", {}, ...rec.map((id) => el("li", {}, el("code", {}, id)))));
  }
  if (currentTopup) pollTopup();
  refreshAll();
});

// ---------- Проверка гонки $100 / 2×$80 ----------

$("#race-btn").addEventListener("click", async (ev) => {
  const btn = ev.currentTarget; btn.disabled = true;
  const box = $("#race-result");
  try {
    const reset = await api("POST", "/api/demo/reset");
    if (!reset.ok) { setResult(box, "err", `Сброс демо-данных не удался: HTTP ${reset.status}`); return; }
    const orders = (await api("GET", `/api/orders?customer_id=${encodeURIComponent(CUSTOMER_ID)}`)).data
      .filter((o) => o.status === "unpaid" && o.amount_cents === 8000).slice(0, 2);
    if (orders.length < 2) { setResult(box, "err", "После сброса не нашлось двух неоплаченных заказов по $80."); return; }
    // Оба запроса уходят без ожидания друг друга
    const results = await Promise.all(orders.map((o) =>
      api("POST", `/api/orders/${encodeURIComponent(o.id)}/pay`, { customer_id: CUSTOMER_ID })));
    const accepted = results.filter((x) => x.ok).length;
    const rejected = results.filter((x) => x.data?.error === "insufficient_funds").length;
    const bal = await api("GET", `/api/customers/${encodeURIComponent(CUSTOMER_ID)}`);
    const pass = accepted === 1 && rejected === 1 && bal.data?.balance_cents === 2000;
    setResult(box, pass ? "ok" : "err",
      pass ? "Пройдено. " : "Не пройдено. ",
      el("ul", {}, ...results.map((x, i) => el("li", {},
        `${orders[i].title || orders[i].id}: `,
        x.ok ? "принят" : `отклонён (${x.data?.error || "HTTP " + x.status})`)),
        el("li", {}, `Остаток: ${fmt(bal.data?.balance_cents ?? NaN)} (ожидается $20.00)`)));
  } finally {
    btn.disabled = false;
    refreshAll();
  }
});

// ---------- Старт ----------

$("#customer-id").textContent = CUSTOMER_ID;
refreshAll();
setInterval(refreshAll, 5000); // ловим отложенные вебхуки и плановую сверку
