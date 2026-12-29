"use strict";

let csrfToken = "";
let stateConfig = null;
let configRevision = "";
let selectedCode = "";
let dashboardData = null;
let discoveredData = null;
let discoverInFlight = false;
let isDirty = false;
let pollTimer = null;
let activeTab = "overview";
let modalHandler = null;
let obForceOpen = false;
let obExpandedStepId = null;

const OB_STORAGE_KEY = "apisync_onboarding_v1";

function loadObState() {
  try {
    const raw = localStorage.getItem(OB_STORAGE_KEY);
    if (!raw) return { dismissed: false, markupConfirmed: {}, docSkipped: {} };
    const parsed = JSON.parse(raw);
    return {
      dismissed: Boolean(parsed && parsed.dismissed),
      markupConfirmed: (parsed && typeof parsed.markupConfirmed === "object" && parsed.markupConfirmed) || {},
      docSkipped: (parsed && typeof parsed.docSkipped === "object" && parsed.docSkipped) || {},
    };
  } catch {
    return { dismissed: false, markupConfirmed: {}, docSkipped: {} };
  }
}

function saveObState(st) {
  try {
    localStorage.setItem(OB_STORAGE_KEY, JSON.stringify(st));
  } catch {}
}

function isPlaceholderUrl(url) {
  const s = String(url || "").trim().toLowerCase();
  if (!s) return true;
  return /(?:^|\/\/|\.)(?:example\.(?:com|org|net)|yourdomain\.com)(?:[:/]|$)/.test(s);
}

const FORBIDDEN_KEYS = new Set(["__proto__", "constructor", "prototype"]);

const STATUS_LABELS = {
  enabled: "已上架",
  disabled_by_sync: "已暂停",
  disabled_by_loss: "亏本停售",
  manual_disabled: "手动停用",
  ok: "正常",
  protected: "已保护拦截",
  failed: "失败",
  partial: "部分查账",
  loss: "亏本倒挂",
  low_margin: "利润偏低",
  overcharge: "卖价偏高",
  ghost_cost: "订单数对不上",
  ambiguous: "归属不明",
  unknown: "待核对",
  unavailable: "暂不可用",
};

const BLOCK_REASONS = {
  locked: "已加入锁价名单（不自动改价，也不自动上架）",
  floor: "算出来的卖价低于最低卖价底线，防亏本已拦下",
  conflict: "价格互相打架（比如跨分组加价冲突，或网页价和接口价差太多）",
  prefix_usage: "带前缀的视频模型（可去「主站连接与提醒」打开视频插件，或给它去掉前缀）",
  unresolvable: "看不清上游怎么计费，为防算错价已先拦下",
};

const TRIGGER_LABELS = {
  dry: "试跑预览",
  web: "手动同步",
  timer: "自动定时同步",
  cli: "命令行同步",
  force: "强行同步",
};

function $(id) {
  return document.getElementById(id);
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[c]));
}

function fmtNum(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return "--";
  return Number(n.toFixed(6)).toString();
}

function fmtTime(ts) {
  if (!ts) return "暂无";
  if (typeof ts === "string") return ts;
  return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
}

function fmtMoney(v) {
  if (v === null || v === undefined || v === "") return "不可用";
  const n = Number(v);
  if (!Number.isFinite(n)) return "--";
  const sign = n < 0 ? "-" : "";
  return sign + "$" + Math.abs(n).toLocaleString("en-US", { maximumFractionDigits: 6 });
}

function formatDuration(sec) {
  if (sec === null || sec === undefined) return "已暂停";
  if (sec < 60) return sec + " 秒后";
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m} 分 ${s} 秒后`;
}

function toast(msg, type = "ok") {
  const wrap = $("toasts");
  const el = document.createElement("div");
  el.className = "toast " + type;
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => { el.remove(); }, 3800);
}

async function api(url, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  const headers = { ...(opts.headers || {}) };
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    if (csrfToken) headers["X-CSRF"] = csrfToken;
  }
  const res = await fetch(url, {
    credentials: "same-origin",
    ...opts,
    method,
    headers,
  });
  let data = {};
  try { data = await res.json(); } catch {}
  if ((res.status === 401 || (res.status === 403 && url !== "/api/login" && url !== "/login")) && url !== "/api/auth/status") {
    showLogin();
    throw new Error(data.error || "登录已过期，请重新登录");
  }
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || data.message || ("HTTP " + res.status));
  }
  return data;
}

function showLogin() {
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  $("appView").classList.add("hidden");
  $("saveBar").classList.add("hidden");
  $("loginView").classList.remove("hidden");
  setTimeout(() => { $("loginPwd").focus(); }, 50);
}

function showApp() {
  $("loginView").classList.add("hidden");
  $("appView").classList.remove("hidden");
}

function markDirty() {
  isDirty = true;
  $("saveBar").classList.remove("hidden");
}

function clearDirty() {
  isDirty = false;
  $("saveBar").classList.add("hidden");
}

function getSelectedUpstreamCfg() {
  if (!stateConfig || !Array.isArray(stateConfig.upstreams)) return null;
  return stateConfig.upstreams.find((u) => u.code === selectedCode) || stateConfig.upstreams[0] || null;
}

function getSelectedUpstreamOverview() {
  const users = (dashboardData && dashboardData.overview && dashboardData.overview.users) || [];
  return users.find((u) => u.code === selectedCode) || users[0] || null;
}

function switchTab(name) {
  activeTab = name;
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  ["overview", "channels", "pricing", "billing", "settings", "logs"].forEach((t) => {
    $("tab-" + t).classList.toggle("hidden", t !== name);
  });
  if (name === "channels" && !discoveredData && !discoverInFlight) {
    discoverLive(true);
  }
}

function updateIntervalHint() {
  const sec = Number($("cfg_interval_seconds").value || 0);
  $("intervalMinHint").textContent = sec >= 60 ? `≈ ${(sec / 60).toFixed(1)} 分钟` : "不能小于 60 秒";
}

// =========================
// 通用弹窗辅助
// =========================
function openModal(title, submitText, onSubmit, extra = {}) {
  const dlg = $("modalDialog");
  $("modalFields").replaceChildren();
  $("modalHeading").textContent = title;
  $("modalSubmitBtn").textContent = submitText;
  $("modalError").textContent = "";
  const remBtn = $("modalRemoveBtn");
  if (extra.showRemove && extra.onRemove) {
    remBtn.classList.remove("hidden");
    remBtn.onclick = extra.onRemove;
  } else {
    remBtn.classList.add("hidden");
    remBtn.onclick = null;
  }
  modalHandler = onSubmit;
  if (!dlg.open) dlg.showModal();
}

function addModalNote(text) {
  const p = document.createElement("p");
  p.className = "hint mb-8";
  p.textContent = text;
  $("modalFields").appendChild(p);
  return p;
}

function addModalField(labelText, initial = "", options = null, type = "text") {
  const wrap = document.createElement("div");
  wrap.className = "field";
  if (type === "checkbox") {
    const lbl = document.createElement("label");
    lbl.className = "check-row";
    const inp = document.createElement("input");
    inp.type = "checkbox";
    inp.checked = Boolean(initial);
    const span = document.createElement("span");
    span.textContent = labelText;
    lbl.append(inp, span);
    wrap.appendChild(lbl);
    $("modalFields").appendChild(wrap);
    return inp;
  }
  const lbl = document.createElement("label");
  lbl.textContent = labelText;
  const ctrl = document.createElement(options ? "select" : "input");
  if (options) {
    for (const [v, t] of options) {
      ctrl.add(new Option(t, v));
    }
    ctrl.value = initial;
  } else {
    ctrl.type = type;
    ctrl.value = initial;
    ctrl.autocomplete = type === "password" ? "new-password" : "off";
  }
  ctrl.required = true;
  wrap.append(lbl, ctrl);
  $("modalFields").appendChild(wrap);
  return ctrl;
}

$("modalCloseBtn").addEventListener("click", () => {
  $("modalDialog").close();
});

$("modalDialog").addEventListener("close", () => {
  $("modalFields").replaceChildren();
  modalHandler = null;
});

$("modalForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!modalHandler) return;
  const btn = $("modalSubmitBtn");
  const errEl = $("modalError");
  const origLabel = btn.textContent;
  errEl.textContent = "";
  btn.disabled = true;
  btn.textContent = "正在核验并处理…";
  try {
    const msg = await modalHandler();
    if (msg === false) return;
    $("modalDialog").close();
    if (msg) toast(msg, "ok");
    await refreshAll(true);
  } catch (err) {
    const errMsg = err.message || "操作失败，请稍后重试";
    errEl.textContent = errMsg;
    toast(errMsg, "err");
  } finally {
    btn.disabled = false;
    btn.textContent = origLabel;
  }
});

// =========================
// 配置加载与表单渲染
// =========================
async function fetchConfig() {
  const res = await api("/api/config");
  stateConfig = res.config;
  configRevision = res.revision;
  if (!selectedCode && stateConfig.upstreams && stateConfig.upstreams.length) {
    selectedCode = stateConfig.upstreams[0].code;
  }
  renderConfigForm(res);
  clearDirty();
}

function renderConfigForm(payload) {
  const c = payload.config;
  const ti = payload.token_info || {};
  const wi = payload.webhook_info || {};
  const d = c.defaults || {};
  const cs = d.channel_sync || {};
  const cb = d.circuit_breaker || {};
  const mp = d.min_prices || {};
  const grs = d.group_ratio_sync || {};
  const rc = d.reconciliation || {};
  const ls = c.local_site || {};
  const sc = c.scheduler || {};
  const wh = c.webhook || {};

  // 环境变量横幅
  const banner = $("envOverrideBanner");
  const visibleOverrides = (ti.env_overrides || []).filter((k) => k !== "LOCAL_ACCESS_TOKEN");
  if (visibleOverrides.length) {
    banner.textContent = `ℹ️ 当前运行环境设置了 ${visibleOverrides.join(", ")}。主站管理员令牌通过 .env 安全注入。`;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }

  // 全局护栏（Tab 2）
  $("cs_remove_after_misses").value = cs.remove_after_misses ?? 2;
  $("cs_group_disable_after_misses").value = cs.group_disable_after_misses ?? 2;
  $("cs_max_group_disappear_ratio").value = cs.max_group_disappear_ratio ?? 0.5;
  $("cs_max_remove_ratio").value = cs.max_remove_ratio ?? 0.75;
  $("cs_max_24h_remove_ratio").value = cs.max_24h_remove_ratio ?? 0.75;
  $("cs_min_remaining_models").value = cs.min_remaining_models ?? 1;
  $("cs_min_upstream_group_models").value = cs.min_upstream_group_models ?? 1;

  // 定价与熔断（Tab 3）
  $("cfg_interval_seconds").value = sc.interval_seconds ?? 1800;
  updateIntervalHint();
  $("cfg_max_concurrent").value = sc.max_concurrent_upstreams ?? 3;
  $("cfg_global_default_markup").value = d.default_markup ?? 1.5;
  $("cfg_circuit_breaker_enabled").checked = cb.enabled !== false;
  $("cfg_circuit_breaker_max_ratio").value = cb.max_ratio ?? 2.0;
  $("grs_min_group_ratio").value = grs.min_group_ratio ?? 0.0001;
  $("grs_max_empty_group_ratio").value = grs.max_empty_group_ratio ?? 100;
  $("min_price_image").value = mp.image ?? 0.005;
  $("min_price_audio").value = mp.audio ?? 0.005;
  $("min_price_video").value = mp.video ?? 0.005;
  $("min_price_text_ratio").value = mp.text_ratio ?? 0.001;
  $("cfg_tiered_multiplies_gr").value = ls.tiered_expr_multiplies_group_ratio !== false ? "true" : "false";
  $("cfg_min_balance_alert_usd").value = d.min_balance_alert_usd ?? 10;

  // 对账全局参数
  $("rec_enabled").checked = rc.enabled !== false;
  $("rec_interval_seconds").value = rc.interval_seconds ?? 3600;
  $("rec_lookback_minutes").value = rc.lookback_minutes ?? 60;
  $("rec_settle_delay_minutes").value = rc.settle_delay_minutes ?? 5;
  $("rec_min_sample_requests").value = rc.min_sample_requests ?? 3;
  $("rec_min_cost_usd").value = rc.min_cost_usd_to_alert ?? 0.2;
  $("rec_low_margin").value = rc.low_margin_ratio_of_target ?? 0.85;
  $("rec_high_margin").value = rc.high_margin_ratio_of_target ?? 1.8;
  $("rec_ghost_ratio").value = rc.ghost_cost_missing_ratio ?? 0.15;

  // 连接与通知（Tab 5）
  $("cfg_local_base_url").value = ls.base_url || "";
  $("cfg_local_user_id").value = ls.user_id || "1";
  $("cfg_sync_usable_group").checked = ls.sync_usable_group !== false;
  if ($("cfg_managed_video_plugin")) {
    $("cfg_managed_video_plugin").checked = Boolean(ls.managed_video_plugin);
  }

  const tBadge = $("tokenStatusBadge");
  const tHint = $("tokenSourceHint");
  if (ti.set) {
    tBadge.className = "badge b-ok";
    tBadge.textContent = `已配置 (${ti.masked})`;
    tHint.textContent = "已从服务器 .env 安全读取主站管理员令牌，不会写进配置文件。";
  } else {
    tBadge.className = "badge b-warn";
    tBadge.textContent = "还没配（暂无法同步到主站）";
    tHint.textContent = "请在宿主机 .env 中配置 LOCAL_ACCESS_TOKEN 后重启服务。";
  }

  $("wh_type").value = wh.type || "telegram";
  $("wh_url").value = "";
  $("wh_clear_url").checked = false;
  $("wh_chat_id").value = wh.chat_id || "";
  const wBadge = $("whStatusBadge");
  if (wi.set) {
    wBadge.className = "badge b-ok";
    wBadge.textContent = `已配置 (${wi.masked})`;
  } else {
    wBadge.className = "badge b-muted";
    wBadge.textContent = "未配置";
  }

  renderUpstreamSpecificConfig();
}

function renderUpstreamSpecificConfig() {
  const u = getSelectedUpstreamCfg();
  if (!u) return;
  $("cfg_up_default_markup").value = u.default_markup ?? 1.5;
  renderTags("locked_models", "lockedModelsTags");
  renderTags("exclude_groups", "excludeGroupsTags");
  renderTags("exclude_models", "excludeModelsTags");
  renderKvList("group_markups", "number");
  renderKvList("model_markups", "number");
  renderKvList("model_modality_overrides", "text");
  renderManualOverrides();
}

function renderManualOverrides() {
  const el = $("manualOverridesList");
  if (!el) return;
  const u = getSelectedUpstreamCfg();
  const map = (u && u.manual_price_overrides) || {};
  const entries = Object.entries(map);
  if (!entries.length) {
    el.innerHTML = `<div class="empty">目前没有手动指定过进价（需要时可在首页被拦模型里点「修复并上架」设置）</div>`;
    return;
  }
  el.innerHTML = entries.map(([m, ov]) => {
    let summary = "";
    if (ov.kind === "model_price") {
      summary = `固定按次进价 ¥${fmtNum(ov.price)}`;
    } else if (ov.kind === "token_ratio") {
      summary = `按字数倍率 输入=${fmtNum(ov.model_ratio)} / 输出=${fmtNum(ov.completion_ratio)}`;
    } else {
      const ex = String(ov.expr || "");
      summary = `阶梯计费公式 (${ex.length > 42 ? ex.slice(0, 42) + "…" : ex})`;
    }
    return `
      <div class="alert-item info">
        <span><strong>${esc(m)}</strong>：${esc(summary)}</span>
        <button class="btn btn-ghost btn-xs flex-shrink-0" type="button" data-action="del-manual-override" data-model="${esc(m)}">恢复自动</button>
      </div>
    `;
  }).join("");
}

function renderTags(fieldKey, containerId) {
  const u = getSelectedUpstreamCfg();
  const arr = (u && u[fieldKey]) || [];
  const el = $(containerId);
  if (!el) return;
  if (!arr.length) {
    el.innerHTML = `<span class="empty p-0">（空）</span>`;
    return;
  }
  el.innerHTML = arr.map((v, i) => `
    <span class="tag-chip">${esc(v)}<button type="button" title="移除" data-action="remove-tag" data-field="${esc(fieldKey)}" data-idx="${i}">×</button></span>
  `).join("");
}

function addTag(fieldKey, inputId) {
  const u = getSelectedUpstreamCfg();
  if (!u) return;
  const input = $(inputId);
  const val = input.value.trim();
  if (!val) return;
  u[fieldKey] = u[fieldKey] || [];
  if (!u[fieldKey].includes(val)) {
    u[fieldKey].push(val);
    markDirty();
  }
  input.value = "";
  renderUpstreamSpecificConfig();
}

function removeTag(fieldKey, idx) {
  const u = getSelectedUpstreamCfg();
  if (!u || !Array.isArray(u[fieldKey])) return;
  u[fieldKey].splice(idx, 1);
  markDirty();
  renderUpstreamSpecificConfig();
}

function renderKvList(fieldKey, valType) {
  const u = getSelectedUpstreamCfg();
  const obj = (u && u[fieldKey]) || {};
  const el = $("kv_" + fieldKey);
  if (!el) return;
  const entries = Object.entries(obj);
  if (!entries.length) {
    el.innerHTML = `<div class="empty">暂无配置项</div>`;
    return;
  }
  const keyPh = fieldKey === "group_markups" ? "上游原始分组名" : "上游原始模型名";
  const valPh = valType === "number" ? "加价倍数(如 1.5)" : "image/audio/video/text";
  const step = "0.05";
  el.innerHTML = entries.map(([k, v], i) => `
    <div class="kv-row">
      <input type="text" data-kv-key="${esc(fieldKey)}" data-kv-type="${esc(valType)}" data-idx="${i}" value="${esc(k)}" placeholder="${esc(keyPh)}" />
      <input type="${esc(valType)}" step="${esc(step)}" data-kv-val="${esc(fieldKey)}" data-kv-type="${esc(valType)}" data-idx="${i}" value="${esc(v)}" placeholder="${esc(valPh)}" />
      <button class="btn btn-ghost btn-sm" type="button" data-action="del-kv-dom" data-field="${esc(fieldKey)}" data-valtype="${esc(valType)}">删除</button>
    </div>
  `).join("");
}

function addKvRow(fieldKey) {
  const valType = fieldKey === "model_modality_overrides" ? "text" : "number";
  const el = $("kv_" + fieldKey);
  if (!el) return;
  const emptyHint = el.querySelector(".empty");
  if (emptyHint) emptyHint.remove();
  const idx = el.querySelectorAll(".kv-row").length;
  const keyPh = fieldKey === "group_markups" ? "上游原始分组名" : "上游原始模型名";
  const defVal = valType === "number" ? "1.5" : "image";
  const step = "0.05";
  const row = document.createElement("div");
  row.className = "kv-row";
  row.innerHTML = `
    <input type="text" data-kv-key="${esc(fieldKey)}" data-kv-type="${esc(valType)}" data-idx="${idx}" value="" placeholder="${esc(keyPh)}" />
    <input type="${esc(valType)}" step="${esc(step)}" data-kv-val="${esc(fieldKey)}" data-kv-type="${esc(valType)}" data-idx="${idx}" value="${esc(defVal)}" />
    <button class="btn btn-ghost btn-sm" type="button" data-action="del-kv-dom" data-field="${esc(fieldKey)}" data-valtype="${esc(valType)}">删除</button>
  `;
  el.appendChild(row);
  const firstInput = row.querySelector("input");
  if (firstInput) firstInput.focus();
  markDirty();
}

function parseKvFromDom(fieldKey, valType, strict = false) {
  const keys = document.querySelectorAll(`[data-kv-key="${fieldKey}"]`);
  const vals = document.querySelectorAll(`[data-kv-val="${fieldKey}"]`);
  const out = Object.create(null);
  for (let i = 0; i < keys.length; i += 1) {
    const k = keys[i].value.trim();
    const rawV = vals[i].value.trim();
    if (!k && !rawV) continue;
    if (!k) {
      if (strict) throw new Error(`${fieldKey} 第 ${i + 1} 行键名不能为空`);
      continue;
    }
    if (FORBIDDEN_KEYS.has(k)) {
      if (strict) throw new Error(`${fieldKey} 含非法保留键名: ${k}`);
      continue;
    }
    if (Object.prototype.hasOwnProperty.call(out, k)) {
      if (strict) throw new Error(`${fieldKey} 存在重复键名: ${k}`);
    }
    if (valType === "number") {
      const n = Number(rawV);
      if (rawV === "" || !Number.isFinite(n)) {
        if (strict) throw new Error(`${fieldKey}[${k}] 必须是有效数字`);
        continue;
      }
      out[k] = n;
    } else {
      if (!rawV) {
        if (strict) throw new Error(`${fieldKey}[${k}] 不能为空`);
        continue;
      }
      out[k] = rawV;
    }
  }
  return { ...out };
}

function syncCurrentUpstreamFromDom(strict = false) {
  const u = getSelectedUpstreamCfg();
  if (!u) return;
  const dm = Number($("cfg_up_default_markup").value);
  if (Number.isFinite(dm) && dm > 0) u.default_markup = dm;
  else if (strict) throw new Error("当前上游默认加价倍数必须是正数");
  u.group_markups = parseKvFromDom("group_markups", "number", strict);
  u.model_markups = parseKvFromDom("model_markups", "number", strict);
  u.model_modality_overrides = parseKvFromDom("model_modality_overrides", "text", strict);
}

function readNum(id, label, asInt = false) {
  const raw = $(id).value.trim();
  if (raw === "") throw new Error(`${label} 不能为空`);
  const n = Number(raw);
  if (!Number.isFinite(n)) throw new Error(`${label} 必须是有效数字`);
  return asInt ? Math.trunc(n) : n;
}

async function saveConfig() {
  const btn = $("btnSaveCfg");
  btn.disabled = true;
  try {
    syncCurrentUpstreamFromDom(true);
    const payload = {
      revision: configRevision,
      local_site: {
        user_id: $("cfg_local_user_id").value.trim(),
        sync_usable_group: $("cfg_sync_usable_group").checked,
        tiered_expr_multiplies_group_ratio: $("cfg_tiered_multiplies_gr").value === "true",
        managed_video_plugin: Boolean($("cfg_managed_video_plugin") && $("cfg_managed_video_plugin").checked),
      },
      scheduler: {
        interval_seconds: readNum("cfg_interval_seconds", "巡检间隔", true),
        max_concurrent_upstreams: readNum("cfg_max_concurrent", "并发上游数", true),
      },
      defaults: {
        default_markup: readNum("cfg_global_default_markup", "全局默认加价倍数"),
        min_balance_alert_usd: readNum("cfg_min_balance_alert_usd", "余额不足告警阈值"),
        circuit_breaker: {
          enabled: $("cfg_circuit_breaker_enabled").checked,
          max_ratio: readNum("cfg_circuit_breaker_max_ratio", "联合熔断最大变动倍数"),
        },
        min_prices: {
          image: readNum("min_price_image", "图像底价"),
          audio: readNum("min_price_audio", "音频底价"),
          video: readNum("min_price_video", "视频底价"),
          text_ratio: readNum("min_price_text_ratio", "文本最低倍率"),
        },
        group_ratio_sync: {
          min_group_ratio: readNum("grs_min_group_ratio", "分组倍率下限"),
          max_empty_group_ratio: readNum("grs_max_empty_group_ratio", "分组倍率上限"),
        },
        channel_sync: {
          remove_after_misses: readNum("cs_remove_after_misses", "模型下架防抖次数", true),
          group_disable_after_misses: readNum("cs_group_disable_after_misses", "分组消失防抖次数", true),
          max_group_disappear_ratio: readNum("cs_max_group_disappear_ratio", "分组消失比例熔断"),
          max_remove_ratio: readNum("cs_max_remove_ratio", "单轮下架比例熔断"),
          max_24h_remove_ratio: readNum("cs_max_24h_remove_ratio", "24h累计下架熔断"),
          min_remaining_models: readNum("cs_min_remaining_models", "渠道最少保留模型数", true),
          min_upstream_group_models: readNum("cs_min_upstream_group_models", "上游分组健康下限", true),
        },
        reconciliation: {
          enabled: $("rec_enabled").checked,
          interval_seconds: readNum("rec_interval_seconds", "对账巡检间隔", true),
          lookback_minutes: readNum("rec_lookback_minutes", "回看窗口", true),
          settle_delay_minutes: readNum("rec_settle_delay_minutes", "缓冲延迟", true),
          min_sample_requests: readNum("rec_min_sample_requests", "最少样本请求数", true),
          min_cost_usd_to_alert: readNum("rec_min_cost_usd", "最低成本告警阈值"),
          low_margin_ratio_of_target: readNum("rec_low_margin", "低毛利告警比例"),
          high_margin_ratio_of_target: readNum("rec_high_margin", "高溢价告警比例"),
          ghost_cost_missing_ratio: readNum("rec_ghost_ratio", "请求数差异比例"),
        },
      },
      upstreams: (stateConfig.upstreams || []).map((u) => ({
        code: u.code,
        default_markup: u.default_markup,
        default_channel_type: u.default_channel_type,
        group_markups: u.group_markups,
        model_markups: u.model_markups,
        locked_models: u.locked_models,
        exclude_groups: u.exclude_groups,
        exclude_models: u.exclude_models,
        channel_type_overrides: u.channel_type_overrides || {},
        model_modality_overrides: u.model_modality_overrides,
        manual_price_overrides: u.manual_price_overrides || {},
      })),
      webhook: {
        type: $("wh_type").value,
        url: $("wh_url").value.trim(),
        clear_url: $("wh_clear_url").checked,
        chat_id: $("wh_chat_id").value.trim(),
      },
    };
    const res = await api("/api/config", { method: "PUT", body: JSON.stringify(payload) });
    stateConfig = res.config;
    configRevision = res.revision;
    renderConfigForm(res);
    clearDirty();
    if (selectedCode) {
      const obSt = loadObState();
      obSt.markupConfirmed[selectedCode] = true;
      saveObState(obSt);
    }
    toast("配置已保存并立即生效！", "ok");
    await fetchDashboard();
    if (discoveredData) renderDiscoverPanel();
  } catch (err) {
    toast("保存失败: " + err.message, "err");
  } finally {
    btn.disabled = false;
  }
}

// =========================
// Dashboard 拉取与完整渲染
// =========================
async function fetchDashboard() {
  const query = selectedCode ? "?code=" + encodeURIComponent(selectedCode) : "";
  const data = await api("/api/dashboard" + query);
  dashboardData = data;
  if (data.overview && data.overview.revision && !isDirty) {
    configRevision = data.overview.revision;
  }
  if (data.selected_code) {
    selectedCode = data.selected_code;
  }
  renderDashboard(data);
}

function renderDashboard(d) {
  const svc = d.service || {};
  const ov = d.overview || {};
  const users = ov.users || [];
  const up = d.upstream || null;
  const kpis = d.kpis || {};

  // 顶部状态灯与时间
  const dot = $("statusDot");
  const badge = $("statusBadge");
  if (svc.running) {
    dot.className = "brand-dot running";
    badge.className = "badge b-info";
    badge.textContent = "正在运行: " + (svc.current_mode || "同步中");
  } else if (svc.scheduler_paused) {
    dot.className = "brand-dot paused";
    badge.className = "badge b-warn";
    badge.textContent = "自动同步已暂停";
  } else {
    dot.className = "brand-dot";
    badge.className = "badge b-ok";
    badge.textContent = "自动同步运行中";
  }

  $("nextRunLabel").textContent = "下次自动同步: " + formatDuration(svc.next_run_in_seconds);
  const lastSyncTs = up && up.last_sync ? fmtTime(up.last_sync) : (svc.last_run_at || "暂无");
  $("lastRunLabel").textContent = "上次同步: " + (svc.last_duration_ms ? `${lastSyncTs} (${svc.last_duration_ms}ms)` : lastSyncTs);

  const disableRun = Boolean(svc.running);
  $("btnDryRun").disabled = disableRun || !users.length;
  $("btnRealSync").disabled = disableRun || !users.length;
  $("btnForceSync").disabled = disableRun || !users.length;
  $("btnToggleSched").textContent = svc.scheduler_paused ? "▶ 开启自动定时同步" : "⏸ 暂停自动定时同步";
  $("btnToggleMenu").textContent = "同步前台分组菜单: " + (ov.menu ? "已开启" : "已关闭");

  // 多上游卡片渲染
  const cardsEl = $("upstreamCards");
  if (!users.length) {
    cardsEl.innerHTML = `<div class="empty">还没有添加上游，点右上角「➕ 添加上游」开始接入。</div>`;
  } else {
    cardsEl.innerHTML = users.map((u) => {
      const active = u.code === selectedCode;
      const stateText = !u.enabled
        ? "已暂停"
        : u.health === "failed"
          ? "上次失败"
          : u.health === "protected"
            ? "有保护拦截"
            : u.active > 0
              ? "正常在售"
              : "待接入";
      const stateCls = !u.enabled
        ? "b-muted"
        : u.health === "failed"
          ? "b-err"
          : u.health === "protected"
            ? "b-warn"
            : u.active > 0
              ? "b-ok"
              : "b-info";
      const modeBadge = u.access_mode === "manual" ? "手动填分组 Key" : (u.access ? "全自动·已填令牌" : "全自动·待填令牌");
      return `
        <div class="up-card ${active ? "active" : ""}" data-action="select-upstream" data-code="${esc(u.code)}">
          <div class="up-card-top">
            <div>
              <div class="up-card-name">${esc(u.internal_name)}</div>
              <div class="up-card-sub">${esc(u.code)} / ${esc(u.public_name)} · ${esc(modeBadge)}</div>
            </div>
            <span class="badge ${stateCls}">${esc(stateText)}</span>
          </div>
          <div class="up-card-stats">
            <div><div class="up-stat-val">${esc(u.active)}</div><div class="up-stat-lbl">已上线渠道</div></div>
            <div><div class="up-stat-val ${u.isolated ? "text-danger" : ""}">${esc(u.isolated)}</div><div class="up-stat-lbl">亏本停售</div></div>
            <div><div class="up-stat-val">${esc(fmtMoney(u.balance))}</div><div class="up-stat-lbl">上游余额</div></div>
          </div>
          <div class="up-card-actions">
            <button class="btn btn-ghost btn-xs" type="button" data-action="open-edit-upstream" data-code="${esc(u.code)}">修改设置</button>
            ${u.access_mode === "auto" ? `<button class="btn btn-ghost btn-xs" type="button" data-action="open-access-secret" data-code="${esc(u.code)}">${u.access ? "换系统令牌" : "填系统令牌"}</button>` : ""}
          </div>
        </div>
      `;
    }).join("");
  }

  const curOv = getSelectedUpstreamOverview();
  $("focusedUpstreamTag").textContent = curOv
    ? `${curOv.internal_name} (${curOv.code} / ${curOv.public_name})`
    : "无上游";
  $("btnAccessToken").classList.toggle("hidden", !curOv || curOv.access_mode === "manual");

  // 错误提示框
  const errBox = $("lastErrorBox");
  const lr = up ? up.latest_run : null;
  const errText = svc.last_error || (lr && lr.status === "failed" ? (lr.error || "最近一次同步失败，请检查日志") : "");
  if (errText) {
    errBox.textContent = "最近一次执行出错: " + errText;
    errBox.classList.remove("hidden");
  } else {
    errBox.classList.add("hidden");
  }

  // 7 项 KPI
  $("kpiUnchanged").textContent = kpis.unchanged ?? "-";
  $("kpiGroupRatioChanges").textContent = kpis.group_ratio_changes ?? "-";
  $("kpiChanges").textContent = kpis.model_price_changes ?? "-";
  $("kpiChannelChanges").textContent = kpis.channel_changes ?? "-";
  $("kpiAddBlocked").textContent = kpis.blocked ?? "-";
  $("kpiPending").textContent = kpis.pending_removals ?? "-";
  $("kpiSkipped").textContent = kpis.skipped_or_isolated ?? "-";

  // 定价拦截告警列表（支持「修复重上架」向导 + 一键加入排除）
  const abEl = $("addBlockedList");
  const blockedMap = (up && up.blocked) || {};
  const blockedDetails = (up && up.blocked_details) || {};
  const blockedEntries = Object.entries(blockedMap);
  const unsupported = (up && up.unsupported) || 0;
  let abHtml = "";
  if (unsupported > 0) {
    abHtml += `<div class="alert-item warn"><span>另有 ${esc(unsupported)} 个模型名称不符合规范，已自动跳过。</span></div>`;
  }
  if (!blockedEntries.length && !unsupported) {
    abEl.innerHTML = `<div class="empty">太棒了，当前没有被拦下的模型</div>`;
  } else {
    abHtml += blockedEntries.map(([model, reason]) => {
      const det = blockedDetails[model] || {};
      const detailText = det.reason || BLOCK_REASONS[reason] || reason;
      return `
        <div class="alert-item danger">
          <span><strong>${esc(model)}</strong>：${esc(detailText)}</span>
          <div class="btn-row flex-shrink-0">
            <button class="btn btn-primary btn-sm" type="button" data-action="open-resolve-blocked" data-model="${esc(model)}">🛠️ 修复并上架</button>
            <button class="btn btn-ghost btn-sm" type="button" data-action="exclude-blocked" data-model="${esc(model)}">屏蔽不卖</button>
          </div>
        </div>
      `;
    }).join("");
    abEl.innerHTML = abHtml;
  }

  // 防抖观察计数 & 24h 已自动下架
  const missEl = $("stateMissList");
  const missItems = (up && up.miss_items) || [];
  if (!missItems.length) {
    missEl.innerHTML = `<div class="empty">当前所有模型都正常在线</div>`;
  } else {
    missEl.innerHTML = missItems.map((it) => `
      <div class="alert-item warn">
        <span><strong>[${esc(it.group)}] ${it.model === "__group__" ? "整个分组暂时消失" : esc(it.model)}</strong> — 已连续 <strong>${esc(it.count)}</strong> 次没查到</span>
        <button class="btn btn-ghost btn-sm flex-shrink-0" type="button" data-action="reset-miss-one" data-code="${esc(it.code)}" data-group="${esc(it.group)}" data-model="${esc(it.model)}">清零</button>
      </div>
    `).join("");
  }

  const remEl = $("stateRemovedList");
  const remMap = (up && up.auto_removed) || {};
  const remEntries = Object.entries(remMap).filter(([, arr]) => arr && arr.length);
  if (remEntries.length) {
    remEl.innerHTML = `<div class="text-sm fw-600 text-muted mb-8">最近 24 小时已自动下架（等上游恢复且有正常价格时会自动重新上架）：</div>` +
      remEntries.map(([g, arr]) => `<div class="alert-item info"><span><strong>${esc(g)}</strong>: ${esc(arr.join(", "))}</span></div>`).join("");
  } else {
    remEl.innerHTML = "";
  }

  // 开箱引导实时进度卡片（跟当前选中上游实时联动）
  renderOnboardingGuide(d);

  // 最近一次运行完整明细
  renderLastRunDetails(up);

  // Tab 2: 分组、渠道与模型改名表
  renderGroupsAndModels(up, curOv);

  // Tab 3: 外部文档价目源与 AI 抓取配置
  renderDocFeed(up, d.doc_ai || null);

  // Tab 4: 对账、止损与快照回滚
  renderBillingTab(up, curOv);

  // Tab 6: 实时日志与最近 30 次执行历史
  renderLogsAndHistory(d.logs || [], d.history || []);
}

function buildOnboardingSteps(d) {
  const svc = (d && d.service) || {};
  const ov = (d && d.overview) || {};
  const users = ov.users || [];
  const up = (d && d.upstream) || null;
  const curOv = getSelectedUpstreamOverview();
  const uCfg = getSelectedUpstreamCfg();
  const tokenInfo = (d && d.token_info) || {};
  const history = (d && d.history) || [];
  const obSt = loadObState();
  const code = (curOv && curOv.code) || "";

  // Step 1: 主站连通性
  const localUrl = (stateConfig && stateConfig.local_site && stateConfig.local_site.base_url) || "";
  const localTokenOk = Boolean(tokenInfo.set);
  const localUrlReal = Boolean(localUrl) && !isPlaceholderUrl(localUrl);
  const discLocalErr = discoveredData && discoveredData.local_error;
  const discLocalOk = Boolean(discoveredData && !discoveredData.local_error && discoveredData.has_admin_token);
  const anyEverSynced = users.some((u) => u.active > 0) || Boolean(up && up.last_sync);
  const step1Done = localTokenOk && (discLocalOk || (!discLocalErr && (localUrlReal || anyEverSynced)));
  const step1Badge = !localTokenOk
    ? { cls: "b-err", text: "缺主站令牌" }
    : discLocalErr
      ? { cls: "b-err", text: "连接异常" }
      : discLocalOk
        ? { cls: "b-ok", text: "已连通" }
        : step1Done
          ? { cls: "b-ok", text: "已配置" }
          : { cls: "b-warn", text: "待核对域名" };

  // Step 2: 上游线路
  const hasUpstream = Boolean(curOv);
  const upEnabled = Boolean(curOv && curOv.enabled);
  const upRealUrl = Boolean(curOv && !isPlaceholderUrl(curOv.base_url));
  const step2Done = hasUpstream && upEnabled && upRealUrl;
  const step2Badge = !hasUpstream
    ? { cls: "b-warn", text: "待新增" }
    : !upRealUrl
      ? { cls: "b-warn", text: "示例地址待改" }
      : !upEnabled
        ? { cls: "b-warn", text: "已暂停" }
        : { cls: "b-ok", text: `已启用 (${code})` };

  // Step 3: 上游凭据（系统令牌或分组 Key）
  const isManual = !curOv || curOv.access_mode === "manual";
  const savedKeyRows = (up && up.rows) ? up.rows.filter((r) => r.saved) : [];
  const step3Done = Boolean(
    step2Done && (isManual ? savedKeyRows.length > 0 : Boolean(curOv && curOv.access))
  );
  const step3Badge = !curOv
    ? { cls: "b-muted", text: "需先添上游" }
    : isManual
      ? (savedKeyRows.length > 0
          ? { cls: "b-ok", text: `已存 ${savedKeyRows.length} 组 Key` }
          : { cls: "b-warn", text: "待录分组 Key" })
      : (curOv.access
          ? { cls: "b-ok", text: "已存系统令牌" }
          : { cls: "b-warn", text: "待录系统令牌" });

  // Step 4: 加价倍数与分组范围
  const defMarkup = (uCfg && uCfg.default_markup) ?? (curOv && curOv.default_markup);
  const grpMkCount = uCfg && uCfg.group_markups ? Object.keys(uCfg.group_markups).length : 0;
  const exGrpCount = uCfg && uCfg.exclude_groups ? uCfg.exclude_groups.length : 0;
  const markupSummary = defMarkup !== undefined && defMarkup !== null
    ? `默认 ×${fmtNum(defMarkup)}${grpMkCount ? ` · 分组加价 ${grpMkCount} 项` : ""}${exGrpCount ? ` · 排除 ${exGrpCount} 组` : ""}`
    : "尚未配置上游";
  const step4Done = Boolean(
    code && (obSt.markupConfirmed[code] || (up && up.last_sync))
  );
  const step4Badge = !code
    ? { cls: "b-muted", text: "需先添上游" }
    : step4Done
      ? { cls: "b-ok", text: `已确认 (×${fmtNum(defMarkup)})` }
      : { cls: "b-warn", text: "待确认加价" };

  // Step 5: 外部文档查价（可选）
  const feed = up && up.doc_feed;
  const docActive = Boolean(feed && ((feed.count || 0) > 0 || feed.auto_sync));
  const docSkipped = Boolean(code && obSt.docSkipped[code]);
  const step5Done = docActive || docSkipped;
  const step5Badge = docActive
    ? { cls: "b-ok", text: feed.auto_sync ? `定时AI (${feed.count || 0}模型)` : `已生效 ${feed.count || 0} 模型` }
    : docSkipped
      ? { cls: "b-muted", text: "已跳过" }
      : { cls: "b-info", text: "可选" };

  // Step 6: 首次 Dry-Run 演练
  const hasDryOk = Boolean(
    code && (
      history.some((h) => h.upstream_code === code && h.dry_run && (h.status === "ok" || h.status === "protected")) ||
      (up && up.latest_run && up.latest_run.dry_run && (up.latest_run.status === "ok" || up.latest_run.status === "protected")) ||
      (up && up.last_sync)
    )
  );
  const step6Done = hasDryOk;
  const step6Badge = step6Done
    ? { cls: "b-ok", text: "已演练通过" }
    : { cls: "b-warn", text: "待演练" };

  // Step 7: 正式同步并开启定时巡检
  const hasRealSync = Boolean(up && up.last_sync);
  const schedRunning = !svc.scheduler_paused;
  const step7Done = hasRealSync && schedRunning;
  const step7Badge = step7Done
    ? { cls: "b-ok", text: "全自动运行中" }
    : hasRealSync
      ? { cls: "b-warn", text: "待开自动同步" }
      : { cls: "b-warn", text: "待正式同步" };

  return [
    {
      id: "local",
      num: 1,
      title: "检查能不能连上你自己的主站",
      meta: localUrl ? localUrl : "还没填主站地址和管理员令牌",
      done: step1Done,
      badge: step1Badge,
      desc: !localTokenOk
        ? "还没读到主站管理员令牌，请先在服务器 .env 文件里填上 LOCAL_ACCESS_TOKEN 并重启服务，再点下面按钮测一下。"
        : discLocalErr
          ? `主站连接提示：${discLocalErr}。请核对主站网址和管理员令牌后重试。`
          : "点下面按钮测一下能不能连上你自己的主站，这一步只读不改任何数据。",
      actions: `
        <button class="btn btn-primary btn-sm" type="button" data-action="ob-check-local">🔎 测一下主站连接</button>
        <button class="btn btn-ghost btn-sm" type="button" data-action="ob-goto-settings">⚙️ 查看主站设置</button>
      `,
    },
    {
      id: "upstream",
      num: 2,
      title: "添加你要进货的上游中转站",
      meta: curOv ? `${curOv.internal_name} (${curOv.code}) · ${curOv.base_url}` : "还没添加上游",
      done: step2Done,
      badge: step2Badge,
      desc: !hasUpstream
        ? "先加一个上游货源站：填个简短代号（如 s1）、上游网址，再选接入方式（上游没开系统令牌就选「手动填分组 Key」）。"
        : !upRealUrl
          ? "当前上游还是演示用的假网址，点「修改当前上游」换成你真实的货源站网址。"
          : !upEnabled
            ? "当前上游已暂停，点「修改当前上游」勾选启用即可。"
            : `已接入 ${curOv.internal_name}（${curOv.code}），可以继续下一步，也可以随时添加更多家上游。`,
      actions: hasUpstream
        ? `
          <button class="btn ${step2Done ? "btn-ghost" : "btn-primary"} btn-sm" type="button" data-action="open-edit-upstream" data-code="${esc(code)}">✏️ 修改当前上游</button>
          <button class="btn btn-ghost btn-sm" type="button" data-action="open-add-upstream">➕ 再加一家上游</button>
        `
        : `<button class="btn btn-primary btn-sm" type="button" data-action="open-add-upstream">➕ 添加上游</button>`,
    },
    {
      id: "creds",
      num: 3,
      title: isManual ? "给要卖的分组填入上游 API Key" : "填入上游的系统访问令牌",
      meta: isManual
        ? (savedKeyRows.length ? `已保存这些分组的 Key：${savedKeyRows.map((r) => r.group).join("、")}` : "手动模式需要把你想卖的分组 sk- Key 逐个填进来")
        : (curOv && curOv.access ? "系统令牌已加密保存，会自动帮每个分组建 Key" : "全自动模式需要先填上游的系统令牌"),
      done: step3Done,
      badge: step3Badge,
      desc: isManual
        ? "先切到「分组、密钥与改名」看看上游有哪些分组，然后把你想售卖的分组 sk- Key 填进来（全部加密保存，系统还会自动核对这个 Key 属不属于这个分组）。"
        : "填入上游的系统访问令牌（加密保存），之后系统就会全自动建好各分组的 Key，还支持自动查账防亏本。",
      actions: !curOv
        ? `<button class="btn btn-ghost btn-sm" type="button" data-action="open-add-upstream">先添加上游</button>`
        : isManual
          ? `
            <button class="btn btn-primary btn-sm" type="button" data-action="open-group-secret">🔑 填入分组 Key</button>
            <button class="btn btn-ghost btn-sm" type="button" data-action="ob-goto-channels">🔄 查看分组列表</button>
          `
          : `
            <button class="btn btn-primary btn-sm" type="button" data-action="open-access-secret" data-code="${esc(code)}">🔐 填入系统令牌</button>
            <button class="btn btn-ghost btn-sm" type="button" data-action="ob-goto-channels">🔄 查看分组列表</button>
          `,
    },
    {
      id: "markup",
      num: 4,
      title: "定好你的加价倍数（打算赚多少）",
      meta: markupSummary,
      done: step4Done,
      badge: step4Badge,
      desc: `你的卖价 = 上游进价 × 加价倍数（比如填 1.5 就是在上游价格上加价 50%）。你也可以给不同分组设不同加价，或把不想卖的分组屏蔽掉。当前设置：${markupSummary}。`,
      tip: "改完加价倍数记得点页面底部的「💾 保存并立即生效」；如果觉得现在的默认倍数刚刚好，也可以直接点右边确认。",
      actions: !code
        ? `<button class="btn btn-ghost btn-sm" type="button" data-action="open-add-upstream">先添加上游</button>`
        : `
          <button class="btn btn-primary btn-sm" type="button" data-action="ob-goto-pricing">💰 去调加价倍数</button>
          ${step4Done ? "" : `<button class="btn btn-ghost btn-sm" type="button" data-action="ob-confirm-markup">✅ 就用当前加价</button>`}
        `,
    },
    {
      id: "doc",
      num: 5,
      title: "补充网页价目表抓价（可选，没用到直接跳过）",
      meta: docActive
        ? `已生效 ${feed.count || 0} 个网页价模型${feed.auto_sync ? " · 自动跟进中" : ""}`
        : docSkipped
          ? "已跳过（只按上游接口价同步）"
          : "只有当上游把视频/音乐价写在网页文档里、接口里没写时才需要",
      done: step5Done,
      skipped: docSkipped && !docActive,
      badge: step5Badge,
      desc: "如果这家上游所有模型价格都在接口里写清楚了，直接点「跳过」就行；如果有部分视频/音乐只在网页文档里标了价，可以配个抓价 AI 自动去网页查价并双重核对。",
      actions: !code
        ? `<button class="btn btn-ghost btn-sm" type="button" data-action="open-add-upstream">先添加上游</button>`
        : `
          <button class="btn btn-ghost btn-sm" type="button" data-action="open-doc-ai">🤖 配置抓价 AI</button>
          <button class="btn btn-primary btn-sm" type="button" data-action="open-doc-feed">📥 导入/抓取网页价目表</button>
          ${docActive
            ? ""
            : docSkipped
              ? `<button class="btn btn-ghost btn-sm" type="button" data-action="ob-unskip-doc">↩ 取消跳过</button>`
              : `<button class="btn btn-ghost btn-sm" type="button" data-action="ob-skip-doc">⏭️ 跳过（不用网页价）</button>`}
        `,
    },
    {
      id: "dry",
      num: 6,
      title: "先试跑预览一次（绝不改主站）",
      meta: step6Done ? "已试跑通过" : "正式上架前必做：先看看系统准备改成什么价、会不会拦下异常模型",
      done: step6Done,
      badge: step6Badge,
      desc: "点「试跑预览」只会演练一遍，绝不会动你主站的任何配置。跑完往下看「最近一次同步改了什么」，确认价格和渠道都没问题再正式同步。",
      actions: `
        <button class="btn btn-primary btn-sm" type="button" data-action="ob-run-dry" ${(!users.length || svc.running) ? "disabled" : ""}>🔍 试跑预览（不改主站）</button>
      `,
    },
    {
      id: "go_live",
      num: 7,
      title: "同步到主站，并开启自动定时同步",
      meta: step7Done
        ? "已正式上架，正在自动定时同步中"
        : hasRealSync
          ? "已同步到主站，再打开「自动定时同步」就能彻底省心了"
          : "试跑没问题后，点一下就能上架到主站，再开启自动同步",
      done: step7Done,
      badge: step7Badge,
      desc: !hasRealSync
        ? "点「🚀 同步到主站」正式把渠道和价格写入主站；确认上架没问题后，再点「▶ 开启自动定时同步」，以后上游调价就会自动跟进。"
        : !schedRunning
          ? "已经同步到主站啦！现在点「▶ 开启自动定时同步」，之后上游改价或上下架都会自动帮你跟进。"
          : "7 步全部搞定！现在可以放手让系统全自动帮你管价格和渠道了。",
      tip: !isManual
        ? "小贴士：全自动上游正式跑起来有了真实订单后，可以去「⚖️ 查账防亏与撤回」查一次账，核对没问题再决定要不要开亏本自动停售。"
        : "",
      actions: `
        ${!hasRealSync ? `<button class="btn btn-primary btn-sm" type="button" data-action="ob-run-real" ${(!users.length || svc.running) ? "disabled" : ""}>🚀 同步到主站</button>` : ""}
        ${!schedRunning ? `<button class="btn ${hasRealSync ? "btn-primary" : "btn-ghost"} btn-sm" type="button" data-action="toggle-sched">▶ 开启自动定时同步</button>` : ""}
        ${step7Done ? `<button class="btn btn-ghost btn-sm" type="button" data-action="ob-dismiss">✅ 全部完成，收起引导</button>` : ""}
      `,
    },
  ];
}

function renderOnboardingGuide(d) {
  const card = $("onboardingCard");
  const topBtn = $("btnToggleGuide");
  if (!card || !d) return;

  const steps = buildOnboardingSteps(d);
  const doneCount = steps.filter((s) => s.done).length;
  const totalCount = steps.length;
  const allDone = doneCount === totalCount;
  const obSt = loadObState();

  if (topBtn) {
    topBtn.textContent = allDone ? "🧭 新手引导" : `🧭 新手引导 (${doneCount}/${totalCount})`;
  }

  const shouldShow = obForceOpen || (!obSt.dismissed && !allDone);
  card.classList.toggle("hidden", !shouldShow);
  if (!shouldShow) return;

  const firstPending = steps.find((s) => !s.done);
  const curId = firstPending ? firstPending.id : null;
  const expandedId = obExpandedStepId !== null ? obExpandedStepId : curId;
  const curOv = getSelectedUpstreamOverview();
  const upLabel = curOv ? `${curOv.internal_name} (${curOv.code})` : "还没添加上游";

  card.innerHTML = `
    <div class="ob-head">
      <div>
        <h2 class="card-title">🧭 新手一步步上手引导 <span class="badge ${allDone ? "b-ok" : "b-info"}">已完成 ${doneCount} / ${totalCount} 步</span></h2>
        <p class="card-sub">当前正在配置：${esc(upLabel)} · 照着从上往下点就能安全上线（点任意一步都能展开看说明）</p>
      </div>
      <div class="btn-row">
        <button class="btn btn-ghost btn-xs" type="button" data-action="ob-dismiss">先收起来</button>
      </div>
    </div>
    <div class="ob-progress-wrap">
      <progress class="ob-progress" max="${totalCount}" value="${doneCount}"></progress>
      <span class="text-sm fw-600 text-muted">${Math.round((doneCount / totalCount) * 100)}%</span>
    </div>
    <div class="ob-steps">
      ${steps.map((s) => {
        const isCurrent = s.id === curId;
        const isExpanded = s.id === expandedId;
        const cls = [
          "ob-step",
          s.done ? "is-done" : "",
          isCurrent ? "is-current" : "",
          s.skipped ? "is-skipped" : "",
          isExpanded ? "is-expanded" : "",
        ].filter(Boolean).join(" ");
        return `
          <div class="${cls}">
            <button class="ob-step-head" type="button" data-action="ob-toggle-step" data-step="${esc(s.id)}">
              <span class="ob-step-left">
                <span class="ob-num">${s.done ? "✓" : esc(s.num)}</span>
                <span class="ob-step-title">${esc(s.title)}</span>
                <span class="ob-step-meta">${esc(s.meta)}</span>
              </span>
              <span class="ob-step-right">
                <span class="badge ${esc(s.badge.cls)}">${esc(s.badge.text)}</span>
                <span class="ob-caret">${isExpanded ? "▲" : "▼"}</span>
              </span>
            </button>
            ${isExpanded ? `
              <div class="ob-step-body">
                <div class="ob-step-desc">${esc(s.desc)}</div>
                ${s.tip ? `<div class="ob-step-tip">💡 ${esc(s.tip)}</div>` : ""}
                <div class="btn-row">${s.actions}</div>
              </div>
            ` : ""}
          </div>
        `;
      }).join("")}
    </div>
  `;
}

function renderLastRunDetails(up) {
  const detEl = $("lastRunDetails");
  const subEl = $("lastRunSummarySub");
  if (!up || !up.latest_run) {
    subEl.textContent = "还没跑过同步，点上面「试跑预览（不改主站）」看一眼会改哪些内容";
    detEl.innerHTML = `<div class="empty">暂无记录</div>`;
    return;
  }
  const r = up.latest_run;
  const trig = TRIGGER_LABELS[up.latest_trigger] || up.latest_trigger || "同步";
  const writes = (r.writes || []).length ? r.writes.join(", ") : "未改动主站";
  subEl.textContent = `${fmtTime(up.latest_time)} | ${r.dry_run ? "试跑预览（未改主站）" : (r.force ? "强行同步" : trig)} | 结果: ${STATUS_LABELS[r.status] || r.status} | 改动: ${writes}`;

  const sections = [];
  const grChanges = r.group_ratio_changes || (r.changes || []).filter((x) => x[0] === "GroupRatio").map((x) => [x[1], x[2], x[3]]);
  const mpChanges = r.model_price_changes || (r.changes || []).filter((x) => x[0] !== "GroupRatio" && x[0] !== "UserUsableGroups");
  const chChanges = r.channel_changes || [];
  const waiting = r.waiting_for_key || [];
  const missingGroups = r.missing_groups || [];
  const frozen = r.frozen || [];
  const rawRenames = r.renames || [];
  const renameSeen = new Set();
  const renames = rawRenames.filter((x) => {
    const k = x.join("|");
    if (renameSeen.has(k)) return false;
    renameSeen.add(k);
    return true;
  });
  const warnings = r.warnings || [];
  const protocolHints = r.protocol_hints || [];
  const vp = r.video_plugin || null;
  const dfSync = r.doc_feed_sync || null;

  if (dfSync && dfSync.status) {
    const dfLabels = {
      updated: dfSync.dry_run ? "AI 复检通过（演练未落盘）" : "AI 复检通过并已更新文档价",
      unchanged: "文档内容未变化（0 AI 调用）",
      protected: "复检保护拦截（已沿用上一版文档价）",
      failed: "抓取/AI 异常（已沿用上一版文档价）",
    };
    const dfCls = dfSync.status === "failed" || dfSync.status === "protected" ? "warn" : "info";
    const extra = [];
    if (dfSync.count !== undefined) extra.push(`核准 ${dfSync.count} 个模型`);
    if (dfSync.audit_summary) {
      const a = dfSync.audit_summary;
      extra.push(`1轮提取 ${a.round1_count ?? "-"} / 2轮复检 ${a.round2_count ?? "-"} / 修正 ${a.ai_fixed_count ?? 0}`);
    }
    if (dfSync.error) extra.push(dfSync.error);
    sections.push(`<div class="mb-10"><strong>📄 外部文档 AI 巡检</strong><div class="alert-item ${dfCls}"><span><strong>${esc(dfLabels[dfSync.status] || dfSync.status)}</strong>${extra.length ? " · " + esc(extra.join(" | ")) : ""}</span></div></div>`);
  }

  if (vp && vp.plugin_key) {
    const vpActMap = {
      create: vp.dry_run ? "将新建并激活" : "已新建并激活",
      update: vp.dry_run ? "将热更新至" : "已热更新至",
      enable: vp.dry_run ? "将重新启用" : "已重新启用",
      unchanged: "无变动（幂等跳过）",
      noop: "暂无待托管视频模型",
    };
    const actText = vpActMap[vp.action] || vp.action;
    const verText = vp.version ? ` v${vp.version}` : "";
    const parts = [
      `托管模型 ${vp.models_count ?? 0} 个`,
      `允许域名 ${(vp.hosts || []).length} 个`,
    ];
    if ((vp.added_models || []).length) parts.push(`新增: ${vp.added_models.join(", ")}`);
    if ((vp.updated_models || []).length) parts.push(`更新: ${vp.updated_models.join(", ")}`);
    if ((vp.removed_models || []).length) parts.push(`移除: ${vp.removed_models.join(", ")}`);
    sections.push(`<div class="mb-10"><strong>🎬 通用视频任务插件 (${esc(vp.plugin_key)})</strong><div class="alert-item info"><span><strong>${esc(actText)}${esc(verText)}</strong> · ${esc(parts.join(" | "))}</span></div></div>`);
  }

  if (grChanges.length) {
    sections.push(`<div class="mb-10"><strong>📐 分组倍率变动 (${grChanges.length})</strong>` +
      grChanges.map(([g, o, n]) => `<div class="alert-item info"><span><strong>${esc(g)}</strong>: ${esc(o ?? "新增")} → <strong>${esc(n)}</strong></span></div>`).join("") + `</div>`);
  }
  if (mpChanges.length) {
    sections.push(`<div class="mb-10"><strong>💰 模型价格变动 (${mpChanges.length})</strong>` +
      mpChanges.map(([opt, m, o, n]) => `<div class="alert-item info"><span>[${esc(opt)}] <strong>${esc(m)}</strong>: ${esc(o ?? "新增")} → <strong>${esc(n)}</strong></span></div>`).join("") + `</div>`);
  }
  if (chChanges.length) {
    sections.push(`<div class="mb-10"><strong>🔄 渠道上下架 (${chChanges.length})</strong>` +
      chChanges.map((x) => `<div class="alert-item info"><span>${esc(x)}</span></div>`).join("") + `</div>`);
  }
  if (renames.length) {
    sections.push(`<div class="mb-10"><strong>✏️ 改名迁移 (${renames.length})</strong>` +
      renames.map(([kind, orig, oldN, newN]) => `<div class="alert-item info"><span>[${esc(kind)}] ${esc(orig)}: ${esc(oldN)} → <strong>${esc(newN)}</strong></span></div>`).join("") + `</div>`);
  }
  if (waiting.length) {
    sections.push(`<div class="mb-10"><strong>🔑 还没填 Key 的分组 (${waiting.length})</strong><div class="alert-item warn"><span>${esc(waiting.join("、"))}（去「分组、密钥与改名」填好 Key 就能自动上架）</span></div></div>`);
  }
  if (missingGroups.length) {
    sections.push(`<div class="mb-10"><strong>⏳ 上游暂时找不到的分组 (${missingGroups.length})</strong><div class="alert-item warn"><span>${esc(missingGroups.join("、"))}</span></div></div>`);
  }
  if (frozen.length) {
    sections.push(`<div class="mb-10"><strong>🛡️ 触发暴涨暴跌保护已暂停 (${frozen.length})</strong>` +
      frozen.map((x) => `<div class="alert-item danger"><span>[${esc(x[0])}] ${esc(x[1])}</span></div>`).join("") + `</div>`);
  }
  if (protocolHints.length) {
    sections.push(`<div class="mb-10"><strong>🔌 接口协议提醒 (${protocolHints.length})</strong>` +
      protocolHints.map((x) => `<div class="alert-item info"><span>${esc(x)}</span></div>`).join("") + `</div>`);
  }
  if (warnings.length) {
    sections.push(`<div><strong>ℹ️ 温馨提醒 (${warnings.length})</strong>` +
      warnings.map((x) => `<div class="alert-item warn"><span>${esc(x)}</span></div>`).join("") + `</div>`);
  }

  detEl.innerHTML = sections.length
    ? sections.join("")
    : `<div class="empty">这次检查所有价格和渠道都和上游一致，不用改任何东西 ✅</div>`;
}

const CHANNEL_TYPE_LABELS = {
  1: "1 OpenAI",
  14: "14 Anthropic",
  24: "24 Gemini",
};

function fmtChannelType(t) {
  const n = Number(t);
  if (!Number.isInteger(n) || n <= 0) return "";
  return CHANNEL_TYPE_LABELS[n] || `类型 ${n}`;
}

function renderGroupsAndModels(up, curOv, forceGroups = false) {
  const gWrap = $("groupsTableWrap");
  const mWrap = $("modelsTableWrap");
  if (!up || !curOv) {
    gWrap.innerHTML = `<div class="empty">请先添加并选择一个上游。</div>`;
    mWrap.innerHTML = `<div class="empty">暂无已上架模型。</div>`;
    return;
  }
  const uCfg = getSelectedUpstreamCfg();
  const overridesMap = (uCfg && uCfg.channel_type_overrides) || {};
  const gFilter = ($("groupSearch").value || "").trim().toLowerCase();
  const manual = curOv.access_mode === "manual";
  const rows = (up.rows || []).filter((r) => {
    if (!gFilter) return true;
    return [r.group, r.local, r.channel, ...(r.models || [])].join(" ").toLowerCase().includes(gFilter);
  });

  const keepGroupsDom =
    !forceGroups &&
    document.activeElement &&
    gWrap.contains(document.activeElement) &&
    document.activeElement.matches("[data-group-type-select]");

  if (!keepGroupsDom) {
    if (!rows.length) {
      gWrap.innerHTML = `<div class="empty">暂时没有分组列表。先回首页点一次「试跑预览」或点上方「拉取主站与上游最新状态」就能看到。</div>`;
    } else {
      gWrap.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>上游分组名</th>
              <th>密钥状态</th>
              <th>主站分组名</th>
              <th>主站渠道名</th>
              <th>已上架模型</th>
              <th>主站倍率</th>
              <th>渠道协议</th>
              <th>状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            ${rows.map((r) => {
              const stText = r.excluded
                ? "已屏蔽"
                : (STATUS_LABELS[r.state] || (!r.count ? "暂不可用" : r.saved ? "待同步" : manual ? "待填 Key" : "待自动建 Key"));
              const stCls = r.state === "enabled"
                ? "b-ok"
                : r.state === "disabled_by_loss"
                  ? "b-err"
                  : r.excluded
                    ? "b-muted"
                    : "b-warn";
              const keyBadge = r.saved
                ? `<span class="badge b-ok">${r.key_source === "auto_created" ? "自动已存" : "已填好"}</span>`
                : `<span class="badge b-warn">还没填</span>`;
              const hasOverride = Object.prototype.hasOwnProperty.call(overridesMap, r.group);
              const overrideVal = hasOverride ? Number(overridesMap[r.group]) : null;
              const dec = r.channel_type_decision || null;
              const effectiveType = dec ? (dec.target_type ?? dec.current_type) : null;
              const autoLabel =
                effectiveType && (!dec || dec.reason !== "manual_override")
                  ? `自动 (${fmtChannelType(effectiveType)})`
                  : "自动识别";
              const selVal = hasOverride && Number.isInteger(overrideVal) ? String(overrideVal) : "";
              const hasCustomOpt =
                hasOverride &&
                Number.isInteger(overrideVal) &&
                ![1, 14, 24].includes(overrideVal);
              let subHint = "";
              if (!hasOverride && r.protocol_hint) {
                const suggest = r.protocol_hint.includes("24 Gemini")
                  ? "可切 24 Gemini"
                  : r.protocol_hint.includes("14 Anthropic")
                    ? "可切 14 Anthropic"
                    : "支持原生协议";
                subHint = `<div class="type-cell-hint" title="${esc(r.protocol_hint)}">${esc(suggest)}</div>`;
              } else if (hasOverride) {
                subHint = `<div class="type-cell-hint is-override">已手动指定</div>`;
              }
              return `
                <tr>
                  <td><strong>${esc(r.group)}</strong></td>
                  <td>${keyBadge}</td>
                  <td>${esc(r.local || "—")}</td>
                  <td>${esc(r.channel || "—")}</td>
                  <td>${r.state === "enabled" ? esc(r.models.length) : 0} / ${esc(r.count)}</td>
                  <td>${r.target_ratio !== null && r.target_ratio !== undefined ? esc(fmtNum(r.target_ratio)) : "—"}</td>
                  <td>
                    <div class="type-cell">
                      <select class="table-type-select ${hasOverride ? "is-override" : ""}" data-group-type-select="${esc(r.group)}" aria-label="${esc(r.group)} 渠道协议">
                        <option value="" ${selVal === "" ? "selected" : ""}>${esc(autoLabel)}</option>
                        <option value="1" ${selVal === "1" ? "selected" : ""}>1 OpenAI</option>
                        <option value="14" ${selVal === "14" ? "selected" : ""}>14 Anthropic</option>
                        <option value="24" ${selVal === "24" ? "selected" : ""}>24 Gemini</option>
                        ${hasCustomOpt ? `<option value="${esc(selVal)}" selected>类型 ${esc(selVal)} (自定义)</option>` : ""}
                        <option value="__custom__">自定义编号…</option>
                      </select>
                      ${subHint}
                    </div>
                  </td>
                  <td><span class="badge ${stCls}">${esc(stText)}</span></td>
                  <td>
                    <div class="btn-row">
                      <button class="btn btn-ghost btn-xs" type="button" data-action="open-group-secret" data-group="${esc(r.group)}">${r.saved ? "换 Key" : "填 Key"}</button>
                      ${r.local ? `<button class="btn btn-ghost btn-xs" type="button" data-action="open-rename" data-kind="group" data-origin="${esc(r.group)}" data-current="${esc(r.local)}">改名</button>` : ""}
                      <button class="btn btn-ghost btn-xs" type="button" data-action="toggle-exclude-group" data-group="${esc(r.group)}">${r.excluded ? "恢复" : "屏蔽"}</button>
                    </div>
                  </td>
                </tr>
              `;
            }).join("")}
          </tbody>
        </table>
      `;
    }
  }

  // 受管模型与在线改名表（含上游最终扣费与主站最终扣费核对）
  const mFilter = ($("modelSearch").value || "").trim().toLowerCase();
  const pricingMap = (up && up.model_pricing) || {};
  const modelMap = new Map();
  for (const r of (up.rows || [])) {
    for (const [orig, localM] of Object.entries(r.mapping || {})) {
      if (!modelMap.has(orig)) modelMap.set(orig, { name: localM, groups: [] });
      modelMap.get(orig).groups.push(r.group);
    }
  }
  const mRows = [...modelMap.entries()].filter(([orig, info]) => {
    if (!mFilter) return true;
    return [orig, info.name, ...info.groups].join(" ").toLowerCase().includes(mFilter);
  });

  function renderPriceLines(items, side) {
    if (!items || !items.length) return `<span class="text-muted">—</span>`;
    const multi = items.length > 1;
    return `<div class="price-stack">${items.map((it) => {
      const grpTag = multi ? `<span class="price-grp">${esc(it.groups.join("/"))}</span>` : "";
      const txt = side === "up" ? it.upstream_text : it.local_text;
      const tip = side === "up" ? it.upstream_detail : it.local_detail;
      const mkBadge = side === "dm" && it.markup ? `<span class="price-mk">×${esc(it.markup)}</span>` : "";
      return `<div class="price-line ${side === "dm" ? "price-dm" : "price-up"}" title="${esc(tip || "")}">${grpTag}<span>${esc(txt)}</span>${mkBadge}</div>`;
    }).join("")}</div>`;
  }

  if (!mRows.length) {
    mWrap.innerHTML = `<div class="empty">还没有已上架的模型（完成一次「同步到主站」后就能在这里对比进价和卖价、以及改名）。</div>`;
  } else {
    mWrap.innerHTML = `
      <table>
        <thead>
          <tr>
            <th>上游模型原名</th>
            <th>主站展示名</th>
            <th>所在分组</th>
            <th>上游进价</th>
            <th>主站卖价</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          ${mRows.map(([orig, info]) => {
            const pItems = (pricingMap[orig] && pricingMap[orig].items) || [];
            return `
            <tr>
              <td><strong>${esc(orig)}</strong></td>
              <td><span class="badge b-info">${esc(info.name)}</span></td>
              <td>${esc(info.groups.join("、"))}</td>
              <td>${renderPriceLines(pItems, "up")}</td>
              <td>${renderPriceLines(pItems, "dm")}</td>
              <td>
                <button class="btn btn-ghost btn-xs" type="button" data-action="open-rename" data-kind="model" data-origin="${esc(orig)}" data-current="${esc(info.name)}">改名</button>
              </td>
            </tr>
          `;
          }).join("")}
        </tbody>
      </table>
    `;
  }
}

function renderBillingTab(up, curOv) {
  const actBar = $("billingActionBar");
  const notice = $("billingModeNotice");
  const billsEl = $("billsContainer");
  const lossesEl = $("lossesTableWrap");
  const snapsEl = $("snapshotsTableWrap");

  if (!up || !curOv) {
    actBar.innerHTML = "";
    notice.innerHTML = "";
    billsEl.innerHTML = `<div class="empty">请先选择一个上游。</div>`;
    lossesEl.innerHTML = `<div class="empty">无记录</div>`;
    snapsEl.innerHTML = `<div class="empty">无记录</div>`;
    return;
  }

  const manual = curOv.access_mode === "manual";
  if (manual) {
    actBar.innerHTML = `<span class="badge b-muted">手动填 Key 模式 · 暂不支持查账</span>`;
    notice.innerHTML = `<div class="alert-item warn mb-10"><span>这家上游用的是「手动填分组 Key 模式」（没给系统令牌），拿不到上游后台的消费账单，所以自动查账和亏本自动下架已自动关闭，不用担心误关渠道。</span></div>`;
    billsEl.innerHTML = `<div class="empty">手动填 Key 模式无法拉取上游账单。</div>`;
  } else {
    const stopOn = Boolean(curOv.auto_disable_on_severe_loss);
    actBar.innerHTML = `
      <span class="badge ${stopOn ? "b-err" : "b-ok"}">${stopOn ? "亏本自动停售已开启" : "当前只提醒（不会自动停售）"}</span>
      <button class="btn ${stopOn ? "btn-ghost" : "btn-warn"} btn-sm" type="button" data-action="toggle-stop">${stopOn ? "关闭亏本自动停售" : "开启亏本自动停售"}</button>
      <button class="btn btn-primary btn-sm" type="button" data-action="run-billing">📊 马上查一次账</button>
    `;
    notice.innerHTML = "";
    const bills = up.bills || [];
    if (!bills.length) {
      billsEl.innerHTML = `<div class="alert-item info"><span>还没有查账记录。等有了真实订单后，点右上角「马上查一次账」核对清楚，再决定要不要开亏本自动停售。</span></div>`;
    } else {
      billsEl.innerHTML = bills.map((b, idx) => `
        <details class="bill-details" ${idx === 0 ? "open" : ""}>
          <summary>
            ${esc(fmtTime(b.window_end))} | 进货花费 ${esc(fmtMoney(b.total_upstream_usd))} · 主站实收 ${esc(fmtMoney(b.total_local_usd))} · 赚了 ${esc(fmtMoney(b.total_profit_usd))}
            | <span class="badge ${b.anomaly_count > 0 ? "b-err" : "b-ok"}">${b.status === "partial" ? "部分分组" : "异常 " + b.anomaly_count + " 项"}</span>
          </summary>
          ${(b.items && b.items.length) ? `
            <div class="overflow-x mt-8">
              <table>
                <thead>
                  <tr>
                    <th>上游分组</th><th>主站模型</th><th>上游/主站订单数</th><th>进货花费</th><th>主站实收</th><th>利润</th><th>实际/目标加价</th><th>结果</th>
                  </tr>
                </thead>
                <tbody>
                  ${b.items.map((x) => `
                    <tr>
                      <td>${esc(x.upstream_group)}</td>
                      <td><strong>${esc(x.local_model)}</strong></td>
                      <td>${esc(x.upstream_req_count)} / ${esc(x.local_req_count)}</td>
                      <td>${esc(fmtMoney(x.upstream_cost_usd))}</td>
                      <td>${esc(fmtMoney(x.local_revenue_usd))}</td>
                      <td>${esc(fmtMoney(x.profit_usd))}</td>
                      <td>${x.actual_markup ? esc(Number(x.actual_markup).toFixed(3)) : "—"} / ${esc(x.expected_markup)}</td>
                      <td><span class="badge ${x.anomaly_type === "ok" ? "b-ok" : x.anomaly_type === "loss" ? "b-err" : "b-warn"}">${esc(STATUS_LABELS[x.anomaly_type] || x.anomaly_type)}</span></td>
                    </tr>
                  `).join("")}
                </tbody>
              </table>
            </div>
          ` : `<div class="empty">这段时间里没有消费订单</div>`}
        </details>
      `).join("");
    }
  }

  // 止损隔离列表
  const losses = up.losses || [];
  if (!losses.length) {
    lossesEl.innerHTML = `<div class="empty">太棒了，目前没有因亏本被停售的模型 ✅</div>`;
  } else {
    lossesEl.innerHTML = `
      <table>
        <thead>
          <tr><th>停售时间</th><th>上游分组</th><th>上游原名</th><th>主站模型名</th><th>状态</th><th>操作</th></tr>
        </thead>
        <tbody>
          ${losses.map((x) => `
            <tr>
              <td>${esc(fmtTime(x.quarantined_at))}</td>
              <td>${esc(x.upstream_group)}</td>
              <td><strong>${esc(x.upstream_model)}</strong></td>
              <td>${esc(x.local_model)}</td>
              <td><span class="badge ${x.applied_to_remote ? "b-err" : "b-warn"}">${x.applied_to_remote ? "已停售下架" : "等待下架"}</span></td>
              <td><button class="btn btn-warn btn-xs" type="button" data-action="release-loss" data-id="${esc(x.id)}" data-group="${esc(x.upstream_group)}" data-model="${esc(x.upstream_model)}">恢复上架</button></td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    `;
  }

  // 受管价格快照与键级回滚
  const snaps = up.snapshots || [];
  if (!snaps.length) {
    snapsEl.innerHTML = `<div class="empty">还没有改价备份（正式同步改过价格后会自动留底）。</div>`;
  } else {
    snapsEl.innerHTML = `
      <table>
        <thead>
          <tr><th>备份编号</th><th>时间</th><th>修改位置</th><th>变动内容</th><th>操作</th></tr>
        </thead>
        <tbody>
          ${snaps.map((s) => `
            <tr>
              <td>#${esc(s.snapshot_id)}</td>
              <td>${esc(fmtTime(s.created_at))}</td>
              <td><span class="badge b-info">${esc(s.option_name)}</span></td>
              <td>${esc(s.count)} 项（${esc(s.keys.slice(0, 4).join(", "))}${s.keys.length > 4 ? " …" : ""}）</td>
              <td>
                ${s.rollbackable
                  ? `<button class="btn btn-ghost btn-xs" type="button" data-action="rollback-snap" data-id="${esc(s.snapshot_id)}" data-opt="${esc(s.option_name)}">一键撤回</button>`
                  : `<span class="text-muted text-sm">新增/删除项不能撤回</span>`}
              </td>
            </tr>
          `).join("")}
        </tbody>
      </table>
    `;
  }
}

function renderLogsAndHistory(logs, history) {
  const logBox = $("logBox");
  const atBottom = logBox.scrollTop + logBox.clientHeight >= logBox.scrollHeight - 25;
  logBox.innerHTML = logs.length
    ? logs.map((item) => `<div class="log-${esc(item.level)}">${esc(item.line)}</div>`).join("")
    : "暂无进程日志";
  if (atBottom) logBox.scrollTop = logBox.scrollHeight;

  const hBody = $("historyBody");
  if (!history.length) {
    hBody.innerHTML = `<tr><td colspan="7" class="empty">暂无执行记录</td></tr>`;
    return;
  }
  const WRITE_LABELS = {
    GroupRatio: "分组倍率",
    ModelRatio: "聊天输入价",
    CompletionRatio: "聊天输出价",
    ModelPrice: "按次价",
    "billing_setting.billing_mode": "阶梯计费模式",
    "billing_setting.billing_expr": "视频/阶梯价",
    UserUsableGroups: "前台分组菜单",
    channels: "渠道列表",
    video_plugin: "视频插件",
  };
  const ERR_LABELS = {
    RemoteError: "网络请求失败（请检查上游/主站地址或网络）",
    TimeoutError: "连接超时",
    ValueError: "配置或价格核对未通过",
  };
  hBody.innerHTML = history.map((h) => {
    const modeLabel = h.billing
      ? "实扣查账"
      : (h.dry_run ? "试跑预览" : (h.force ? "强行同步" : (TRIGGER_LABELS[h.trigger] || h.trigger)));
    const stCls = h.status === "ok" ? "b-ok" : h.status === "failed" ? "b-err" : "b-warn";
    const stats = h.billing
      ? `异常 ${esc(h.anomalies ?? 0)} 项`
      : `${esc(h.unchanged)} / ${esc(h.group_ratio_changes)} / ${esc(h.model_price_changes)} / ${esc(h.channel_changes)} / ${esc(h.blocked)} / ${esc(h.pending_removals)}`;
    const niceWrites = (h.writes || []).map((w) => {
      if (WRITE_LABELS[w]) return WRITE_LABELS[w];
      if (String(w).startsWith("Channel#")) return "渠道 #" + String(w).slice(8);
      if (String(w).startsWith("channel:disable:")) return "停用渠道 " + String(w).slice(16);
      return w;
    });
    const niceErr = h.error ? (ERR_LABELS[h.error] || h.error) : "";
    const notes = [
      niceWrites.length ? "已更新: " + niceWrites.join("、") : "",
      niceErr ? "失败原因: " + niceErr : "",
      ...(h.warnings || []),
    ].filter(Boolean).join("；") || "无";
    return `
      <tr>
        <td>${esc(fmtTime(h.time))}</td>
        <td><strong>${esc(h.upstream_code)}</strong></td>
        <td><span class="badge ${h.dry_run ? "b-muted" : "b-info"}">${esc(modeLabel)}</span></td>
        <td><span class="badge ${stCls}">${esc(STATUS_LABELS[h.status] || h.status)}</span></td>
        <td>${esc(h.duration_ms)}ms</td>
        <td>${stats}</td>
        <td>${esc(notes)}</td>
      </tr>
    `;
  }).join("");
}

// =========================
// 实时探测：主站真实渠道 + 实时目标 GroupRatio 对比表
// =========================
async function discoverLive(silent = false) {
  if (discoverInFlight) return;
  discoverInFlight = true;
  const btn = $("btnDiscover");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "拉取中...";
  }
  try {
    const query = selectedCode ? "?code=" + encodeURIComponent(selectedCode) : "";
    discoveredData = await api("/api/discover" + query);
    renderDiscoverPanel();
    if (dashboardData) renderOnboardingGuide(dashboardData);
    if (!silent) toast("已拉取主站与上游的最新状态", "ok");
  } catch (err) {
    if (!silent) toast("拉取失败: " + err.message, "err");
  } finally {
    discoverInFlight = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = "🔎 拉取主站与上游最新状态";
    }
  }
}

function renderDiscoverPanel() {
  const panel = $("discoverPanel");
  if (!discoveredData) return;
  const d = discoveredData;
  const uCfg = getSelectedUpstreamCfg();
  let html = "";
  if (d.local_error) {
    html += `<div class="alert-item warn"><span>${esc(d.local_error)}</span></div>`;
  }
  if (d.upstream_error) {
    html += `<div class="alert-item warn"><span>${esc(d.upstream_error)}</span></div>`;
  }
  const ug = d.upstream_groups || [];
  if (ug.length) {
    html += `
      <div class="overflow-x mb-14">
        <table>
          <thead>
            <tr>
              <th>上游分组 (${esc(d.upstream_code)})</th>
              <th>目标主站分组</th>
              <th>上游倍率</th>
              <th>生效组加价</th>
              <th>目标主站倍率</th>
              <th>主站现行倍率</th>
              <th>模型数</th>
              <th>状态</th>
            </tr>
          </thead>
          <tbody>
            ${ug.map((g) => {
              const liveMarkup = uCfg
                ? Number((uCfg.group_markups && uCfg.group_markups[g.upstream_group]) ?? uCfg.default_markup ?? g.markup)
                : g.markup;
              const liveTarget = Number.isFinite(liveMarkup) && Number.isFinite(g.upstream_ratio)
                ? g.upstream_ratio * liveMarkup
                : g.target_ratio;
              const diff = g.local_ratio !== null && g.local_ratio !== undefined && Math.abs(Number(g.local_ratio) - liveTarget) > 1e-6;
              return `
                <tr>
                  <td><strong>${esc(g.upstream_group)}</strong></td>
                  <td>${esc(g.local_group || "—")}</td>
                  <td>×${esc(fmtNum(g.upstream_ratio))}</td>
                  <td>×${esc(fmtNum(liveMarkup))}</td>
                  <td><span class="badge ${diff ? "b-warn" : "b-ok"}">${esc(fmtNum(liveTarget))}</span></td>
                  <td>${g.local_ratio !== null && g.local_ratio !== undefined ? esc(fmtNum(g.local_ratio)) : "未设置"}</td>
                  <td>${esc(g.model_count)}</td>
                  <td>${g.excluded ? `<span class="badge b-muted">已排除</span>` : (g.has_key ? `<span class="badge b-ok">有 Key</span>` : `<span class="badge b-warn">待录 Key</span>`)}</td>
                </tr>
              `;
            }).join("")}
          </tbody>
        </table>
      </div>
    `;
  }

  const chs = d.local_channels || [];
  if (chs.length) {
    const chips = chs.map((c) => {
      const tagLabel = c.managed_by ? `自动托管:${c.managed_by}` : "手工渠道（不动）";
      const cls = c.managed_by ? (c.status === 1 ? "b-info" : "b-muted") : "b-ok";
      return `<span class="badge ${cls}">#${esc(c.id)} ${esc(c.name)} [${esc(c.group)}] (${esc(c.model_count)}模型 · ${esc(tagLabel)})</span>`;
    }).join(" ");
    html += `
      <div class="alert-item info col-stack">
        <div><strong>主站后台真实渠道 (${chs.length})：</strong><div class="chip-wrap">${chips}</div></div>
      </div>
    `;
  }
  panel.innerHTML = html || `<div class="empty">未拉取到分组或渠道信息</div>`;
}

// =========================
// 弹窗业务：新增/编辑上游、加密录密、在线改名
// =========================
function openUpstreamModal(isAdd, targetCode = "") {
  const users = (dashboardData && dashboardData.overview && dashboardData.overview.users) || [];
  const u = isAdd ? {} : (users.find((x) => x.code === (targetCode || selectedCode)) || {});
  openModal(
    isAdd ? "添加上游货源站" : `修改上游 · ${u.internal_name || u.code}`,
    "保存上游",
    async () => {
      const payload = {
        revision: configRevision,
        code: cInput.value.trim(),
        internal_name: internalInput.value.trim(),
        public_name: pubInput.value.trim(),
        base_url: urlInput.value.trim().replace(/\/+$/, ""),
        user_id: uidInput.value.trim(),
        access_mode: modeSel.value,
        default_markup: Number(markupInput.value),
        enabled: enabledChk.checked,
      };
      if (!isAdd && (payload.base_url !== u.base_url || payload.user_id !== u.user_id || payload.access_mode !== u.access_mode)) {
        if (!confirm("修改上游网址、账号 ID 或接入方式后，为了安全会自动暂停这个上游并清空旧密钥（需要重新填一次密钥），主站已有渠道不会被误关。确定修改吗？")) {
          return false;
        }
        payload.confirm_identity = true;
      }
      await api(isAdd ? "/add" : "/edit", { method: "POST", body: JSON.stringify(payload) });
      selectedCode = payload.code;
      discoveredData = null;
      return payload.confirm_identity ? "已保存并暂停，请重新填入密钥后再启用。" : "上游设置已保存！";
    },
    {
      showRemove: !isAdd,
      onRemove: () => {
        openModal(`删除上游 · ${u.internal_name}`, "确认删除并停用渠道", async () => {
          await api("/remove", {
            method: "POST",
            body: JSON.stringify({ revision: configRevision, code: u.code, confirm_code: confirmInput.value.trim() }),
          });
          selectedCode = "";
          discoveredData = null;
          return `已删除上游 ${u.code}，主站对应渠道已安全停用。`;
        });
        addModalNote("会停用这个上游在你主站上的所有自动托管渠道，并清空已保存的密钥；不会删除你在上游网站自己建的 Key。");
        const confirmInput = addModalField(`请输入代号 ${u.code} 确认删除`, "");
      },
    }
  );
  const cInput = addModalField("简短代号（如 s2，保存后不可改，建议别写上游真名）", u.code || "");
  cInput.readOnly = !isAdd;
  const internalInput = addModalField("你自己的备注名（只给自己看，绝不显示给客户）", u.internal_name || "");
  const pubInput = addModalField("对外展示名（如 线路2，会显示在主站渠道名里）", u.public_name || "");
  const urlInput = addModalField("上游中转站网址（https:// 开头）", u.base_url || "", null, "url");
  const modeSel = addModalField("接入方式", u.access_mode || "manual", [
    ["manual", "手动填入各分组的 sk- Key（上游没开系统令牌选这个）"],
    ["auto", "填系统令牌全自动建 Key + 自动查账"],
  ]);
  const uidInput = addModalField("你在上游的账号 ID（只有全自动模式需要填）", u.user_id || "");
  const syncUidReq = () => {
    const manual = modeSel.value === "manual";
    uidInput.parentElement.classList.toggle("hidden", manual);
    uidInput.required = !manual;
  };
  modeSel.addEventListener("change", syncUidReq);
  syncUidReq();
  const markupInput = addModalField("默认加价倍数（填 1.5 就是在上游进价上加价 50%）", u.default_markup ?? 1.5, null, "number");
  markupInput.step = "any";
  markupInput.min = "0.01";
  const enabledChk = addModalField("启用这个上游参与自动同步", u.enabled ?? true, null, "checkbox");
  addModalNote("取消启用只是暂停同步，不会关掉你主站已经在跑的渠道。");
}

function openSecretModal(group = "", isAccess = false, targetCode = "") {
  const users = (dashboardData && dashboardData.overview && dashboardData.overview.users) || [];
  const u = users.find((x) => x.code === (targetCode || selectedCode)) || getSelectedUpstreamOverview();
  if (!u) return;
  const rows = (dashboardData && dashboardData.upstream && dashboardData.upstream.code === u.code)
    ? (dashboardData.upstream.rows || [])
    : [];
  const discoveredGroups = (discoveredData && discoveredData.upstream_code === u.code)
    ? (discoveredData.upstream_groups || []).map((g) => g.upstream_group)
    : [];
  const allGroups = [...new Set([...rows.map((r) => r.group), ...discoveredGroups, ...(group ? [group] : [])])];

  openModal(
    isAccess ? `填入上游系统令牌 · ${u.internal_name}` : `填入分组 API Key · ${u.internal_name}`,
    "加密保存",
    async () => {
      const g = isAccess ? "" : (groupCtrl.value || "").trim();
      const val = secretInput.value.trim();
      if (!isAccess && !g) throw new Error("请先选择或填写上游分组名");
      if (!val) throw new Error("请粘贴密钥内容");
      await api("/secret", {
        method: "POST",
        body: JSON.stringify({
          code: u.code,
          revision: configRevision,
          host: u.base_url,
          group: g,
          secret: val,
        }),
      });
      secretInput.value = "";
      return (g || "系统令牌") + " 已高强度加密保存！";
    }
  );
  addModalNote(`${u.internal_name} (${u.code}) · ${u.base_url}`);
  let groupCtrl = null;
  if (!isAccess) {
    if (allGroups.length) {
      const opts = allGroups.map((g) => {
        const saved = rows.some((r) => r.group === g && r.saved);
        return [g, g + (saved ? "（已填过，再填会覆盖）" : "")];
      });
      groupCtrl = addModalField("选择上游分组", group || allGroups[0], opts);
    } else {
      groupCtrl = addModalField("上游分组名（可先去「分组、密钥与改名」拉一次列表）", group || "");
    }
  }
  const secretInput = addModalField(
    isAccess ? "上游系统令牌（Access Token）" : "这个分组对应的 sk- API Key",
    "",
    null,
    "password"
  );
  addModalNote("密钥会高强度加密保存，保存后不会再显示明文。点保存时系统会自动帮你检查这个 Key 属不属于选中的分组，防止贴串。");
}

function openRenameModal(kind, origin, currentName) {
  const u = getSelectedUpstreamOverview();
  if (!u) return;
  openModal(
    kind === "group" ? "修改主站里的分组名" : "修改主站里的模型名",
    "检查防重名并同步修改",
    async () => {
      const val = nameInput.value.trim();
      if (val === currentName) throw new Error("新名字和现在一样，请换个名字，或留空恢复默认前缀。");
      if (!confirm(`确定把「${currentName}」改成「${val || "默认带前缀的名字"}」吗？\n系统会先检查有没有撞名，再平滑切换价格和渠道，不会弄断在线服务。`)) {
        return false;
      }
      const res = await api("/rename", {
        method: "POST",
        body: JSON.stringify({
          code: u.code,
          revision: configRevision,
          kind,
          origin,
          value: val,
          confirmed: true,
        }),
      });
      discoveredData = null;
      return res.report && res.report.status === "ok"
        ? "改名成功，已同步到主站！"
        : "配置已保存，同步有提示或保护拦截，请去首页看明细。";
    }
  );
  addModalNote(`上游原名：${origin}　|　现在主站名：${currentName}`);
  const nameInput = addModalField("改成什么名字（留空则恢复默认前缀）", currentName);
  nameInput.required = false;
  nameInput.maxLength = kind === "group" ? 64 : 128;
  if (kind === "model") {
    const quickBtn = document.createElement("button");
    quickBtn.type = "button";
    quickBtn.className = "btn btn-ghost btn-sm mb-8";
    quickBtn.textContent = "一键填入上游原名（去掉前缀）";
    quickBtn.addEventListener("click", () => { nameInput.value = origin; });
    $("modalFields").appendChild(quickBtn);
  }
  addModalNote("提示：如果老客户的程序已经写死了旧名字，改名后记得通知他们换新名字。");
}

function openResolveBlockedModal(model) {
  const u = getSelectedUpstreamOverview();
  const uCfg = getSelectedUpstreamCfg();
  const up = dashboardData && dashboardData.upstream;
  if (!u || !up) return;
  const statusCode = (up.blocked && up.blocked[model]) || "unresolvable";
  const det = (up.blocked_details && up.blocked_details[model]) || {};
  const reasonText = det.reason || BLOCK_REASONS[statusCode] || statusCode;
  const groups = Array.isArray(det.groups) ? det.groups : [];
  const targetRatios = det.target_ratios || {};
  const floorVal = Number.isFinite(Number(det.floor)) ? Number(det.floor) : 0.005;
  const hasTieredExpr = Boolean(det.api_billing_expr && String(det.api_billing_expr).trim());
  const isMarkupConflict = statusCode === "conflict" && uCfg && uCfg.model_markups && Object.prototype.hasOwnProperty.call(uCfg.model_markups, model);

  // 根据拦截原因自动选出最合适的默认修复步骤
  let defaultStrategy = "manual_price";
  if (statusCode === "locked") defaultStrategy = "unlock";
  else if (statusCode === "prefix_usage") defaultStrategy = "unprefix";
  else if (statusCode === "floor") defaultStrategy = "markup";
  else if (isMarkupConflict) defaultStrategy = "clear_model_markup";

  let defaultPriceKind = "model_price";
  if (hasTieredExpr) defaultPriceKind = "tiered_expr";
  else if (det.api_quota_type === 0 && Number(det.api_model_ratio) > 0) defaultPriceKind = "token_ratio";

  openModal(`修复并上架 · ${model}`, "检查并上架", async () => {
    const strategy = stratSel.value;
    const payload = {
      code: u.code,
      revision: configRevision,
      model,
      strategy,
      apply_now: applyNowChk.checked,
    };
    if (strategy === "manual_price") {
      const pk = priceKindSel.value;
      if (pk === "model_price") {
        payload.override = { kind: "model_price", price: Number(priceInp.value) };
      } else if (pk === "token_ratio") {
        payload.override = {
          kind: "token_ratio",
          model_ratio: Number(mrInp.value),
          completion_ratio: Number(crInp.value),
        };
      } else {
        payload.override = { kind: "tiered_expr", expr: exprTxt.value.trim() };
      }
      if (modOptSel.value) payload.modality = modOptSel.value;
    } else if (strategy === "modality") {
      payload.modality = modFixSel.value;
    } else if (strategy === "markup") {
      payload.markup = Number(markupFixInp.value);
    }
    const res = await api("/api/blocked/resolve", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    discoveredData = null;
    if (res.applied) {
      return `模型 ${model} 已通过预检并成功同步上架！`;
    }
    return `模型 ${model} 已保存修复并通过预检，点击「立即正式同步」即可上线。`;
  });

  const fieldsRoot = $("modalFields");

  // 第 1 步：拦截原因诊断卡片
  const step1 = document.createElement("div");
  step1.className = "wizard-step";
  let rawLines = "";
  if (det.api_billing_mode || det.api_quota_type !== undefined) {
    const parts = [];
    if (det.api_billing_mode) parts.push(`计费模式: ${det.api_billing_mode}`);
    if (det.api_quota_type !== undefined && det.api_quota_type !== null) {
      parts.push(det.api_quota_type === 1 ? `按次价: ${fmtNum(det.api_model_price)}` : `按字数倍率: 输入=${fmtNum(det.api_model_ratio)}, 输出=${fmtNum(det.api_completion_ratio)}`);
    }
    rawLines += `<div class="wizard-kv"><strong>上游接口返回的价格：</strong>${esc(parts.join(" | "))}</div>`;
  }
  if (hasTieredExpr) {
    rawLines += `<div class="wizard-kv"><strong>上游阶梯计费公式：</strong><code class="wizard-code">${esc(det.api_billing_expr)}</code></div>`;
  }
  const groupSummary = groups.length
    ? groups.map((g) => `${g}(卖价倍率 ×${fmtNum(targetRatios[g])})`).join("、")
    : "请先点一次「试跑预览」查看所属分组";
  step1.innerHTML = `
    <div class="wizard-step-title">第 1 步：为什么被拦下？</div>
    <div class="wizard-kv"><strong>原因分类：</strong><span class="badge b-err">${esc(BLOCK_REASONS[statusCode] || statusCode)}</span></div>
    <div class="wizard-kv"><strong>详细说明：</strong>${esc(reasonText)}</div>
    <div class="wizard-kv"><strong>识别类型 / 所在分组：</strong>${esc(DOC_CAT_LABELS[det.modality] || det.modality || "未知")} · ${esc(groupSummary)}</div>
    ${rawLines}
  `;
  fieldsRoot.appendChild(step1);

  // 第 2 步：选择并填写修复方案
  const step2 = document.createElement("div");
  step2.className = "wizard-step";
  step2.innerHTML = `<div class="wizard-step-title">第 2 步：按引导核实并填写修复方案</div>`;
  fieldsRoot.appendChild(step2);

  const stratWrap = document.createElement("div");
  stratWrap.className = "field";
  stratWrap.innerHTML = `<label>怎么解决？选一种方式</label>`;
  const stratSel = document.createElement("select");
  [
    ["manual_price", "手动填入核实过的真实进价（最通用）"],
    ["unprefix", "去掉前缀直接用上游原名（解决部分视频模型不能带前缀的问题）"],
    ["modality", "纠正模型类型（比如画图被认成了聊天）后重新识别"],
    ["markup", "调高这个模型的加价倍数（解决卖价低于底线的问题）"],
    ["clear_model_markup", "取消这个模型的单独加价（改成跟分组加价一致）"],
    ["unlock", "从「锁价名单」里移出来，恢复自动同步"],
  ].forEach(([v, t]) => stratSel.add(new Option(t, v)));
  stratSel.value = defaultStrategy;
  stratWrap.appendChild(stratSel);
  step2.appendChild(stratWrap);

  // --- 方案 A: 填入核实后的实际价格 ---
  const paneManual = document.createElement("div");
  const pkWrap = document.createElement("div");
  pkWrap.className = "field";
  pkWrap.innerHTML = `<label>这个模型怎么收费</label>`;
  const priceKindSel = document.createElement("select");
  [
    ["model_price", "按次固定进价（主站卖价 = 进价 × 分组倍率）"],
    ["token_ratio", "按字数计费（填输入倍率 + 输出倍率）"],
    ["tiered_expr", "按秒 / 按清晰度阶梯公式（直接确认采纳上游公式）"],
  ].forEach(([v, t]) => priceKindSel.add(new Option(t, v)));
  priceKindSel.value = defaultPriceKind;
  pkWrap.appendChild(priceKindSel);
  paneManual.appendChild(pkWrap);

  const boxPrice = document.createElement("div");
  boxPrice.className = "field";
  boxPrice.innerHTML = `<label>核实过的按次进价</label>`;
  const priceInp = document.createElement("input");
  priceInp.type = "number";
  priceInp.step = "any";
  priceInp.min = "0.000001";
  priceInp.placeholder = "例如 0.05（上游真实进价）";
  if (Number(det.api_model_price) > 0) priceInp.value = String(det.api_model_price);
  boxPrice.appendChild(priceInp);
  paneManual.appendChild(boxPrice);

  const boxRatio = document.createElement("div");
  boxRatio.className = "mini-grid-2 mb-8";
  const mrWrap = document.createElement("div");
  mrWrap.className = "field";
  mrWrap.innerHTML = `<label>输入价格倍率</label>`;
  const mrInp = document.createElement("input");
  mrInp.type = "number";
  mrInp.step = "any";
  mrInp.min = "0.000001";
  mrInp.placeholder = "例如 1.5";
  if (Number(det.api_model_ratio) > 0) mrInp.value = String(det.api_model_ratio);
  mrWrap.appendChild(mrInp);
  const crWrap = document.createElement("div");
  crWrap.className = "field";
  crWrap.innerHTML = `<label>输出价格倍率</label>`;
  const crInp = document.createElement("input");
  crInp.type = "number";
  crInp.step = "any";
  crInp.min = "0.000001";
  crInp.placeholder = "例如 3.0";
  if (Number(det.api_completion_ratio) > 0) crInp.value = String(det.api_completion_ratio);
  crWrap.appendChild(crInp);
  boxRatio.append(mrWrap, crWrap);
  paneManual.appendChild(boxRatio);

  const boxExpr = document.createElement("div");
  boxExpr.className = "field";
  boxExpr.innerHTML = `<label>核实过的按秒 / 阶梯计费公式</label>`;
  const exprTxt = document.createElement("textarea");
  exprTxt.className = "wizard-textarea";
  exprTxt.placeholder = "粘贴或确认上游的阶梯计费公式";
  exprTxt.value = hasTieredExpr ? String(det.api_billing_expr) : "";
  boxExpr.appendChild(exprTxt);
  paneManual.appendChild(boxExpr);

  const modOptWrap = document.createElement("div");
  modOptWrap.className = "field";
  modOptWrap.innerHTML = `<label>顺便纠正模型类型（可选）</label>`;
  const modOptSel = document.createElement("select");
  [
    ["", "保持自动识别"],
    ["text", "聊天模型"],
    ["image", "画图模型"],
    ["audio", "音乐 / 语音模型"],
    ["video", "视频模型"],
  ].forEach(([v, t]) => modOptSel.add(new Option(t, v)));
  modOptWrap.appendChild(modOptSel);
  paneManual.appendChild(modOptWrap);

  const calcPreview = document.createElement("div");
  calcPreview.className = "wizard-preview ok";
  paneManual.appendChild(calcPreview);
  step2.appendChild(paneManual);

  // --- 方案 B: 修正类型 ---
  const paneMod = document.createElement("div");
  paneMod.className = "field";
  paneMod.innerHTML = `<label>这个模型实际属于哪类？</label>`;
  const modFixSel = document.createElement("select");
  [
    ["text", "聊天模型"],
    ["image", "画图模型"],
    ["audio", "音乐 / 语音模型"],
    ["video", "视频模型"],
  ].forEach(([v, t]) => modFixSel.add(new Option(t, v)));
  modFixSel.value = ["text", "image", "audio", "video"].includes(det.modality) ? det.modality : "text";
  paneMod.appendChild(modFixSel);
  step2.appendChild(paneMod);

  // --- 方案 C: 调高单模型加价倍数 ---
  const paneMarkup = document.createElement("div");
  paneMarkup.className = "field";
  const curMk = Number((uCfg && uCfg.model_markups && uCfg.model_markups[model]) || (uCfg && uCfg.default_markup) || 1.5);
  let suggestMk = curMk;
  if (Number(det.min_effective) > 0 && floorVal > Number(det.min_effective)) {
    suggestMk = Math.ceil((curMk * floorVal / Number(det.min_effective)) * 10) / 10;
  }
  paneMarkup.innerHTML = `<label>设置单模型总加价倍数（当前底价下限 ${esc(fmtNum(floorVal))}，建议至少 ${esc(fmtNum(suggestMk))} 倍）</label>`;
  const markupFixInp = document.createElement("input");
  markupFixInp.type = "number";
  markupFixInp.step = "0.1";
  markupFixInp.min = "0.1";
  markupFixInp.value = String(suggestMk);
  paneMarkup.appendChild(markupFixInp);
  step2.appendChild(paneMarkup);

  // --- 方案 D/E: 提示文案 ---
  const paneSimpleNote = document.createElement("p");
  paneSimpleNote.className = "hint";
  step2.appendChild(paneSimpleNote);

  // 第 3 步：执行选项
  const step3 = document.createElement("div");
  step3.className = "wizard-step";
  step3.innerHTML = `<div class="wizard-step-title">第 3 步：预检与重上架</div>`;
  const applyLbl = document.createElement("label");
  applyLbl.className = "check-row";
  const applyNowChk = document.createElement("input");
  applyNowChk.type = "checkbox";
  applyNowChk.checked = true;
  const applySpan = document.createElement("span");
  applySpan.textContent = "预检通过后立即正式同步上架到主站（取消勾选则仅保存并演练）";
  applyLbl.append(applyNowChk, applySpan);
  const step3Hint = document.createElement("p");
  step3Hint.className = "hint mt-6";
  step3Hint.textContent = "系统会先执行无写入预检；如果仍不达标或仍触发拦截，会自动中止并提示原因，不会改动线上配置。";
  step3.append(applyLbl, step3Hint);
  fieldsRoot.appendChild(step3);

  function refreshCalcPreview() {
    const pk = priceKindSel.value;
    const grList = groups.length
      ? groups.map((g) => [g, Number(targetRatios[g] || 1)])
      : [["默认分组", Number((uCfg && uCfg.default_markup) || 1.5)]];
    if (pk === "model_price") {
      const p = Number(priceInp.value);
      if (!Number.isFinite(p) || p <= 0) {
        calcPreview.className = "wizard-preview warn";
        calcPreview.textContent = "请先填入大于 0 的按次底价以试算主站最终实售价。";
        return;
      }
      const items = grList.map(([g, gr]) => `${g}: ¥${fmtNum(p * gr)}`);
      const minSell = Math.min(...grList.map(([, gr]) => p * gr));
      const pass = minSell >= floorVal;
      calcPreview.className = "wizard-preview " + (pass ? "ok" : "warn");
      calcPreview.textContent = `实售价试算（底价 × 目标分组倍率）：${items.join("；")} | ${pass ? "✅ 高于底价护栏 " + fmtNum(floorVal) : "⚠️ 低于底价护栏 " + fmtNum(floorVal) + "，预检会被拦！"}`;
    } else if (pk === "token_ratio") {
      const mr = Number(mrInp.value);
      const cr = Number(crInp.value);
      if (!Number.isFinite(mr) || mr <= 0 || !Number.isFinite(cr) || cr <= 0) {
        calcPreview.className = "wizard-preview warn";
        calcPreview.textContent = "请填写大于 0 的输入底倍率与输出补全倍率。";
        return;
      }
      const minIn = Math.min(...grList.map(([, gr]) => mr * gr));
      const minOut = Math.min(...grList.map(([, gr]) => mr * cr * gr));
      const floorText = Number((stateConfig && stateConfig.defaults && stateConfig.defaults.min_prices && stateConfig.defaults.min_prices.text_ratio) || 0.001);
      const pass = Math.min(minIn, minOut) >= floorText;
      calcPreview.className = "wizard-preview " + (pass ? "ok" : "warn");
      calcPreview.textContent = `实售倍率试算：最低输入倍率 ${fmtNum(minIn)}（约 $${fmtNum(minIn * 2)}/百万输入），最低输出倍率 ${fmtNum(minOut)}（约 $${fmtNum(minOut * 2)}/百万输出）| ${pass ? "✅ 达标" : "⚠️ 低于文本最低倍率 " + fmtNum(floorText)}`;
    } else {
      const ex = exprTxt.value.trim();
      calcPreview.className = "wizard-preview " + (ex ? "ok" : "warn");
      calcPreview.textContent = ex ? "已填写阶梯表达式，点击下方按钮将先执行完整预检验证数值与底价。" : "请填写或保留上游阶梯计费表达式。";
    }
  }

  function refreshWizardVisibility() {
    const s = stratSel.value;
    paneManual.classList.toggle("hidden", s !== "manual_price");
    paneMod.classList.toggle("hidden", s !== "modality");
    paneMarkup.classList.toggle("hidden", s !== "markup");
    paneSimpleNote.classList.toggle("hidden", s !== "clear_model_markup" && s !== "unlock" && s !== "unprefix");
    if (s === "clear_model_markup") {
      paneSimpleNote.textContent = "将移除该模型的专属加价倍数 (model_markups)，统一跟随各分组自己的加价倍数，消除跨组冲突。";
    } else if (s === "unprefix") {
      paneSimpleNote.textContent = `将在 model_aliases 中把 ${model} 设为原名（去掉前缀），以满足主站 New API 任务参数 u(...) 的校验要求；预检会自动核验是否与其他上游撞名。`;
    } else if (s === "unlock") {
      paneSimpleNote.textContent = "将从锁定列表 (locked_models) 中移出该模型，恢复自动定价和上架。";
    }
    const pk = priceKindSel.value;
    boxPrice.classList.toggle("hidden", pk !== "model_price");
    boxRatio.classList.toggle("hidden", pk !== "token_ratio");
    boxExpr.classList.toggle("hidden", pk !== "tiered_expr");
    priceInp.required = s === "manual_price" && pk === "model_price";
    mrInp.required = s === "manual_price" && pk === "token_ratio";
    crInp.required = s === "manual_price" && pk === "token_ratio";
    exprTxt.required = s === "manual_price" && pk === "tiered_expr";
    markupFixInp.required = s === "markup";
    if (s === "manual_price") refreshCalcPreview();
  }

  stratSel.addEventListener("change", refreshWizardVisibility);
  priceKindSel.addEventListener("change", refreshWizardVisibility);
  priceInp.addEventListener("input", refreshCalcPreview);
  mrInp.addEventListener("input", refreshCalcPreview);
  crInp.addEventListener("input", refreshCalcPreview);
  exprTxt.addEventListener("input", refreshCalcPreview);
  refreshWizardVisibility();
}

const DOC_CAT_LABELS = {
  video: "视频",
  audio: "音乐/语音",
  image: "画图",
  text: "聊天",
};

const DOC_BILLING_LABELS = {
  per_request: "按次收费",
  per_second: "按秒收费",
  per_second_res: "按清晰度每秒",
  token_ratio: "按字数计费",
};

function renderDocFeed(up, docAi) {
  const wrap = $("docFeedTableWrap");
  const sub = $("docFeedMetaSub");
  const clearBtn = $("btnClearDocFeed");
  const aiBadge = $("docAiStatusBadge");
  const autoBadge = $("docAutoSyncBadge");
  const autoBtn = $("btnToggleDocAutoSync");
  const alertBox = $("docFeedAlertBox");
  if (!wrap || !sub || !clearBtn) return;

  if (aiBadge) {
    if (docAi && docAi.key_set) {
      aiBadge.className = "badge b-ok";
      aiBadge.textContent = `抓价AI: ${docAi.model} (${docAi.key_source === "env" ? "环境变量" : "已加密"})`;
    } else if (docAi && docAi.key_mismatch) {
      aiBadge.className = "badge b-err";
      aiBadge.textContent = "抓价AI: 换了网址需重填 Key";
    } else {
      aiBadge.className = "badge b-muted";
      aiBadge.textContent = "抓价AI: 还没配";
    }
  }

  const feed = up && up.doc_feed;
  const autoOn = Boolean(feed && feed.auto_sync);
  if (autoBadge) {
    autoBadge.className = autoOn ? "badge b-ok" : "badge b-muted";
    autoBadge.textContent = autoOn ? "自动跟进网页价: 运行中" : "自动跟进网页价: 关闭";
  }
  if (autoBtn) {
    autoBtn.textContent = autoOn ? "⏸ 关闭自动跟进网页价" : "🔁 开启自动跟进网页价";
  }
  if (alertBox) {
    if (feed && feed.last_error) {
      alertBox.textContent = "最近一次自动抓网页价提醒：" + feed.last_error;
      alertBox.classList.remove("hidden");
    } else {
      alertBox.classList.add("hidden");
    }
  }

  if (!feed || !feed.exists || !(feed.items || []).length) {
    clearBtn.classList.toggle("hidden", !(feed && feed.exists));
    sub.textContent = autoOn && feed && feed.source_url
      ? `已开启自动跟进网页价（网址: ${feed.source_url}），下次同步时会自动抓价并核对入库。`
      : "还没有导入网页价目表（目前只用上游接口价）。如果这家上游把部分价格只写在网页文档里，点右边按钮即可抓取。";
    wrap.innerHTML = `<div class="empty">这个上游目前没有配置网页价目表</div>`;
    return;
  }
  clearBtn.classList.remove("hidden");
  const metaParts = [
    `已生效 ${feed.count} 个模型`,
    feed.updated_at ? `更新于 ${fmtTime(feed.updated_at)}` : "",
    feed.last_checked_at ? `上次检查 ${fmtTime(feed.last_checked_at)}` : "",
    feed.price_scale && feed.price_scale !== 1 ? `汇率换算 ×${fmtNum(feed.price_scale)}` : "",
    feed.source_url ? `来源: ${feed.source_url}` : "",
  ].filter(Boolean);
  sub.textContent = metaParts.join(" · ") + "（同步时会和上游接口价互相核对：按次/按秒冲突或价差超过 3 倍自动拦下，小幅差异按高价算防亏本）";
  wrap.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>上游模型名</th>
          <th>所属分组</th>
          <th>类型</th>
          <th>怎么收费</th>
          <th>核准进价</th>
          <th>网页原文</th>
          <th>操作</th>
        </tr>
      </thead>
      <tbody>
        ${feed.items.map((it) => `
          <tr>
            <td><strong>${esc(it.model)}</strong></td>
            <td>${(it.groups && it.groups.length)
              ? `<div class="doc-group-chips">${it.groups.map((g) => `<span class="badge b-muted">${esc(g)}</span>`).join("")}</div>`
              : `<span class="text-muted">—</span>`}</td>
            <td><span class="badge b-info">${esc(DOC_CAT_LABELS[it.category] || it.category)}</span></td>
            <td>${esc(DOC_BILLING_LABELS[it.billing] || it.billing)}</td>
            <td><strong>${esc(it.summary)}</strong></td>
            <td class="doc-excerpt">${esc(it.excerpt || "—")}</td>
            <td><button class="btn btn-ghost btn-xs" type="button" data-action="del-doc-feed-one" data-model="${esc(it.model)}">移除</button></td>
          </tr>
        `).join("")}
      </tbody>
    </table>
  `;
}

const AI_PREFERRED_MODELS = [
  "gpt-4o-mini",
  "gpt-4.1-mini",
  "gemini-2.5-flash",
  "gemini-2.0-flash",
  "deepseek-chat",
];

function pickDefaultAiModel(models, currentModel) {
  if (currentModel && models.includes(currentModel)) return currentModel;
  for (const pref of AI_PREFERRED_MODELS) {
    const hit = models.find((m) => m.toLowerCase() === pref || m.toLowerCase().endsWith("-" + pref));
    if (hit) return hit;
  }
  return models[0] || currentModel || "";
}

function openDocAiModal() {
  const curAi = (dashboardData && dashboardData.doc_ai) || {};
  let loadedModels = [];

  openModal(
    "配置帮忙读网页价目表的 AI 助手",
    "💾 加密保存 AI 设置",
    async () => {
      const base = urlInp.value.trim();
      const model = (modelSel.value || manualModelInp.value || "").trim();
      const key = keyInp.value.trim();
      if (!base) throw new Error("请先填 AI 中转站网址");
      if (!model) throw new Error("请先点「🔄 获取可用模型」选一个模型（或展开手填）");
      await api("/api/doc-ai/save", {
        method: "POST",
        body: JSON.stringify({
          revision: configRevision,
          base_url: base,
          model,
          api_key: key,
        }),
      });
      keyInp.value = "";
      return "抓价 AI 配置已加密保存！";
    },
    {
      showRemove: Boolean(curAi.key_source === "vault"),
      onRemove: async () => {
        if (!confirm("确定清空已保存的抓价 AI 密钥吗？")) return;
        await api("/api/doc-ai/clear", {
          method: "POST",
          body: JSON.stringify({ revision: configRevision }),
        });
        $("modalDialog").close();
        toast("已清空抓价 AI 密钥", "ok");
        await fetchDashboard();
      },
    }
  );
  $("modalRemoveBtn").textContent = "清空已存密钥";
  addModalNote("填一个任意中转站网址和 Key（也可以填你自己的主站），再点「🔄 获取模型」选一个便宜又快的模型就行。网页内容没改时完全不花一分钱。");

  const urlInp = addModalField("AI 中转站网址（https:// 开头，末尾带不带 /v1 都行）", curAi.base_url || "", null, "url");
  urlInp.placeholder = "https://api.example.com";

  const keyPlaceholder = curAi.key_set
    ? `已保存 (${curAi.key_source === "env" ? "环境变量" : "已加密 " + (curAi.key_fingerprint || "")})，留空表示不改`
    : "粘贴你的 API Key（例如 sk-...）";
  const keyInp = addModalField("API Key（高强度加密保存，绝不外泄）", "", null, "password");
  keyInp.placeholder = keyPlaceholder;
  keyInp.required = !curAi.key_set;

  // 模型获取与选择区
  const modelWrap = document.createElement("div");
  modelWrap.className = "field";
  const modelHead = document.createElement("div");
  modelHead.className = "doc-file-row";
  const modelLbl = document.createElement("label");
  modelLbl.textContent = "调用模型";
  const fetchModelsBtn = document.createElement("button");
  fetchModelsBtn.type = "button";
  fetchModelsBtn.className = "btn btn-primary btn-xs";
  fetchModelsBtn.textContent = "🔄 获取模型";
  modelHead.append(modelLbl, fetchModelsBtn);

  const filterInp = document.createElement("input");
  filterInp.type = "search";
  filterInp.placeholder = "搜索模型名（如 flash / mini / deepseek）...";
  filterInp.className = "hidden mb-8";

  const modelSel = document.createElement("select");
  const initModel = (curAi.key_set && curAi.model) ? curAi.model : "";
  if (initModel) {
    const opt = document.createElement("option");
    opt.value = initModel;
    opt.textContent = `${initModel}（当前已保存，点上方「获取模型」可重新拉取）`;
    opt.selected = true;
    modelSel.appendChild(opt);
  } else {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "请先填好中转站网址和 Key，再点右上角「获取模型」";
    modelSel.appendChild(opt);
  }

  const manualDetails = document.createElement("details");
  manualDetails.className = "mt-6";
  const manualSum = document.createElement("summary");
  manualSum.className = "hint";
  manualSum.textContent = "拉不到模型列表？点这里手动填模型名";
  const manualModelInp = document.createElement("input");
  manualModelInp.type = "text";
  manualModelInp.className = "mt-6";
  manualModelInp.placeholder = "手动输入模型名（留空则用上面下拉选中的）";
  manualModelInp.addEventListener("input", () => {
    const v = manualModelInp.value.trim();
    if (v) {
      let existing = [...modelSel.options].find((o) => o.value === v);
      if (!existing) {
        existing = document.createElement("option");
        existing.value = v;
        existing.textContent = v + "（手动输入）";
        modelSel.prepend(existing);
      }
      modelSel.value = v;
    }
  });
  manualDetails.append(manualSum, manualModelInp);

  const modelHint = document.createElement("div");
  modelHint.className = "hint mt-6";
  modelHint.textContent = "提示：点右上角「获取模型」会自动拉取这个 Key 能用的模型列表。";

  modelWrap.append(modelHead, filterInp, modelSel, modelHint, manualDetails);
  $("modalFields").appendChild(modelWrap);

  function renderModelOptions(list, preferred) {
    const kw = (filterInp.value || "").trim().toLowerCase();
    const filtered = kw ? list.filter((m) => m.toLowerCase().includes(kw)) : list;
    const prevSel = preferred || modelSel.value;
    modelSel.innerHTML = "";
    if (!filtered.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "没搜到匹配的模型，清空搜索词试试";
      modelSel.appendChild(opt);
      return;
    }
    const chosen = filtered.includes(prevSel) ? prevSel : pickDefaultAiModel(filtered, initModel);
    for (const m of filtered) {
      const opt = document.createElement("option");
      opt.value = m;
      opt.textContent = m;
      if (m === chosen) opt.selected = true;
      modelSel.appendChild(opt);
    }
  }

  filterInp.addEventListener("input", () => {
    if (loadedModels.length) renderModelOptions(loadedModels, modelSel.value);
  });

  fetchModelsBtn.addEventListener("click", async () => {
    $("modalError").textContent = "";
    const base = urlInp.value.trim();
    const key = keyInp.value.trim();
    if (!base) {
      $("modalError").textContent = "请先填好中转站网址";
      return;
    }
    if (!key && !curAi.key_set) {
      $("modalError").textContent = "请先填好 API Key";
      return;
    }
    fetchModelsBtn.disabled = true;
    fetchModelsBtn.textContent = "获取中...";
    try {
      const res = await api("/api/doc-ai/models", {
        method: "POST",
        body: JSON.stringify({ base_url: base, api_key: key }),
      });
      loadedModels = res.models || [];
      if (res.base_url) urlInp.value = res.base_url;
      filterInp.classList.toggle("hidden", loadedModels.length < 8);
      filterInp.value = "";
      const best = pickDefaultAiModel(loadedModels, initModel);
      renderModelOptions(loadedModels, best);
      modelHint.textContent = `已从 ${res.base_url} 拉取到 ${loadedModels.length} 个可用模型，已为你选中 ${modelSel.value}`;
      toast(`获取成功：共 ${loadedModels.length} 个可用模型`, "ok");
    } catch (err) {
      $("modalError").textContent = err.message;
    } finally {
      fetchModelsBtn.disabled = false;
      fetchModelsBtn.textContent = "🔄 获取模型";
    }
  });
}

async function toggleDocAutoSyncAction() {
  const curOv = getSelectedUpstreamOverview();
  const up = dashboardData && dashboardData.upstream;
  const feed = up && up.doc_feed;
  const curAi = (dashboardData && dashboardData.doc_ai) || {};
  if (!curOv) {
    toast("请先新增并选择一个上游", "warn");
    return;
  }
  const curOn = Boolean(feed && feed.auto_sync);
  if (curOn) {
    if (!confirm(`确定关闭上游 ${curOv.code} 的「自动跟进网页价」吗？（已保存的网页价会保留）`)) return;
    try {
      await api("/api/doc-feed/auto-sync", {
        method: "POST",
        body: JSON.stringify({ revision: configRevision, code: curOv.code, auto_sync: false }),
      });
      toast("已关闭自动跟进网页价", "ok");
      await fetchDashboard();
    } catch (err) {
      toast(err.message, "err");
    }
    return;
  }
  if (!curAi.key_set) {
    toast("请先点「🤖 配置抓价 AI」填好中转站网址和 Key", "warn");
    openDocAiModal();
    return;
  }
  if (!feed || !feed.source_url) {
    toast("请先点「📥 导入/抓取网页价目表」填入网页网址并勾选自动跟进", "warn");
    openDocFeedModal();
    return;
  }
  if (!confirm(`确定为上游 ${curOv.code} 开启「自动跟进网页价」吗？\n网页地址：${feed.source_url}\n网页内容没改时完全不调用 AI、不花钱；网页改价时会自动让 AI 抓价并双重核对。`)) return;
  try {
    await api("/api/doc-feed/auto-sync", {
      method: "POST",
      body: JSON.stringify({ revision: configRevision, code: curOv.code, auto_sync: true }),
    });
    toast("已开启自动跟进网页价！", "ok");
    await fetchDashboard();
  } catch (err) {
    toast(err.message, "err");
  }
}

function openDocFeedModal() {
  const curOv = getSelectedUpstreamOverview();
  if (!curOv) {
    toast("请先新增并选择一个上游", "warn");
    return;
  }
  const curFeed = dashboardData && dashboardData.upstream && dashboardData.upstream.doc_feed;
  const curAi = (dashboardData && dashboardData.doc_ai) || {};
  let previewData = null;
  const dlg = $("modalDialog");
  dlg.classList.add("doc-modal-wide");

  openModal(
    `抓取/导入网页价目表 · ${curOv.internal_name} (${curOv.code})`,
    "✅ 确认保存勾选的价格",
    async () => {
      if (!previewData || !(previewData.items || []).length) {
        throw new Error("请先点「🔍 开始抓价并预览」核对结果后再保存");
      }
      const checkedModels = {};
      const boxes = previewWrap.querySelectorAll("input[data-doc-pick]");
      boxes.forEach((cb) => {
        if (!cb.checked) return;
        const idx = Number(cb.dataset.docPick);
        const item = previewData.items[idx];
        if (item && item.model && item.entry) {
          checkedModels[item.model] = item.entry;
        }
      });
      if (!Object.keys(checkedModels).length) {
        throw new Error("请至少勾选 1 个核对无误的模型");
      }
      const applyBody = {
        revision: configRevision,
        code: curOv.code,
        models: checkedModels,
        merge: mergeChk.checked,
        source_mode: previewData.engine || "table",
        source_url: previewData.source_url || "",
        doc_hash: previewData.doc_hash || "",
        audit_summary: previewData.audit_summary || null,
        price_scale: Number(scaleInp.value) || 1.0,
      };
      if (srcTypeSel.value === "url") {
        applyBody.auto_sync = autoSyncChk.checked;
      }
      const res = await api("/api/doc-feed/apply", {
        method: "POST",
        body: JSON.stringify(applyBody),
      });
      return `已保存 ${res.count} 个模型的网页进价${applyBody.auto_sync ? "（已开启自动跟进网页改价）" : ""}，建议回首页点一次「试跑预览」看看效果。`;
    }
  );
  dlg.addEventListener("close", () => dlg.classList.remove("doc-modal-wide"), { once: true });

  addModalNote("工作原理：先查上游分组里真正在卖哪些模型，再照着名单去网页里查价；没上架的模型直接忽略，同步时还会和上游接口价互相核对防亏本。");

  const engineSel = addModalField("用哪种方式读网页价格", curAi.key_set ? "ai" : "table", [
    ["table", "⚡ 免费表格直读（不花钱，适合规整的网页表格 / Excel 复制）"],
    ["ai", "🤖 让 AI 帮读 + 双重核对（推荐！啥排版都能看懂，还会自动复查防瞎编）"],
  ]);

  const aiBox = document.createElement("div");
  aiBox.className = "doc-ai-box hidden";
  const aiNote = document.createElement("div");
  aiNote.className = "hint mb-8";
  aiNote.textContent = curAi.key_set
    ? `当前已保存抓价 AI：${curAi.base_url} · 模型 ${curAi.model || "未选"} (${curAi.key_fingerprint || curAi.key_source})，留空自动复用。`
    : "首次使用请填入中转站网址与 API Key，再点右侧「获取模型」选一个模型（勾选下方可加密保存，以后自动复用）。";
  const aiGrid = document.createElement("div");
  aiGrid.className = "grid-3";
  const mkInlineField = (label, type, val, ph) => {
    const f = document.createElement("div");
    f.className = "field";
    const l = document.createElement("label");
    l.textContent = label;
    const inp = document.createElement("input");
    inp.type = type;
    inp.value = val;
    inp.placeholder = ph;
    f.append(l, inp);
    return { wrap: f, inp };
  };
  const aiUrlF = mkInlineField("中转站 HTTPS 地址", "url", curAi.base_url || "", "https://api.example.com");
  const aiKeyF = mkInlineField("中转站 API Key", "password", "", curAi.key_set ? "已加密保存，留空复用" : "sk-...");
  const aiModelWrap = document.createElement("div");
  aiModelWrap.className = "field";
  const aiModelLbl = document.createElement("label");
  aiModelLbl.textContent = "调用模型";
  const aiModelRow = document.createElement("div");
  aiModelRow.className = "doc-model-picker-row";
  const aiModelSel = document.createElement("select");
  const initInlineModel = (curAi.key_set && curAi.model) ? curAi.model : "";
  const initInlineOpt = document.createElement("option");
  initInlineOpt.value = initInlineModel;
  initInlineOpt.textContent = initInlineModel || "请点右侧「获取模型」";
  initInlineOpt.selected = true;
  aiModelSel.appendChild(initInlineOpt);
  const aiFetchBtn = document.createElement("button");
  aiFetchBtn.type = "button";
  aiFetchBtn.className = "btn btn-ghost btn-xs flex-shrink-0";
  aiFetchBtn.textContent = "🔄 获取模型";
  aiFetchBtn.addEventListener("click", async () => {
    $("modalError").textContent = "";
    const base = aiUrlF.inp.value.trim();
    const key = aiKeyF.inp.value.trim();
    if (!base) {
      $("modalError").textContent = "请先填写中转站 HTTPS 地址";
      return;
    }
    if (!key && !curAi.key_set) {
      $("modalError").textContent = "请先填写中转站 API Key";
      return;
    }
    aiFetchBtn.disabled = true;
    aiFetchBtn.textContent = "拉取中...";
    try {
      const res = await api("/api/doc-ai/models", {
        method: "POST",
        body: JSON.stringify({ base_url: base, api_key: key }),
      });
      const list = res.models || [];
      if (res.base_url) aiUrlF.inp.value = res.base_url;
      const best = pickDefaultAiModel(list, aiModelSel.value || curAi.model);
      aiModelSel.innerHTML = "";
      for (const m of list) {
        const o = document.createElement("option");
        o.value = m;
        o.textContent = m;
        if (m === best) o.selected = true;
        aiModelSel.appendChild(o);
      }
      toast(`已获取 ${list.length} 个可用模型`, "ok");
    } catch (err) {
      $("modalError").textContent = err.message;
    } finally {
      aiFetchBtn.disabled = false;
      aiFetchBtn.textContent = "🔄 获取模型";
    }
  });
  aiModelRow.append(aiModelSel, aiFetchBtn);
  aiModelWrap.append(aiModelLbl, aiModelRow);
  aiGrid.append(aiUrlF.wrap, aiKeyF.wrap, aiModelWrap);
  const saveAiLbl = document.createElement("label");
  saveAiLbl.className = "check-row mt-6";
  const saveAiChk = document.createElement("input");
  saveAiChk.type = "checkbox";
  saveAiChk.checked = !curAi.key_set;
  const saveAiSpan = document.createElement("span");
  saveAiSpan.textContent = "加密保存中转站网址、模型和 Key（以后自动跟进网页价时直接复用）";
  saveAiLbl.append(saveAiChk, saveAiSpan);
  aiBox.append(aiNote, aiGrid, saveAiLbl);
  $("modalFields").appendChild(aiBox);

  const srcTypeSel = addModalField("怎么导入价目表", (curFeed && curFeed.source_url) ? "url" : "text", [
    ["text", "直接粘贴文字或表格（适合需要登录才能看的网页 / 飞书 / Excel）"],
    ["url", "直接抓公开网页网址（支持以后自动跟进改价）"],
  ]);

  const urlInp = addModalField("公开文档 HTTPS 网址", (curFeed && curFeed.source_url) || "", null, "url");
  urlInp.placeholder = "https://docs.example.com/pricing";
  const urlFieldWrap = urlInp.parentElement;

  const textFieldWrap = document.createElement("div");
  textFieldWrap.className = "field";
  const textHead = document.createElement("div");
  textHead.className = "doc-file-row";
  const textLbl = document.createElement("label");
  textLbl.textContent = "粘贴价格表内容（支持直接从网页/飞书/Excel 复制）";
  const fileInp = document.createElement("input");
  fileInp.type = "file";
  fileInp.accept = ".txt,.md,.csv,.tsv,.json,.html,.htm";
  fileInp.className = "hidden";
  const fileBtn = document.createElement("button");
  fileBtn.type = "button";
  fileBtn.className = "btn btn-ghost btn-xs";
  fileBtn.textContent = "📂 读取本地文件";
  fileBtn.addEventListener("click", () => fileInp.click());
  fileInp.addEventListener("change", () => {
    const f = fileInp.files && fileInp.files[0];
    if (!f) return;
    const reader = new FileReader();
    reader.onload = () => {
      docTextarea.value = String(reader.result || "");
      toast(`已载入文件 ${f.name}`, "ok");
    };
    reader.readAsText(f, "utf-8");
  });
  textHead.append(textLbl, fileBtn, fileInp);
  const docTextarea = document.createElement("textarea");
  docTextarea.className = "wizard-textarea";
  docTextarea.placeholder = "示例：\n模型名\t单价\nsuno-v6-mini\t0.5元/次\nkling-video-v4\t720p 0.15/秒 1080p 0.25/秒";
  textFieldWrap.append(textHead, docTextarea);
  $("modalFields").appendChild(textFieldWrap);

  const scaleInp = addModalField(
    "汇率换算倍数（网页原价 × 这个数 = 你的进价基准）",
    String((curFeed && curFeed.price_scale) || 1),
    null,
    "number"
  );
  scaleInp.step = "any";
  scaleInp.min = "0.000001";
  const scaleHint = document.createElement("div");
  scaleHint.className = "hint";
  scaleHint.textContent = "网页和主站货币单位一样就填 1；比如网页标人民币而你主站按美元算，就填 0.1389（1 ÷ 7.2）。";
  scaleInp.parentElement.appendChild(scaleHint);

  const parseRow = document.createElement("div");
  parseRow.className = "btn-row mt-8";
  const parseBtn = document.createElement("button");
  parseBtn.type = "button";
  parseBtn.className = "btn btn-primary btn-sm";
  parseBtn.textContent = "🔍 开始抓价并预览";
  const mergeLbl = document.createElement("label");
  mergeLbl.className = "check-row";
  const mergeChk = document.createElement("input");
  mergeChk.type = "checkbox";
  mergeChk.checked = true;
  const mergeSpan = document.createElement("span");
  mergeSpan.textContent = "保留之前导入的，只补充/更新（不勾选则全部替换）";
  mergeLbl.append(mergeChk, mergeSpan);
  const autoSyncLbl = document.createElement("label");
  autoSyncLbl.className = "check-row";
  const autoSyncChk = document.createElement("input");
  autoSyncChk.type = "checkbox";
  autoSyncChk.checked = Boolean(curFeed && curFeed.auto_sync);
  const autoSyncSpan = document.createElement("span");
  autoSyncSpan.textContent = "保存后自动跟进网页改价（网页没改不花钱）";
  autoSyncLbl.append(autoSyncChk, autoSyncSpan);
  parseRow.append(parseBtn, mergeLbl, autoSyncLbl);
  $("modalFields").appendChild(parseRow);

  const previewSummary = document.createElement("div");
  previewSummary.className = "wizard-preview hidden";
  const previewWrap = document.createElement("div");
  previewWrap.className = "doc-preview-wrap hidden";
  $("modalFields").append(previewSummary, previewWrap);

  function syncVisibility() {
    const isUrl = srcTypeSel.value === "url";
    const isAi = engineSel.value === "ai";
    aiBox.classList.toggle("hidden", !isAi);
    urlFieldWrap.classList.toggle("hidden", !isUrl);
    textFieldWrap.classList.toggle("hidden", isUrl);
    autoSyncLbl.classList.toggle("hidden", !isUrl);
    mergeChk.checked = !isUrl;
  }
  srcTypeSel.addEventListener("change", syncVisibility);
  engineSel.addEventListener("change", syncVisibility);
  syncVisibility();

  parseBtn.addEventListener("click", async () => {
    $("modalError").textContent = "";
    const sc = Number(scaleInp.value);
    if (!Number.isFinite(sc) || sc <= 0) {
      $("modalError").textContent = "价格换算系数必须是正数";
      return;
    }
    const isAi = engineSel.value === "ai";
    parseBtn.disabled = true;
    parseBtn.textContent = isAi ? "AI 提取与内部复检中..." : "解析中...";
    try {
      const reqBody = {
        code: curOv.code,
        engine: engineSel.value,
        source_type: srcTypeSel.value,
        text: docTextarea.value,
        url: urlInp.value.trim(),
        price_scale: sc,
      };
      if (isAi) {
        reqBody.ai_base_url = aiUrlF.inp.value.trim();
        reqBody.ai_model = aiModelSel.value.trim();
        reqBody.ai_api_key = aiKeyF.inp.value.trim();
        reqBody.save_ai_settings = saveAiChk.checked;
      }
      const res = await api("/api/doc-feed/preview", {
        method: "POST",
        body: JSON.stringify(reqBody),
      });
      previewData = res;
      if (isAi && saveAiChk.checked) {
        await fetchDashboard();
      }
      const items = res.items || [];
      const scopeModeLabel = res.scope_mode === "configured_groups"
        ? "已配分组 Key 精确清单"
        : "上游 /api/pricing 在架清单";
      const scopeGroupsText = (res.scope_groups || []).length
        ? (res.scope_groups || []).join("、")
        : "—";
      const ignoredCnt = Number(res.ignored_unlisted_count || 0);
      const scopeLine = `范围：${scopeModeLabel}（分组：${scopeGroupsText}，在架 ${Number(res.scope_model_count || 0)} 个模型）`;
      const extraNotes = [res.scope_notice, ...(res.scope_warnings || [])].filter(Boolean);
      previewSummary.classList.remove("hidden");
      if (!items.length) {
        previewSummary.className = "wizard-preview warn";
        previewSummary.innerHTML =
          `<div>${esc(scopeLine)}</div>` +
          `<div>文档中未匹配到当前上游在架模型的明确价格${ignoredCnt ? `（已自动忽略 ${ignoredCnt} 个未上架模型）` : ""}，请检查文档内容或上游分组配置。</div>` +
          (extraNotes.length ? `<div class="doc-scope-note">${esc(extraNotes.join("；"))}</div>` : "");
        previewWrap.classList.add("hidden");
        previewWrap.innerHTML = "";
        return;
      }
      previewSummary.className = "wizard-preview " + (res.unverified_count ? "warn" : "ok");
      let auditText = "";
      if (res.audit_summary) {
        const a = res.audit_summary;
        auditText = ` · AI 1轮提取 ${a.round1_count} → 2轮复检 ${a.round2_count}（修正 ${a.ai_fixed_count} / 剔除 ${a.ai_dropped_count}）`;
      }
      const ignoreText = ignoredCnt ? `（已自动忽略 ${ignoredCnt} 个未上架模型）` : "";
      const summaryLine = `解析完成（引擎: ${res.engine}）${auditText} · 命中在架模型 ${items.length} 个${ignoreText}，程序硬核对通过 ${res.verified_count} 个` +
        (res.unverified_count ? `，⚠️ 待核对 ${res.unverified_count} 个（默认未勾选）` : " ✅");
      previewSummary.innerHTML =
        `<div>${esc(scopeLine)}</div>` +
        `<div>${esc(summaryLine)}</div>` +
        (extraNotes.length ? `<div class="doc-scope-note">${esc(extraNotes.join("；"))}</div>` : "");
      previewWrap.classList.remove("hidden");
      previewWrap.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>选</th>
              <th>模型名</th>
              <th>所属分组</th>
              <th>类型 · 收费方式</th>
              <th>网页原价</th>
              <th>核准进价</th>
              <th>核对结果</th>
            </tr>
          </thead>
          <tbody>
            ${items.map((it, idx) => `
              <tr>
                <td><input type="checkbox" data-doc-pick="${idx}" ${it.verified ? "checked" : ""} /></td>
                <td><strong>${esc(it.model)}</strong></td>
                <td>${(it.groups && it.groups.length)
                  ? `<div class="doc-group-chips">${it.groups.map((g) => `<span class="badge b-muted">${esc(g)}</span>`).join("")}</div>`
                  : `<span class="text-muted">—</span>`}</td>
                <td>${esc(DOC_CAT_LABELS[it.category] || it.category)} · ${esc(DOC_BILLING_LABELS[it.billing] || it.billing)}</td>
                <td>${esc(it.raw_summary)}</td>
                <td><strong>${esc(it.scaled_summary)}</strong></td>
                <td>${it.verified
                  ? `<span class="badge b-ok">复检通过</span>`
                  : `<span class="badge b-err">⚠️ 待核对</span>${(it.issues && it.issues.length) ? `<div class="doc-issue-hint">${esc(it.issues.join("；"))}</div>` : ""}`}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      `;
    } catch (err) {
      $("modalError").textContent = err.message;
    } finally {
      parseBtn.disabled = false;
      parseBtn.textContent = "🔍 开始解析并预览";
    }
  });
}

// =========================
// 快捷操作调用
// =========================
async function triggerSync(dryRun, force, billing = false) {
  if (isDirty && !confirm("你有尚未保存的配置修改，是否按当前已保存配置执行任务？")) return;
  const scope = $("syncScope").value;
  const targetCode = billing ? selectedCode : (scope === "all" ? null : selectedCode);
  try {
    const res = await api("/api/sync/run", {
      method: "POST",
      body: JSON.stringify({ code: targetCode, dry_run: dryRun, force, billing }),
    });
    toast(res.message || "任务已启动", "ok");
    await fetchDashboard();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function toggleScheduler() {
  const curPaused = Boolean(dashboardData && dashboardData.service && dashboardData.service.scheduler_paused);
  try {
    const res = await api("/api/scheduler/toggle", {
      method: "POST",
      body: JSON.stringify({ paused: !curPaused }),
    });
    toast(res.scheduler_paused ? "已暂停自动定时同步" : "已开启自动定时同步", "ok");
    await fetchDashboard();
  } catch (err) {
    toast(err.message, "err");
  }
}

async function toggleMenuSwitch() {
  const cur = Boolean(dashboardData && dashboardData.overview && dashboardData.overview.menu);
  if (!confirm(`确定${cur ? "关闭" : "开启"}自动同步主站前台分组下拉菜单吗？`)) return;
  try {
    await api("/menu", {
      method: "POST",
      body: JSON.stringify({ revision: configRevision, value: !cur }),
    });
    toast("前台分组菜单开关已更新", "ok");
    await refreshAll(true);
  } catch (err) {
    toast(err.message, "err");
  }
}

async function toggleAutoStop() {
  const u = getSelectedUpstreamOverview();
  const up = dashboardData && dashboardData.upstream;
  if (!u || !up) return;
  const nextVal = !u.auto_disable_on_severe_loss;
  const msg = nextVal
    ? "我已核对过最近一次真实查账结果，确认开启「亏本自动停售」（一旦确认倒挂亏本，系统会自动下架对应模型或停用渠道）。"
    : "关闭后如果发现亏本只会发提醒，不会自动下架，也不会自动恢复之前已停售的模型。确定关闭吗？";
  if (!confirm(msg)) return;
  try {
    await api("/stop", {
      method: "POST",
      body: JSON.stringify({
        code: u.code,
        revision: configRevision,
        value: nextVal,
        bill: up.bills && up.bills[0] ? up.bills[0].reconcile_id : null,
        confirmed: true,
      }),
    });
    toast("自动止损设置已保存", "ok");
    await refreshAll(true);
  } catch (err) {
    toast(err.message, "err");
  }
}

async function refreshAll(forceReloadConfig = false) {
  await fetchDashboard();
  if (forceReloadConfig || !isDirty) {
    await fetchConfig();
  }
}

async function initAppData() {
  await fetchConfig();
  await fetchDashboard();
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    try { await fetchDashboard(); } catch {}
  }, 3000);
}

// =========================
// 统一事件委托（零内联 JS）
// =========================
$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const pwd = $("loginPwd").value;
  const errEl = $("loginErr");
  const btn = $("loginBtn");
  errEl.textContent = "";
  btn.disabled = true;
  try {
    const res = await api("/api/login", { method: "POST", body: JSON.stringify({ password: pwd }) });
    csrfToken = res.csrf || "";
    $("loginPwd").value = "";
    showApp();
    await initAppData();
  } catch (err) {
    errEl.textContent = err.message;
  } finally {
    btn.disabled = false;
  }
});

$("cfg_interval_seconds").addEventListener("input", () => {
  updateIntervalHint();
  markDirty();
});

$("groupSearch").addEventListener("input", () => {
  if (dashboardData) renderGroupsAndModels(dashboardData.upstream, getSelectedUpstreamOverview());
});

$("modelSearch").addEventListener("input", () => {
  if (dashboardData) renderGroupsAndModels(dashboardData.upstream, getSelectedUpstreamOverview());
});

[
  ["newLockedModel", "locked_models"],
  ["newExcludeGroup", "exclude_groups"],
  ["newExcludeModel", "exclude_models"],
].forEach(([inpId, fieldKey]) => {
  $(inpId).addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      addTag(fieldKey, inpId);
    }
  });
});

document.addEventListener("click", async (e) => {
  const tabBtn = e.target.closest(".tab-btn[data-tab]");
  if (tabBtn) {
    switchTab(tabBtn.dataset.tab);
    return;
  }
  const btn = e.target.closest("[data-action]");
  if (!btn) return;
  const act = btn.dataset.action;

  if (act === "select-upstream") {
    if (e.target.closest("button")) return;
    const nextCode = btn.dataset.code;
    if (!nextCode || nextCode === selectedCode) return;
    if (isDirty) syncCurrentUpstreamFromDom(false);
    selectedCode = nextCode;
    discoveredData = null;
    obExpandedStepId = null;
    renderUpstreamSpecificConfig();
    await fetchDashboard();
    if (activeTab === "channels") discoverLive(true);
    return;
  }

  if (act === "toggle-guide") {
    const obSt = loadObState();
    const card = $("onboardingCard");
    const isVisible = card && !card.classList.contains("hidden");
    if (activeTab !== "overview") {
      obForceOpen = true;
      obSt.dismissed = false;
      saveObState(obSt);
      switchTab("overview");
      if (dashboardData) renderOnboardingGuide(dashboardData);
      if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
    } else if (isVisible) {
      obForceOpen = false;
      obSt.dismissed = true;
      saveObState(obSt);
      if (dashboardData) renderOnboardingGuide(dashboardData);
    } else {
      obForceOpen = true;
      obSt.dismissed = false;
      saveObState(obSt);
      if (dashboardData) renderOnboardingGuide(dashboardData);
      if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    return;
  } else if (act === "ob-dismiss") {
    obForceOpen = false;
    const obSt = loadObState();
    obSt.dismissed = true;
    saveObState(obSt);
    if (dashboardData) renderOnboardingGuide(dashboardData);
    toast("已收起开箱引导，随时可点顶栏「🧭 开箱引导」重新打开", "ok");
    return;
  } else if (act === "ob-toggle-step") {
    const sid = btn.dataset.step || "";
    if (!sid) return;
    const steps = dashboardData ? buildOnboardingSteps(dashboardData) : [];
    const curPending = steps.find((s) => !s.done);
    const curExpanded = obExpandedStepId !== null ? obExpandedStepId : (curPending ? curPending.id : null);
    obExpandedStepId = curExpanded === sid ? "" : sid;
    if (dashboardData) renderOnboardingGuide(dashboardData);
    return;
  } else if (act === "ob-check-local") {
    await discoverLive(false);
    if (discoveredData && !discoveredData.local_error && discoveredData.has_admin_token) {
      obExpandedStepId = null;
      if (dashboardData) renderOnboardingGuide(dashboardData);
    }
    return;
  } else if (act === "ob-goto-settings") {
    switchTab("settings");
    const el = $("cfg_local_url");
    if (el) {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      el.focus();
    }
    return;
  } else if (act === "ob-goto-channels") {
    switchTab("channels");
    return;
  } else if (act === "ob-goto-pricing") {
    switchTab("pricing");
    const el = $("cfg_up_default_markup");
    if (el) {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      el.focus();
    }
    return;
  } else if (act === "ob-confirm-markup") {
    if (!selectedCode) return;
    const obSt = loadObState();
    obSt.markupConfirmed[selectedCode] = true;
    saveObState(obSt);
    obExpandedStepId = null;
    if (dashboardData) renderOnboardingGuide(dashboardData);
    toast(`已确认上游 ${selectedCode} 的当前加价倍数设置`, "ok");
    return;
  } else if (act === "ob-skip-doc") {
    if (!selectedCode) return;
    const obSt = loadObState();
    obSt.docSkipped[selectedCode] = true;
    saveObState(obSt);
    obExpandedStepId = null;
    if (dashboardData) renderOnboardingGuide(dashboardData);
    toast("已跳过外部文档查价（当前仅使用上游 /api/pricing 接口定价）", "ok");
    return;
  } else if (act === "ob-unskip-doc") {
    if (!selectedCode) return;
    const obSt = loadObState();
    delete obSt.docSkipped[selectedCode];
    saveObState(obSt);
    obExpandedStepId = "doc";
    if (dashboardData) renderOnboardingGuide(dashboardData);
    return;
  } else if (act === "ob-run-dry") {
    const scopeEl = $("syncScope");
    if (scopeEl) scopeEl.value = "current";
    obExpandedStepId = null;
    await triggerSync(true, false, false);
    return;
  } else if (act === "ob-run-real") {
    if (confirm("确定执行正式同步并写入主站吗？")) {
      const scopeEl = $("syncScope");
      if (scopeEl) scopeEl.value = "current";
      obExpandedStepId = null;
      await triggerSync(false, false, false);
    }
    return;
  }

  if (act === "refresh-all") {
    await refreshAll(false);
    toast("已刷新最新状态", "ok");
  } else if (act === "refresh-dash") {
    await fetchDashboard();
  } else if (act === "logout") {
    try { await api("/api/logout", { method: "POST", body: "{}" }); } catch {}
    csrfToken = "";
    showLogin();
  } else if (act === "toggle-menu") {
    await toggleMenuSwitch();
  } else if (act === "open-add-upstream") {
    openUpstreamModal(true);
  } else if (act === "open-edit-upstream") {
    openUpstreamModal(false, btn.dataset.code);
  } else if (act === "open-access-secret") {
    openSecretModal("", true, btn.dataset.code || selectedCode);
  } else if (act === "open-group-secret") {
    openSecretModal(btn.dataset.group || "", false, selectedCode);
  } else if (act === "open-rename") {
    openRenameModal(btn.dataset.kind, btn.dataset.origin, btn.dataset.current);
  } else if (act === "open-resolve-blocked") {
    openResolveBlockedModal(btn.dataset.model);
  } else if (act === "del-manual-override") {
    const u = getSelectedUpstreamCfg();
    const m = btn.dataset.model;
    if (u && u.manual_price_overrides && m) {
      delete u.manual_price_overrides[m];
      markDirty();
      renderManualOverrides();
      toast(`已移除 ${m} 的手工底价覆盖，请点击底部「保存配置」生效`, "ok");
    }
  } else if (act === "sync-dry") {
    await triggerSync(true, false, false);
  } else if (act === "sync-real") {
    if (confirm("确定正式同步并写入主站吗？")) {
      await triggerSync(false, false, false);
    }
  } else if (act === "sync-force") {
    if (confirm("⚠️ 强行同步会跳过「价格暴涨暴跌」和大比例下架拦截，但仍会严格检查最低卖价底线、亏本停售名单和外部渠道防冲突！确定继续吗？")) {
      await triggerSync(false, true, false);
    }
  } else if (act === "run-billing") {
    const u = getSelectedUpstreamOverview();
    if (!u || !u.auto_disable_on_severe_loss || confirm("这家上游开启了「亏本自动停售」，这次查账一旦发现确认亏本会自动下架！确定马上查账吗？")) {
      await triggerSync(false, false, true);
    }
  } else if (act === "toggle-sched") {
    await toggleScheduler();
  } else if (act === "toggle-stop") {
    await toggleAutoStop();
  } else if (act === "discover") {
    await discoverLive(false);
  } else if (act === "exclude-blocked") {
    const u = getSelectedUpstreamCfg();
    const m = btn.dataset.model;
    if (u && m) {
      u.exclude_models = u.exclude_models || [];
      if (!u.exclude_models.includes(m)) {
        u.exclude_models.push(m);
        markDirty();
        renderUpstreamSpecificConfig();
        toast(`已将 ${m} 加入 ${u.code} 排除列表，请点击底部「保存配置」生效`, "ok");
      } else {
        toast(`${m} 已在排除列表中`, "warn");
      }
    }
  } else if (act === "toggle-exclude-group") {
    const u = getSelectedUpstreamCfg();
    const g = btn.dataset.group;
    if (u && g) {
      u.exclude_groups = u.exclude_groups || [];
      const idx = u.exclude_groups.indexOf(g);
      if (idx >= 0) {
        u.exclude_groups.splice(idx, 1);
        toast(`已从排除列表移除分组 ${g}，请保存配置生效`, "ok");
      } else {
        u.exclude_groups.push(g);
        toast(`已将分组 ${g} 加入排除列表，请保存配置生效`, "ok");
      }
      markDirty();
      renderUpstreamSpecificConfig();
    }
  } else if (act === "reset-miss-all") {
    if (!confirm("确定把当前上游所有「临时失联观察」次数清零吗？")) return;
    try {
      await api("/api/state/reset-miss", { method: "POST", body: JSON.stringify({ code: selectedCode, clear_all: true }) });
      toast("已清零观察计数", "ok");
      await fetchDashboard();
    } catch (err) {
      toast(err.message, "err");
    }
  } else if (act === "reset-miss-one") {
    try {
      await api("/api/state/reset-miss", {
        method: "POST",
        body: JSON.stringify({ code: btn.dataset.code, group: btn.dataset.group, model: btn.dataset.model, clear_all: false }),
      });
      toast("已清零这一项的观察次数", "ok");
      await fetchDashboard();
    } catch (err) {
      toast(err.message, "err");
    }
  } else if (act === "release-loss") {
    if (!confirm(`确定把 [${btn.dataset.group} / ${btn.dataset.model}] 从「亏损停售名单」移出吗？下次同步会重新检查并上架。`)) return;
    try {
      await api("/release", {
        method: "POST",
        body: JSON.stringify({ code: selectedCode, revision: configRevision, id: Number(btn.dataset.id), confirmed: true }),
      });
      toast("已移出亏损停售名单", "ok");
      await refreshAll(true);
    } catch (err) {
      toast(err.message, "err");
    }
  } else if (act === "rollback-snap") {
    if (!confirm(`确定一键撤回备份 #${btn.dataset.id}（${btn.dataset.opt}）的改价吗？只会恢复系统自动改过的项，绝不动你手工改的价格。`)) return;
    try {
      await api("/api/rollback", {
        method: "POST",
        body: JSON.stringify({ code: selectedCode, revision: configRevision, snapshot_id: Number(btn.dataset.id), confirmed: true }),
      });
      toast(`快照 #${btn.dataset.id} 回滚成功！`, "ok");
      await refreshAll(true);
    } catch (err) {
      toast("回滚失败: " + err.message, "err");
    }
  } else if (act === "add-tag") {
    addTag(btn.dataset.field, btn.dataset.input);
  } else if (act === "remove-tag") {
    removeTag(btn.dataset.field, Number(btn.dataset.idx));
  } else if (act === "add-kv") {
    addKvRow(btn.dataset.field);
  } else if (act === "del-kv-dom") {
    const row = btn.closest(".kv-row");
    if (row) row.remove();
    syncCurrentUpstreamFromDom(false);
    markDirty();
    if (dashboardData) renderGroupsAndModels(dashboardData.upstream, getSelectedUpstreamOverview(), true);
    if (discoveredData) renderDiscoverPanel();
  } else if (act === "test-webhook") {
    if (isDirty) {
      toast("请先点击底部「保存配置」后再发送测试消息", "warn");
      return;
    }
    try {
      const res = await api("/api/webhook/test", { method: "POST", body: "{}" });
      toast(res.message || "测试消息已发送！", "ok");
    } catch (err) {
      toast("发送失败: " + err.message, "err");
    }
  } else if (act === "clear-logs") {
    try {
      await api("/api/logs/clear", { method: "POST", body: "{}" });
      await fetchDashboard();
    } catch (err) {
      toast(err.message, "err");
    }
  } else if (act === "open-doc-ai") {
    openDocAiModal();
  } else if (act === "toggle-doc-auto-sync") {
    await toggleDocAutoSyncAction();
  } else if (act === "open-doc-feed") {
    openDocFeedModal();
  } else if (act === "clear-doc-feed") {
    if (!confirm(`确定清空上游 ${selectedCode} 的全部外部文档价目源并还原纯接口同步吗？`)) return;
    try {
      await api("/api/doc-feed/delete", {
        method: "POST",
        body: JSON.stringify({ revision: configRevision, code: selectedCode }),
      });
      toast("已清空该上游外部文档价目源", "ok");
      await fetchDashboard();
    } catch (err) {
      toast(err.message, "err");
    }
  } else if (act === "del-doc-feed-one") {
    const m = btn.dataset.model;
    if (!m || !confirm(`确定从文档价目源移除模型「${m}」吗？`)) return;
    try {
      await api("/api/doc-feed/delete", {
        method: "POST",
        body: JSON.stringify({ revision: configRevision, code: selectedCode, model: m }),
      });
      toast(`已移除文档价模型 ${m}`, "ok");
      await fetchDashboard();
    } catch (err) {
      toast(err.message, "err");
    }
  } else if (act === "save-cfg") {
    await saveConfig();
  } else if (act === "discard-cfg") {
    await fetchConfig();
    if (dashboardData) renderGroupsAndModels(dashboardData.upstream, getSelectedUpstreamOverview(), true);
    if (discoveredData) renderDiscoverPanel();
    toast("已放弃修改，恢复上次保存的配置", "warn");
  }
});

function applyGroupChannelTypeOverride(group, typeVal) {
  const u = getSelectedUpstreamCfg();
  if (!u || !group) return;
  u.channel_type_overrides = u.channel_type_overrides || {};
  if (typeVal === null || typeVal === "") {
    delete u.channel_type_overrides[group];
    toast(`已将分组「${group}」恢复为自动识别，请点击底部「保存配置」生效`, "ok");
  } else {
    u.channel_type_overrides[group] = typeVal;
    toast(`已将分组「${group}」渠道协议覆盖为 ${fmtChannelType(typeVal)}，请点击底部「保存配置」生效`, "ok");
  }
  markDirty();
  if (dashboardData) renderGroupsAndModels(dashboardData.upstream, getSelectedUpstreamOverview(), true);
}

function openCustomChannelTypeModal(group) {
  const u = getSelectedUpstreamCfg();
  const cur = (u && u.channel_type_overrides && u.channel_type_overrides[group]) || "";
  openModal(`自定义渠道类型编号 · ${group}`, "应用覆盖", async () => {
    const n = Number(numInp.value);
    if (!Number.isInteger(n) || n < 1 || n > 999) {
      throw new Error("渠道类型编号必须是 1 ~ 999 之间的整数");
    }
    applyGroupChannelTypeOverride(group, n);
    $("modalDialog").close();
    return false;
  });
  addModalNote("常用编号：1=OpenAI、14=Anthropic、24=Gemini。点击确定后需再点击底部「保存配置」才会写入配置文件。");
  const numInp = addModalField("渠道类型编号（正整数）", cur ? String(cur) : "", null, "number");
  numInp.min = "1";
  numInp.max = "999";
  numInp.step = "1";
  const dlg = $("modalDialog");
  dlg.addEventListener(
    "close",
    () => {
      if (dashboardData) renderGroupsAndModels(dashboardData.upstream, getSelectedUpstreamOverview(), true);
    },
    { once: true }
  );
}

document.addEventListener("change", (e) => {
  const el = e.target;
  if (el.dataset.groupTypeSelect) {
    const group = el.dataset.groupTypeSelect;
    const raw = el.value;
    if (raw === "__custom__") {
      openCustomChannelTypeModal(group);
      return;
    }
    el.blur();
    if (raw === "") {
      applyGroupChannelTypeOverride(group, null);
    } else {
      const n = Number(raw);
      if (Number.isInteger(n) && n > 0) {
        applyGroupChannelTypeOverride(group, n);
      }
    }
    return;
  }
  if (el.dataset.dirty === "1") {
    markDirty();
    if (el.id === "cfg_up_default_markup") {
      syncCurrentUpstreamFromDom(false);
      if (discoveredData) renderDiscoverPanel();
    }
    return;
  }
  if (el.dataset.kvKey || el.dataset.kvVal) {
    syncCurrentUpstreamFromDom(false);
    markDirty();
    if (discoveredData) renderDiscoverPanel();
  }
});

(async function boot() {
  try {
    const res = await fetch("/api/auth/status", { credentials: "same-origin" });
    const data = await res.json();
    if (data.authenticated) {
      csrfToken = data.csrf || "";
      showApp();
      await initAppData();
    } else {
      showLogin();
    }
  } catch {
    showLogin();
  }
})();
