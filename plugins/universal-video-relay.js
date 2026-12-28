// Universal Multi-Upstream Video Relay Plugin for New API (Task Plugin API v1)
// Brand-neutral OpenAI /v1/videos relay plugin managed by AutoSync.
// Supports JSON & multipart/form-data uploads, prefixed multi-upstream model mapping,
// per-second / resolution-tiered / per-request billing, and automatic full refund on failure.

/* __AUTOSYNC_CONFIG_START__ */
const PLUGIN_VERSION = "1.0.0";
const ALLOWED_HOSTS = [];
const MODEL_SPECS = {};
const MANAGED_STATE = {"upstreams":{}};
/* __AUTOSYNC_CONFIG_END__ */

const MAX_FILE_BYTES = 100 * 1024 * 1024;
const MAX_TOTAL_UPLOAD_BYTES = 200 * 1024 * 1024;
const RES_ORDER = ["360p", "480p", "540p", "720p", "768p", "1080p", "2k", "4k"];

const ALL_MODELS = Object.keys(MODEL_SPECS);
const MODEL_CASES = new Map(ALL_MODELS.map((m) => [m.toLowerCase(), m]));

const SECONDS_FIELD = {
  type: "number",
  unit: "second",
  description: { en: "Generated video duration in seconds", zh: "生成视频时长（秒）" },
};

const REQUESTS_FIELD = {
  type: "number",
  unit: "count",
  unitLabel: { en: "req", zh: "次" },
  description: { en: "Billable video generation request", zh: "按次计费请求数" },
};

function makeResEnum(values) {
  const enumLabels = {};
  for (const v of values) {
    enumLabels[v] = { en: v.toUpperCase(), zh: v.toUpperCase() };
  }
  return {
    enum: values,
    enumLabels,
    description: { en: "Video resolution tier", zh: "输出视频分辨率档位" },
  };
}

function sortResolutions(values) {
  const unique = [];
  for (const r of RES_ORDER) {
    if (values.includes(r) && !unique.includes(r)) unique.push(r);
  }
  for (const r of values) {
    if (r && !unique.includes(r)) unique.push(r);
  }
  return unique;
}

function buildUsageConfig() {
  const allRes = [];
  const resGroups = new Map();
  const perSecModels = [];
  const perReqModels = [];

  for (const model of ALL_MODELS) {
    const spec = MODEL_SPECS[model] || {};
    if (spec.billing === "per_second_res") {
      const resList = sortResolutions(
        Array.isArray(spec.resolutions) && spec.resolutions.length
          ? spec.resolutions.map((x) => String(x).toLowerCase())
          : ["720p", "1080p"]
      );
      for (const r of resList) {
        if (!allRes.includes(r)) allRes.push(r);
      }
      const sig = resList.join(",");
      if (!resGroups.has(sig)) resGroups.set(sig, { resList, models: [] });
      resGroups.get(sig).models.push(model);
    } else if (spec.billing === "per_request") {
      perReqModels.push(model);
    } else {
      perSecModels.push(model);
    }
  }

  const orderedAllRes = sortResolutions(allRes.length ? allRes : ["480p", "720p", "1080p"]);
  const usageSchema = {
    seconds: SECONDS_FIELD,
    resolution: makeResEnum(orderedAllRes),
    requests: REQUESTS_FIELD,
  };

  const usageProfiles = [];
  for (const { resList, models } of resGroups.values()) {
    if (models.length) {
      usageProfiles.push({
        models,
        schema: { seconds: SECONDS_FIELD, resolution: makeResEnum(resList) },
      });
    }
  }
  if (perSecModels.length) {
    usageProfiles.push({ models: perSecModels, schema: { seconds: SECONDS_FIELD } });
  }
  if (perReqModels.length) {
    usageProfiles.push({ models: perReqModels, schema: { requests: REQUESTS_FIELD } });
  }

  return { usageSchema, usageProfiles };
}

const USAGE_CONFIG = buildUsageConfig();

export const meta = {
  apiVersion: 1,
  key: "universal-video-relay",
  name: { en: "Universal Video Relay", zh: "通用视频任务中继插件" },
  icon: "Sora.Color",
  description: {
    en: "Universal OpenAI /v1/videos relay plugin for multi-upstream channels with prefixed model mapping, tiered billing, and automatic refund on failure.",
    zh: "通用多上游视频任务中继插件（/v1/videos），支持多线路带前缀模型映射、按秒/分辨率/按次精准计费、文件直传与失败自动全额退费。",
  },
  version: PLUGIN_VERSION,
  author: { name: "AutoSync" },
  channelTypes: [1],
  allowedHosts: ALLOWED_HOSTS,
  upstreams: ["vendor", "new_api"],
  models: ALL_MODELS,
  fetchMode: "per_task",
  protocols: ["openai_video"],
  auth: "api_key",
  keyHint: {
    en: "Configure your upstream API key and Base URL in the OpenAI-compatible channel settings",
    zh: "在 OpenAI 兼容渠道配置中填写上游 Base URL 与对应分组 API Key",
  },
  usageSchema: USAGE_CONFIG.usageSchema,
  usageProfiles: USAGE_CONFIG.usageProfiles,
};

export const managedState = MANAGED_STATE;

function isObject(v) {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

function trimmed(v) {
  return typeof v === "string" ? v.trim() : "";
}

function requiredString(v, name) {
  const s = trimmed(v);
  if (!s) throw new Error(name + " must be a non-empty string");
  return s;
}

function canonicalLocalModel(v) {
  const raw = trimmed(v);
  if (!raw) return "";
  const hit = MODEL_CASES.get(raw.toLowerCase());
  return hit || raw;
}

function endpoint(ctx, path) {
  const rawBase = requiredString(ctx && ctx.baseUrl, "baseUrl");
  const cleaned = rawBase.replace(/\/+$/, "").replace(/\/v1$/i, "");
  return cleaned + path;
}

function authHeaders(ctx) {
  const apiKey = ctx && typeof ctx.apiKey === "string" ? ctx.apiKey.trim() : "";
  const authHeader = ctx && typeof ctx.authHeader === "string" ? ctx.authHeader.trim() : "";
  const key = (apiKey || authHeader).replace(/^Bearer(?:\s+|$)/i, "").trim();
  if (!key) throw new Error("Upstream API key is required in channel settings");
  return { Authorization: "Bearer " + key };
}

function parseSeconds(val, fallback) {
  if (val === undefined || val === null || val === "") return fallback;
  const s = typeof val === "string" ? val.trim().replace(/s$/i, "") : val;
  const n = Number(s);
  if (Number.isFinite(n) && n > 0) return Math.round(n * 1000) / 1000;
  return fallback;
}

function normalizeResolution(body, spec) {
  if (!spec || !Array.isArray(spec.resolutions) || !spec.resolutions.length) return "";
  const allowed = spec.resolutions;
  const raw = trimmed(body && body.resolution).toLowerCase();
  if (raw && allowed.includes(raw)) return raw;
  const sz = trimmed(body && body.size).toLowerCase();
  if (sz) {
    if (allowed.includes(sz)) return sz;
    const m = /^(\d+)x(\d+)$/.exec(sz);
    if (m) {
      const shortSide = Math.min(Number(m[1]), Number(m[2]));
      const longSide = Math.max(Number(m[1]), Number(m[2]));
      if (longSide >= 3000 && allowed.includes("4k")) return "4k";
      if (longSide >= 2000 && allowed.includes("2k")) return "2k";
      if (shortSide >= 1000 && allowed.includes("1080p")) return "1080p";
      if (shortSide >= 740 && allowed.includes("768p")) return "768p";
      if (shortSide >= 680 && allowed.includes("720p")) return "720p";
      if (shortSide >= 520 && allowed.includes("540p")) return "540p";
      if (shortSide >= 420 && allowed.includes("480p")) return "480p";
      if (allowed.includes("360p")) return "360p";
    }
  }
  return spec.defaultResolution || allowed[0];
}

function decodeBody(bodyObj) {
  if (!bodyObj || (bodyObj.kind !== "json" && bodyObj.kind !== "multipart" && bodyObj.kind !== "form")) {
    throw new Error("JSON or multipart/form-data body is required");
  }
  if (bodyObj.kind === "json") {
    if (!isObject(bodyObj.value)) throw new Error("JSON body must be an object");
    return bodyObj.value;
  }
  const out = {};
  const fields = isObject(bodyObj.fields) ? bodyObj.fields : {};
  for (const k of Object.keys(fields)) {
    const cleanKey = k.replace(/\[\]$/, "");
    const vals = Array.isArray(fields[k]) ? fields[k] : [fields[k]];
    if (k.endsWith("[]") || vals.length > 1) {
      out[cleanKey] = (out[cleanKey] || []).concat(vals);
    } else if (vals[0] !== undefined) {
      out[cleanKey] = vals[0];
    }
  }
  const files = Array.isArray(bodyObj.files) ? bodyObj.files : [];
  let totalBytes = 0;
  for (const f of files) {
    if (!isObject(f) || !trimmed(f.ref)) continue;
    const size = Number(f.size || 0);
    if (size > MAX_FILE_BYTES) throw new Error("Single uploaded file exceeds 100 MB");
    totalBytes += size;
    if (totalBytes > MAX_TOTAL_UPLOAD_BYTES) throw new Error("Total uploaded files exceed 200 MB");
    const fieldName = String(f.field || "input_reference").replace(/\[\]$/, "");
    const marker = {
      __relay_upload_ref__: trimmed(f.ref),
      field: fieldName,
      filename: trimmed(f.filename) || "upload.bin",
    };
    if (out[fieldName] === undefined) out[fieldName] = marker;
    else if (Array.isArray(out[fieldName])) out[fieldName].push(marker);
    else out[fieldName] = [out[fieldName], marker];
  }
  return out;
}

function normalizeRequest(rawBody, upstreamModel) {
  if (!isObject(rawBody)) throw new Error("Request body must be an object");
  const model = requiredString(upstreamModel || rawBody.model, "model");
  const out = { model };
  for (const k of Object.keys(rawBody)) {
    if (k === "model") continue;
    const v = rawBody[k];
    if (v !== undefined && v !== null && v !== "") out[k] = v;
  }
  return out;
}

function statusName(value) {
  const s = trimmed(value).toLowerCase();
  const map = {
    queued: "QUEUED",
    pending: "QUEUED",
    submitted: "QUEUED",
    not_start: "QUEUED",
    in_progress: "IN_PROGRESS",
    processing: "IN_PROGRESS",
    running: "IN_PROGRESS",
    completed: "SUCCESS",
    succeeded: "SUCCESS",
    success: "SUCCESS",
    failed: "FAILURE",
    error: "FAILURE",
    cancelled: "FAILURE",
    canceled: "FAILURE",
  };
  return Object.prototype.hasOwnProperty.call(map, s) ? map[s] : "UNKNOWN";
}

function unwrapBody(raw) {
  if (isObject(raw) && isObject(raw.data) && (raw.data.id || raw.data.task_id) && !Array.isArray(raw.data)) {
    return raw.data;
  }
  return raw;
}

function failureMessage(data) {
  if (!isObject(data)) return "Video generation failed";
  if (typeof data.error === "string" && data.error.trim()) return data.error.trim().slice(0, 500);
  if (isObject(data.error) && typeof data.error.message === "string" && data.error.message.trim()) {
    return data.error.message.trim().slice(0, 500);
  }
  if (typeof data.fail_reason === "string" && data.fail_reason.trim()) return data.fail_reason.trim().slice(0, 500);
  if (typeof data.message === "string" && data.message.trim()) return data.message.trim().slice(0, 500);
  return "Video generation failed";
}

function resolveSpec(localModelName) {
  const canonical = canonicalLocalModel(localModelName);
  return {
    model: canonical,
    spec: MODEL_SPECS[canonical] || { billing: "per_second", defaultSeconds: 5 },
  };
}

function computeUsageForBody(body, localModelName) {
  const { spec } = resolveSpec(localModelName || (body && body.model));
  if (spec.billing === "per_request") {
    return { requests: 1 };
  }
  const sec = parseSeconds(
    body && body.duration !== undefined ? body.duration : body && body.seconds,
    spec.defaultSeconds || 5
  );
  if (spec.billing === "per_second_res") {
    return { seconds: sec, resolution: normalizeResolution(body || {}, spec) };
  }
  return { seconds: sec };
}

export function buildSubmitRequest(ctx) {
  const upstreamModel = requiredString(
    (ctx && (ctx.upstreamModel || ctx.model)) || (ctx && ctx.requestBody && ctx.requestBody.model),
    "model"
  );
  const normalized = normalizeRequest((ctx && ctx.requestBody) || {}, upstreamModel);
  const targetUrl = endpoint(ctx, "/v1/videos");
  const headers = { ...authHeaders(ctx), Accept: "application/json" };

  const fileParts = [];
  const seenRefs = new Set();

  function addMarker(marker, fallbackField) {
    const ref = trimmed(marker.__relay_upload_ref__);
    if (!ref || seenRefs.has(ref)) return;
    seenRefs.add(ref);
    fileParts.push({
      name: trimmed(marker.field) || fallbackField || "input_reference",
      fileRef: ref,
      filename: trimmed(marker.filename) || "upload.bin",
    });
  }

  function stripMarkers(val, keyHint) {
    if (isObject(val) && val.__relay_upload_ref__) {
      addMarker(val, keyHint);
      return undefined;
    }
    if (Array.isArray(val)) {
      const rest = [];
      for (const item of val) {
        const cleaned = stripMarkers(item, keyHint);
        if (cleaned !== undefined) rest.push(cleaned);
      }
      return rest.length > 0 ? rest : undefined;
    }
    if (isObject(val)) {
      const copy = {};
      for (const k of Object.keys(val)) {
        const cleaned = stripMarkers(val[k], k);
        if (cleaned !== undefined) copy[k] = cleaned;
      }
      return copy;
    }
    return val;
  }

  const cleanPayload = stripMarkers(normalized, "") || {};
  if (Array.isArray(ctx && ctx.files)) {
    for (const f of ctx.files) {
      if (!isObject(f) || !trimmed(f.ref) || seenRefs.has(trimmed(f.ref))) continue;
      seenRefs.add(trimmed(f.ref));
      fileParts.push({
        name: String(f.field || "input_reference").replace(/\[\]$/, ""),
        fileRef: trimmed(f.ref),
        filename: trimmed(f.filename) || "upload.bin",
      });
    }
  }

  if (fileParts.length > 0) {
    const formParts = [];
    for (const [k, v] of Object.entries(cleanPayload)) {
      if (v === undefined || v === null || v === "") continue;
      if (Array.isArray(v)) {
        for (const elem of v) {
          if (elem !== undefined && elem !== null && elem !== "") {
            formParts.push({ name: k, value: typeof elem === "object" ? JSON.stringify(elem) : String(elem) });
          }
        }
      } else if (typeof v === "object") {
        formParts.push({ name: k, value: JSON.stringify(v) });
      } else {
        formParts.push({ name: k, value: String(v) });
      }
    }
    return { url: targetUrl, method: "POST", headers, bodyType: "multipart", parts: formParts.concat(fileParts) };
  }

  return {
    url: targetUrl,
    method: "POST",
    headers: { ...headers, "Content-Type": "application/json" },
    body: cleanPayload,
  };
}

export function parseSubmitResponse(ctx, response) {
  const status = isObject(response) ? (response.statusCode !== undefined ? response.statusCode : response.status) : 200;
  if (Number.isInteger(status) && (status < 200 || status >= 300)) {
    throw new Error("Upstream video gateway returned HTTP " + status);
  }
  const rawBody = isObject(response) && isObject(response.body) ? response.body : response;
  const body = unwrapBody(rawBody);
  if (!isObject(body)) throw new Error("Invalid video submission response");
  const taskId = trimmed(body.id || body.task_id);
  if (!taskId) throw new Error("Video response did not return a task id");
  const reqBody = (ctx && ctx.requestBody) || {};
  const localModel = canonicalLocalModel((ctx && ctx.model) || reqBody.model);
  const usage = computeUsageForBody(reqBody, localModel);
  return { taskId, taskData: body, state: { video_relay: { localModel, usage } } };
}

export function buildQueryRequest(ctx) {
  const taskId = requiredString(ctx && ctx.taskId, "taskId");
  return {
    url: endpoint(ctx, "/v1/videos/" + encodeURIComponent(taskId)),
    method: "GET",
    headers: { ...authHeaders(ctx), Accept: "application/json" },
  };
}

export function parseTaskResult(ctx, value, response) {
  const httpStatus = isObject(response) ? (response.status !== undefined ? response.status : response.statusCode) : 200;
  if (Number.isInteger(httpStatus) && (httpStatus < 200 || httpStatus >= 300)) {
    throw new Error("Upstream video query returned HTTP " + httpStatus);
  }
  const body = unwrapBody(value);
  if (!isObject(body)) return { status: "UNKNOWN", reason: "Invalid video task payload" };
  const status = statusName(body.status);
  const result = { status, taskData: body, state: ctx && ctx.state };
  if (typeof body.progress === "number" && Number.isFinite(body.progress)) {
    result.progress = status === "SUCCESS" || status === "FAILURE" ? "100%" : Math.max(0, Math.min(100, Math.round(body.progress))) + "%";
  } else if (typeof body.progress === "string" && /^\d{1,3}%$/.test(body.progress)) {
    result.progress = status === "SUCCESS" || status === "FAILURE" ? "100%" : body.progress;
  } else if (status === "SUCCESS" || status === "FAILURE") {
    result.progress = "100%";
  }
  if (status === "FAILURE") {
    result.reason = failureMessage(body);
  }
  return result;
}

export function extractUsage(ctx) {
  const body = (ctx && ctx.requestBody) || {};
  const localModel = canonicalLocalModel((ctx && ctx.model) || body.model);
  return computeUsageForBody(body, localModel);
}

export function extractUsageOnSubmit(ctx) {
  return extractUsage(ctx);
}

export function extractUsageOnComplete(task, result, data) {
  const relayState =
    isObject(task) && isObject(task.state) && isObject(task.state.video_relay)
      ? task.state.video_relay
      : {};
  const localModel = canonicalLocalModel(relayState.localModel || (task && task.model) || "");
  const { spec } = resolveSpec(localModel);
  const stored = isObject(relayState.usage) ? relayState.usage : computeUsageForBody({}, localModel);

  if (result && result.status === "FAILURE") {
    if (spec.billing === "per_request") return { requests: 0 };
    if (spec.billing === "per_second_res") {
      return { seconds: 0, resolution: stored.resolution || spec.defaultResolution };
    }
    return { seconds: 0 };
  }

  if (spec.billing === "per_request") return { requests: 1 };
  const snap = unwrapBody(isObject(data) ? data : (isObject(task && task.data) ? task.data : {}));
  const actualSec = parseSeconds(
    snap.seconds !== undefined ? snap.seconds : snap.duration,
    stored.seconds || spec.defaultSeconds || 5
  );
  if (spec.billing === "per_second_res") {
    const res = trimmed(snap.resolution).toLowerCase();
    const finalRes =
      res && Array.isArray(spec.resolutions) && spec.resolutions.includes(res)
        ? res
        : (stored.resolution || spec.defaultResolution);
    return { seconds: actualSec, resolution: finalRes };
  }
  return { seconds: actualSec };
}

export function listArtifacts(task) {
  if (!task || task.status !== "SUCCESS") return [];
  return [{ key: "video", type: "video", mimeType: "video/mp4" }];
}

export function buildContentRequest(ctx) {
  if (ctx.artifactKey !== "video") throw new Error("artifact_not_found");
  const method = String((ctx.clientRequest && ctx.clientRequest.method) || "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD") throw new Error("Content method must be GET or HEAD");
  const upstreamId = requiredString(ctx.upstreamTaskId, "upstreamTaskId");
  return {
    url: endpoint(ctx, "/v1/videos/" + encodeURIComponent(upstreamId) + "/content"),
    method,
    headers: authHeaders(ctx),
  };
}

export const protocols = {
  openai_video: {
    decodeRequest(ctx) {
      if (ctx.operation !== "create" || ctx.stream) {
        throw new Error("Only asynchronous video creation is supported");
      }
      const decoded = decodeBody(ctx.body);
      const upstreamModel = requiredString(ctx.upstreamModel || ctx.model || decoded.model, "model");
      const normalized = normalizeRequest(decoded, upstreamModel);
      return {
        kind: "submit",
        model: ctx.model,
        action: "generate",
        requestBody: normalized,
      };
    },
    render(ctx, task) {
      const statuses = {
        NOT_START: "queued",
        SUBMITTED: "queued",
        QUEUED: "queued",
        IN_PROGRESS: "in_progress",
        SUCCESS: "completed",
        FAILURE: "failed",
      };
      const data = unwrapBody(isObject(task && task.data) ? task.data : {});
      const result = {
        id: task.task_id,
        object: "video",
        model: (ctx && ctx.model) || (task && task.model) || "",
        status: statuses[task.status] || "queued",
      };
      for (const field of ["created_at", "completed_at", "progress", "resolution", "aspect_ratio", "size"]) {
        if (data[field] !== undefined) result[field] = data[field];
      }
      if (data.seconds !== undefined) result.seconds = String(data.seconds);
      if (task.status === "SUCCESS") {
        const origin =
          ctx && typeof ctx.serverAddress === "string" && /^https?:\/\//i.test(ctx.serverAddress.trim())
            ? ctx.serverAddress.trim().replace(/\/+$/, "")
            : "";
        const contentUrl = origin + "/v1/videos/" + encodeURIComponent(task.task_id) + "/content";
        result.url = contentUrl;
        result.output = [{ url: contentUrl }];
      }
      if (task.status === "FAILURE") {
        result.error = {
          code: "video_generation_failed",
          message: task.fail_reason || failureMessage(data),
        };
      }
      return result;
    },
  },
};
