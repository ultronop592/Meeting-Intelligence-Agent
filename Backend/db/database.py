import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import(
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from core.config import settings
from db.models import (
    Base, Meeting, ActionItem, Decision, Participant, NotificationLog,
    ProcessingJob, ChatSession, UserToolCredential, OutboxDispatch
)
from models.schemas import AgentState, EmbeddingStatus

logger = logging.getLogger(__name__)


def _normalized_async_database_url(url: str) -> str:
    """Strips query parameters from asyncpg URLs so connect_args can handle SSL cleanly."""
    if url.startswith("postgresql+asyncpg://"):
        return url.split("?")[0]
    return url


# =============================================================================
# DATABASE ENGINE
# =============================================================================

# create_async_engine builds the connection pool to Neon.
# pool_size=10      — 10 base slots for 100 concurrent users
# max_overflow=20   — 30 total max connections under burst load
# pool_timeout=10   — fail fast after 10s (not 30s) to avoid cascading queues
# pool_recycle=300  — recycle connections every 5 min to avoid Neon idle disconnects
# pool_pre_ping=True — test connections before use (handles Neon idle timeouts)
if settings.database_url.startswith("sqlite+"):
    engine = create_async_engine(
        settings.database_url,
        echo=not settings.is_production,
    )
else:
    engine = create_async_engine(
        _normalized_async_database_url(settings.database_url),
        connect_args={
            "ssl": "require",
            "statement_cache_size": 0,  # Required for Neon PgBouncer transaction pooler
        },
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=settings.db_pool_recycle,
        pool_timeout=settings.db_pool_timeout,
        pool_pre_ping=True,
        echo=not settings.is_production,  # Log SQL queries in development only
    )
 
# async_sessionmaker creates a factory for DB sessions
# expire_on_commit=False — keep ORM objects usable after commit (important for async)
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)
 
 
# =============================================================================
# DATABASE INITIALISATION & MIGRATIONS
# =============================================================================

def run_migrations() -> None:
    """
    Run Alembic migrations programmatically up to 'head'.
    Uses the synchronous database URL (database_url_sync) via Alembic config.
    """
    from alembic.config import Config
    from alembic import command

    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    alembic_ini = os.path.join(backend_dir, "alembic.ini")

    if not os.path.exists(alembic_ini):
        logger.warning("alembic.ini not found at %s, skipping automated migrations.", alembic_ini)
        return

    alembic_cfg = Config(alembic_ini)
    alembic_cfg.set_main_option("script_location", os.path.join(backend_dir, "alembic"))
    command.upgrade(alembic_cfg, "head")


async def init_db() -> None:
    """
    Ensures pgvector extension and applies Alembic migrations up to head.
    Called once at FastAPI startup (in main.py lifespan).
    """
    # 1. Ensure pgvector extension on Postgres
    if settings.database_url.startswith("postgresql+"):
        try:
            async with engine.begin() as conn:
                await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        except Exception as exc:
            logger.warning("Failed ensuring pgvector extension: %s", exc)

    # 2. Run Alembic migrations to apply pending schema changes and new columns
    try:
        await asyncio.to_thread(run_migrations)
        logger.info("Database schema migrated to latest Alembic revision.")
    except Exception as exc:
        logger.warning(
            "Alembic automated migration failed: %s. Falling back to Base.metadata.create_all.",
            exc,
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
 
 
# =============================================================================
# SESSION DEPENDENCY (used by FastAPI routes)
# =============================================================================
 
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency — yields a DB session for each request.
 
    Usage in a route:
        @router.get("/meetings")
        async def list_meetings(db: AsyncSession = Depends(get_db)):
            ...
 
    The session is automatically closed after the request finishes,
    even if an exception occurs (the finally block handles it).
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
 
 
# =============================================================================
# NODE 4 — save_to_database (LangGraph node)
# =============================================================================
 
async def save_to_database(state: AgentState) -> dict:
    """
    LangGraph Node 4 — Save to Database.
 
    Saves all data produced by Nodes 1-3 into Neon Postgres:
      - One Meeting row
      - One ActionItem row per action item
      - One Decision row per decision
      - One Participant row per participant
 
    INPUT  (reads from state): summary, extraction, audio_filename
    OUTPUT (writes to state):  meeting_id
    """
    logger.info("Node 4 — save_to_database: starting")
 
    # Guard — need at minimum a summary to save
    if not state.summary:
        error = "save_to_database: summary is missing — Node 3 may have failed."
        logger.error(error)
        return {"errors": state.errors + [error]}
 
    async with AsyncSessionLocal() as session:
        try:
            # --- 1. Create the Meeting row -----------------------------------
            meeting = Meeting(
                user_id=getattr(state, "user_id", None),
                title=state.summary.title,
                audio_filename=state.audio_filename or "unknown.mp3",
                audio_storage_key=getattr(state, "audio_storage_key", None),
                duration_minutes=state.summary.duration_minutes,
                short_summary=state.summary.short_summary,
                detailed_summary=state.summary.detailed_summary,
                transcript=state.transcript,
                diarized_transcript=state.diarized_transcript,
                transcript_words=getattr(state, "transcript_words", None),
                embedding_status=EmbeddingStatus.PENDING.value,
            )
            session.add(meeting)
 
            # Flush to get the auto-generated meeting.id before inserting children
            # (flush sends SQL to DB but doesn't commit yet — it's still in transaction)
            await session.flush()
            meeting_id: str = meeting.id
            logger.info("Meeting row created — id: %s", meeting_id)
 
            # --- 2. Save Action Items ----------------------------------------
            if state.extraction and state.extraction.action_items:
                for item in state.extraction.action_items:
                    db_item = ActionItem(
                        meeting_id=meeting_id,
                        description=item.description,
                        owner=item.owner,
                        due_date=item.due_date or "unspecified",
                        priority=item.priority.value if hasattr(item.priority, "value") else str(item.priority),
                        evidence_quote=getattr(item, "evidence_quote", None),
                        evidence_timestamp=getattr(item, "evidence_timestamp", None),
                        confidence=float(getattr(item, "confidence", 1.0) or 1.0),
                        needs_review=bool(getattr(item, "needs_review", False)),
                        owner_status=str(getattr(item, "owner_status", "stated") or "stated"),
                        verification_reasoning=getattr(item, "verification_reasoning", None),
                    )
                    session.add(db_item)
                logger.info("Saved %d action items.", len(state.extraction.action_items))

            # --- 3. Save Decisions -------------------------------------------
            if state.extraction and state.extraction.decisions:
                for decision in state.extraction.decisions:
                    db_decision = Decision(
                        meeting_id=meeting_id,
                        description=decision.description,
                        context=decision.context,
                        evidence_quote=getattr(decision, "evidence_quote", None),
                        evidence_timestamp=getattr(decision, "evidence_timestamp", None),
                        confidence=float(getattr(decision, "confidence", 1.0) or 1.0),
                        needs_review=bool(getattr(decision, "needs_review", False)),
                        verification_reasoning=getattr(decision, "verification_reasoning", None),
                    )
                    session.add(db_decision)
                logger.info("Saved %d decisions.", len(state.extraction.decisions))
 
            # --- 4. Save Participants ----------------------------------------
            if state.extraction and state.extraction.participants:
                for name in state.extraction.participants:
                    db_participant = Participant(
                        meeting_id=meeting_id,
                        name=name,
                        email=None,  # Email resolved later via settings page
                    )
                    session.add(db_participant)
                logger.info("Saved %d participants.", len(state.extraction.participants))
 
            # --- 5. Commit everything in one transaction ----------------------
            # If ANY insert fails, ALL inserts are rolled back — data stays clean
            await session.commit()
            logger.info("All data committed to Neon successfully.")

            # --- 6. Index Meeting into Vector Memory Layer (RAG) --------------
            try:
                from core.memory_service import memory_service
                await memory_service.index_meeting(session, meeting_id)
            except Exception as mem_err:
                logger.warning("Memory indexing warning for meeting %s: %s", meeting_id, mem_err)

            # --- 7. Phase 6: Index chunk-level embeddings for hybrid retrieval ---
            try:
                from core.chunk_indexer import index_meeting_chunks
                await index_meeting_chunks(session, meeting_id)
            except Exception as chunk_err:
                logger.warning("Chunk indexing warning for meeting %s: %s", meeting_id, chunk_err)

            # --- 8. Phase 7: Track Cross-Meeting Commitments & Contradictions ---
            try:
                from core.commitment_tracker import (
                    track_and_link_commitments,
                    detect_decision_contradictions,
                )
                await track_and_link_commitments(session, meeting_id)
                await detect_decision_contradictions(session, meeting_id)
            except Exception as diff_err:
                logger.warning("Phase 7 commitment tracking warning for meeting %s: %s", meeting_id, diff_err)

            return {
                "meeting_id":      meeting_id,
                "completed_nodes": state.completed_nodes + ["save_to_database"],
            }
 
        except Exception as e:
            await session.rollback()
            error = f"Database save failed: {e}"
            logger.exception(error)
            return {"errors": state.errors + [error]}
 
 
# =============================================================================
# HELPER — log a notification result (called by tools in Nodes 5-7)
# =============================================================================
 
async def log_notification(
    meeting_id:        str,
    notification_type: str,
    status:            str,
    detail:            str | None = None,
) -> None:
    """
    Saves one row to notifications_log.
    Called by jira_tool, calendar_tool, email_tool, slack_tool
    to record whether their integration succeeded or failed.
    """
    async with AsyncSessionLocal() as session:
        try:
            log = NotificationLog(
                meeting_id=meeting_id,
                type=notification_type,
                status=status,
                detail=detail,
            )
            session.add(log)
            await session.commit()
        except Exception as e:
            logger.error("Failed to log notification: %s", e)
            await session.rollback()


# =============================================================================
# HELPERS — persistent job state (ProcessingJob table)
# =============================================================================

async def create_processing_job(job_id: str, user_id: str | None = None) -> None:
    """Insert a new ProcessingJob row in 'processing' state."""
    async with AsyncSessionLocal() as session:
        try:
            job = ProcessingJob(
                id=job_id,
                user_id=user_id,
                status="processing",
                completed_nodes=[],
                errors=[],
                node_timings={},
            )
            session.add(job)
            await session.commit()
        except Exception as e:
            logger.error("Failed to create processing job %s: %s", job_id, e)
            await session.rollback()


async def update_processing_job(job_id: str, **kwargs) -> None:
    """Merge a partial update into an existing ProcessingJob row."""
    async with AsyncSessionLocal() as session:
        try:
            job = await session.get(ProcessingJob, job_id)
            if not job:
                logger.warning("update_processing_job: job %s not found", job_id)
                return
            for key, value in kwargs.items():
                if hasattr(job, key):
                    setattr(job, key, value)
            await session.commit()

            # Broadcast update to connected WebSocket clients
            try:
                from core.ws_manager import ws_manager
                await ws_manager.broadcast(job_id, {
                    "event": "job_status_updated",
                    "job_id": job_id,
                    "status": job.status,
                    "completed_nodes": job.completed_nodes or [],
                    "errors": job.errors or [],
                    "meeting_id": job.meeting_id,
                    "duration_ms": job.duration_ms,
                    "title": job.title,
                    "short_summary": job.short_summary,
                })
            except Exception as ws_err:
                logger.debug("WebSocket broadcast failed for job %s: %s", job_id, ws_err)
        except Exception as e:
            logger.error("Failed to update processing job %s: %s", job_id, e)
            await session.rollback()


async def get_processing_job(job_id: str) -> dict | None:
    """Return a ProcessingJob as a plain dict, or None if not found."""
    async with AsyncSessionLocal() as session:
        try:
            job = await session.get(ProcessingJob, job_id)
            if not job:
                return None
            return {
                "status":              job.status,
                "user_id":             job.user_id,
                "completed_nodes":     job.completed_nodes or [],
                "errors":              job.errors or [],
                "meeting_id":          job.meeting_id,
                "started_at":          job.started_at.isoformat() if job.started_at else None,
                "completed_at":        job.completed_at.isoformat() if job.completed_at else None,
                "duration_ms":         job.duration_ms,
                "node_timings":        job.node_timings or {},
                "title":               job.title,
                "short_summary":       job.short_summary,
                "action_items_count":  job.action_items_count,
                "decisions_count":     job.decisions_count,
                "participants_count":  job.participants_count,
                "jira_tickets_created":job.jira_tickets_created,
                "calendar_event_id":   job.calendar_event_id,
                "notifications_sent":  job.notifications_sent,
                "checkpoint_state":    job.checkpoint_state or {},
                "last_heartbeat":      job.last_heartbeat.isoformat() if job.last_heartbeat else None,
                "worker_id":           job.worker_id,
                "retry_count":         job.retry_count or 0,
            }
        except Exception as e:
            logger.error("Failed to get processing job %s: %s", job_id, e)
            return None


async def recover_stale_jobs() -> int:
    """
    Called once at startup — marks any job still in 'processing' state as 'failed'.

    When uvicorn restarts (e.g. due to --reload or a crash), any in-flight
    BackgroundTasks are killed instantly. Without this, those jobs stay stuck
    in 'processing' forever and the frontend spinner never stops.

    Returns the number of jobs recovered.
    """
    from datetime import datetime, timezone
    from sqlalchemy import update as sa_update

    async with AsyncSessionLocal() as session:
        try:
            result = await session.execute(
                sa_update(ProcessingJob)
                .where(ProcessingJob.status == "processing")
                .values(
                    status="failed",
                    errors=["Server restarted while job was in progress. Please resubmit."],
                    completed_at=datetime.now(timezone.utc),
                )
                .returning(ProcessingJob.id)
            )
            recovered = result.fetchall()
            await session.commit()
            if recovered:
                logger.warning(
                    "Recovered %d orphaned job(s) on startup: %s",
                    len(recovered),
                    [r[0] for r in recovered],
                )
            return len(recovered)
        except Exception as exc:
            logger.error("Failed to recover stale jobs: %s", exc)
            await session.rollback()
            return 0


async def detect_and_recover_stuck_jobs(
    timeout_minutes: int = 5,
    max_retries: int = 3,
    session: AsyncSession | None = None,
) -> list[str]:
    """Detect jobs in 'processing' state without recent heartbeat and recover them.

    If a worker crashed or was killed mid-pipeline:
      - If retry_count < max_retries: increments retry_count and leaves in 'processing' / flags for resume.
      - If retry_count >= max_retries: marks as 'failed' (dead letter queue).

    Returns list of recovered job IDs.
    """
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=timeout_minutes)
    recovered_ids: list[str] = []

    async with _get_context_session(session) as s:
        try:
            stmt = select(ProcessingJob).where(ProcessingJob.status == "processing")
            res = await s.execute(stmt)
            jobs = res.scalars().all()

            for job in jobs:
                last_time = job.last_heartbeat or job.started_at
                if last_time and last_time.tzinfo is None:
                    last_time = last_time.replace(tzinfo=timezone.utc)

                if last_time and last_time < cutoff:
                    current_retries = job.retry_count or 0
                    if current_retries < max_retries:
                        job.retry_count = current_retries + 1
                        job.last_heartbeat = now
                        errs = list(job.errors or [])
                        errs.append(f"Heartbeat timeout detected; scheduled for resume from checkpoint (attempt {job.retry_count}).")
                        job.errors = errs
                        recovered_ids.append(job.id)
                        logger.warning(
                            "Recovered stuck job %s (attempt %d/%d) from checkpoint",
                            job.id, job.retry_count, max_retries,
                        )
                    else:
                        job.status = "failed"
                        job.completed_at = now
                        errs = list(job.errors or [])
                        errs.append(f"Job exceeded maximum retry attempts ({max_retries}) after worker heartbeat timeouts.")
                        job.errors = errs
                        recovered_ids.append(job.id)
                        logger.error(
                            "Job %s moved to dead-letter (failed after %d heartbeat timeouts)",
                            job.id, max_retries,
                        )

            await s.commit()
            return recovered_ids
        except Exception as exc:
            logger.error("Failed running detect_and_recover_stuck_jobs: %s", exc)
            await s.rollback()
            return []


# =============================================================================
# Context Session Helper
# =============================================================================

@asynccontextmanager
async def _get_context_session(db: AsyncSession | None = None):
    if db is not None:
        yield db
    else:
        async with AsyncSessionLocal() as session:
            yield session


# =============================================================================
# PHASE 3 — Checkpointing & Outbox Helpers
# =============================================================================

async def save_job_checkpoint(
    job_id: str,
    node_name: str,
    node_data: dict[str, Any],
    completed_nodes: list[str] | None = None,
    session: AsyncSession | None = None,
) -> None:
    """Persist intermediate node output state so pipeline crashes can resume
    without repeating costly upstream nodes (transcription, diarization, etc.).
    """
    from datetime import datetime, timezone
    async with _get_context_session(session) as s:
        try:
            job = await s.get(ProcessingJob, job_id)
            if not job:
                return
            state = dict(job.checkpoint_state or {})
            state.update(node_data)
            job.checkpoint_state = state

            nodes = list(job.completed_nodes or [])
            if node_name not in nodes:
                nodes.append(node_name)
            if completed_nodes:
                for n in completed_nodes:
                    if n not in nodes:
                        nodes.append(n)
            job.completed_nodes = nodes
            job.last_heartbeat = datetime.now(timezone.utc)
            await s.commit()
        except Exception as exc:
            logger.error("Failed to save checkpoint for job %s (node=%s): %s", job_id, node_name, exc)
            await s.rollback()


# Chunks finish in parallel; without this, concurrent JSON updates overwrite each other.
_chunk_checkpoint_lock = asyncio.Lock()


async def save_chunk_checkpoint(
    job_id: str,
    chunk_idx: int,
    chunk_payload: dict[str, Any],
    total_chunks: int,
    stage: str = "transcribing",
    session: AsyncSession | None = None,
) -> None:
    """Persist a single completed transcription chunk and broadcast live chunk progress."""
    from datetime import datetime, timezone
    async with _chunk_checkpoint_lock, _get_context_session(session) as s:
        try:
            job = await s.get(ProcessingJob, job_id)
            if not job:
                return
            state = dict(job.checkpoint_state or {})
            chunks_map = dict(state.get("chunk_transcripts") or {})
            chunks_map[str(chunk_idx)] = chunk_payload
            state["chunk_transcripts"] = chunks_map
            job.checkpoint_state = state

            timings = dict(job.node_timings or {})
            completed_count = len(chunks_map)
            timings["_progress"] = {
                "stage": stage,
                "chunk": completed_count,
                "total_chunks": total_chunks,
            }
            if "chunk_seconds" not in timings or not isinstance(timings.get("chunk_seconds"), dict):
                timings["chunk_seconds"] = {}
            if "duration_s" in chunk_payload:
                chunk_secs = dict(timings["chunk_seconds"])
                chunk_secs[str(chunk_idx)] = chunk_payload["duration_s"]
                timings["chunk_seconds"] = chunk_secs
            job.node_timings = timings
            job.last_heartbeat = datetime.now(timezone.utc)
            await s.commit()

            try:
                from core.ws_manager import ws_manager
                await ws_manager.broadcast(job_id, {
                    "event": "job_progress",
                    "job_id": job_id,
                    "stage": stage,
                    "chunk": completed_count,
                    "total_chunks": total_chunks,
                    "node_timings": timings,
                })
            except Exception:
                pass
        except Exception as exc:
            logger.error("Failed to save chunk checkpoint for job %s (chunk=%s): %s", job_id, chunk_idx, exc)
            await s.rollback()


async def update_job_progress(
    job_id: str,
    stage: str,
    chunk: int | None = None,
    total_chunks: int | None = None,
    timing_key: str | None = None,
    duration_s: float | None = None,
    session: AsyncSession | None = None,
) -> None:
    """Update current stage / chunk progress and optional step duration in ProcessingJob.node_timings."""
    from datetime import datetime, timezone
    async with _get_context_session(session) as s:
        try:
            job = await s.get(ProcessingJob, job_id)
            if not job:
                return
            timings = dict(job.node_timings or {})
            progress_obj: dict[str, Any] = {"stage": stage}
            if chunk is not None:
                progress_obj["chunk"] = chunk
            if total_chunks is not None:
                progress_obj["total_chunks"] = total_chunks
            timings["_progress"] = progress_obj
            if timing_key and duration_s is not None:
                timings[timing_key] = round(duration_s, 3)
            job.node_timings = timings
            job.last_heartbeat = datetime.now(timezone.utc)
            await s.commit()

            try:
                from core.ws_manager import ws_manager
                await ws_manager.broadcast(job_id, {
                    "event": "job_progress",
                    "job_id": job_id,
                    "stage": stage,
                    "chunk": chunk,
                    "total_chunks": total_chunks,
                    "node_timings": timings,
                })
            except Exception:
                pass
        except Exception as exc:
            logger.debug("Failed to update job progress for %s: %s", job_id, exc)
            await s.rollback()


async def get_job_checkpoint(job_id: str, session: AsyncSession | None = None) -> dict[str, Any] | None:
    """Retrieve saved intermediate node output dictionary for job resumption."""
    async with _get_context_session(session) as s:
        try:
            job = await s.get(ProcessingJob, job_id)
            if not job:
                return None
            return {
                "checkpoint_state": job.checkpoint_state or {},
                "completed_nodes": job.completed_nodes or [],
                "status": job.status,
                "retry_count": job.retry_count or 0,
            }
        except Exception as exc:
            logger.error("Failed to get checkpoint for job %s: %s", job_id, exc)
            return None


async def update_job_heartbeat(job_id: str, worker_id: str | None = None, session: AsyncSession | None = None) -> None:
    """Touch job heartbeat timestamp so stuck-job monitor knows worker is alive."""
    from datetime import datetime, timezone
    async with _get_context_session(session) as s:
        try:
            job = await s.get(ProcessingJob, job_id)
            if job:
                job.last_heartbeat = datetime.now(timezone.utc)
                if worker_id:
                    job.worker_id = worker_id
                await s.commit()
        except Exception as exc:
            logger.debug("Failed to update heartbeat for job %s: %s", job_id, exc)
            await s.rollback()


async def create_or_get_outbox_dispatch(
    idempotency_key: str,
    meeting_id: str,
    channel: str,
    payload: dict[str, Any] | None = None,
    user_id: str | None = None,
    session: AsyncSession | None = None,
) -> tuple[OutboxDispatch, bool]:
    """Atomically retrieve or insert an OutboxDispatch record.

    Returns:
        (dispatch, created): created is True if inserted fresh, False if existing.
    """
    async with _get_context_session(session) as s:
        stmt = select(OutboxDispatch).where(OutboxDispatch.idempotency_key == idempotency_key)
        res = await s.execute(stmt)
        existing = res.scalar_one_or_none()
        if existing:
            return existing, False

        new_disp = OutboxDispatch(
            idempotency_key=idempotency_key,
            meeting_id=meeting_id,
            user_id=user_id,
            channel=channel,
            status="pending",
            payload=payload or {},
            retry_count=0,
        )
        s.add(new_disp)
        await s.commit()
        await s.refresh(new_disp)
        return new_disp, True


async def update_outbox_dispatch(
    idempotency_key: str,
    status: str,
    external_id: str | None = None,
    last_error: str | None = None,
    session: AsyncSession | None = None,
) -> OutboxDispatch | None:
    """Update outbox dispatch state (sent/failed) and record external resource ID."""
    from datetime import datetime, timezone
    async with _get_context_session(session) as s:
        stmt = select(OutboxDispatch).where(OutboxDispatch.idempotency_key == idempotency_key)
        res = await s.execute(stmt)
        disp = res.scalar_one_or_none()
        if not disp:
            return None

        disp.status = status
        if external_id is not None:
            disp.external_id = external_id
        if last_error is not None:
            disp.last_error = last_error
        if status == "failed":
            disp.retry_count = (disp.retry_count or 0) + 1
        disp.updated_at = datetime.now(timezone.utc)

        await s.commit()
        await s.refresh(disp)
        return disp


async def get_outbox_dispatch(
    idempotency_key: str,
    session: AsyncSession | None = None,
) -> OutboxDispatch | None:
    """Fetch an OutboxDispatch by idempotency_key."""
    async with _get_context_session(session) as s:
        stmt = select(OutboxDispatch).where(OutboxDispatch.idempotency_key == idempotency_key)
        res = await s.execute(stmt)
        return res.scalar_one_or_none()





async def create_chat_session(
    user_id: str,
    meeting_id: str | None = None,
    title: str | None = None,
    db: AsyncSession | None = None,
) -> dict:
    """Create a new ChatSession record in the DB and return its dict."""
    async with _get_context_session(db) as session:
        new_session = ChatSession(
            user_id=user_id,
            meeting_id=meeting_id,
            title=title or "New Conversation",
            messages=[],
        )
        session.add(new_session)
        await session.commit()
        await session.refresh(new_session)
        return {
            "id": new_session.id,
            "title": new_session.title,
            "meeting_id": new_session.meeting_id,
            "messages": new_session.messages or [],
            "created_at": new_session.created_at,
            "updated_at": new_session.updated_at,
        }


async def get_chat_session(
    session_id: str,
    user_id: str | None = None,
    db: AsyncSession | None = None,
) -> dict | None:
    """Get a ChatSession record by id (with optional user ownership verification)."""
    async with _get_context_session(db) as session:
        chat_sess = await session.get(ChatSession, session_id)
        if not chat_sess:
            return None
        if user_id and chat_sess.user_id and chat_sess.user_id != user_id:
            return None
        return {
            "id": chat_sess.id,
            "user_id": chat_sess.user_id,
            "title": chat_sess.title,
            "meeting_id": chat_sess.meeting_id,
            "messages": chat_sess.messages or [],
            "created_at": chat_sess.created_at,
            "updated_at": chat_sess.updated_at,
        }


async def list_chat_sessions(
    user_id: str,
    limit: int = 30,
    offset: int = 0,
    db: AsyncSession | None = None,
) -> list[dict]:
    """List chat sessions for a user, sorted by updated_at descending, with meeting titles."""
    from sqlalchemy import select
    async with _get_context_session(db) as session:
        stmt = (
            select(ChatSession, Meeting.title.label("meeting_title"))
            .outerjoin(Meeting, Meeting.id == ChatSession.meeting_id)
            .where((ChatSession.user_id == user_id) | (ChatSession.user_id.is_(None)))
            .order_by(ChatSession.updated_at.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await session.execute(stmt)).all()
        results = []
        for sess, meeting_title in rows:
            msgs = sess.messages or []
            last_msg = msgs[-1]["content"] if msgs and "content" in msgs[-1] else None
            preview = (last_msg[:90] + "...") if last_msg and len(last_msg) > 90 else last_msg
            results.append({
                "id": sess.id,
                "title": sess.title,
                "meeting_id": sess.meeting_id,
                "meeting_title": meeting_title,
                "message_count": len(msgs),
                "preview": preview,
                "created_at": sess.created_at,
                "updated_at": sess.updated_at,
            })
        return results


async def append_chat_session_turn(
    session_id: str,
    user_message: str,
    assistant_message: str,
    sources: list[str] | None = None,
    user_id: str | None = None,
    meeting_id: str | None = None,
    db: AsyncSession | None = None,
) -> str:
    """Appends user and assistant messages to a ChatSession. Creates session if not existing."""
    from datetime import datetime, timezone
    async with _get_context_session(db) as session:
        chat_sess = await session.get(ChatSession, session_id)
        now_str = datetime.now(timezone.utc).isoformat()

        if not chat_sess:
            title = user_message.strip()[:40]
            if len(user_message.strip()) > 40:
                title += "..."
            chat_sess = ChatSession(
                id=session_id,
                user_id=user_id,
                meeting_id=meeting_id,
                title=title or "New Conversation",
                messages=[],
            )
            session.add(chat_sess)

        current_messages = list(chat_sess.messages or [])
        current_messages.append({
            "role": "user",
            "content": user_message,
            "timestamp": now_str,
        })
        current_messages.append({
            "role": "assistant",
            "content": assistant_message,
            "timestamp": now_str,
            "sources": sources or [],
        })
        chat_sess.messages = current_messages
        if chat_sess.title == "New Conversation" and user_message:
            title = user_message.strip()[:40]
            if len(user_message.strip()) > 40:
                title += "..."
            chat_sess.title = title
        if meeting_id and not chat_sess.meeting_id:
            chat_sess.meeting_id = meeting_id

        chat_sess.updated_at = datetime.now(timezone.utc)
        await session.commit()
        return chat_sess.id


async def delete_chat_session(
    session_id: str,
    user_id: str,
    db: AsyncSession | None = None,
) -> bool:
    """Delete a chat session, verifying user ownership."""
    async with _get_context_session(db) as session:
        chat_sess = await session.get(ChatSession, session_id)
        if not chat_sess:
            return False
        if chat_sess.user_id and chat_sess.user_id != user_id:
            return False
        await session.delete(chat_sess)
        await session.commit()
        return True


# =============================================================================
# USER TOOL CREDENTIALS — Per-User Integration Settings
# =============================================================================

async def get_user_tool_credentials(
    user_id: str,
    tool_name: str,
    db: AsyncSession | None = None,
) -> dict | None:
    """Retrieve decrypted/stored credentials dict for a specific tool for a user."""
    from sqlalchemy import select
    async with _get_context_session(db) as session:
        stmt = select(UserToolCredential).where(
            UserToolCredential.user_id == user_id,
            UserToolCredential.tool_name == tool_name,
            UserToolCredential.is_active.is_(True),
        )
        row = (await session.execute(stmt)).scalar_one_or_none()
        if not row or not row.credentials:
            return None
        return dict(row.credentials)


async def save_user_tool_credentials(
    user_id: str,
    tool_name: str,
    credentials: dict,
    db: AsyncSession | None = None,
) -> dict:
    """Create or update credentials for a user and tool."""
    from sqlalchemy import select
    from datetime import datetime, timezone
    async with _get_context_session(db) as session:
        stmt = select(UserToolCredential).where(
            UserToolCredential.user_id == user_id,
            UserToolCredential.tool_name == tool_name,
        )
        row = (await session.execute(stmt)).scalar_one_or_none()
        if row:
            # Merge with existing credentials so omitted secret fields aren't cleared
            current = dict(row.credentials or {})
            for k, v in credentials.items():
                if v is not None and v != "":
                    current[k] = v
            row.credentials = current
            row.is_active = True
            row.updated_at = datetime.now(timezone.utc)
        else:
            row = UserToolCredential(
                user_id=user_id,
                tool_name=tool_name,
                credentials=credentials,
                is_active=True,
            )
            session.add(row)

        await session.commit()
        await session.refresh(row)
        return {
            "tool_name": row.tool_name,
            "is_active": row.is_active,
            "updated_at": row.updated_at,
        }


async def delete_user_tool_credentials(
    user_id: str,
    tool_name: str,
    db: AsyncSession | None = None,
) -> bool:
    """Remove/disconnect credentials for a tool."""
    from sqlalchemy import select
    async with _get_context_session(db) as session:
        stmt = select(UserToolCredential).where(
            UserToolCredential.user_id == user_id,
            UserToolCredential.tool_name == tool_name,
        )
        row = (await session.execute(stmt)).scalar_one_or_none()
        if not row:
            return False
        await session.delete(row)
        await session.commit()
        return True


async def list_user_tool_credentials(
    user_id: str,
    db: AsyncSession | None = None,
) -> dict[str, dict]:
    """List all stored credentials for a user mapped by tool_name."""
    from sqlalchemy import select
    async with _get_context_session(db) as session:
        stmt = select(UserToolCredential).where(UserToolCredential.user_id == user_id)
        rows = (await session.execute(stmt)).scalars().all()
        return {r.tool_name: dict(r.credentials or {}) for r in rows if r.is_active}



