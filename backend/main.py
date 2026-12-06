"""FastAPI app. Run from the repo root:  uvicorn backend.main:app --reload"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Literal, Optional

from fastapi import Depends, FastAPI, Path as PathParam, Query, Request
from pydantic import BaseModel, Field, ValidationError, field_validator
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from backend.agent.assistant_chat import CHAT_KINDS, REPLY_KIND, USER_KIND, AssistantChat
from backend.agent.budget import QuotaExhausted, shared_budget
from backend.agent.llm import GeminiClient, LLMError
from backend.agent.gaps import verify_gap
from backend.agent.paper_chat import MAX_HISTORY, ChatContext, PaperChat
from backend.agent.pipeline import enrich_result, load_texts
from backend.agent.planner import Planner, ResearchPlan, plan_to_request
from backend.agent.roles import RoleLLM
from backend.agent.run_logger import RunLogger
from backend.agent.research_agent import run_research
from backend.agent.schemas import ResearchRequest, ResearchResult
from backend.config import ConfigError, Settings, load_settings
from backend.jobs import FINAL, Job, JobContext, JobManager, RateLimiter, ResultCache, cache_key
from backend.sessions import Session, SessionStore
from backend.tools.export import export_csv
from backend.tools.rankings import load_rankings
from backend.tools.search import OpenAlexClient, SearchBackend

logger = logging.getLogger(__name__)

RUN_ID_PATTERN = r"^[a-f0-9]{12}$"
GAP_ID_PATTERN = r"^G[1-9]$"
PAPER_ID_PATTERN = r"^W\d{1,12}$"
MAX_PAPER_QUESTIONS_PER_RUN = 20
MAX_PAPER_CHAT_KEYS = 5000
_RUN_ID_RE = re.compile(RUN_ID_PATTERN)
QUEUE_TIMEOUT_SECONDS = 90.0
SSE_HEARTBEAT_SECONDS = 15.0

ResearchFn = Callable[..., ResearchResult]


# --- dependencies (overridable in tests via app.dependency_overrides) ----------------------------
def get_settings(request: Request) -> Settings:
    """Settings attached to the app at creation time."""
    return request.app.state.settings


def get_research_fn() -> ResearchFn:
    """The function that runs one research request. Tests override this with a fake."""
    return run_research


LLMFactory = Callable[[str, Settings], Any]


def role_models(role: str, settings: Settings) -> List[str]:
    """Model chain for a role: its own model (EXTRACT_MODEL / GAP_MODEL) first, then GEMINI_MODEL and the
    fallbacks. A role switches model only between conversations, never inside one."""
    own = {"extractor": settings.extract_model, "gap_analyst": settings.gap_model}.get(role)
    chain: List[str] = []
    for model in (own, settings.gemini_model, *settings.gemini_fallback_models):
        if model and model not in chain:
            chain.append(model)
    return chain


def default_llm_factory(role: str, settings: Settings) -> Any:
    """A Gemini client for one role (role model, main model, fallbacks). Each role gets its own conversation."""
    settings.require_ready()
    chain = role_models(role, settings)
    return GeminiClient(
        settings.gemini_key() or "", chain[0], temperature=settings.gemini_temperature,
        min_interval_seconds=settings.gemini_min_interval_seconds, secrets=settings.secret_values(),
        fallback_models=tuple(chain[1:]),
    )


def get_llm_factory() -> LLMFactory:
    """Builds the LLM client for a role. Tests override this with fakes."""
    return default_llm_factory


PipelineFn = Callable[..., ResearchResult]
SearchFactory = Callable[[Settings], SearchBackend]


def default_search_factory(settings: Settings) -> SearchBackend:
    settings.require_ready()
    return OpenAlexClient(settings.openalex_key() or "")


def get_search_factory() -> SearchFactory:
    """OpenAlex client for gap verification and paper chat. Tests override this with FakeOpenAlex."""
    return default_search_factory


def get_pipeline_fn() -> PipelineFn:
    """Post-research stages (venues, full text, cards) for job/chat runs. Tests override this."""
    return enrich_result


class MessageBody(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    skip_clarify: bool = False  # user explicitly wants a plan now (no clarifying question on the first turn)
    mode: Literal["plan", "chat"] = "plan"  # plan: the planner; chat: free chat that never touches the plan

    @field_validator("text", mode="before")
    @classmethod
    def _strip(cls, v: Any) -> Any:
        return v.strip() if isinstance(v, str) else v


class PaperQuestionBody(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    session_id: Optional[str] = Field(default=None, pattern=RUN_ID_PATTERN)  # chat session, if any

    @field_validator("question", mode="before")
    @classmethod
    def _strip(cls, v: Any) -> Any:
        return v.strip() if isinstance(v, str) else v


class ConfirmBody(BaseModel):
    plan_version: int
    plan_overrides: Optional[Dict[str, Any]] = None


def _run_dir(settings: Settings, run_id: str) -> Path:
    if not _RUN_ID_RE.match(run_id):  # defence in depth; the route already enforces the pattern
        raise ValueError("invalid run id")
    return settings.runs_dir / run_id


def _error(status: int, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": message, **extra})


def quota_response(exc: QuotaExhausted) -> JSONResponse:
    return _error(429, "The daily model quota is used up. Please try again after the reset time.",
                  code="QUOTA_EXHAUSTED", model=exc.model, reset_at=exc.reset_at.isoformat())


def client_ip(request: Request) -> str:
    """First hop of X-Forwarded-For (Render's proxy), else the socket peer."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded.strip():
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def rate_limited(limiter: RateLimiter, request: Request) -> Optional[JSONResponse]:
    retry_after = limiter.hit(client_ip(request))
    if retry_after is None:
        return None
    return JSONResponse(status_code=429, headers={"Retry-After": str(retry_after)},
                        content={"detail": "Too many requests from this client. Please wait and try again.",
                                 "code": "RATE_LIMITED", "retry_after_s": retry_after})


def persist_result(settings: Settings, result: ResearchResult) -> None:
    """Best-effort: runs/{run_id}/result.json and results.csv (ephemeral disk on Render)."""
    try:
        run_dir = _run_dir(settings, result.run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "result.json").write_text(
            json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        export_csv(result, run_dir / "results.csv")
    except (OSError, ValueError):
        logger.exception("Could not persist run %s", result.run_id)


def load_result(settings: Settings, run_id: str) -> Optional[ResearchResult]:
    """The saved result of a run, or None if missing/unreadable."""
    try:
        path = _run_dir(settings, run_id) / "result.json"
        return ResearchResult.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def run_exists(settings: Settings, run_id: str) -> bool:
    return bool(_RUN_ID_RE.match(run_id)) and (settings.runs_dir / run_id / "result.json").is_file()


def start_research_job(
    app: FastAPI, request_model: ResearchRequest, run_fn: ResearchFn, settings: Settings,
    cache_payload: Dict[str, Any], kind: str = "research", after_run: Optional[Callable[[ResearchResult, JobContext], None]] = None,
    pipeline_fn: Optional[PipelineFn] = None, llm_factory: Optional[LLMFactory] = None,
) -> Job:
    """Start (or reuse from cache) a background research job; then run the post-research pipeline."""
    state = app.state
    key = cache_key(cache_payload, settings.gemini_model or "")
    cached = state.cache.get(key)
    if cached and run_exists(settings, cached):
        return state.jobs.completed(cached, kind=kind, cache_key=key[:12])

    def body(ctx: JobContext) -> Optional[str]:
        ctx.stage("research", "running")
        role_counts: Dict[str, int] = {}
        try:
            result = run_fn(request_model, settings=settings, on_event=ctx.on_run_event, budget=state.budget,
                            role_counts=role_counts)
        except ConfigError as exc:
            exc.public_message = f"Server configuration incomplete: {exc}"  # type: ignore[attr-defined]
            ctx.stage("research", "error", error="config")
            raise
        ctx.stage("research", "done", result_status=result.status)
        if pipeline_fn is not None and llm_factory is not None:
            try:
                result = pipeline_fn(result, settings=settings, llm_factory=llm_factory, budget=state.budget,
                                     stage=ctx.stage, on_event=ctx.on_run_event,
                                     role_counts={**result.llm_calls_by_role, **role_counts})
            except Exception:  # the pipeline degrades, it never fails the job
                logger.exception("Post-research pipeline failed for run %s", result.run_id)
                ctx.stage("pipeline", "error")
        if after_run is not None:
            after_run(result, ctx)
        persist_result(settings, result)
        if result.status != "error":
            state.cache.put(key, result.run_id)
        return result.run_id

    return state.jobs.submit(body, kind=kind)


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    """Application factory (tests pass their own Settings)."""
    settings = settings or load_settings(strict=False)
    app = FastAPI(title="PaperScout AI", version="1.1.0")
    app.state.settings = settings
    app.state.semaphore = threading.BoundedSemaphore(settings.max_concurrent_runs)
    app.state.queue_timeout = QUEUE_TIMEOUT_SECONDS
    app.state.sse_heartbeat_s = SSE_HEARTBEAT_SECONDS
    app.state.budget = shared_budget(settings.llm_daily_limits)
    app.state.jobs = JobManager(workers=settings.max_concurrent_runs, semaphore=app.state.semaphore)
    app.state.research_limiter = RateLimiter(settings.rate_limit_research_per_hour)
    app.state.message_limiter = RateLimiter(settings.rate_limit_messages_per_hour)
    app.state.cache = ResultCache(settings.cache_ttl_hours)
    app.state.sessions = SessionStore(settings.session_ttl_minutes, persist_dir=settings.runs_dir / "sessions")
    app.state.result_lock = threading.Lock()  # read-modify-write of saved results (gap verification)
    app.state.gap_jobs = {}  # (run_id, gap_id) -> job_id of a verification in progress
    app.state.paper_chats = {}  # (who, run_id, paper_id) -> [{"question", "answer"}] (in memory only)
    app.state.paper_questions_by_run = {}  # run_id -> questions accepted (in memory only)
    app.state.paper_question_counts = {}  # (who, run_id, paper_id) -> questions accepted
    app.state.paper_chat_lock = threading.Lock()

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Content-Disposition"],
    )

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        problems: List[Dict[str, str]] = []
        for err in exc.errors():
            field = ".".join(str(p) for p in err.get("loc", ()) if p != "body")
            message = str(err.get("msg", "invalid value")).removeprefix("Value error, ")
            problems.append({"field": field, "message": message})
        summary = "; ".join(f"{p['field']}: {p['message']}" if p["field"] else p["message"] for p in problems)
        return JSONResponse(status_code=422, content={"detail": f"Invalid request: {summary}", "errors": problems})

    @app.exception_handler(QuotaExhausted)
    async def _quota(request: Request, exc: QuotaExhausted) -> JSONResponse:
        return quota_response(exc)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error")
        return _error(500, "Internal server error.")

    @app.get("/health")
    def health(current: Settings = Depends(get_settings)) -> Dict[str, Any]:
        roles = ("planner", "searcher", "extractor", "gap_analyst", "gap_verifier", "paper_chat")
        return {
            "status": "ok",
            "model": current.gemini_model,
            "gemini_key_configured": bool(current.gemini_key()),
            "openalex_key_configured": bool(current.openalex_key()),
            "features": {  # added for the chat pipeline; the keys above are unchanged
                "fulltext_enabled": current.fulltext_enabled,
                "rankings_loaded": load_rankings(current.scimago_path).loaded,
                "models_by_role": {role: (role_models(role, current) or [None])[0] for role in roles},
                "max_gap_verifications": current.max_gap_verifications,
                "max_paper_questions": current.max_paper_questions,
            },
        }

    @app.post("/api/research", response_model=ResearchResult)
    def research(
        body: ResearchRequest,
        request: Request,
        current: Settings = Depends(get_settings),
        run_fn: ResearchFn = Depends(get_research_fn),
    ):
        semaphore: threading.BoundedSemaphore = request.app.state.semaphore
        if not semaphore.acquire(timeout=request.app.state.queue_timeout):
            return _error(429, "The server is busy with another research run. Please try again shortly.")
        try:
            result = run_fn(body, settings=current)
        except ConfigError as exc:
            return _error(503, f"Server configuration incomplete: {exc}")
        except QuotaExhausted as exc:
            return quota_response(exc)
        except Exception:
            logger.exception("Research run failed unexpectedly")
            return _error(500, "Internal server error while running the research.")
        finally:
            semaphore.release()
        persist_result(current, result)
        return result

    # --- background jobs ---------------------------------------------------------------------------
    @app.post("/api/jobs/research")
    def research_job(
        body: ResearchRequest,
        request: Request,
        current: Settings = Depends(get_settings),
        run_fn: ResearchFn = Depends(get_research_fn),
        pipeline_fn: PipelineFn = Depends(get_pipeline_fn),
        llm_factory: LLMFactory = Depends(get_llm_factory),
    ):
        """Async variant of POST /api/research: returns a job id at once (poll or stream its events).
        Also runs the post-research pipeline (venues, full text, paper cards)."""
        limited = rate_limited(request.app.state.research_limiter, request)
        if limited is not None:
            return limited
        job = start_research_job(request.app, body, run_fn, current, {"request": body.model_dump(mode="json")},
                                 pipeline_fn=pipeline_fn, llm_factory=llm_factory)
        return {"job_id": job.job_id, "status": job.status, "result_run_id": job.result_run_id}

    @app.get("/api/jobs/{job_id}")
    def get_job(request: Request, job_id: str = PathParam(..., pattern=RUN_ID_PATTERN), after: int = Query(0, ge=0)):
        jobs: JobManager = request.app.state.jobs
        job = jobs.get(job_id)
        if job is None:
            return _error(404, "Job not found (it may have been lost when the server restarted).", code="JOB_NOT_FOUND")
        events, next_index = jobs.events_after(job_id, after)
        return {**job.public(), "events": events, "next_event_index": next_index}

    @app.get("/api/jobs/{job_id}/events")
    def job_events(request: Request, job_id: str = PathParam(..., pattern=RUN_ID_PATTERN), after: int = Query(0, ge=0)):
        """Server-Sent Events: replays past events, streams new ones, heartbeats, ends with event `end`."""
        jobs: JobManager = request.app.state.jobs
        if jobs.get(job_id) is None:
            return _error(404, "Job not found (it may have been lost when the server restarted).", code="JOB_NOT_FOUND")
        heartbeat = float(request.app.state.sse_heartbeat_s)

        def stream() -> Iterator[str]:
            index, last_sent = after, time.monotonic()
            yield ": connected\n\n"
            while True:
                events, index = jobs.events_after(job_id, index)
                for event in events:
                    yield f"id: {event['index']}\nevent: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                    last_sent = time.monotonic()
                job = jobs.get(job_id)
                if job is None or (job.status in FINAL and not events):
                    final = job.public() if job else {"job_id": job_id, "status": "unknown"}
                    yield f"event: end\ndata: {json.dumps(final, ensure_ascii=False)}\n\n"
                    return
                if not events and not jobs.wait(job_id, index, timeout=heartbeat):
                    if time.monotonic() - last_sent >= heartbeat:
                        yield ": heartbeat\n\n"
                        last_sent = time.monotonic()

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})

    # --- chat sessions (planner) --------------------------------------------------------------------
    def _session_or_404(request: Request, session_id: str):
        session = request.app.state.sessions.get(session_id)
        if session is None:
            return None, _error(404, "Chat session not found or expired.", code="SESSION_NOT_FOUND")
        _reconcile(request.app, session)
        return session, None

    def _reconcile(app_: FastAPI, session: Session) -> None:
        """Bring a running session up to date with its job (covers cache hits and job errors)."""
        if session.state != "running" or not session.job_id:
            return
        job = app_.state.jobs.get(session.job_id)
        if job is None:
            session.state = "error"
            session.add("assistant", "status", "The research job was lost (the server restarted). Please confirm the plan again.")
        elif job.status == "done":
            _finish_session(app_, session, job.result_run_id)
        elif job.status == "error":
            session.state = "error"
            session.add("assistant", "status", job.error or "The research job failed.")
        app_.state.sessions.save(session)

    def _finish_session(app_: FastAPI, session: Session, run_id: Optional[str]) -> None:
        if session.state == "done" and session.run_id == run_id:
            return
        session.state, session.run_id = "done", run_id
        summary: Dict[str, Any] = {"run_id": run_id}
        path = app_.state.settings.runs_dir / (run_id or "-") / "result.json"
        if run_id and path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8"))
            summary.update(status=saved.get("status"), message=saved.get("message"),
                           label_counts=saved.get("label_counts"), selected=len(saved.get("selected_ids") or []))
        session.add("assistant", "result_summary", summary)

    @app.post("/api/chat/sessions")
    def create_session(request: Request) -> Dict[str, Any]:
        return {"session_id": request.app.state.sessions.create().session_id}

    @app.get("/api/chat/sessions/{session_id}")
    def get_session(request: Request, session_id: str = PathParam(..., pattern=RUN_ID_PATTERN)):
        session, missing = _session_or_404(request, session_id)
        return missing or session.public()

    @app.post("/api/chat/sessions/{session_id}/messages")
    def post_message(
        body: MessageBody,
        request: Request,
        session_id: str = PathParam(..., pattern=RUN_ID_PATTERN),
        current: Settings = Depends(get_settings),
        llm_factory: LLMFactory = Depends(get_llm_factory),
    ):
        store: SessionStore = request.app.state.sessions
        with store.lock():
            session, missing = _session_or_404(request, session_id)
            if missing:
                return missing
            if session.state == "running" and body.mode == "plan":
                return _error(409, "Research is running for this session; wait for it to finish.", code="SESSION_BUSY")
            limited = rate_limited(request.app.state.message_limiter, request)
            if limited is not None:
                return limited
            history = list(session.messages)
            current_plan, clarify_turns = session.pending_plan, session.clarify_turns
            run_id = session.run_id
        log = RunLogger(f"chat_{session_id}", current.log_dir, current.secret_values())
        if body.mode == "chat":
            return _chat_turn(request, session, body.text, history, current_plan, run_id, current, llm_factory, log)
        history = [m for m in history if m.get("kind") not in CHAT_KINDS]  # the planner never sees free chat
        try:
            llm = RoleLLM(llm_factory("planner", current), "planner", request.app.state.budget, log.log)
        except ConfigError as exc:
            return _error(503, f"Server configuration incomplete: {exc}", code="CONFIG_INCOMPLETE")
        try:
            first_turn = not any(m.get("role") == "assistant" for m in history)
            reply = Planner(llm, current.max_clarify_turns).reply(
                history, body.text, current_plan, clarify_turns, first_turn=first_turn, skip_clarify=body.skip_clarify)
        except QuotaExhausted as exc:
            return quota_response(exc)
        except LLMError as exc:
            log.log("planner_error", None, code=exc.code)
            return _error(503, "The language model is unavailable right now. Please try again shortly.", code="LLM_UNAVAILABLE")
        finally:
            llm.detach()
        with store.lock():
            session.add("user", "text", body.text)
            if reply.kind == "plan":
                session.pending_plan, session.plan_version = reply.content, session.plan_version + 1
                session.state = "plan_proposed"
                message = session.add("assistant", "plan", reply.content)
            elif reply.kind == "question":
                session.clarify_turns += 1
                session.state = "plan_proposed" if session.pending_plan else "clarifying"
                message = session.add("assistant", "question", reply.content)
            else:
                session.state = "plan_proposed" if session.pending_plan else "clarifying"
                message = session.add("assistant", "text", reply.content)
            log.log("planner_reply", None, kind=reply.kind, error_code=reply.error_code, plan_version=session.plan_version)
            store.touch(session)
            return {"assistant_message": message, "state": session.state, "pending_plan": session.pending_plan,
                    "plan_version": session.plan_version or None}

    def _chat_turn(request: Request, session: Session, text: str, history: List[Dict[str, Any]],
                   current_plan: Optional[Dict[str, Any]], run_id: Optional[str], current: Settings,
                   llm_factory: LLMFactory, log: RunLogger):
        """Chat mode: one free answer (role "assistant"). Session state, plan and clarify count stay as they are."""
        papers: List[Dict[str, Any]] = []
        result = load_result(current, run_id) if run_id else None
        if result is not None:
            papers = [{"title": s.metadata.title, "year": s.metadata.year} for s in result.selected]
        try:
            llm = RoleLLM(llm_factory("assistant", current), "assistant", request.app.state.budget, log.log)
        except ConfigError as exc:
            return _error(503, f"Server configuration incomplete: {exc}", code="CONFIG_INCOMPLETE")
        try:
            answer = AssistantChat(llm, log.log).reply(history, text, papers=papers, plan=current_plan)
        except QuotaExhausted as exc:
            return quota_response(exc)
        except LLMError as exc:
            log.log("assistant_error", None, code=exc.code)
            return _error(503, "The language model is unavailable right now. Please try again shortly.", code="LLM_UNAVAILABLE")
        finally:
            llm.detach()
        store: SessionStore = request.app.state.sessions
        with store.lock():
            session.add("user", USER_KIND, text)
            message = session.add("assistant", REPLY_KIND, answer)
            log.log("assistant_reply", None, chars=len(answer))
            store.touch(session)
            return {"assistant_message": message, "state": session.state, "pending_plan": session.pending_plan,
                    "plan_version": session.plan_version or None}

    @app.post("/api/chat/sessions/{session_id}/confirm")
    def confirm_plan(
        body: ConfirmBody,
        request: Request,
        session_id: str = PathParam(..., pattern=RUN_ID_PATTERN),
        current: Settings = Depends(get_settings),
        run_fn: ResearchFn = Depends(get_research_fn),
        pipeline_fn: PipelineFn = Depends(get_pipeline_fn),
        llm_factory: LLMFactory = Depends(get_llm_factory),
    ):
        store: SessionStore = request.app.state.sessions
        with store.lock():
            session, missing = _session_or_404(request, session_id)
            if missing:
                return missing
            if session.state != "plan_proposed" or not session.pending_plan:
                return _error(409, "There is no plan waiting for confirmation.", code="NO_PENDING_PLAN")
            if body.plan_version != session.plan_version:
                return _error(409, "This plan version is out of date; review the latest plan.",
                              code="PLAN_VERSION_MISMATCH", plan_version=session.plan_version)
            try:
                plan = ResearchPlan.model_validate({**session.pending_plan, **(body.plan_overrides or {})})
            except ValidationError as exc:
                return _error(422, "The edited plan is invalid.", code="PLAN_INVALID",
                              errors=[{"field": ".".join(map(str, e["loc"])), "message": e["msg"]} for e in exc.errors()])
            limited = rate_limited(request.app.state.research_limiter, request)
            if limited is not None:
                return limited
            app_ = request.app

            def after_run(result: ResearchResult, ctx: JobContext) -> None:
                with store.lock():
                    persist_result(current, result)
                    _finish_session(app_, session, result.run_id)
                    store.save(session)

            job = start_research_job(app_, plan_to_request(plan), run_fn, current,
                                     {"plan": plan.model_dump(mode="json")}, kind="chat_research", after_run=after_run,
                                     pipeline_fn=pipeline_fn, llm_factory=llm_factory)
            session.pending_plan, session.state, session.job_id = plan.model_dump(mode="json"), "running", job.job_id
            session.add("assistant", "status", {"job_id": job.job_id, "message": "research_started"})
            _reconcile(app_, session)
            store.touch(session)
            return {"job_id": job.job_id, "status": job.status, "result_run_id": job.result_run_id}

    # --- research gaps ------------------------------------------------------------------------------
    @app.post("/api/runs/{run_id}/gaps/{gap_id}/verify")
    def verify_gap_endpoint(
        request: Request,
        run_id: str = PathParam(..., pattern=RUN_ID_PATTERN),
        gap_id: str = PathParam(..., pattern=GAP_ID_PATTERN),
        current: Settings = Depends(get_settings),
        llm_factory: LLMFactory = Depends(get_llm_factory),
        search_factory: SearchFactory = Depends(get_search_factory),
    ):
        """Check one proposed gap against OpenAlex in the background. Returns a job (poll or stream it)."""
        app_ = request.app
        jobs: JobManager = app_.state.jobs
        with app_.state.result_lock:
            result = load_result(current, run_id)
            if result is None:
                return _error(404, "Run not found.", code="RUN_NOT_FOUND")
            gap = next((g for g in result.gaps if g.gap_id == gap_id), None)
            if gap is None:
                return _error(404, "Gap not found in this run.", code="GAP_NOT_FOUND")
            if gap.verification is not None:  # already verified: nothing to spend
                job = jobs.completed(run_id, kind="gap_verify", gap_id=gap_id)
                return {"job_id": job.job_id, "status": job.status, "result_run_id": run_id,
                        "verification": gap.verification.model_dump(mode="json")}
            running = app_.state.gap_jobs.get((run_id, gap_id))
            if running and jobs.get(running) is not None and jobs.get(running).status not in FINAL:
                return {"job_id": running, "status": jobs.get(running).status, "result_run_id": None}
            if result.gap_verifications_used >= current.max_gap_verifications:
                return _error(429, "The verification limit for this run is reached.", code="GAP_VERIFY_LIMIT",
                              limit=current.max_gap_verifications)
            limited = rate_limited(app_.state.message_limiter, request)
            if limited is not None:
                return limited
            result.gap_verifications_used += 1  # counted when started, so failures cannot be retried forever
            persist_result(current, result)
            exclude = list(dict.fromkeys([e.metadata.paper_id for e in result.screened] + result.selected_ids))

        def body(ctx: JobContext) -> Optional[str]:
            ctx.stage("gap_verify", "running", gap_id=gap_id)
            log = RunLogger(run_id, current.log_dir, current.secret_values(), ctx.on_run_event)
            llm = backend = None
            try:
                llm = RoleLLM(llm_factory("gap_verifier", current), "gap_verifier", app_.state.budget, log.log)
                backend = search_factory(current)
                verification = verify_gap(gap, llm=llm, backend=backend, exclude_ids=exclude,
                                          searches=current.gap_verify_searches, log=log.log)
            except Exception as exc:
                code = getattr(exc, "code", type(exc).__name__)
                exc.public_message = f"Gap verification failed ({code}). Please try again later."  # type: ignore[attr-defined]
                ctx.stage("gap_verify", "error", gap_id=gap_id, error=code)
                raise
            finally:
                if llm is not None:
                    llm.detach()
                if backend is not None and hasattr(backend, "close"):
                    backend.close()
                app_.state.gap_jobs.pop((run_id, gap_id), None)
            with app_.state.result_lock:
                latest = load_result(current, run_id) or result
                for g in latest.gaps:
                    if g.gap_id == gap_id:
                        g.verification = verification
                persist_result(current, latest)
            ctx.emit("gap_verified", {"gap_id": gap_id, **verification.model_dump(mode="json")})
            ctx.stage("gap_verify", "done", gap_id=gap_id, verdict=verification.verdict)
            return run_id

        job = jobs.submit(body, kind="gap_verify")
        app_.state.gap_jobs[(run_id, gap_id)] = job.job_id
        return {"job_id": job.job_id, "status": job.status, "result_run_id": None}

    # --- paper chat ---------------------------------------------------------------------------------
    @app.post("/api/runs/{run_id}/papers/{paper_id}/chat")
    def paper_chat(
        body: PaperQuestionBody,
        request: Request,
        run_id: str = PathParam(..., pattern=RUN_ID_PATTERN),
        paper_id: str = PathParam(..., pattern=PAPER_ID_PATTERN),
        current: Settings = Depends(get_settings),
        llm_factory: LLMFactory = Depends(get_llm_factory),
        search_factory: SearchFactory = Depends(get_search_factory),
    ):
        """Answer one question about one paper of a finished run (synchronous, at most 4 model calls)."""
        app_ = request.app
        result = load_result(current, run_id)
        if result is None:
            return _error(404, "Run not found.", code="RUN_NOT_FOUND")
        # selected papers first, so they are the ones listed with titles to the model
        run_papers = {s.metadata.paper_id: s.metadata for s in result.selected}
        for e in result.screened:
            run_papers.setdefault(e.metadata.paper_id, e.metadata)
        if paper_id not in run_papers:
            return _error(404, "This paper is not part of the run.", code="PAPER_NOT_IN_RUN")
        who = body.session_id or client_ip(request)
        key = (who, run_id, paper_id)
        with app_.state.paper_chat_lock:
            asked = app_.state.paper_question_counts.get(key, 0)
            run_asked = app_.state.paper_questions_by_run.get(run_id, 0)
            if current.max_paper_questions == 0 or asked >= current.max_paper_questions:
                return _error(429, "The question limit for this paper is reached.", code="PAPER_QUESTION_LIMIT",
                              limit=current.max_paper_questions)
            if run_asked >= MAX_PAPER_QUESTIONS_PER_RUN:
                return _error(429, "The question limit for this run is reached.", code="RUN_QUESTION_LIMIT",
                              limit=MAX_PAPER_QUESTIONS_PER_RUN)
            limited = rate_limited(app_.state.message_limiter, request)
            if limited is not None:
                return limited
            app_.state.paper_questions_by_run[run_id] = run_asked + 1  # counted when accepted
            app_.state.paper_question_counts[key] = asked + 1
            history = list(app_.state.paper_chats.get(key, []))[-MAX_HISTORY:]
            app_.state.paper_chats.setdefault(key, [])
            if len(app_.state.paper_chats) > MAX_PAPER_CHAT_KEYS:  # bound memory: forget the oldest history
                app_.state.paper_chats.pop(next(iter(app_.state.paper_chats)))
        ctx = ChatContext(focus=run_papers[paper_id], run_papers=run_papers, texts=load_texts(current, run_id),
                          cards={c.paper_id: c for c in result.cards}, language=result.request.language)
        log = RunLogger(run_id, current.log_dir, current.secret_values())
        llm = backend = None
        try:
            llm = RoleLLM(llm_factory("paper_chat", current), "paper_chat", app_.state.budget, log.log)
            backend = search_factory(current)
            reply = PaperChat(llm, backend, log.log).ask(ctx, body.question, history)
        except ConfigError as exc:
            return _error(503, f"Server configuration incomplete: {exc}", code="CONFIG_INCOMPLETE")
        except QuotaExhausted as exc:
            return quota_response(exc)
        except LLMError as exc:
            log.log("paper_chat_error", None, code=exc.code)
            return _error(503, "The language model is unavailable right now. Please try again shortly.", code="LLM_UNAVAILABLE")
        finally:
            if llm is not None:
                llm.detach()
            if backend is not None and hasattr(backend, "close"):
                backend.close()
        with app_.state.paper_chat_lock:
            chat = app_.state.paper_chats.setdefault(key, [])
            chat.append({"question": body.question, "answer": reply.answer})
            asked = app_.state.paper_question_counts.get(key, 0)
            run_asked = app_.state.paper_questions_by_run.get(run_id, 0)
        log.log("paper_chat", None, paper_id=paper_id, steps=reply.steps, openalex_calls=reply.openalex_calls,
                tools=reply.tools_used, refs=[r["paper_id"] for r in reply.source_refs], dropped_refs=reply.dropped_refs)
        return {
            "answer": reply.answer, "source_refs": reply.source_refs, "steps": reply.steps,
            "openalex_calls": reply.openalex_calls, "tools_used": reply.tools_used,
            "questions_left_paper": max(0, current.max_paper_questions - asked),
            "questions_left_run": max(0, MAX_PAPER_QUESTIONS_PER_RUN - run_asked),
        }

    @app.get("/api/usage")
    def usage(request: Request) -> Dict[str, Any]:
        from backend.tools import credits as credits_mod, fulltext as fulltext_mod

        current: Settings = request.app.state.settings
        out = request.app.state.budget.usage()
        out["openalex_credits"] = credits_mod.shared_ledger().usage(
            current.openalex_daily_credits, current.openalex_reserve_credits)  # never contains the key
        out["fulltext"] = {"enabled": current.fulltext_enabled, "downloads_today": fulltext_mod.SHARED_DAILY.used,
                           "daily_limit": current.fulltext_daily_limit, "max_per_run": current.max_fulltext_per_run}
        return out

    # --- saved results --------------------------------------------------------------------------------
    @app.get("/api/runs/{run_id}")
    def get_run(
        run_id: str = PathParam(..., pattern=RUN_ID_PATTERN), current: Settings = Depends(get_settings)
    ):
        path = _run_dir(current, run_id) / "result.json"
        if not path.is_file():
            return _error(404, "Run not found.")
        return JSONResponse(content=json.loads(path.read_text(encoding="utf-8")))

    @app.get("/api/exports/{run_id}")
    def get_export(
        run_id: str = PathParam(..., pattern=RUN_ID_PATTERN), current: Settings = Depends(get_settings)
    ):
        path = _run_dir(current, run_id) / "results.csv"
        if not path.is_file():
            return _error(404, "Export not found.")
        return FileResponse(path, media_type="text/csv", filename=f"paperscout_{run_id}.csv")

    return app


app = create_app()
