// Mock backend used when USE_MOCK is true. Responses follow the JSON examples in docs/API_CHAT.md.
// Values the document shows only as "…" are filled with clearly marked placeholders ("[… mẫu]").
// Type one of these in a chat message to simulate an error for that message:
//   /ratelimit  /quota  /llm  /expired  /network  /timeout   (/mismatch: the next confirm fails once)
import { ApiError } from "./errors.js";
import { getLang } from "./i18n.js";

const SESSION_ID = "a1b2c3d4e5f6"; // from the API document
const RUN_ID = "5e6f7a8b9c0d";
const DB_KEY = "ps.mockdb";
let healthCalls = 0;

const DISCLAIMER = { // the backend's fixed text (backend/agent/gaps.py)
  vi: "Đây là suy đoán dựa trên các bài đã tìm, chưa được kiểm chứng. Bạn có thể yêu cầu kiểm chứng từng hướng.",
  en: "This is speculation based on the papers found and has not been verified. You can ask to verify each direction.",
};

function loadDb() {
  try { return JSON.parse(sessionStorage.getItem(DB_KEY)) || { sessions: {}, jobs: {}, run: null, chats: {} }; } catch {
    return { sessions: {}, jobs: {}, run: null, chats: {} };
  }
}
let db = loadDb();
function saveDb() {
  try { sessionStorage.setItem(DB_KEY, JSON.stringify(db)); } catch { /* ignore */ }
}

const now = () => new Date().toISOString();
const hex12 = () => Array.from(crypto.getRandomValues(new Uint8Array(6)), (b) => b.toString(16).padStart(2, "0")).join("");
const delay = (ms) => new Promise((r) => setTimeout(r, ms));

function fault(code) {
  switch (code) {
    case "network": return new ApiError({ kind: "network" });
    case "timeout": return new ApiError({ kind: "timeout" });
    case "ratelimit": return new ApiError({ status: 429, code: "RATE_LIMITED", retryAfter: 30 });
    case "quota": {
      const reset = new Date(); reset.setUTCHours(24 + 7, 0, 0, 0); // next midnight Pacific (07:00 UTC)
      return new ApiError({ status: 429, code: "QUOTA_EXHAUSTED", resetAt: reset.toISOString() });
    }
    case "llm": return new ApiError({ status: 503, code: "LLM_UNAVAILABLE" });
    case "expired": return new ApiError({ status: 404, code: "SESSION_NOT_FOUND" });
    default: return null;
  }
}

// ---------------------------------------------------------------- fixtures
function paper(id, extra) {
  return {
    paper_id: id, title: `[Bài mẫu ${id}]`, authors: [], year: null, doi: null,
    source_url: `https://example.org/mock/${id}`, abstract: null, source: "openalex",
    venue_name: null, venue_type: null, publisher: null, issn_l: null, work_type: "article",
    is_oa: null, cited_by_count: null, has_fulltext: null, ...extra,
  };
}

function field(text, quote, verified) {
  return { text, evidence_quote: quote, verified };
}

function buildRun(plan) {
  const lang = plan?.language || getLang();
  const w1 = paper("W1", {
    authors: ["[Tác giả 1]", "[Tác giả 2]", "[Tác giả 3]", "[Tác giả 4]", "[Tác giả 5]"], year: 2023,
    abstract: "[Abstract mẫu của W1. Nội dung thật đến từ OpenAlex.]", venue_name: "[Tên tạp chí mẫu]",
    venue_type: "journal", publisher: "[Nhà xuất bản mẫu]", is_oa: true, cited_by_count: 12, has_fulltext: true,
  });
  const w2 = paper("W2", {
    authors: ["[Tác giả 1]"], year: 2021, abstract: "[Abstract mẫu của W2.]", venue_name: "[Tên tạp chí mẫu]",
    venue_type: "journal", work_type: "article", cited_by_count: 30,
  });
  const w3 = paper("W3", { authors: [], year: 2024, abstract: "[Abstract mẫu của W3.]", work_type: "conference-paper" });
  const w4 = paper("W4", { authors: ["[Tác giả 1]", "[Tác giả 2]"], year: 2019, abstract: "[Abstract mẫu của W4.]", venue_type: "repository", work_type: "preprint" });
  const w5 = paper("W5", { authors: ["[Tác giả 1]"], year: 2022 });
  const selected = [
    { metadata: w1, label: "Relevant", reason: "[Lý do sàng lọc mẫu cho W1]", confidence: "high", paper_type: "empirical",
      ranking: { sjr_quartile: "Q1", sjr_year: 2024, sjr_title: "..." } },
    { metadata: w2, label: "Possibly Relevant", reason: "[Lý do sàng lọc mẫu cho W2]", confidence: "medium", paper_type: "review", ranking: null },
    { metadata: w3, label: "Relevant", reason: "[Lý do sàng lọc mẫu cho W3]", confidence: "low", paper_type: "empirical", ranking: null },
  ];
  const screened = [
    ...selected.map((s, i) => ({ ...s, found_by_step: 1, found_via: i === 2 ? "related" : "search" })),
    { metadata: w4, label: "Not Relevant", reason: "[Lý do sàng lọc mẫu cho W4]", confidence: "high", paper_type: "other", ranking: null, found_by_step: 1, found_via: "search" },
    { metadata: w5, label: "Insufficient Information", reason: "[Lý do sàng lọc mẫu cho W5]", confidence: "low", paper_type: "other", ranking: null, found_by_step: 1, found_via: "search" },
  ];
  const angle = plan?.search_angles?.[0] || "[truy vấn mẫu]";
  return {
    run_id: RUN_ID,
    status: "completed",
    message: "Found 2/8 Relevant papers after 2 searches.",
    request: { topic: plan?.research_problem || "[bài toán mẫu]", year_from: plan?.year_from ?? null, year_to: plan?.year_to ?? null,
      num_papers: plan?.num_papers ?? 8, criteria: null, language: lang },
    selected_ids: ["W1", "W2", "W3"],
    selected,
    screened,
    label_counts: { "Relevant": 2, "Possibly Relevant": 1, "Not Relevant": 1, "Insufficient Information": 1 },
    searches_used: 2,
    queries: [angle],
    tool_history: [],
    errors: [],
    terminated_by: "model_finish",
    model: "mock-model",
    started_at: now(),
    finished_at: now(),
    groups: { // exactly the document's example
      by_type: { empirical: ["W1", "W3"], review: ["W2"] },
      by_venue_type: { journal: ["W1", "W2"], unknown: ["W3"] },
      by_quartile: { Q1: ["W1"], Unranked: ["W2", "W3"] },
    },
    cards: [
      { paper_id: "W1", source: "abstract", fallback_reason: "run_limit",
        problem: field("[Nội dung mẫu: bài toán của W1]", "[Trích dẫn mẫu từ abstract của W1]", true),
        technique: field("[Nội dung mẫu: kỹ thuật của W1]", "[Trích dẫn mẫu về kỹ thuật]", true),
        results: field("Không xác định được từ nguồn", null, false),
        compared_against: field("not_stated", null, null),
        data: field("[Nội dung mẫu: dữ liệu của W1]", "[Trích dẫn mẫu về dữ liệu]", true),
        limitations: field("not_stated", null, null) },
      { paper_id: "W2", source: "abstract", fallback_reason: "run_limit",
        problem: field("[Nội dung mẫu: bài toán của W2]", "[Trích dẫn mẫu từ abstract của W2]", true),
        technique: field("not_stated", null, null),
        results: field("[Nội dung mẫu: kết quả của W2]", "[Trích dẫn mẫu về kết quả]", true),
        compared_against: field("not_stated", null, null),
        data: field("not_stated", null, null),
        limitations: field("Không xác định được từ nguồn", null, false) },
      { paper_id: "W3", source: "abstract", fallback_reason: "credit_reserve",
        problem: field("[Nội dung mẫu: bài toán của W3]", "[Trích dẫn mẫu từ abstract của W3]", true),
        technique: field("[Nội dung mẫu: kỹ thuật của W3]", null, true),
        results: field("not_stated", null, null),
        compared_against: field("[Nội dung mẫu: phương pháp so sánh của W3]", "[Trích dẫn mẫu]", true),
        data: field("not_stated", null, null),
        limitations: field("not_stated", null, null) },
    ],
    fulltext_stats: { enabled: true, attempted: 0, fetched: 0, cached: 0, fallback: 3, reasons: { run_limit: 2, credit_reserve: 1 } },
    stages: [
      { name: "venues", status: "done", detail: {} },
      { name: "fulltext", status: "done", detail: {} },
      { name: "cards", status: "done", detail: {} },
      { name: "gaps", status: "done", detail: {} },
    ],
    llm_calls_by_role: { searcher: 5, extractor: 3, gap_analyst: 1 },
    gaps: [
      { gap_id: "G1", title: "[Tiêu đề khoảng trống mẫu G1]", description: "[Mô tả khoảng trống mẫu G1, do mô hình đề xuất từ các bài W1 và W3.]",
        based_on: ["W1", "W3"], search_queries: ["[truy vấn gợi ý mẫu 1]", "[truy vấn gợi ý mẫu 2]"], verification: null },
      { gap_id: "G2", title: "[Tiêu đề khoảng trống mẫu G2]", description: "[Mô tả khoảng trống mẫu G2, dựa trên bài W2.]",
        based_on: ["W2"], search_queries: ["[truy vấn gợi ý mẫu 3]"], verification: null },
    ],
    gaps_disclaimer: DISCLAIMER[lang] || DISCLAIMER.vi,
    gap_verifications_used: 0,
  };
}

function buildPlan(text, lang) {
  return {
    research_problem: text.slice(0, 300),
    purpose: "find_methods",
    core_concepts: ["[khái niệm mẫu 1]", "[khái niệm mẫu 2]", "[khái niệm mẫu 3]"],
    search_angles: ["[hướng tìm kiếm mẫu 1]", "[hướng tìm kiếm mẫu 2]"],
    inclusion_criteria: ["[tiêu chí chọn mẫu]"],
    exclusion_criteria: ["[tiêu chí loại mẫu]"],
    year_from: null,
    year_to: null,
    num_papers: 10,
    language: lang,
  };
}

// ---------------------------------------------------------------- job scripts: [ms offset, type, data]
function researchScript(plan, jobId) {
  const q1 = plan.search_angles?.[0] || "[truy vấn mẫu]";
  const llm = (role) => ["llm_call", { role, model: "mock-model", latency_ms: 1200, status: "ok" }];
  const s = [
    [0, "job_queued", { kind: "chat_research" }],
    [400, "job_started", {}],
    [600, "stage", { name: "research", status: "running" }],
    [900, ...llm("searcher")],
    [1200, "tool_call", { step: 1, name: "search_papers", args: { query: q1, rationale: "[Lý do mẫu: tìm kiếm ban đầu theo hướng thứ nhất của kế hoạch]" }, rationale: "[Lý do mẫu: tìm kiếm ban đầu theo hướng thứ nhất của kế hoạch]" }],
    [2300, "tool_result", { step: 1, name: "search_papers", status: "ok", error_code: null, summary: `search_papers('${q1}') -> 5 trả về, 5 mới`, latency_ms: 1873, metrics: { searches_used: 1 } }],
    [2700, ...llm("searcher")],
    [3000, "tool_call", { step: 2, name: "record_screening", args: {}, rationale: "[Lý do mẫu: sàng lọc các bài vừa tìm theo tiêu đề và abstract]" }],
    [3600, "guard", { step: 2, kind: "ABSTRACT_REQUIRED", paper_id: "W5" }],
    [3900, "tool_result", { step: 2, name: "record_screening", status: "ok", error_code: null, summary: "record_screening -> 5 bài được ghi nhận", latency_ms: 12, metrics: { searches_used: 1 } }],
    [4300, ...llm("searcher")],
    [4600, "tool_call", { step: 3, name: "find_related_papers", args: { paper_id: "W1" }, rationale: "[Lý do mẫu: mở rộng từ bài liên quan nhất]" }],
    [5500, "tool_result", { step: 3, name: "find_related_papers", status: "ok", error_code: null, summary: "find_related_papers('W1') -> 1 bài mới", latency_ms: 1410, metrics: { searches_used: 2 } }],
    [5900, ...llm("searcher")],
    [6200, "tool_call", { step: 4, name: "finish_research", args: {}, rationale: "[Lý do mẫu: đã đủ bài liên quan]" }],
    [6500, "guard", { step: 4, kind: "PREMATURE_FINISH_CONFIRM" }],
    [6900, ...llm("searcher")],
    [7200, "tool_result", { step: 4, name: "finish_research", status: "ok", error_code: null, summary: "finish_research -> dừng", latency_ms: 3, metrics: { searches_used: 2 } }],
    [7500, "stage", { name: "research", status: "done", result_status: "completed" }],
    [7700, "stage", { name: "venues", status: "running" }],
    [8200, "stage", { name: "venues", status: "done" }],
    [8400, "stage", { name: "fulltext", status: "running" }],
    [8900, "stage", { name: "fulltext", status: "done" }],
    [9100, "stage", { name: "cards", status: "running" }],
    [9500, ...llm("extractor")],
    [9900, ...llm("extractor")],
    [10300, ...llm("extractor")],
    [10600, "stage", { name: "cards", status: "done" }],
    [10800, "stage", { name: "gaps", status: "running" }],
    [11400, ...llm("gap_analyst")],
    [11800, "stage", { name: "gaps", status: "done" }],
    [12000, "job_finished", { status: "done", result_run_id: RUN_ID }],
  ];
  return { script: s, final: { job_id: jobId, kind: "chat_research", status: "done", stage: "gaps", result_run_id: RUN_ID, error: null } };
}

function verification(gap) {
  const evidence = [{ paper_id: "W9", title: "[Bài bằng chứng mẫu]", year: 2023, doi: null,
    source_url: "https://example.org/mock/W9", judgement: "yes", reason: "[Lý do đánh giá mẫu]" }];
  if (gap.gap_id === "G2") {
    return { verdict: "not_found_in_openalex", queries: gap.search_queries, checked: 14, counts: { yes: 0, partly: 0, no: 14 }, evidence: [], verified_at: now() };
  }
  return { verdict: "partially_studied", queries: gap.search_queries, checked: 14, counts: { yes: 1, partly: 2, no: 11 }, evidence, verified_at: now() };
}

function verifyScript(gap, jobId) {
  const v = verification(gap);
  return {
    script: [
      [0, "job_queued", { kind: "gap_verify" }],
      [300, "job_started", {}],
      [500, "stage", { name: "gap_verify", status: "running", gap_id: gap.gap_id }],
      [1500, "llm_call", { role: "gap_verifier", model: "mock-model", latency_ms: 900, status: "ok" }],
      [2600, "llm_call", { role: "gap_verifier", model: "mock-model", latency_ms: 1100, status: "ok" }],
      [3200, "gap_verified", { gap_id: gap.gap_id, ...v }],
      [3300, "stage", { name: "gap_verify", status: "done", gap_id: gap.gap_id, verdict: v.verdict }],
      [3400, "job_finished", { status: "done", result_run_id: RUN_ID }],
    ],
    final: { job_id: jobId, kind: "gap_verify", status: "done", stage: "gap_verify", result_run_id: RUN_ID, error: null },
    apply: { gap_id: gap.gap_id, verification: v },
  };
}

function startJob(spec) {
  const jobId = hex12();
  const built = spec(jobId);
  db.jobs[jobId] = { ...built, startedAt: Date.now() };
  saveDb();
  return jobId;
}

/** Applies a finished job's side effects (run saved, gap verification written) once. */
function settle(jobId) {
  const job = db.jobs[jobId];
  if (!job || job.settled) return;
  const total = job.script[job.script.length - 1][0];
  if (Date.now() - job.startedAt < total) return;
  job.settled = true;
  if (job.apply && db.run) {
    const gap = db.run.gaps.find((g) => g.gap_id === job.apply.gap_id);
    if (gap) gap.verification = job.apply.verification;
  }
  for (const s of Object.values(db.sessions)) {
    if (s.job_id === jobId && s.state === "running") {
      s.state = "done"; s.run_id = RUN_ID;
      s.messages.push({ role: "assistant", kind: "result_summary", created_at: now(),
        content: { run_id: RUN_ID, status: db.run.status, message: db.run.message, label_counts: db.run.label_counts, selected: db.run.selected_ids.length } });
    }
  }
  saveDb();
}

function eventsOf(jobId, after) {
  const job = db.jobs[jobId];
  const elapsed = Date.now() - job.startedAt;
  return job.script
    .map(([at, type, data], index) => ({ at, index, type, data, ts: new Date(job.startedAt + at).toISOString() }))
    .filter((e) => e.index >= after && e.at <= elapsed)
    .map(({ at, ...e }) => e);
}

/** SSE stand-in: replays past events at once, then emits the rest on timers. */
export function streamJob(jobId, { onEvent, onEnd, onError }, after = 0) {
  const job = db.jobs[jobId];
  if (!job) {
    setTimeout(() => onError(new ApiError({ status: 404, code: "JOB_NOT_FOUND" })), 300);
    return { stop() {} };
  }
  const timers = [];
  const elapsed = Date.now() - job.startedAt;
  job.script.forEach(([at, type, data], index) => {
    if (index < after) return;
    const evt = { index, type, data, ts: new Date(job.startedAt + at).toISOString() };
    timers.push(setTimeout(() => onEvent(evt), Math.max(0, at - elapsed)));
  });
  const total = job.script[job.script.length - 1][0];
  timers.push(setTimeout(() => { settle(jobId); onEnd(job.final); }, Math.max(0, total - elapsed) + 150));
  return { stop() { timers.forEach(clearTimeout); } };
}

// ---------------------------------------------------------------- request router
export async function handle(method, path, body) {
  const url = new URL(path, "http://mock");
  const p = url.pathname;
  const isChat = /\/messages$|\/chat$/.test(p);
  await delay(p === "/health" ? (healthCalls++ === 0 ? 3500 : 300) : isChat ? 1400 : 350);

  if (method === "GET" && p === "/health") {
    return { status: "ok", model: "mock-model", gemini_key_configured: true, openalex_key_configured: true,
      features: { fulltext_enabled: true, rankings_loaded: true, models_by_role: {}, max_gap_verifications: 3, max_paper_questions: 5 } };
  }
  if (method === "GET" && p === "/api/usage") {
    return {
      openalex_credits: { day_utc: "2026-12-06", resets_at: "2026-12-07T00:00:00+00:00", daily_credits: 10000, reserve_credits: 4000,
        spent: 330, remaining: 9670, available_for_fulltext: 5670,
        by_kind: { search: { requests: 3, credits: 30 }, content: { requests: 3, credits: 300 } },
        costs: { singleton: 0, list: 1, search: 10, content: 100 }, scope: "this server process only" },
      fulltext: { enabled: false, downloads_today: 0, daily_limit: 50, max_per_run: 5 },
    };
  }
  if (method === "POST" && p === "/api/chat/sessions") {
    db.sessions[SESSION_ID] = { session_id: SESSION_ID, state: "clarifying", messages: [], pending_plan: null, plan_version: 0,
      clarify: 0, job_id: null, run_id: null, created_at: now(), mismatch: false };
    saveDb();
    return { session_id: SESSION_ID };
  }

  let m = /^\/api\/chat\/sessions\/([0-9a-f]{12})(\/messages|\/confirm)?$/.exec(p);
  if (m) {
    const s = db.sessions[m[1]];
    if (!s) throw new ApiError({ status: 404, code: "SESSION_NOT_FOUND" });
    if (method === "GET" && !m[2]) {
      if (s.job_id) settle(s.job_id);
      return { session_id: s.session_id, state: s.state, messages: s.messages, pending_plan: s.pending_plan,
        plan_version: s.plan_version || null, job_id: s.job_id, run_id: s.run_id, created_at: s.created_at };
    }
    if (method === "POST" && m[2] === "/messages") {
      const text = String(body?.text || "").trim();
      if (!text || text.length > 2000) throw new ApiError({ status: 422, code: "INVALID_REQUEST" });
      if (body?.mode === "chat") { // free chat: never touches the plan or the session state
        s.messages.push({ role: "user", kind: "chat", content: text, created_at: now() });
        const reply = getLang() === "en"
          ? `(Demo) This is a sample chat answer to: "${text.slice(0, 80)}". The real server answers with Gemini.`
          : `(Demo) Đây là câu trả lời mẫu cho: "${text.slice(0, 80)}". Máy chủ thật sẽ trả lời bằng Gemini.`;
        const msg = { role: "assistant", kind: "chat_reply", content: reply, created_at: now() };
        s.messages.push(msg);
        saveDb();
        return { assistant_message: msg, state: s.state, pending_plan: s.pending_plan, plan_version: s.plan_version || null };
      }
      if (s.state === "running") throw new ApiError({ status: 409, code: "SESSION_BUSY" });
      const magic = /\/(ratelimit|quota|llm|expired|network|timeout|mismatch)\b/.exec(text);
      if (magic && magic[1] === "mismatch") s.mismatch = true;
      else if (magic) throw fault(magic[1]);
      s.messages.push({ role: "user", kind: "text", content: text, created_at: now() });
      let msg;
      if (s.clarify === 0 && !body?.skip_clarify && !s.pending_plan) {
        s.clarify += 1;
        msg = { role: "assistant", kind: "question", content: "Bạn quan tâm cấp học nào?", created_at: now() };
      } else {
        const firstUser = s.messages.find((x) => x.role === "user" && x.kind !== "chat")?.content || text;
        s.pending_plan = buildPlan(firstUser, getLang());
        s.plan_version = Math.max(2, s.plan_version + 1); // the document's confirm example uses plan_version 2
        msg = { role: "assistant", kind: "plan", content: s.pending_plan, created_at: now() };
      }
      s.state = s.pending_plan ? "plan_proposed" : "clarifying";
      s.messages.push(msg);
      saveDb();
      return { assistant_message: msg, state: s.state, pending_plan: s.pending_plan, plan_version: s.plan_version || null };
    }
    if (method === "POST" && m[2] === "/confirm") {
      if (s.state !== "plan_proposed" || !s.pending_plan) throw new ApiError({ status: 409, code: "NO_PENDING_PLAN" });
      if (s.mismatch) { // simulate a plan that changed on the server
        s.mismatch = false;
        s.plan_version += 1;
        s.pending_plan = { ...s.pending_plan, num_papers: 8 };
        s.messages.push({ role: "assistant", kind: "plan", content: s.pending_plan, created_at: now() });
        saveDb();
        throw new ApiError({ status: 409, code: "PLAN_VERSION_MISMATCH", planVersion: s.plan_version });
      }
      if (body?.plan_version !== s.plan_version) throw new ApiError({ status: 409, code: "PLAN_VERSION_MISMATCH", planVersion: s.plan_version });
      const plan = { ...s.pending_plan, ...(body?.plan_overrides || {}) };
      if (!(plan.num_papers >= 1 && plan.num_papers <= 30)) {
        throw new ApiError({ status: 422, code: "PLAN_INVALID", errors: [{ field: "num_papers", message: "Input should be less than or equal to 30" }] });
      }
      db.run = buildRun(plan);
      const jobId = startJob((id) => researchScript(plan, id));
      Object.assign(s, { pending_plan: plan, state: "running", job_id: jobId });
      s.messages.push({ role: "assistant", kind: "status", content: { job_id: jobId, message: "research_started" }, created_at: now() });
      saveDb();
      return { job_id: jobId, status: "queued", result_run_id: null };
    }
  }

  m = /^\/api\/jobs\/([0-9a-f]{12})$/.exec(p);
  if (m && method === "GET") {
    const job = db.jobs[m[1]];
    if (!job) throw new ApiError({ status: 404, code: "JOB_NOT_FOUND" });
    const after = Number(url.searchParams.get("after") || 0);
    const events = eventsOf(m[1], after);
    settle(m[1]);
    const done = job.settled;
    return { ...job.final, status: done ? "done" : "running", result_run_id: done ? RUN_ID : null,
      events, next_event_index: events.length ? events[events.length - 1].index + 1 : after };
  }

  m = /^\/api\/runs\/([0-9a-f]{12})$/.exec(p);
  if (m && method === "GET") {
    if (!db.run || m[1] !== RUN_ID) throw new ApiError({ status: 404, code: "RUN_NOT_FOUND" });
    for (const id of Object.keys(db.jobs)) settle(id);
    return JSON.parse(JSON.stringify(db.run));
  }

  m = /^\/api\/runs\/([0-9a-f]{12})\/gaps\/(G[1-3])\/verify$/.exec(p);
  if (m && method === "POST") {
    if (!db.run || m[1] !== RUN_ID) throw new ApiError({ status: 404, code: "RUN_NOT_FOUND" });
    const gap = db.run.gaps.find((g) => g.gap_id === m[2]);
    if (!gap) throw new ApiError({ status: 404, code: "GAP_NOT_FOUND" });
    if (gap.verification) {
      const jobId = startJob((id) => ({ script: [[0, "job_finished", { status: "done", result_run_id: RUN_ID }]], final: { job_id: id, kind: "gap_verify", status: "done", stage: "cache", result_run_id: RUN_ID, error: null } }));
      return { job_id: jobId, status: "done", result_run_id: RUN_ID, verification: gap.verification };
    }
    if (db.run.gap_verifications_used >= 3) throw new ApiError({ status: 429, code: "GAP_VERIFY_LIMIT", limit: 3 });
    db.run.gap_verifications_used += 1;
    const jobId = startJob((id) => verifyScript(gap, id));
    saveDb();
    return { job_id: jobId, status: "queued", result_run_id: null };
  }

  m = /^\/api\/runs\/([0-9a-f]{12})\/papers\/([^/]+)\/chat$/.exec(p);
  if (m && method === "POST") {
    if (!db.run || m[1] !== RUN_ID) throw new ApiError({ status: 404, code: "RUN_NOT_FOUND" });
    const paperId = decodeURIComponent(m[2]);
    const all = [...db.run.selected, ...db.run.screened].map((e) => e.metadata);
    const focus = all.find((x) => x.paper_id === paperId);
    if (!focus) throw new ApiError({ status: 404, code: "PAPER_NOT_IN_RUN" });
    const asked = (db.chats[paperId] || 0) + 1;
    if (asked > 5) throw new ApiError({ status: 429, code: "PAPER_QUESTION_LIMIT", limit: 5 });
    const runAsked = Object.values(db.chats).reduce((a, b) => a + b, 0) + 1;
    db.chats[paperId] = asked;
    saveDb();
    const question = String(body?.question || "");
    const ref = (x) => ({ paper_id: x.paper_id, title: x.title, year: x.year, doi: x.doi, source_url: x.source_url, in_run: true });
    const refs = [ref(focus)];
    if (/so sánh|compare/i.test(question)) {
      const other = all.find((x) => x.paper_id !== paperId);
      if (other) refs.push(ref(other));
    }
    return {
      answer: `**[Câu trả lời mẫu]**\n\nĐây là câu trả lời giả lập cho câu hỏi: _${question.replace(/[_*`]/g, "")}_\n\n- Ở chế độ thật, máy chủ đọc nội dung bài và trả lời bằng Markdown.\n- Các nguồn bên dưới đã được code kiểm tra.`,
      source_refs: refs, steps: 2, openalex_calls: 0, tools_used: refs.length > 1 ? ["get_paper_text", "compare_with"] : ["get_paper_text"],
      questions_left_paper: Math.max(0, 5 - asked), questions_left_run: Math.max(0, 20 - runAsked),
    };
  }

  throw new ApiError({ status: 404, code: "" });
}
