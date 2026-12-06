// HTTP client for the PaperScout API. Every call goes through request(), which adds timeouts and
// turns failures into ApiError. In mock mode the same calls are answered by mock.js.
import { API_BASE_URL, USE_MOCK } from "../config.js";
import { ApiError } from "./errors.js";
import * as mock from "./mock.js";

const CHAT_TIMEOUT_MS = 60000;
const DEFAULT_TIMEOUT_MS = 30000;

function mockFromUrl() {
  const value = new URLSearchParams(location.search).get("mock");
  if (value === "1" || value === "true") return true;
  if (value === "0" || value === "false") return false;
  return null;
}

export const MOCK = mockFromUrl() ?? USE_MOCK;
export const API_BASE = API_BASE_URL.replace(/\/+$/, "");

function codeFromStatus(status, notFoundCode) {
  if (status === 404 && notFoundCode) return notFoundCode;
  if (status === 422) return "INVALID_REQUEST";
  if (status === 429) return "RATE_LIMITED";
  return "";
}

async function request(method, path, { body, timeout = DEFAULT_TIMEOUT_MS, notFoundCode } = {}) {
  if (MOCK) return mock.handle(method, path, body);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  let res;
  try {
    res = await fetch(API_BASE + path, {
      method,
      headers: body === undefined ? { Accept: "application/json" } : { "Content-Type": "application/json", Accept: "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    });
  } catch (err) {
    throw new ApiError({ kind: err?.name === "AbortError" ? "timeout" : "network" });
  } finally {
    clearTimeout(timer);
  }
  let data = null;
  try { data = await res.json(); } catch { data = null; }
  if (!res.ok) {
    const header = Number(res.headers.get("Retry-After"));
    throw new ApiError({
      status: res.status,
      code: (data && typeof data.code === "string" && data.code) || codeFromStatus(res.status, notFoundCode),
      retryAfter: data?.retry_after_s ?? (Number.isFinite(header) && header > 0 ? header : null),
      resetAt: data?.reset_at ?? null,
      errors: Array.isArray(data?.errors) ? data.errors : null,
      planVersion: data?.plan_version ?? null,
      limit: data?.limit ?? null,
    });
  }
  return data;
}

export const api = {
  health: () => request("GET", "/health"),
  usage: () => request("GET", "/api/usage"),
  createSession: () => request("POST", "/api/chat/sessions"),
  getSession: (sid) => request("GET", `/api/chat/sessions/${sid}`, { notFoundCode: "SESSION_NOT_FOUND" }),
  postMessage: (sid, text, skipClarify = false, mode = "plan") =>
    request("POST", `/api/chat/sessions/${sid}/messages`, {
      body: { text, skip_clarify: skipClarify, mode }, timeout: CHAT_TIMEOUT_MS, notFoundCode: "SESSION_NOT_FOUND",
    }),
  confirm: (sid, planVersion, overrides) =>
    request("POST", `/api/chat/sessions/${sid}/confirm`, {
      body: overrides && Object.keys(overrides).length ? { plan_version: planVersion, plan_overrides: overrides } : { plan_version: planVersion },
      notFoundCode: "SESSION_NOT_FOUND",
    }),
  getJob: (jobId, after = 0) => request("GET", `/api/jobs/${jobId}?after=${after}`, { notFoundCode: "JOB_NOT_FOUND" }),
  getRun: (runId) => request("GET", `/api/runs/${runId}`, { notFoundCode: "RUN_NOT_FOUND" }),
  verifyGap: (runId, gapId) => request("POST", `/api/runs/${runId}/gaps/${gapId}/verify`, { notFoundCode: "RUN_NOT_FOUND" }),
  paperChat: (runId, paperId, question, sessionId) =>
    request("POST", `/api/runs/${runId}/papers/${encodeURIComponent(paperId)}/chat`, {
      body: sessionId ? { question, session_id: sessionId } : { question },
      timeout: CHAT_TIMEOUT_MS, notFoundCode: "RUN_NOT_FOUND",
    }),
  exportUrl: (runId) => `${API_BASE}/api/exports/${runId}`,
  eventsUrl: (jobId, after = 0) => `${API_BASE}/api/jobs/${jobId}/events?after=${after}`,
};
