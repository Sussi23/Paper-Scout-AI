// App state plus a tiny topic-based pub/sub. UI modules re-render their own region on their topics.

const STORAGE_KEY = "ps.ids";

export const state = {
  health: null, // GET /health body, or null until it answers
  usage: null, // GET /api/usage body
  sessionId: null,
  jobId: null,
  runId: null,
  sessionState: null, // clarifying | plan_proposed | running | done | error
  planVersion: null,
  pendingPlan: null,
  messages: [], // server messages plus local ones (welcome, error, progress anchors)
  busy: false, // a chat request is in flight
  chatMode: "plan", // composer mode: plan (planner) | chat (free chat, never changes the plan)
  job: null, // live model of the research job (see jobmodel.js)
  run: null, // GET /api/runs/{id} body
  activeTab: "activity",
  planEditing: false,
  planDraft: null,
  planErrors: [],
  papersView: { group: "type", label: "", type: "", fulltext: false, yearFrom: "", yearTo: "", sort: "api", showAll: false },
  gapJobs: {}, // gap_id -> job model while verifying
  paperChats: {}, // paper_id -> { messages: [], left: number|null, busy: false }
  runQuestionsLeft: null,
  resultsOpen: false, // mobile overlay
};

const listeners = new Map();

export function on(topic, fn) {
  if (!listeners.has(topic)) listeners.set(topic, new Set());
  listeners.get(topic).add(fn);
}

export function emit(...topics) {
  for (const topic of topics) {
    for (const fn of listeners.get(topic) || []) fn();
  }
}

export function saveIds() {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ sessionId: state.sessionId, jobId: state.jobId, runId: state.runId }));
  } catch { /* storage blocked */ }
}

export function loadIds() {
  try {
    const raw = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}");
    const ok = (v) => (typeof v === "string" && /^[0-9a-f]{12}$/.test(v) ? v : null);
    return { sessionId: ok(raw.sessionId), jobId: ok(raw.jobId), runId: ok(raw.runId) };
  } catch {
    return { sessionId: null, jobId: null, runId: null };
  }
}

export function clearIds() {
  try { localStorage.removeItem(STORAGE_KEY); } catch { /* ignore */ }
}

/** Reset everything tied to a session (keeps health, usage and language). */
export function resetSession() {
  Object.assign(state, {
    sessionId: null, jobId: null, runId: null, sessionState: null, planVersion: null, pendingPlan: null,
    messages: [], busy: false, job: null, run: null, activeTab: "activity", planEditing: false, planDraft: null,
    planErrors: [], gapJobs: {}, paperChats: {}, runQuestionsLeft: null,
  });
  state.papersView = { group: "type", label: "", type: "", fulltext: false, yearFrom: "", yearTo: "", sort: "api", showAll: false };
  clearIds();
}

/** Selected and screened papers of the current run, keyed by paper_id (selected wins). */
export function runPapers() {
  const map = new Map();
  const run = state.run;
  if (!run) return map;
  for (const entry of run.screened || []) {
    if (entry?.metadata?.paper_id) map.set(entry.metadata.paper_id, { ...entry, selected: false });
  }
  for (const entry of run.selected || []) {
    if (entry?.metadata?.paper_id) map.set(entry.metadata.paper_id, { ...entry, selected: true });
  }
  return map;
}
