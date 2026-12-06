// Turns a job's event stream into a view model: stage stepper, search budget, queries, timeline, LLM counters.

export const STEPS = ["plan", "search", "screening", "venues", "fulltext", "cards", "gaps"];
const PIPELINE = new Set(["venues", "fulltext", "cards", "gaps"]);
const STAGE_STATUS = { running: "active", done: "done", degraded: "degraded", skipped: "skipped", error: "error" };

export function createJobModel(jobId) {
  return {
    jobId,
    status: "queued", // queued | running | done | error
    transport: "sse",
    stages: { plan: "done", search: "pending", screening: "pending", venues: "pending", fulltext: "pending", cards: "pending", gaps: "pending" },
    gapStage: "pending",
    searchesUsed: 0,
    maxSearches: null,
    queries: [],
    timeline: [], // {type:"step", step, tool, rationale, summary, status, errorCode, latencyMs, ts, done} | {type:"note", ...}
    llmByRole: {},
    resultRunId: null,
    error: null,
    cacheHit: false,
    fromHistory: false,
  };
}

function findStep(model, step, tool) {
  return model.timeline.find((it) => it.type === "step" && it.step === step && (!tool || it.tool === tool));
}

export function applyEvent(model, evt) {
  const d = evt.data || {};
  switch (evt.type) {
    case "job_started":
      if (model.status === "queued") model.status = "running";
      break;
    case "run_started":
      if (typeof d.max_searches === "number") model.maxSearches = d.max_searches;
      break;
    case "stage": {
      if (model.status === "queued") model.status = "running";
      const status = STAGE_STATUS[d.status] || d.status;
      if (d.name === "research") {
        if (d.status === "running") {
          if (model.stages.search === "pending") model.stages.search = "active";
        } else {
          model.stages.search = status === "error" ? "error" : "done";
          model.stages.screening = status === "error" ? (model.stages.screening === "pending" ? "pending" : "error") : "done";
        }
      } else if (PIPELINE.has(d.name)) {
        model.stages[d.name] = status;
      } else if (d.name === "gap_verify") {
        model.gapStage = status;
      } else if (d.name === "cache" && d.status === "hit") {
        model.cacheHit = true;
        for (const key of STEPS) model.stages[key] = "done";
        model.gapStage = "done";
        model.timeline.push({ type: "note", kind: "cache", ts: evt.ts });
      } else if (d.name === "pipeline" && d.status === "error") {
        model.timeline.push({ type: "note", kind: "pipeline", ts: evt.ts });
      }
      break;
    }
    case "tool_call": {
      const tool = d.name || "";
      if (!findStep(model, d.step, tool)) {
        model.timeline.push({
          type: "step", step: d.step, tool, rationale: d.rationale || d.args?.rationale || "",
          summary: "", status: null, errorCode: null, latencyMs: null, ts: evt.ts, done: false,
        });
      }
      if (tool === "search_papers" && d.args?.query && !model.queries.includes(d.args.query)) model.queries.push(d.args.query);
      if (tool === "record_screening" && model.stages.search === "active") {
        model.stages.search = "done";
        model.stages.screening = "active";
      }
      break;
    }
    case "tool_result": {
      let item = findStep(model, d.step, d.name);
      if (!item) {
        item = { type: "step", step: d.step, tool: d.name || "", rationale: "", ts: evt.ts };
        model.timeline.push(item);
      }
      Object.assign(item, { summary: d.summary || "", status: d.status || "ok", errorCode: d.error_code || null,
        latencyMs: typeof d.latency_ms === "number" ? d.latency_ms : null, done: true });
      const used = d.metrics?.searches_used;
      if (typeof used === "number") model.searchesUsed = Math.max(model.searchesUsed, used);
      break;
    }
    case "guard":
      model.timeline.push({ type: "note", kind: "guard", code: d.kind || "", step: d.step ?? null, ts: evt.ts });
      break;
    case "model_fallback":
      model.timeline.push({ type: "note", kind: "fallback", model: d.to_model || "", ts: evt.ts });
      break;
    case "llm_call":
      if (d.role) model.llmByRole[d.role] = (model.llmByRole[d.role] || 0) + 1;
      break;
    case "job_finished":
      model.status = d.status === "error" ? "error" : "done";
      model.resultRunId = d.result_run_id || model.resultRunId;
      if (d.error) model.error = d.error;
      break;
    default:
      break;
  }
}

/** Final job state from the SSE `end` event or polling. */
export function applyEnd(model, job) {
  if (!job) return;
  model.status = job.status === "error" ? "error" : "done";
  model.resultRunId = job.result_run_id || model.resultRunId;
  model.error = job.error || model.error;
  if (model.status === "done") {
    for (const key of ["search", "screening"]) if (model.stages[key] !== "error") model.stages[key] = "done";
    for (const key of PIPELINE) if (model.stages[key] === "active") model.stages[key] = "done";
  }
}

/** Fill the model from a saved run when live events are gone (server restarted). */
export function modelFromRun(jobId, run) {
  const model = createJobModel(jobId);
  model.fromHistory = true;
  model.status = run.status === "error" ? "error" : "done";
  model.resultRunId = run.run_id;
  model.stages.search = "done";
  model.stages.screening = "done";
  for (const s of run.stages || []) if (PIPELINE.has(s.name)) model.stages[s.name] = STAGE_STATUS[s.status] || s.status;
  model.searchesUsed = run.searches_used || 0;
  model.queries = [...(run.queries || [])];
  model.llmByRole = { ...(run.llm_calls_by_role || {}) };
  for (const h of run.tool_history || []) {
    model.timeline.push({
      type: "step", step: h.step, tool: h.tool, rationale: h.rationale || h.args?.rationale || "", summary: h.summary || "",
      status: h.status, errorCode: h.error_code, latencyMs: h.latency_ms, ts: h.timestamp, done: true,
    });
  }
  return model;
}

/** The stage currently running, else the next one to run (between stages), or null. */
export function currentStage(model) {
  return STEPS.find((key) => model.stages[key] === "active") || STEPS.find((key) => model.stages[key] === "pending") || null;
}

export function stepsDone(model) {
  return STEPS.filter((key) => ["done", "degraded", "skipped"].includes(model.stages[key])).length;
}
