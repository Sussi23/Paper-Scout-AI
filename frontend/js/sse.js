// Follows a job: Server-Sent Events first; after 2 errors, polling GET /api/jobs/{id}?after=N every 3 s.
import { api, MOCK } from "./api.js";
import { ApiError } from "./errors.js";
import * as mock from "./mock.js";

const POLL_MS = 3000;
const MAX_POLL_FAILURES = 5;
const FINAL = new Set(["done", "error"]);
// Named SSE events only reach listeners registered for their name.
const EVENT_TYPES = [
  "job_queued", "job_started", "job_finished", "stage", "run_started", "run_finished", "tool_call", "tool_result",
  "llm_call", "llm_retry", "model_fallback", "guard", "relabel", "gap_verified", "model_error",
];

/**
 * handlers: onEvent(event) for each {index, type, data, ts}; onEnd(job) once with the job's public state;
 * onError(ApiError) when following is no longer possible; onMode("sse"|"polling") on transport changes.
 * Returns { stop() }.
 */
export function trackJob(jobId, { onEvent, onEnd, onError, onMode = () => {} }) {
  let next = 0; // next event index to request
  let stopped = false;
  let es = null;
  let pollTimer = null;

  const deliver = (evt) => {
    if (stopped || typeof evt?.index !== "number" || evt.index < next) return;
    next = evt.index + 1;
    onEvent(evt);
  };
  const finish = (job) => {
    if (stopped) return;
    stop();
    onEnd(job);
  };
  const fail = (err) => {
    if (stopped) return;
    stop();
    onError(err);
  };
  function stop() {
    stopped = true;
    if (es) es.close();
    clearTimeout(pollTimer);
  }

  if (MOCK) {
    const handle = mock.streamJob(jobId, { onEvent: deliver, onEnd: finish, onError: fail });
    return { stop() { stopped = true; handle.stop(); } };
  }

  let pollFailures = 0;
  async function poll() {
    if (stopped) return;
    try {
      const job = await api.getJob(jobId, next);
      pollFailures = 0;
      for (const evt of job.events || []) deliver(evt);
      if (typeof job.next_event_index === "number") next = Math.max(next, job.next_event_index);
      if (FINAL.has(job.status)) {
        const { events, next_event_index, ...pub } = job;
        finish(pub);
        return;
      }
    } catch (err) {
      if (err instanceof ApiError && err.code === "JOB_NOT_FOUND") return fail(err);
      if (++pollFailures >= MAX_POLL_FAILURES) return fail(err);
    }
    pollTimer = setTimeout(poll, POLL_MS);
  }

  function startPolling() {
    if (es) { es.close(); es = null; }
    onMode("polling");
    poll();
  }

  if (typeof EventSource === "undefined") {
    startPolling();
  } else {
    let errors = 0;
    es = new EventSource(api.eventsUrl(jobId, 0));
    onMode("sse");
    const onMessage = (e) => {
      try { deliver(JSON.parse(e.data)); } catch { /* ignore malformed event */ }
    };
    for (const type of EVENT_TYPES) es.addEventListener(type, onMessage);
    es.onmessage = onMessage; // unnamed events, if any
    es.addEventListener("end", (e) => {
      let job = null;
      try { job = JSON.parse(e.data); } catch { job = null; }
      if (job && job.status === "unknown") return fail(new ApiError({ status: 404, code: "JOB_NOT_FOUND" }));
      finish(job || { job_id: jobId, status: "done" });
    });
    es.onerror = () => {
      if (stopped) return;
      errors += 1;
      // CLOSED means the browser gave up (e.g. a 404); polling will tell us why.
      if (errors >= 2 || es.readyState === EventSource.CLOSED) startPolling();
    };
  }

  return { stop };
}
