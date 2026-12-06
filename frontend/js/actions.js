// User actions and server flows. UI modules call these; they update `state` and emit topics.
import { api } from "./api.js";
import { ApiError, friendlyError } from "./errors.js";
import { t } from "./i18n.js";
import { applyEnd, applyEvent, createJobModel, modelFromRun } from "./jobmodel.js";
import { trackJob } from "./sse.js";
import { clearIds, emit, loadIds, resetSession, saveIds, state } from "./state.js";
import { toast } from "./ui/toast.js";

let jobHandle = null;
const gapHandles = {};

// Batch bursts of events (e.g. a replay after reload) into one render per frame.
const pendingTopics = new Set();
let frame = 0;
export function emitSoon(...topics) {
  topics.forEach((x) => pendingTopics.add(x));
  if (frame) return;
  frame = requestAnimationFrame(() => {
    frame = 0;
    const list = [...pendingTopics];
    pendingTopics.clear();
    emit(...list);
  });
}

const nowIso = () => new Date().toISOString();
function local(kind, content) {
  return { role: "assistant", kind, content, created_at: nowIso(), local: true };
}

function isCode(err, code) {
  return err instanceof ApiError && err.code === code;
}

/** Adds an error bubble to the chat. `retry` is optional; SESSION_NOT_FOUND offers a new session. */
export function pushError(err, retry) {
  const expired = isCode(err, "SESSION_NOT_FOUND") || isCode(err, "JOB_NOT_FOUND");
  state.messages.push(local("error", {
    text: friendlyError(err),
    retry: !expired && (err?.retryable || isCode(err, "LLM_UNAVAILABLE")) ? retry : null,
    newSession: expired,
  }));
  emit("chat");
}

function expireSession(textKey = "chat.sessionExpired") {
  jobHandle?.stop();
  state.sessionId = null;
  state.jobId = null;
  state.sessionState = null;
  state.busy = false;
  clearIds();
  state.messages.push(local("error", { text: t(textKey), newSession: true }));
  emit("chat", "tabs");
}

// ---------------------------------------------------------------- health + usage
/** GET /health with a "waking up" banner after 3 s; calls onReady once the server answers. */
export async function checkHealth(banner, onReady) {
  const slow = setTimeout(() => banner.show(t("wake.slow")), 3000);
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      state.health = await api.health();
      clearTimeout(slow);
      banner.hide();
      emit("header", "tabs");
      onReady?.();
      return true;
    } catch (err) {
      if (attempt < 3 && err instanceof ApiError && (err.kind === "timeout" || err.kind === "network")) continue;
      clearTimeout(slow);
      const text = err instanceof ApiError && err.kind !== "http" ? friendlyError(err) : `${t("wake.failed")} ${friendlyError(err)}`;
      banner.error(text, () => checkHealth(banner, onReady));
      return false;
    }
  }
  return false;
}

export async function refreshUsage() {
  try {
    state.usage = await api.usage();
    emit("header");
  } catch { /* the pill just stays as it was */ }
}

// ---------------------------------------------------------------- chat
export async function sendMessage(text, { skipClarify = false, mode = state.chatMode } = {}) {
  const body = String(text || "").trim();
  const chat = mode === "chat";
  if (!body || state.busy || (state.sessionState === "running" && !chat)) return false;
  state.busy = true;
  const userMsg = { role: "user", kind: chat ? "chat" : "text", content: body, created_at: nowIso(), local: true };
  state.messages.push(userMsg);
  emit("chat");
  try {
    if (!state.sessionId) {
      const created = await api.createSession();
      state.sessionId = created.session_id;
      saveIds();
    }
    const res = await api.postMessage(state.sessionId, body, skipClarify, mode);
    userMsg.local = false;
    state.messages.push(res.assistant_message);
    state.sessionState = res.state;
    state.pendingPlan = res.pending_plan;
    state.planVersion = res.plan_version;
    if (!chat) { // a chat answer leaves an open plan editor as it is
      state.planEditing = false;
      state.planErrors = [];
    }
  } catch (err) {
    userMsg.failed = true;
    if (isCode(err, "SESSION_NOT_FOUND")) {
      expireSession();
    } else {
      pushError(err, () => {
        state.messages = state.messages.filter((m) => m !== userMsg && m.content?.retryFor !== userMsg);
        sendMessage(body, { skipClarify, mode });
      });
      state.messages[state.messages.length - 1].content.retryFor = userMsg;
    }
  } finally {
    state.busy = false;
    emit("chat");
    refreshUsage();
  }
  return true;
}

/** "Cứ tìm luôn": resend the last user message with skip_clarify=true. */
export function skipClarify() {
  const last = [...state.messages].reverse().find((m) => m.role === "user" && m.kind !== "chat" && !m.failed);
  if (last) sendMessage(last.content, { skipClarify: true, mode: "plan" });
}

function applySession(s) {
  state.messages = Array.isArray(s.messages) ? [...s.messages] : [];
  state.sessionState = s.state;
  state.pendingPlan = s.pending_plan;
  state.planVersion = s.plan_version;
  state.planEditing = false;
  state.planDraft = null;
  state.planErrors = [];
  if (s.job_id) state.jobId = s.job_id;
  if (s.run_id) state.runId = s.run_id;
  saveIds();
}

async function reloadSession() {
  const s = await api.getSession(state.sessionId);
  applySession(s);
  emit("chat");
}

export async function confirmPlan(overrides) {
  if (state.busy || !state.sessionId) return;
  state.busy = true;
  state.planErrors = [];
  emit("chat");
  try {
    const res = await api.confirm(state.sessionId, state.planVersion, overrides);
    state.pendingPlan = { ...state.pendingPlan, ...(overrides || {}) };
    state.planEditing = false;
    state.planDraft = null;
    state.sessionState = "running";
    state.jobId = res.job_id;
    state.runId = null;
    state.run = null;
    saveIds();
    state.messages.push({ role: "assistant", kind: "status", content: { job_id: res.job_id, message: "research_started" }, created_at: nowIso(), local: true });
    startTracking(res.job_id);
  } catch (err) {
    if (isCode(err, "PLAN_VERSION_MISMATCH")) {
      try { await reloadSession(); toast(t("plan.reloaded")); } catch (e2) { pushError(e2); }
    } else if (isCode(err, "PLAN_INVALID")) {
      state.planEditing = true;
      state.planErrors = (err.errors || []).map((e) => (e.field ? `${e.field}: ${e.message}` : e.message));
      if (!state.planErrors.length) state.planErrors = [t("err.PLAN_INVALID")];
    } else if (isCode(err, "SESSION_NOT_FOUND")) {
      expireSession();
    } else {
      pushError(err, () => confirmPlan(overrides));
    }
  } finally {
    state.busy = false;
    emit("chat");
  }
}

// ---------------------------------------------------------------- job tracking
export function startTracking(jobId) {
  jobHandle?.stop();
  state.job = createJobModel(jobId);
  if (!state.run) state.activeTab = "activity";
  emit("job", "tabs", "chat");
  jobHandle = trackJob(jobId, {
    onEvent: (evt) => {
      applyEvent(state.job, evt);
      emitSoon("job");
    },
    onMode: (mode) => {
      state.job.transport = mode;
      emitSoon("job");
    },
    onEnd: async (job) => {
      applyEnd(state.job, job);
      emit("job");
      if (state.job.status === "done" && state.job.resultRunId) {
        await loadRun(state.job.resultRunId, { announce: true });
      } else {
        state.sessionState = "error";
        state.messages.push(local("error", { text: t("err.jobFailed"), newSession: true }));
        emit("chat", "tabs");
      }
    },
    onError: (err) => {
      if (isCode(err, "JOB_NOT_FOUND")) {
        if (state.runId) {
          loadRun(state.runId, { announce: true });
        } else {
          state.job = null;
          expireSession("chat.jobLost");
        }
        return;
      }
      pushError(err, () => startTracking(jobId));
    },
  });
}

export async function loadRun(runId, { announce = false } = {}) {
  try {
    const run = await api.getRun(runId);
    state.run = run;
    state.runId = run.run_id || runId;
    if (state.sessionState === "running") state.sessionState = "done";
    if (!state.job || state.job.status !== "done") state.job = modelFromRun(state.jobId, run);
    saveIds();
    if (announce && !state.messages.some((m) => m.kind === "result_summary" && m.content?.run_id === state.runId)) {
      state.messages.push({
        role: "assistant", kind: "result_summary", created_at: nowIso(), local: true,
        content: { run_id: state.runId, status: run.status, message: run.message, label_counts: run.label_counts,
          selected: (run.selected_ids || []).length },
      });
    }
    emit("run", "chat", "tabs", "job");
    refreshUsage();
  } catch (err) {
    pushError(err, () => loadRun(runId, { announce }));
  }
}

async function refreshRun() {
  if (!state.runId) return;
  try {
    state.run = await api.getRun(state.runId);
    emit("run", "tabs");
  } catch { /* keep the copy we have */ }
}

/** On page load: bring back the saved session, its job and its run. */
export async function restore() {
  const ids = loadIds();
  if (!ids.sessionId) return;
  Object.assign(state, ids);
  try {
    const s = await api.getSession(ids.sessionId);
    applySession(s);
    emit("chat");
    if (s.job_id && (s.state === "running" || s.state === "done")) startTracking(s.job_id);
    else if (s.run_id) loadRun(s.run_id);
  } catch (err) {
    if (isCode(err, "SESSION_NOT_FOUND")) expireSession();
    else pushError(err, () => { state.messages = state.messages.filter((m) => m.kind !== "error"); restore(); });
  }
}

export function newSession() {
  jobHandle?.stop();
  Object.values(gapHandles).forEach((hnd) => hnd.stop());
  resetSession();
  document.body.classList.remove("results-open");
  emit("chat", "job", "run", "tabs", "paperchat-close");
}

// ---------------------------------------------------------------- tabs + navigation
export function openTab(tab) {
  state.activeTab = tab;
  if (window.matchMedia("(max-width: 767px)").matches) document.body.classList.add("results-open");
  emit("tabs");
}

export function highlightPaper(paperId) {
  const view = state.papersView;
  const isSelected = (state.run?.selected_ids || []).includes(paperId);
  if (!isSelected) view.showAll = true;
  Object.assign(view, { label: "", type: "", fulltext: false, yearFrom: "", yearTo: "" });
  state.flashPaper = paperId;
  openTab("papers");
}

export function showSummary(paperId) {
  state.flashCard = paperId;
  openTab("summaries");
}

// ---------------------------------------------------------------- gap verification
export async function verifyGap(gapId) {
  const run = state.run;
  if (!run || state.gapJobs[gapId]) return;
  state.gapJobs[gapId] = createJobModel(null);
  emit("run");
  const finish = () => {
    delete state.gapJobs[gapId];
    delete gapHandles[gapId];
    emit("run");
  };
  try {
    const res = await api.verifyGap(run.run_id, gapId);
    if (res.status === "done" && res.verification) {
      const gap = run.gaps.find((g) => g.gap_id === gapId);
      if (gap) gap.verification = res.verification;
      finish();
      return;
    }
    const model = createJobModel(res.job_id);
    state.gapJobs[gapId] = model;
    emit("run");
    gapHandles[gapId] = trackJob(res.job_id, {
      onEvent: (evt) => {
        applyEvent(model, evt);
        if (evt.type === "gap_verified" && evt.data?.gap_id === gapId) {
          const { gap_id, ...verification } = evt.data;
          const gap = state.run?.gaps?.find((g) => g.gap_id === gapId);
          if (gap) gap.verification = verification;
        }
        emitSoon("run");
      },
      onEnd: async (job) => {
        applyEnd(model, job);
        if (model.status === "error") toast(t("err.jobFailed"));
        await refreshRun();
        finish();
      },
      onError: async (err) => {
        toast(friendlyError(err));
        await refreshRun();
        finish();
      },
    });
  } catch (err) {
    if (isCode(err, "GAP_VERIFY_LIMIT")) run.gap_verifications_used = err.limit ?? maxGapVerifications();
    toast(friendlyError(err));
    finish();
  }
}

export function maxGapVerifications() {
  return state.health?.features?.max_gap_verifications ?? 3;
}

// ---------------------------------------------------------------- paper chat
export function paperChat(paperId) {
  if (!state.paperChats[paperId]) {
    state.paperChats[paperId] = { messages: [], left: state.health?.features?.max_paper_questions ?? null, busy: false };
  }
  return state.paperChats[paperId];
}

export async function askPaper(paperId, question) {
  const q = String(question || "").trim();
  const chat = paperChat(paperId);
  if (!q || chat.busy || chat.left === 0 || state.runQuestionsLeft === 0 || !state.runId) return;
  const userMsg = { role: "user", text: q };
  chat.messages.push(userMsg);
  chat.busy = true;
  emit("paperchat");
  try {
    const res = await api.paperChat(state.runId, paperId, q, state.sessionId);
    chat.messages.push({ role: "assistant", answer: res.answer, refs: res.source_refs || [], tools: res.tools_used || [] });
    if (typeof res.questions_left_paper === "number") chat.left = res.questions_left_paper;
    if (typeof res.questions_left_run === "number") state.runQuestionsLeft = res.questions_left_run;
  } catch (err) {
    if (isCode(err, "PAPER_QUESTION_LIMIT")) chat.left = 0;
    if (isCode(err, "RUN_QUESTION_LIMIT")) state.runQuestionsLeft = 0;
    const errMsg = { role: "error", text: friendlyError(err), retry: null };
    if (err?.retryable || isCode(err, "LLM_UNAVAILABLE")) {
      errMsg.retry = () => {
        chat.messages = chat.messages.filter((m) => m !== userMsg && m !== errMsg);
        askPaper(paperId, q);
      };
    }
    chat.messages.push(errMsg);
  } finally {
    chat.busy = false;
    emit("paperchat");
    refreshUsage();
  }
}
