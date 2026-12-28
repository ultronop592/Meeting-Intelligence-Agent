"""Domain router: Meetings lifecycle, audio processing, status tracking, and dispatch tools.

Endpoints:
- POST   /meeting/upload: Upload recorded meeting audio.
- POST   /meetings/process: Trigger background multi-agent processing pipeline.
- GET    /meetings/status/{job_id}: Poll processing job status.
- WS     /meetings/ws/{job_id}: Real-time WebSocket pipeline events.
- GET    /meetings: List paginated meetings for current user.
- GET    /meetings/{meeting_id}: Retrieve meeting details (summary, actions, decisions, participants).
- GET    /meetings/{meeting_id}/export/pdf: Download formatted meeting summary PDF.
- PATCH  /meetings/{meeting_id}/action-items/{item_id}: Update action item status.
- PATCH  /meetings/{meeting_id}/participants/{participant_id}: Update participant email.
- DELETE /meetings/{meeting_id}: Delete meeting and all child records.
- POST   /meetings/{meeting_id}/send/email: Dispatch personalized emails to participants.
- POST   /meetings/{meeting_id}/send/slack: Dispatch summary and action items to Slack.
- POST   /meetings/{meeting_id}/send/jira: Create Jira issue tickets for action items.
- POST   /meetings/{meeting_id}/send/calendar: Book Google Calendar follow-up event.
- POST   /meetings/{meeting_id}/dispatch: Human-in-the-loop multi-channel dispatch.
- GET    /meetings/{meeting_id}/audio: Stream meeting audio (S3 redirect or local file).
- POST   /meetings/{meeting_id}/speakers: Map diarization speaker labels to human names.
- GET    /health/detailed: Detailed health diagnostics.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import mimetypes
import os
from pathlib import Path
import secrets
import time
from typing import Any, Optional
import uuid

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import verify_meeting_ownership
from core.auth import get_current_user
from core.cache import (
    TTL_MEETING_LIST,
    cache_get,
    cache_set,
    invalidate_meetings_list,
    invalidate_user_analytics,
    key_meetings_list,
)
from core.config import settings
from core.limiter import limiter
from core.pdf_service import generate_meeting_pdf
from core.storage import storage_service
from core.ws_manager import ws_manager
from db.database import (
    AsyncSessionLocal,
    create_processing_job,
    get_db,
    get_processing_job,
    update_processing_job,
)
from db.models import ActionItem as DBActionItem, Decision, Meeting, NotificationLog, Participant, User
from graph.agent_graph import arun_meeting_agent
from models.schemas import (
    ActionItem as ActionItemSchema,
    ActionItemRow,
    ActionItemStatus,
    DecisionRow,
    DispatchMeetingRequest,
    DispatchMeetingResponse,
    LiveTranscriptionChunkResponse,
    MeetingDetailResponse,
    MeetingListItem,
    MeetingRow,
    NotificationLogRow,
    ParticipantRow,
    PresignedUploadRequest,
    PresignedUploadResponse,
    Priority,
    ProcessMeetingRequest,
    PublicMeetingResponse,
    ResumableUploadTokenRequest,
    ResumableUploadTokenResponse,
    ShareLinkCreateRequest,
    ShareLinkResponse,
    UpdateActionItemRequest,
)
from tools.calender_tool import send_calendar_for_meeting
from tools.email_tool import send_email_for_meeting
from tools.jira_tool import send_jira_for_meeting
from tools.slack_tool import send_slack_for_meeting

logger = logging.getLogger(__name__)

meetings_router = APIRouter(tags=["meetings"])

ALLOWED_AUDIO_EXTENSIONS = {
    ".mp3",
    ".wav",
    ".m4a",
    ".flac",
    ".aac",
    ".ogg",
    ".webm",
    ".mp4",
}
UPLOAD_CHUNK_SIZE_BYTES = 1024 * 1024


@meetings_router.post("/meeting/upload")
@limiter.limit("30/minute")
async def upload_audio(request: Request, file: UploadFile = File(...), current_user: User = Depends(get_current_user)):
    lower_name = (file.filename or "").lower()
    suffix = ".mp4" if lower_name.endswith(".mp.4") else Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED_AUDIO_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type: {suffix}",
        )

    user_folder = str(current_user.id) if current_user else "shared"
    unique_name = f"{uuid.uuid4().hex[:8]}_{file.filename}"
    is_s3 = storage_service.is_s3_configured()
    storage_key = f"audio/{user_folder}/{unique_name}" if is_s3 else unique_name
    content_type = file.content_type or mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream"

    upload_t0 = time.perf_counter()
    try:
        saved_key, size_bytes = await storage_service.stream_upload(
            file_obj=file,
            storage_key=storage_key,
            content_type=content_type,
            max_size_bytes=settings.max_upload_size_bytes,
        )
        upload_s = round(time.perf_counter() - upload_t0, 3)
        logger.info(
            "Upload completed in %.2fs | %.2f MB | file=%s",
            upload_s, size_bytes / (1024 * 1024), file.filename,
        )
    except ValueError as val_err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(val_err))
    except Exception as exc:
        err_msg = str(exc)
        if "540" in err_msg or "paused" in err_msg.lower():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Supabase Storage project is currently paused (HTTP 540). "
                    "Please visit your Supabase dashboard (https://supabase.com/dashboard) "
                    "and unpause your project, or set STORAGE_BACKEND=local in Backend/.env to use local storage."
                ),
            )
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to store uploaded file: {exc}")
    finally:
        await file.close()

    local_path = os.path.join(settings.upload_dir, saved_key)
    has_local = os.path.exists(local_path)

    return {
        "filename": file.filename,
        "stored_filename": unique_name,
        "storage_key": saved_key if (is_s3 and not has_local) else None,
        "audio_file_path": os.path.abspath(local_path) if has_local else None,
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / (1024 * 1024), 2),
    }


@meetings_router.post(
    "/meeting/presigned-upload-url",
    response_model=PresignedUploadResponse,
    summary="Get presigned S3 upload URL",
    description="Generate a presigned PUT URL allowing the client to upload meeting audio directly to cloud storage.",
)
@limiter.limit("60/minute")
async def get_presigned_upload_url_endpoint(
    request: Request,
    payload: PresignedUploadRequest,
    current_user: User = Depends(get_current_user),
):
    lower_name = (payload.filename or "").lower()
    suffix = ".mp4" if lower_name.endswith(".mp.4") else Path(payload.filename or "").suffix.lower()
    if suffix not in ALLOWED_AUDIO_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type: {suffix}",
        )

    if not storage_service.is_s3_configured():
        return PresignedUploadResponse(direct_upload_available=False)

    user_folder = str(current_user.id) if current_user else "shared"
    unique_key = f"audio/{user_folder}/{uuid.uuid4().hex[:8]}_{payload.filename}"
    content_type = payload.content_type or mimetypes.guess_type(payload.filename)[0] or "application/octet-stream"

    presigned_url = await storage_service.get_presigned_upload_url(
        storage_key=unique_key,
        content_type=content_type,
        expires_in=settings.s3_presigned_url_expire_seconds or 3600,
    )

    if not presigned_url:
        return PresignedUploadResponse(direct_upload_available=False)

    return PresignedUploadResponse(
        direct_upload_available=True,
        presigned_url=presigned_url,
        storage_key=unique_key,
        content_type=content_type,
    )


@meetings_router.post(
    "/meeting/resumable-upload-token",
    response_model=ResumableUploadTokenResponse,
    summary="Get Supabase TUS resumable-upload credentials",
    description=(
        "Returns the Supabase TUS endpoint URL and a short-lived auth token so the "
        "browser can upload meeting audio files of any size (1 GB+) directly to "
        "Supabase Storage using the TUS resumable-upload protocol, bypassing the "
        "FastAPI server entirely and avoiding memory/timeout limits."
    ),
)
@limiter.limit("60/minute")
async def get_resumable_upload_token(
    request: Request,
    payload: ResumableUploadTokenRequest,
    current_user: User = Depends(get_current_user),
):
    """Issue a Supabase TUS upload token for direct browser → Supabase Storage uploads."""
    tus_endpoint = settings.supabase_tus_endpoint
    bucket = settings.s3_bucket_name.strip() if settings.s3_bucket_name else ""

    if not tus_endpoint or not bucket:
        return ResumableUploadTokenResponse(resumable_upload_available=False)

    lower_name = (payload.filename or "").lower()
    suffix = ".mp4" if lower_name.endswith(".mp.4") else Path(payload.filename or "").suffix.lower()
    if suffix not in ALLOWED_AUDIO_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type: {suffix}",
        )

    user_folder = str(current_user.id) if current_user else "shared"
    storage_key = f"audio/{user_folder}/{uuid.uuid4().hex[:8]}_{payload.filename}"
    content_type = (
        payload.content_type
        or mimetypes.guess_type(payload.filename or "")[0]
        or "application/octet-stream"
    )

    # Extract the raw JWT from the Authorization header so the browser can
    # forward it to Supabase's TUS endpoint unchanged.
    auth_header = request.headers.get("Authorization", "")
    raw_token = auth_header.removeprefix("Bearer ").strip()
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authorization token",
        )

    return ResumableUploadTokenResponse(
        resumable_upload_available=True,
        tus_endpoint=tus_endpoint,
        auth_token=raw_token,
        storage_key=storage_key,
        bucket_name=bucket,
        content_type=content_type,
    )


@meetings_router.post(
    "/transcribe/live-chunk",
    response_model=LiveTranscriptionChunkResponse,
    summary="Transcribe audio chunk for live feedback",
    description="Transcribe an in-browser live audio recording chunk (WebM/MP4/WAV) to stream real-time text feedback.",
)
@limiter.limit("60/minute")
async def transcribe_live_chunk_endpoint(
    request: Request,
    file: UploadFile = File(...),
    prompt: Optional[str] = Query(default=None, description="Previous transcript context prompt"),
    current_user: User = Depends(get_current_user),
):
    """Receive a short audio chunk from the browser and return transcribed text in real-time."""
    from agents.transcription import transcribe_audio_chunk

    lower_name = (file.filename or "").lower()
    suffix = ".mp4" if lower_name.endswith(".mp.4") else Path(file.filename or "").suffix.lower()
    if suffix and suffix not in ALLOWED_AUDIO_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file type: {suffix}",
        )

    content = await file.read()
    await file.close()

    if not content:
        return LiveTranscriptionChunkResponse(text="", is_final=True, chunk_size_bytes=0)

    # Restrict chunk size to 10 MB to prevent abuse
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Live audio chunk exceeds maximum 10 MB limit",
        )

    text = transcribe_audio_chunk(
        audio_bytes=content,
        filename=file.filename or "chunk.webm",
        prompt=prompt,
    )

    return LiveTranscriptionChunkResponse(
        text=text,
        is_final=True,
        chunk_size_bytes=len(content),
    )


async def _process_job(job_id: str, payload: ProcessMeetingRequest, user_id: str | None = None):
    """Background task: run the multi-agent pipeline and persist status in DB."""
    await create_processing_job(job_id, user_id=user_id)

    local_temp_path = None
    try:
        audio_path_to_use = payload.audio_file_path
        storage_key_to_use = payload.storage_key

        # If audio was uploaded directly to cloud storage, download it to temp disk for Whisper/FFmpeg
        if storage_key_to_use and (not audio_path_to_use or not os.path.exists(audio_path_to_use)):
            from db.database import update_job_progress
            await update_job_progress(job_id, "downloading")
            dl_t0 = time.perf_counter()
            os.makedirs(settings.upload_dir, exist_ok=True)
            local_temp_path = os.path.join(
                settings.upload_dir,
                f"s3_temp_{uuid.uuid4().hex[:8]}_{payload.audio_filename}",
            )
            download_ok = await storage_service.download_file(storage_key_to_use, local_temp_path)
            dl_s = round(time.perf_counter() - dl_t0, 3)
            if not download_ok or not os.path.exists(local_temp_path):
                raise RuntimeError(f"Failed to retrieve audio from object storage: {storage_key_to_use}")
            logger.info(
                "Download from object storage completed in %.2fs | key=%s",
                dl_s, storage_key_to_use,
            )
            await update_job_progress(job_id, "extracting_audio", timing_key="download_seconds", duration_s=dl_s)
            audio_path_to_use = local_temp_path

        phase_start = time.perf_counter()
        state = await arun_meeting_agent(
            audio_path_to_use,
            payload.audio_filename,
            user_id=user_id,
            job_id=job_id,
            storage_key=storage_key_to_use,
        )

        completed_nodes = ["upload"] + (state.completed_nodes or [])

        if not state.meeting_id:
            err_details = state.errors if state.errors else ["Pipeline finished without persisting a meeting record."]
            logger.error("Pipeline did not persist meeting for job %s. Errors: %s", job_id, err_details)
            await update_processing_job(
                job_id,
                status="failed",
                completed_nodes=completed_nodes,
                errors=err_details,
                completed_at=datetime.now(timezone.utc),
            )
            return

        async with AsyncSessionLocal() as session:
            meeting = await session.get(Meeting, state.meeting_id)
            if not meeting:
                raise RuntimeError(f"Meeting not found after pipeline run: {state.meeting_id}")

            action_items_count = (
                await session.execute(select(func.count(DBActionItem.id)).where(DBActionItem.meeting_id == meeting.id))
            ).scalar_one()
            decisions_count = (
                await session.execute(select(func.count(Decision.id)).where(Decision.meeting_id == meeting.id))
            ).scalar_one()
            participants_count = (
                await session.execute(select(func.count(Participant.id)).where(Participant.meeting_id == meeting.id))
            ).scalar_one()

        completed_at = datetime.now(timezone.utc)
        total_duration_ms = int((time.perf_counter() - phase_start) * 1000)

        await update_processing_job(
            job_id,
            status="completed",
            completed_nodes=completed_nodes,
            errors=state.errors,
            meeting_id=meeting.id,
            completed_at=completed_at,
            duration_ms=total_duration_ms,
            title=meeting.title,
            short_summary=meeting.short_summary,
            action_items_count=int(action_items_count or 0),
            decisions_count=int(decisions_count or 0),
            participants_count=int(participants_count or 0),
            jira_tickets_created=0,
            calendar_event_id=None,
            notifications_sent=0,
        )
        if user_id:
            await invalidate_meetings_list(user_id)
            await invalidate_user_analytics(user_id)
    except Exception as exc:
        logger.exception("Processing job failed with unexpected error")
        await update_processing_job(
            job_id,
            status="failed",
            completed_nodes=["upload"],
            errors=[f"Pipeline processing error: {exc}"],
            completed_at=datetime.now(timezone.utc),
        )
    finally:
        # Clean up temporary S3 download scratch file
        if local_temp_path and os.path.exists(local_temp_path):
            try:
                os.remove(local_temp_path)
            except OSError:
                pass
        # Clean up local upload path if delete_audio_after_processing is set
        elif payload.audio_file_path and settings.delete_audio_after_processing and os.path.exists(payload.audio_file_path):
            try:
                os.remove(payload.audio_file_path)
            except OSError:
                pass


@meetings_router.post("/meetings/process")
async def process_meeting(
    request: ProcessMeetingRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
):
    if not request.storage_key:
        if not request.audio_file_path or not os.path.exists(request.audio_file_path):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Audio file not found")

    job_id = str(uuid.uuid4())
    user_id = current_user.id

    from core.queue import enqueue_meeting_job
    enqueued = await enqueue_meeting_job(job_id, request.model_dump(), user_id=user_id)
    if not enqueued:
        background_tasks.add_task(_process_job, job_id, request, user_id=user_id)

    return {"job_id": job_id, "message": "Meeting processing started.", "status": "processing"}


@meetings_router.get("/meetings/status/{job_id}")
async def get_processing_status(job_id: str, current_user: User = Depends(get_current_user)):
    """Return the current processing job status from the database."""
    job = await get_processing_job(job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found")
    if job.get("user_id") and job["user_id"] != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view this job status.",
        )
    return job


@meetings_router.websocket("/meetings/ws/{job_id}")
async def meeting_ws_progress(websocket: WebSocket, job_id: str):
    """Real-time pipeline progress events over WebSocket with fallback keepalive."""
    await ws_manager.connect(job_id, websocket)
    try:
        current_job = await get_processing_job(job_id)
        if current_job:
            await websocket.send_json({
                "event": "initial_state",
                "job_id": job_id,
                **current_job,
            })

        while True:
            try:
                data = await asyncio.wait_for(websocket.receive_text(), timeout=25.0)
                if data == "ping":
                    await websocket.send_text("pong")
            except asyncio.TimeoutError:
                await websocket.send_json({"event": "ping", "job_id": job_id})
    except WebSocketDisconnect:
        logger.info("WebSocket client disconnected for job %s", job_id)
    except Exception as exc:
        logger.debug("WebSocket error for job %s: %s", job_id, exc)
    finally:
        await ws_manager.disconnect(job_id, websocket)


@meetings_router.get("/meetings", response_model=list[MeetingListItem])
async def list_meetings(
    response: Response,
    limit: int = Query(default=20, ge=1, le=100, description="Max meetings to return per page"),
    offset: int = Query(default=0, ge=0, description="Offset cursor for pagination"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    user_filter = (Meeting.user_id == current_user.id) | (Meeting.user_id.is_(None))

    _ck = key_meetings_list(current_user.id, limit, offset)
    cached = await cache_get(_ck)
    if cached is not None:
        response.headers["X-Total-Count"] = str(cached.get("total", 0))
        response.headers["X-Page-Limit"]  = str(limit)
        response.headers["X-Page-Offset"] = str(offset)
        response.headers["X-Cache"] = "HIT"
        return [MeetingListItem(**m) for m in cached["items"]]

    total_count = (
        await db.execute(select(func.count(Meeting.id)).where(user_filter))
    ).scalar_one()

    stmt = (
        select(Meeting, func.count(DBActionItem.id).label("action_items_count"))
        .outerjoin(DBActionItem, DBActionItem.meeting_id == Meeting.id)
        .where(user_filter)
        .group_by(Meeting.id)
        .order_by(Meeting.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await db.execute(stmt)).all()

    response.headers["X-Total-Count"] = str(total_count)
    response.headers["X-Page-Limit"] = str(limit)
    response.headers["X-Page-Offset"] = str(offset)
    response.headers["X-Cache"] = "MISS"

    items = [
        MeetingListItem(
            id=meeting.id,
            title=meeting.title,
            audio_filename=meeting.audio_filename,
            duration_minutes=meeting.duration_minutes,
            short_summary=meeting.short_summary,
            action_items_count=count or 0,
            created_at=meeting.created_at,
        )
        for meeting, count in rows
    ]
    await cache_set(_ck, {"total": total_count, "items": [i.model_dump() for i in items]}, ttl=TTL_MEETING_LIST)
    return items


@meetings_router.get("/meetings/{meeting_id}", response_model=MeetingDetailResponse)
async def get_meeting_details(
    meeting_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    action_items = (
        await db.execute(select(DBActionItem).where(DBActionItem.meeting_id == meeting_id).order_by(DBActionItem.created_at))
    ).scalars().all()
    decisions = (await db.execute(select(Decision).where(Decision.meeting_id == meeting_id))).scalars().all()
    participants = (await db.execute(select(Participant).where(Participant.meeting_id == meeting_id))).scalars().all()
    notifications = (
        await db.execute(select(NotificationLog).where(NotificationLog.meeting_id == meeting_id).order_by(NotificationLog.created_at.desc()))
    ).scalars().all()

    return MeetingDetailResponse(
        meeting=MeetingRow.model_validate(meeting),
        action_items=[ActionItemRow.model_validate(item) for item in action_items],
        decisions=[DecisionRow.model_validate(decision) for decision in decisions],
        participants=[ParticipantRow.model_validate(participant) for participant in participants],
        notifications=[NotificationLogRow.model_validate(notification) for notification in notifications],
    )


@meetings_router.get("/meetings/{meeting_id}/export/pdf")
async def export_meeting_pdf(
    meeting_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Export a meeting's intelligence summary, action items, and decisions as a formatted PDF."""
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    action_items = (
        await db.execute(
            select(DBActionItem).where(DBActionItem.meeting_id == meeting_id).order_by(DBActionItem.created_at)
        )
    ).scalars().all()
    decisions = (
        await db.execute(
            select(Decision).where(Decision.meeting_id == meeting_id).order_by(Decision.created_at)
        )
    ).scalars().all()
    participants = (
        await db.execute(
            select(Participant).where(Participant.meeting_id == meeting_id).order_by(Participant.name)
        )
    ).scalars().all()

    pdf_bytes = generate_meeting_pdf(
        meeting=meeting,
        action_items=action_items,
        decisions=decisions,
        participants=participants,
    )

    safe_title = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in (meeting.title or "meeting")).strip("_")
    filename = f"{safe_title[:40]}_{meeting.id[:8]}_summary.pdf"

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(len(pdf_bytes)),
        },
    )


@meetings_router.patch("/meetings/{meeting_id}/action-items/{item_id}", response_model=ActionItemRow)
async def update_action_item(
    meeting_id: str,
    item_id: str,
    payload: UpdateActionItemRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    item = await db.get(DBActionItem, item_id)
    if not item or item.meeting_id != meeting_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Action item not found")
    item.status = payload.status.value if isinstance(payload.status, ActionItemStatus) else str(payload.status)
    await db.flush()
    await invalidate_user_analytics(current_user.id)
    return ActionItemRow.model_validate(item)


@meetings_router.patch("/meetings/{meeting_id}/participants/{participant_id}", response_model=ParticipantRow)
async def update_participant_email(
    meeting_id: str,
    participant_id: str,
    email: str = Query(..., min_length=3),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    participant = await db.get(Participant, participant_id)
    if not participant or participant.meeting_id != meeting_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Participant not found")
    participant.email = email
    await db.flush()
    return ParticipantRow.model_validate(participant)


@meetings_router.delete("/meetings/{meeting_id}")
async def delete_meeting(
    meeting_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)
    await db.delete(meeting)
    await db.flush()
    await invalidate_meetings_list(current_user.id)
    await invalidate_user_analytics(current_user.id)
    return {"deleted": True, "meeting_id": meeting_id}


@meetings_router.post("/meetings/{meeting_id}/send/email")
async def send_email(
    meeting_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Send personalised emails to all participants who have email addresses stored."""
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    action_items_rows = (
        await db.execute(select(DBActionItem).where(DBActionItem.meeting_id == meeting_id))
    ).scalars().all()
    participants = (
        await db.execute(select(Participant).where(Participant.meeting_id == meeting_id))
    ).scalars().all()

    participant_emails: dict[str, str] = {
        p.name: p.email
        for p in participants
        if p.email
    }

    if not participant_emails:
        return {
            "message": "No participant emails configured. Update participant emails first.",
            "sent": 0,
            "failed": 0,
        }

    action_items = [
        ActionItemSchema(
            description=i.description,
            owner=i.owner,
            due_date=i.due_date,
            priority=Priority(i.priority),
        )
        for i in action_items_rows
    ]

    result = await send_email_for_meeting(
        meeting_id=meeting_id,
        meeting_title=meeting.title,
        short_summary=meeting.short_summary,
        all_action_items=action_items,
        participant_emails=participant_emails,
        user_id=current_user.id,
    )
    return {
        "message": f"Email dispatch complete — sent: {result['sent']}, failed: {result['failed']}",
        "sent": result["sent"],
        "failed": result["failed"],
    }


@meetings_router.post("/meetings/{meeting_id}/send/slack")
async def send_slack(
    meeting_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Post meeting summary and action items to the configured Slack channel."""
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    action_items_rows = (
        await db.execute(select(DBActionItem).where(DBActionItem.meeting_id == meeting_id))
    ).scalars().all()
    decisions_count = (
        await db.execute(select(func.count(Decision.id)).where(Decision.meeting_id == meeting_id))
    ).scalar_one()
    participants = (
        await db.execute(select(Participant).where(Participant.meeting_id == meeting_id))
    ).scalars().all()

    action_items = [
        ActionItemSchema(
            description=i.description,
            owner=i.owner,
            due_date=i.due_date,
            priority=Priority(i.priority),
        )
        for i in action_items_rows
    ]

    result = await send_slack_for_meeting(
        meeting_id=meeting_id,
        meeting_title=meeting.title,
        short_summary=meeting.short_summary,
        action_items=action_items,
        participants=[p.name for p in participants],
        decisions_count=int(decisions_count or 0),
        duration_minutes=meeting.duration_minutes,
        user_id=current_user.id,
    )

    if not result["success"]:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Slack dispatch failed: {result['error']}",
        )
    return {"message": "Slack notification sent successfully.", "sent": 1, "failed": 0}


@meetings_router.post("/meetings/{meeting_id}/send/jira")
async def send_jira(
    meeting_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create Jira tickets for all action items in this meeting."""
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    action_items_rows = (
        await db.execute(select(DBActionItem).where(DBActionItem.meeting_id == meeting_id))
    ).scalars().all()

    if not action_items_rows:
        return {"message": "No action items found for this meeting.", "sent": 0, "failed": 0, "created": []}

    # Policy gate: do not dispatch items that are flagged for review
    dispatchable_rows = [i for i in action_items_rows if not getattr(i, "needs_review", False)]
    flagged_count = len(action_items_rows) - len(dispatchable_rows)

    if not dispatchable_rows:
        return {
            "message": f"All {len(action_items_rows)} action items are flagged for human review. Please review and resolve items before dispatching to Jira.",
            "sent": 0,
            "failed": 0,
            "flagged_for_review": flagged_count,
            "created": [],
        }

    action_items = [
        ActionItemSchema(
            description=i.description,
            owner=i.owner,
            due_date=i.due_date,
            priority=Priority(i.priority),
        )
        for i in dispatchable_rows
    ]

    try:
        result = await send_jira_for_meeting(
            meeting_id=meeting_id,
            action_items=action_items,
            user_id=current_user.id,
            session=db,
        )
        for idx, row in enumerate(dispatchable_rows):
            if idx < len(result.get("created", [])):
                row.jira_ticket_id = result["created"][idx]
            elif idx < len(result.get("skipped", [])):
                row.jira_ticket_id = result["skipped"][idx]
        await db.commit()
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))

    return {
        "message": f"Jira dispatch complete — created: {len(result['created'])}, skipped: {len(result.get('skipped', []))}, failed: {len(result['failed'])}",
        "sent": len(result["created"]),
        "skipped": len(result.get("skipped", [])),
        "failed": len(result["failed"]),
        "created": result["created"],
    }


@meetings_router.post("/meetings/{meeting_id}/send/calendar")
async def send_calendar(
    meeting_id: str,
    days_from_now: int = Query(7, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Book a follow-up Google Calendar event for all participants."""
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    participants = (
        await db.execute(select(Participant).where(Participant.meeting_id == meeting_id))
    ).scalars().all()

    participant_names = [p.name for p in participants]
    participant_emails = [p.email for p in participants if p.email]

    result = await send_calendar_for_meeting(
        meeting_id=meeting_id,
        meeting_title=meeting.title,
        participants=participant_names,
        emails=participant_emails,
        days_from_now=days_from_now,
        user_id=current_user.id,
        session=db,
    )

    if result.get("error"):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Calendar dispatch failed: {result['error']}",
        )

    return {
        "message": f"Calendar follow-up booked for {days_from_now} day(s) from now.",
        "sent": 1,
        "failed": 0,
        "event_id": result.get("event_id"),
        "event_url": result.get("event_url"),
    }


@meetings_router.post("/meetings/{meeting_id}/dispatch", response_model=DispatchMeetingResponse)
async def dispatch_meeting(
    meeting_id: str,
    payload: DispatchMeetingRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Human-in-the-Loop Batch Dispatch: Send meeting intelligence to approved external tools."""
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    results: dict[str, Any] = {}
    requested_channels = set(payload.channels or [])

    # 1. Slack
    if "slack" in requested_channels:
        try:
            action_items_rows = (
                await db.execute(select(DBActionItem).where(DBActionItem.meeting_id == meeting_id))
            ).scalars().all()
            decisions_count = (
                await db.execute(select(func.count(Decision.id)).where(Decision.meeting_id == meeting_id))
            ).scalar_one()
            participants = (
                await db.execute(select(Participant).where(Participant.meeting_id == meeting_id))
            ).scalars().all()

            action_items = [
                ActionItemSchema(
                    description=i.description,
                    owner=i.owner,
                    due_date=i.due_date,
                    priority=Priority(i.priority),
                )
                for i in action_items_rows
            ]

            slack_res = await send_slack_for_meeting(
                meeting_id=meeting_id,
                meeting_title=meeting.title,
                short_summary=meeting.short_summary,
                action_items=action_items,
                participants=[p.name for p in participants],
                decisions_count=int(decisions_count or 0),
                duration_minutes=meeting.duration_minutes,
                user_id=current_user.id,
                session=db,
            )
            results["slack"] = {
                "status": "sent" if slack_res["success"] else "failed",
                "is_duplicate": slack_res.get("is_duplicate", False),
                "message": "Slack notification sent successfully." if slack_res["success"] else slack_res.get("error", "Slack dispatch failed"),
            }
        except Exception as exc:
            results["slack"] = {"status": "failed", "message": str(exc)}

    # 2. Jira
    if "jira" in requested_channels:
        try:
            action_items_rows = (
                await db.execute(select(DBActionItem).where(DBActionItem.meeting_id == meeting_id))
            ).scalars().all()

            if not action_items_rows:
                results["jira"] = {
                    "status": "skipped",
                    "created_count": 0,
                    "skipped_count": 0,
                    "failed_count": 0,
                    "message": "No action items found for Jira ticket creation.",
                    "created": [],
                    "skipped": [],
                }
            else:
                action_items = [
                    ActionItemSchema(
                        description=i.description,
                        owner=i.owner,
                        due_date=i.due_date,
                        priority=Priority(i.priority),
                    )
                    for i in action_items_rows
                ]
                jira_res = await send_jira_for_meeting(
                    meeting_id=meeting_id,
                    action_items=action_items,
                    user_id=current_user.id,
                    session=db,
                )
                created_keys = jira_res.get("created", [])
                skipped_keys = jira_res.get("skipped", [])
                for idx, row in enumerate(action_items_rows):
                    if idx < len(created_keys):
                        row.jira_ticket_id = created_keys[idx]
                    elif idx < len(skipped_keys):
                        row.jira_ticket_id = skipped_keys[idx]
                await db.commit()

                results["jira"] = {
                    "status": "sent" if (created_keys or skipped_keys) else ("failed" if jira_res["failed"] else "skipped"),
                    "created_count": len(created_keys),
                    "skipped_count": len(skipped_keys),
                    "failed_count": len(jira_res.get("failed", [])),
                    "message": f"Jira dispatch complete: {len(created_keys)} created, {len(skipped_keys)} skipped (idempotent duplicate).",
                    "created": created_keys,
                    "skipped": skipped_keys,
                }
        except Exception as exc:
            results["jira"] = {"status": "failed", "message": str(exc)}

    # 3. Calendar
    if "calendar" in requested_channels:
        try:
            participants = (
                await db.execute(select(Participant).where(Participant.meeting_id == meeting_id))
            ).scalars().all()
            cal_res = await send_calendar_for_meeting(
                meeting_id=meeting_id,
                meeting_title=meeting.title,
                participants=[p.name for p in participants],
                emails=[p.email for p in participants if p.email],
                days_from_now=payload.days_from_now,
                user_id=current_user.id,
                session=db,
            )
            results["calendar"] = {
                "status": "sent" if not cal_res.get("error") else "failed",
                "is_duplicate": cal_res.get("is_duplicate", False),
                "event_id": cal_res.get("event_id"),
                "event_url": cal_res.get("event_url"),
                "message": f"Calendar follow-up booked for {payload.days_from_now} day(s) from now." if not cal_res.get("error") else cal_res.get("error"),
            }
        except Exception as exc:
            results["calendar"] = {"status": "failed", "message": str(exc)}

    # 4. Email
    if "email" in requested_channels:
        try:
            action_items_rows = (
                await db.execute(select(DBActionItem).where(DBActionItem.meeting_id == meeting_id))
            ).scalars().all()
            participants = (
                await db.execute(select(Participant).where(Participant.meeting_id == meeting_id))
            ).scalars().all()
            participant_emails = {p.name: p.email for p in participants if p.email}
            if not participant_emails:
                results["email"] = {
                    "status": "skipped",
                    "sent_count": 0,
                    "skipped_count": 0,
                    "failed_count": 0,
                    "message": "No participant email addresses configured.",
                }
            else:
                action_items = [
                    ActionItemSchema(
                        description=i.description,
                        owner=i.owner,
                        due_date=i.due_date,
                        priority=Priority(i.priority),
                    )
                    for i in action_items_rows
                ]
                email_res = await send_email_for_meeting(
                    meeting_id=meeting_id,
                    meeting_title=meeting.title,
                    short_summary=meeting.short_summary,
                    all_action_items=action_items,
                    participant_emails=participant_emails,
                    user_id=current_user.id,
                    session=db,
                )
                sent_cnt = email_res.get("sent", 0)
                skip_cnt = email_res.get("skipped", 0)
                fail_cnt = email_res.get("failed", 0)
                results["email"] = {
                    "status": "sent" if (sent_cnt > 0 or skip_cnt > 0) else "failed",
                    "sent_count": sent_cnt,
                    "skipped_count": skip_cnt,
                    "failed_count": fail_cnt,
                    "message": f"Email dispatch complete — sent: {sent_cnt}, skipped: {skip_cnt}, failed: {fail_cnt}",
                }
        except Exception as exc:
            results["email"] = {"status": "failed", "message": str(exc)}

    return DispatchMeetingResponse(
        meeting_id=meeting_id,
        results=results,
    )


@meetings_router.get("/meetings/{meeting_id}/audio")
async def stream_meeting_audio(
    meeting_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Stream the audio file associated with a meeting for playback in the frontend audio player."""
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    if getattr(meeting, "audio_storage_key", None):
        presigned_url = await storage_service.get_presigned_url(meeting.audio_storage_key)
        if presigned_url:
            return RedirectResponse(
                url=presigned_url,
                status_code=status.HTTP_307_TEMPORARY_REDIRECT,
                headers={"Cache-Control": "private, max-age=3600"},
            )

    possible_paths = []
    if getattr(meeting, "audio_storage_key", None):
        possible_paths.append(os.path.join(settings.upload_dir, meeting.audio_storage_key))

    possible_paths.append(os.path.join(settings.upload_dir, meeting.audio_filename))
    if os.path.exists(settings.upload_dir):
        for fname in os.listdir(settings.upload_dir):
            if fname.endswith(meeting.audio_filename) or meeting.audio_filename in fname:
                possible_paths.insert(0, os.path.join(settings.upload_dir, fname))

    found_path = None
    for path in possible_paths:
        if os.path.exists(path) and os.path.isfile(path):
            found_path = path
            break

    if not found_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Audio file for meeting '{meeting.title}' is not available on server disk or object storage.",
        )

    ext = Path(found_path).suffix.lower()
    media_types = {
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".m4a": "audio/mp4",
        ".flac": "audio/flac",
        ".ogg": "audio/ogg",
        ".webm": "audio/webm",
        ".mp4": "video/mp4",
    }
    media_type = media_types.get(ext, "application/octet-stream")

    return FileResponse(
        path=found_path,
        media_type=media_type,
        filename=meeting.audio_filename,
        headers={"Accept-Ranges": "bytes"},
    )


@meetings_router.post("/meetings/{meeting_id}/speakers")
async def update_speaker_mapping(
    meeting_id: str,
    payload: dict[str, str],
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update speaker label mappings (e.g. SPEAKER_00 -> 'Alice Chen') and rewrite diarized transcript."""
    stmt = select(Meeting).where(Meeting.id == meeting_id)
    meeting = (await db.execute(stmt)).scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    stmt_parts = select(Participant).where(Participant.meeting_id == meeting_id)
    existing_parts = (await db.execute(stmt_parts)).scalars().all()
    part_map = {p.speaker_label: p for p in existing_parts if p.speaker_label}

    for speaker_key, resolved_name in payload.items():
        clean_key = speaker_key.strip()
        clean_name = resolved_name.strip()
        if not clean_name:
            continue

        if clean_key in part_map:
            part_map[clean_key].name = clean_name
        else:
            new_p = Participant(
                meeting_id=meeting_id,
                name=clean_name,
                speaker_label=clean_key,
            )
            db.add(new_p)

        if meeting.diarized_transcript:
            meeting.diarized_transcript = meeting.diarized_transcript.replace(
                f"{clean_key}:", f"{clean_name}:"
            )

    await db.commit()
    await db.refresh(meeting)

    stmt_updated_parts = select(Participant).where(Participant.meeting_id == meeting_id)
    updated_parts = (await db.execute(stmt_updated_parts)).scalars().all()

    return {
        "meeting_id": meeting_id,
        "diarized_transcript": meeting.diarized_transcript,
        "participants": [
            {
                "id": p.id,
                "name": p.name,
                "email": p.email,
                "speaker_label": p.speaker_label,
            }
            for p in updated_parts
        ],
    }


# =============================================================================
# Public Share Links (Unauthenticated Stakeholder Access)
# =============================================================================

@meetings_router.post(
    "/meetings/{meeting_id}/share",
    response_model=ShareLinkResponse,
    summary="Create or update public share link for a meeting",
)
async def create_or_update_share_link(
    meeting_id: str,
    payload: Optional[ShareLinkCreateRequest] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Generate or update an unauthenticated public share link with optional expiration."""
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    if not meeting.share_token:
        meeting.share_token = f"sh_{secrets.token_urlsafe(18)}"

    if payload and payload.expires_in_days:
        meeting.share_token_expires_at = datetime.now(timezone.utc) + timedelta(days=payload.expires_in_days)
    elif payload and payload.expires_in_days is None:
        meeting.share_token_expires_at = None

    meeting.is_publicly_shared = True
    await db.commit()
    await db.refresh(meeting)

    share_url = f"/share/{meeting.share_token}"
    logger.info("Public share link active for meeting %s (token: %s)", meeting.id, meeting.share_token)

    return ShareLinkResponse(
        meeting_id=meeting.id,
        share_token=meeting.share_token,
        share_url=share_url,
        is_publicly_shared=meeting.is_publicly_shared,
        expires_at=meeting.share_token_expires_at,
    )


@meetings_router.get(
    "/meetings/{meeting_id}/share",
    response_model=ShareLinkResponse,
    summary="Get current share link status for a meeting",
)
async def get_meeting_share_link(
    meeting_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Retrieve the current share link status and URL for the specified meeting."""
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    share_url = f"/share/{meeting.share_token}" if meeting.share_token else None
    return ShareLinkResponse(
        meeting_id=meeting.id,
        share_token=meeting.share_token,
        share_url=share_url,
        is_publicly_shared=bool(meeting.is_publicly_shared),
        expires_at=meeting.share_token_expires_at,
    )


@meetings_router.delete(
    "/meetings/{meeting_id}/share",
    summary="Revoke public share link for a meeting",
)
async def revoke_meeting_share_link(
    meeting_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Deactivate public sharing for a meeting immediately."""
    meeting = await db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found")
    verify_meeting_ownership(meeting, current_user)

    meeting.is_publicly_shared = False
    await db.commit()
    logger.info("Public share link revoked for meeting %s", meeting.id)
    return {
        "meeting_id": meeting_id,
        "is_publicly_shared": False,
        "message": "Share link revoked successfully",
    }


@meetings_router.get(
    "/public/share/{share_token}",
    response_model=PublicMeetingResponse,
    summary="Retrieve sanitized meeting details using an unauthenticated public share link",
)
async def get_public_meeting_by_token(
    share_token: str,
    db: AsyncSession = Depends(get_db),
):
    """Unauthenticated public endpoint for stakeholders to view shared meeting details."""
    query = select(Meeting).where(Meeting.share_token == share_token)
    result = await db.execute(query)
    meeting = result.scalar_one_or_none()

    if not meeting or not meeting.is_publicly_shared:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This share link is inactive or invalid.",
        )

    now = datetime.now(timezone.utc)
    if meeting.share_token_expires_at and now > meeting.share_token_expires_at:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This share link has expired.",
        )

    # Load child entities
    action_items_result = await db.execute(
        select(DBActionItem).where(DBActionItem.meeting_id == meeting.id)
    )
    action_items = action_items_result.scalars().all()

    decisions_result = await db.execute(
        select(Decision).where(Decision.meeting_id == meeting.id)
    )
    decisions = decisions_result.scalars().all()

    participants_result = await db.execute(
        select(Participant).where(Participant.meeting_id == meeting.id)
    )
    participants = participants_result.scalars().all()

    audio_stream_url = f"/api/public/share/{share_token}/audio"

    return PublicMeetingResponse(
        title=meeting.title,
        audio_filename=meeting.audio_filename,
        duration_minutes=meeting.duration_minutes,
        short_summary=meeting.short_summary,
        detailed_summary=meeting.detailed_summary,
        transcript=meeting.transcript,
        diarized_transcript=meeting.diarized_transcript,
        transcript_words=meeting.transcript_words,
        action_items=[ActionItemRow.model_validate(a) for a in action_items],
        decisions=[DecisionRow.model_validate(d) for d in decisions],
        participants=[ParticipantRow.model_validate(p) for p in participants],
        created_at=meeting.created_at,
        audio_stream_url=audio_stream_url,
        expires_at=meeting.share_token_expires_at,
        is_expired=False,
    )


@meetings_router.get(
    "/public/share/{share_token}/audio",
    summary="Stream meeting audio for a valid public share link without authentication",
)
async def stream_public_share_audio(
    share_token: str,
    db: AsyncSession = Depends(get_db),
):
    """Stream audio for a shared meeting directly via S3 presigned URL or local disk."""
    query = select(Meeting).where(Meeting.share_token == share_token)
    result = await db.execute(query)
    meeting = result.scalar_one_or_none()

    if not meeting or not meeting.is_publicly_shared:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share link is invalid or disabled.",
        )

    now = datetime.now(timezone.utc)
    if meeting.share_token_expires_at and now > meeting.share_token_expires_at:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Share link has expired.",
        )

    # 1. Presigned S3/Supabase URL
    if getattr(meeting, "audio_storage_key", None):
        presigned_url = await storage_service.get_presigned_url(meeting.audio_storage_key)
        if presigned_url:
            return RedirectResponse(
                url=presigned_url,
                status_code=status.HTTP_307_TEMPORARY_REDIRECT,
                headers={"Cache-Control": "private, max-age=3600"},
            )

    # 2. Local fallback
    possible_paths = []
    if getattr(meeting, "audio_storage_key", None):
        possible_paths.append(os.path.join(settings.upload_dir, meeting.audio_storage_key))

    possible_paths.append(os.path.join(settings.upload_dir, meeting.audio_filename))
    if os.path.exists(settings.upload_dir):
        for fname in os.listdir(settings.upload_dir):
            if fname.endswith(meeting.audio_filename) or meeting.audio_filename in fname:
                possible_paths.insert(0, os.path.join(settings.upload_dir, fname))

    found_path = None
    for path in possible_paths:
        if os.path.exists(path) and os.path.isfile(path):
            found_path = path
            break

    if not found_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Audio recording for meeting '{meeting.title}' is not available.",
        )

    ext = Path(found_path).suffix.lower()
    media_types = {
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".m4a": "audio/mp4",
        ".flac": "audio/flac",
        ".ogg": "audio/ogg",
        ".webm": "audio/webm",
        ".mp4": "video/mp4",
    }
    media_type = media_types.get(ext, "application/octet-stream")

    return FileResponse(
        path=found_path,
        media_type=media_type,
        filename=meeting.audio_filename,
        headers={
            "Accept-Ranges": "bytes",
            "Cache-Control": "public, max-age=3600",
        },
    )


@meetings_router.get("/health/detailed", tags=["health"])
async def detailed_health_check(db: AsyncSession = Depends(get_db)):
    """Comprehensive system observability endpoint checking database & Groq connectivity."""
    db_healthy = False
    db_error = None
    try:
        await db.execute(select(1))
        db_healthy = True
    except Exception as exc:
        db_error = str(exc)

    groq_configured = bool(settings.groq_api_key and settings.groq_api_key.strip())
    overall = "healthy" if (db_healthy and groq_configured) else "degraded"

    return {
        "status": overall,
        "version": settings.app_version,
        "database": {
            "connected": db_healthy,
            "error": db_error,
        },
        "groq_api": {
            "configured": groq_configured,
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
