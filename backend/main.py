"""FastAPI app. Run from the repo root:  uvicorn backend.main:app --reload"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from fastapi import Depends, FastAPI, Path as PathParam, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from backend.agent.budget import QuotaExhausted, shared_budget
from backend.agent.research_agent import run_research
from backend.agent.schemas import ResearchRequest, ResearchResult
from backend.config import ConfigError, Settings, load_settings
from backend.jobs import FINAL, Job, JobContext, JobManager, RateLimiter, ResultCache, cache_key
from backend.tools.export import export_csv

logger = logging.getLogger(__name__)

RUN_ID_PATTERN = r"^[a-f0-9]{12}$"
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


def run_exists(settings: Settings, run_id: str) -> bool:
    return bool(_RUN_ID_RE.match(run_id)) and (settings.runs_dir / run_id / "result.json").is_file()


def start_research_job(
    app: FastAPI, request_model: ResearchRequest, run_fn: ResearchFn, settings: Settings,
    cache_payload: Dict[str, Any], kind: str = "research", after_run: Optional[Callable[[ResearchResult, JobContext], None]] = None,
) -> Job:
    """Start (or reuse from cache) a background research job."""
    state = app.state
    key = cache_key(cache_payload, settings.gemini_model or "")
    cached = state.cache.get(key)
    if cached and run_exists(settings, cached):
        return state.jobs.completed(cached, kind=kind, cache_key=key[:12])

    def body(ctx: JobContext) -> Optional[str]:
        ctx.stage("research", "running")
        try:
            result = run_fn(request_model, settings=settings, on_event=ctx.on_run_event, budget=state.budget)
        except ConfigError as exc:
            exc.public_message = f"Server configuration incomplete: {exc}"  # type: ignore[attr-defined]
            ctx.stage("research", "error", error="config")
            raise
        ctx.stage("research", "done", result_status=result.status)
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
        return {
            "status": "ok",
            "model": current.gemini_model,
            "gemini_key_configured": bool(current.gemini_key()),
            "openalex_key_configured": bool(current.openalex_key()),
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
    ):
        """Async variant of POST /api/research: returns a job id at once (poll or stream its events)."""
        limited = rate_limited(request.app.state.research_limiter, request)
        if limited is not None:
            return limited
        job = start_research_job(request.app, body, run_fn, current, {"request": body.model_dump(mode="json")})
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

    @app.get("/api/usage")
    def usage(request: Request) -> Dict[str, Any]:
        return request.app.state.budget.usage()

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
