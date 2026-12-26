"""FastAPI router for e-learning vertical endpoints.

Management endpoints (enrollments, content, tokens) require admin or ingest scope.
The query endpoint authenticates via JWT dashboard token (not API key).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import httpx
import jwt
import structlog
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vektra_learn.query import (
    CourseQueryRequest,
    build_course_query,
    pipeline_response_to_course_response,
)
from vektra_learn.service import (
    ContentIngestRequest,
    EnrollmentRequest,
    EnrollmentResponse,
    LearnService,
    TokenRequest,
    TokenResponse,
)
from vektra_learn.suggestions import (
    EMPTY as _NO_SUGGESTION,
)
from vektra_learn.suggestions import (
    RETRIEVAL_BUDGET_SHARE,
    RatingRequest,
    ReplayGuard,
    SuggestionRequest,
    SuggestionResponse,
    bounded,
    bump_counter,
    issue_rating_ref,
    make_suggestion,
    verify_rating_ref,
)
from vektra_shared.audit import log_event as _audit_log_event
from vektra_shared.auth import ApiKeyInfo, require_scope
from vektra_shared.errors import (
    ERR_LEARN_001,
    ERR_LEARN_002,
    ERR_LEARN_003,
    ERR_LEARN_004,
    ERR_LEARN_005,
    ERR_LEARN_006,
    ERR_LEARN_007,
    ERR_LEARN_008,
    ERR_LEARN_009,
    ErrorCategory,
    ErrorResponse,
    http_status_for,
)
from vektra_shared.namespace import (
    refuse_reserved_namespace,
    resolve_citations_enabled,
    resolve_grounding_mode,
    resolve_show_sources,
)
from vektra_shared.types import trace_from_dict

# Sentinel key_id for learn-originated conversations (JWT auth has no API key).
_LEARN_SENTINEL_KEY_ID = UUID("00000000-0000-0000-0000-000000000000")


def _resolve_request_id(request: Request) -> UUID:
    """Return ``request.state.request_id`` or synthesize a fallback ``uuid4()``.

    Always returns a UUID so audit logging never silently skips sensitive
    endpoints (NFR-007) when the request-id middleware misbehaves. Emits a
    structlog warning on the fallback path so misconfiguration is observable.
    """
    rid: UUID | None = getattr(request.state, "request_id", None)
    if rid is not None:
        return rid
    fallback = uuid4()
    structlog.get_logger(__name__).warning(
        "request_id_middleware_missing_fallback", fallback=str(fallback)
    )
    return fallback


router = APIRouter(prefix="/api/v1/learn", tags=["learn"])


async def _learn_sse_generator(
    stream: AsyncGenerator[Any, None],
    request: Request,
    conversation_id: str | None = None,
    *,
    analytics_service: Any | None = None,
    db_session_factory: Any | None = None,
    namespace: str = "default",
    store_traces: bool = False,
    show_sources: bool = True,
) -> AsyncGenerator[str, None]:
    """Format QueryChunk events as SSE lines for learn endpoint.

    The *show_sources* flag (FEAT-014) is attached to the ``sources`` event
    so the widget can decide whether to render citations for this response.
    The payload itself is always sent in full for analytics/debugging.
    """
    log = structlog.get_logger(__name__)
    try:
        async for chunk in stream:
            if await request.is_disconnected():
                break
            if chunk.type == "token":
                payload = json.dumps({"type": "token", "data": chunk.data})
                yield f"data: {payload}\n\n"
            elif chunk.type in ("sources", "error"):
                event: dict[str, Any] = {"type": chunk.type, "data": chunk.data}
                if chunk.type == "sources":
                    event["show_sources"] = show_sources
                payload = json.dumps(event)
                yield f"data: {payload}\n\n"
            elif chunk.type == "trace":
                # Persist trace (best-effort, BUG-013)
                if store_traces and analytics_service and db_session_factory:
                    try:
                        trace_obj = trace_from_dict(chunk.data)
                        async with db_session_factory() as sess:
                            await analytics_service.store_trace(
                                sess, trace_obj, namespace=namespace
                            )
                            await sess.commit()
                    except Exception:
                        log.warning("stream_trace_store_failed", exc_info=True)
            elif chunk.type == "done":
                if conversation_id:
                    meta = json.dumps(
                        {"type": "done", "data": {"conversation_id": conversation_id}}
                    )
                    yield f"data: {meta}\n\n"
                yield "data: [DONE]\n\n"
    finally:
        await stream.aclose()


_bearer = HTTPBearer(auto_error=False)


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------


def _resolve_and_validate_url(url: str) -> tuple[str, str]:
    """Resolve DNS once, validate IPs, return (safe_url, hostname).

    Prevents DNS rebinding by resolving the hostname to an IP, validating
    that the IP is not private/reserved, then building a URL that connects
    directly to the validated IP. The original hostname is returned so
    the caller can set the Host header for virtual-host routing.
    """
    parsed = urlparse(url)
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("URL has no hostname")
    try:
        addr_info = socket.getaddrinfo(
            hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM
        )
    except socket.gaierror as exc:
        raise ValueError(f"Cannot resolve hostname: {exc}") from exc
    if not addr_info:
        raise ValueError(f"Cannot resolve hostname: {hostname}")

    # Validate ALL resolved addresses (not just the first)
    for _family, _type, _proto, _canonname, sockaddr in addr_info:
        ip = ipaddress.ip_address(sockaddr[0])
        if ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local:
            raise ValueError(f"URL resolves to private/reserved address: {ip}")

    # Use first resolved IP to build a safe URL (prevents DNS rebinding)
    validated_ip = addr_info[0][4][0]
    port = f":{parsed.port}" if parsed.port else ""
    path = parsed.path or "/"
    query = f"?{parsed.query}" if parsed.query else ""
    safe_url = f"{parsed.scheme}://{validated_ip}{port}{path}{query}"
    return safe_url, hostname


class EnrollmentListResponse(BaseModel):
    items: list[EnrollmentResponse]
    count: int


class ContentIngestResponse(BaseModel):
    status: str
    namespace: str
    course_id: str
    metadata: dict[str, Any]
    document_id: str | None = None
    chunk_count: int | None = None


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------


def _get_service(request: Request) -> LearnService:
    """Retrieve LearnService from app state."""
    svc: LearnService | None = getattr(request.app.state, "learn_service", None)
    if svc is None or not isinstance(svc, LearnService):
        err = ErrorResponse(
            category=ErrorCategory.TRANSIENT,
            code=ERR_LEARN_001,
            message="Learn service is not available.",
            remediation="The service may be starting up. Try again shortly.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())
    return svc


async def _get_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """Yield a request-scoped database session."""
    factory = getattr(request.app.state, "db_session_factory", None)
    if factory is None:
        err = ErrorResponse(
            category=ErrorCategory.TRANSIENT,
            code=ERR_LEARN_001,
            message="Learn database session is not configured.",
            remediation="The service may be starting up. Try again shortly.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())
    async with factory() as session:
        yield session


async def _validate_dashboard_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, Any]:
    """Validate a JWT dashboard token for the query endpoint.

    Returns the decoded payload containing sub (student_id), course_id.
    """
    if credentials is None:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_003,
            message="Dashboard token is missing.",
            remediation="Include a valid dashboard JWT in the Authorization header.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    service = _get_service(request)
    try:
        payload = await service.validate_token(credentials.credentials)
    except jwt.InvalidTokenError as exc:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_003,
            message=f"Invalid or expired dashboard token: {exc}",
            remediation="Request a new dashboard token via POST /api/v1/learn/tokens.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())
    return payload


# ---------------------------------------------------------------------------
# Enrollment endpoints
# ---------------------------------------------------------------------------


@router.post("/enrollments", response_model=EnrollmentResponse, status_code=201)
async def create_enrollment(
    req: EnrollmentRequest,
    _key: ApiKeyInfo = Depends(require_scope("ingest")),
    service: LearnService = Depends(_get_service),
    session: AsyncSession = Depends(_get_session),
) -> EnrollmentResponse:
    """Register a student enrollment."""
    try:
        enrollment = await service.create_enrollment(session, req)
    except IntegrityError as exc:
        pgcode = getattr(exc.orig, "sqlstate", None) or getattr(
            exc.orig, "pgcode", None
        )
        if pgcode == "23505":
            err = ErrorResponse(
                category=ErrorCategory.PERMANENT,
                code=ERR_LEARN_004,
                message=f"Enrollment already exists for student '{req.student_id}' in course '{req.course_id}'.",
                remediation="Use GET /api/v1/learn/enrollments to check existing enrollments.",
            )
        elif pgcode == "23503":
            err = ErrorResponse(
                category=ErrorCategory.PERMANENT,
                code=ERR_LEARN_002,
                message=f"Namespace '{req.namespace}' does not exist.",
                remediation="Create the namespace via the admin dashboard before enrolling students.",
            )
        else:
            err = ErrorResponse(
                category=ErrorCategory.TRANSIENT,
                code=ERR_LEARN_001,
                message="Failed to create enrollment.",
                remediation="Check the request data and try again.",
            )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())
    await session.commit()
    return enrollment


@router.get("/enrollments", response_model=EnrollmentListResponse)
async def list_enrollments(
    course_id: str | None = Query(None),
    student_id: str | None = Query(None),
    namespace: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _key: ApiKeyInfo = Depends(require_scope("admin")),
    service: LearnService = Depends(_get_service),
    session: AsyncSession = Depends(_get_session),
) -> EnrollmentListResponse:
    """List enrollments with optional filters."""
    items = await service.list_enrollments(
        session,
        course_id=course_id,
        student_id=student_id,
        namespace=namespace,
        limit=limit,
        offset=offset,
    )
    return EnrollmentListResponse(items=items, count=len(items))


@router.delete("/enrollments/{enrollment_id}", status_code=204)
async def delete_enrollment(
    enrollment_id: UUID,
    _key: ApiKeyInfo = Depends(require_scope("admin")),
    service: LearnService = Depends(_get_service),
    session: AsyncSession = Depends(_get_session),
) -> None:
    """Remove an enrollment."""
    deleted = await service.delete_enrollment(session, enrollment_id)
    if not deleted:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_002,
            message=f"Enrollment '{enrollment_id}' not found.",
            remediation="Verify the enrollment ID is correct.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())
    await session.commit()


# ---------------------------------------------------------------------------
# Content ingestion trigger
# ---------------------------------------------------------------------------


@router.post("/content/ingest", response_model=ContentIngestResponse)
async def trigger_ingest(
    req: ContentIngestRequest,
    request: Request,
    _key: ApiKeyInfo = Depends(require_scope("ingest")),
    service: LearnService = Depends(_get_service),
    session: AsyncSession = Depends(_get_session),
) -> ContentIngestResponse:
    """Trigger content ingestion with course metadata.

    When document_url is provided, fetches the file and runs it through
    the ingest pipeline with course-scoped metadata. Without a URL,
    returns the enriched metadata for manual ingestion via /api/v1/ingest.
    """
    refuse_reserved_namespace(req.namespace)
    metadata = service.build_ingest_metadata(req)

    if req.document_url:
        registry = getattr(request.app.state, "registry", None)
        if registry is None or not registry.has("ingest", "default"):
            err = ErrorResponse(
                category=ErrorCategory.TRANSIENT,
                code=ERR_LEARN_001,
                message="Ingest pipeline not available.",
                remediation="The service may be starting up. Try again shortly.",
            )
            raise HTTPException(
                status_code=http_status_for(err), detail=err.to_envelope()
            )

        # Fetch document from URL
        parsed = urlparse(req.document_url)
        if parsed.scheme not in ("http", "https"):
            err = ErrorResponse(
                category=ErrorCategory.PERMANENT,
                code=ERR_LEARN_004,
                message="Only http and https URLs are supported.",
                remediation="Provide a valid http or https URL.",
            )
            raise HTTPException(
                status_code=http_status_for(err), detail=err.to_envelope()
            )

        try:
            safe_url, original_host = _resolve_and_validate_url(req.document_url)
        except ValueError as exc:
            err = ErrorResponse(
                category=ErrorCategory.PERMANENT,
                code=ERR_LEARN_004,
                message=f"Blocked URL: {exc}",
                remediation="Provide a publicly accessible URL.",
            )
            raise HTTPException(
                status_code=http_status_for(err), detail=err.to_envelope()
            )

        try:
            max_redirects = 5
            current_url = safe_url
            current_host = original_host
            async with httpx.AsyncClient(
                timeout=30.0,
                verify=True,
                follow_redirects=False,
            ) as client:
                for _ in range(max_redirects + 1):
                    resp = await client.get(current_url, headers={"Host": current_host})
                    if resp.is_redirect:
                        location = resp.headers.get("location", "")
                        current_url, current_host = _resolve_and_validate_url(location)
                        continue
                    break
                resp.raise_for_status()
                file_bytes = resp.content
        except ValueError as exc:
            err = ErrorResponse(
                category=ErrorCategory.PERMANENT,
                code=ERR_LEARN_004,
                message=f"Blocked redirect URL: {exc}",
                remediation="Ensure redirect targets are publicly accessible URLs.",
            )
            raise HTTPException(
                status_code=http_status_for(err), detail=err.to_envelope()
            )
        except httpx.HTTPError as exc:
            err = ErrorResponse(
                category=ErrorCategory.TRANSIENT,
                code=ERR_LEARN_001,
                message=f"Failed to fetch document from URL: {exc}",
                remediation="Verify the URL is accessible and try again.",
            )
            raise HTTPException(
                status_code=http_status_for(err), detail=err.to_envelope()
            )

        # Extract filename from URL path
        filename = parsed.path.rsplit("/", 1)[-1] or "document"

        # Run ingest pipeline with course metadata attached to chunks
        ingest_fn = registry.get("ingest", "default")
        result = await ingest_fn(
            file_content=file_bytes,
            filename=filename,
            namespace=req.namespace,
            session=session,
            registry=registry,
            extra_metadata=metadata,
        )
        await session.commit()

        return ContentIngestResponse(
            status=result.status,
            namespace=req.namespace,
            course_id=req.course_id,
            metadata=metadata,
            document_id=str(result.document_id) if result.document_id else None,
            chunk_count=result.chunk_count,
        )

    return ContentIngestResponse(
        status="accepted",
        namespace=req.namespace,
        course_id=req.course_id,
        metadata=metadata,
    )


# ---------------------------------------------------------------------------
# Token generation
# ---------------------------------------------------------------------------


@router.post("/tokens", response_model=TokenResponse, status_code=201)
async def generate_token(
    req: TokenRequest,
    _key: ApiKeyInfo = Depends(require_scope("admin")),
    service: LearnService = Depends(_get_service),
    session: AsyncSession = Depends(_get_session),
) -> TokenResponse:
    """Generate a dashboard token (JWT) for the chatbot widget."""
    token_resp = await service.generate_token(session, req)
    await session.commit()
    return token_resp


# ---------------------------------------------------------------------------
# Conversation turns (WI-1, FEAT-004)
# ---------------------------------------------------------------------------


class ConversationTurnItem(BaseModel):
    """Decrypted student-facing conversation turn.

    Intentionally omits admin-only metadata (model, prompt_tokens,
    completion_tokens, response_id). v0.5.0 returns an empty ``sources``
    list; source enrichment from query_traces is deferred.
    """

    turn_number: int
    question: str
    answer: str | None
    created_at: datetime
    sources: list[dict[str, Any]] = []


class ConversationTurnsResponse(BaseModel):
    conversation_id: UUID
    namespace: str
    turns: list[ConversationTurnItem]


def _resolve_namespace_from_token(
    token_payload: dict[str, Any], request: Request
) -> str:
    """Same fallback chain used by /query: namespace claim, else course_id."""
    course_id = token_payload.get("course_id")
    if not course_id:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_003,
            message="Dashboard token is missing 'course_id' claim.",
            remediation="Request a new dashboard token with a valid 'course_id'.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())
    ns = token_payload.get("namespace") or course_id
    return str(ns)


async def _conversation_owner(
    conv_store: Any, conversation_id: Any
) -> tuple[bool, Any]:
    """Return ``(known, owner_subject)`` for the query-side ownership check.

    The persistent store answers through ``get_metadata`` (soft-deleted rows
    included, so a deleted conversation stays its owner's). The in-memory
    store answers through ``get_owner``; it has no ``get_metadata`` because
    ``_get_conversation_store`` treats that method as the mark of a
    persistent store.
    """
    if hasattr(conv_store, "get_metadata"):
        meta = await conv_store.get_metadata(conversation_id)
        if meta is None:
            return False, None
        return True, meta.get("owner_subject")
    known, owner = await conv_store.get_owner(conversation_id)
    return known, owner


def _get_conversation_store(request: Request) -> Any:
    """Return the registered conversation store, or raise the right envelope.

    The store is a runtime choice: without VEKTRA_CONVERSATION_KEY the app
    registers an in-memory one, which holds no rows a student could own and
    cannot decrypt anything. Endpoints that need durable, per-student history
    say so explicitly instead of returning an empty list that reads like
    "you have no conversations".
    """
    registry = getattr(request.app.state, "registry", None)
    if registry is None:
        err = ErrorResponse(
            category=ErrorCategory.TRANSIENT,
            code=ERR_LEARN_001,
            message="Conversation store not available.",
            remediation="The service may be starting up. Try again shortly.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    try:
        conv_store = registry.get("conversation_store", "default")
    except ValueError:
        err = ErrorResponse(
            category=ErrorCategory.TRANSIENT,
            code=ERR_LEARN_001,
            message="Conversation store not configured.",
            remediation="The service may be starting up. Try again shortly.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    if not hasattr(conv_store, "get_metadata"):
        err = ErrorResponse(
            category=ErrorCategory.CONFIGURATION,
            code=ERR_LEARN_001,
            message="Conversation store does not support stored conversations.",
            remediation=(
                "Configure a persistent conversation store "
                "(VEKTRA_CONVERSATION_KEY must be set)."
            ),
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    return conv_store


def _require_subject(token_payload: dict[str, Any]) -> str:
    """Return the token's `sub`, the identity a conversation belongs to.

    A token without one cannot own history, and must not fall back to
    "anything in this course" — that fallback is exactly the authorization
    hole FEAT-027 closes.
    """
    subject = token_payload.get("sub")
    if not subject:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_003,
            message="Dashboard token is missing the 'sub' (student) claim.",
            remediation="Request a new dashboard token with a student identifier.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())
    return str(subject)


class ConversationSummary(BaseModel):
    """One resumable conversation, metadata only."""

    conversation_id: UUID
    title: str | None
    turn_count: int
    created_at: datetime
    updated_at: datetime


class ConversationListResponse(BaseModel):
    namespace: str
    conversations: list[ConversationSummary]


@router.get("/conversations", response_model=ConversationListResponse)
async def list_my_conversations(
    request: Request,
    background_tasks: BackgroundTasks,
    limit: int = Query(20, ge=1, le=100),
    token_payload: dict[str, Any] = Depends(_validate_dashboard_token),
) -> ConversationListResponse:
    """List the caller's own conversations in this course, most recent first.

    This is what makes history survive a closed tab or a different device: the
    widget no longer depends on a conversation id it kept in sessionStorage,
    because the server knows which conversations belong to the student the
    token was issued for (FEAT-027).
    """
    namespace = _resolve_namespace_from_token(token_payload, request)
    subject = _require_subject(token_payload)
    conv_store = _get_conversation_store(request)

    if not hasattr(conv_store, "list_conversations"):
        err = ErrorResponse(
            category=ErrorCategory.CONFIGURATION,
            code=ERR_LEARN_001,
            message="Conversation store does not support listing conversations.",
            remediation=(
                "Configure a persistent conversation store "
                "(VEKTRA_CONVERSATION_KEY must be set)."
            ),
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    rows = await conv_store.list_conversations(
        namespace_id=namespace, owner_subject=subject, limit=limit
    )

    background_tasks.add_task(
        _audit_log_event,
        key_id=_LEARN_SENTINEL_KEY_ID,
        endpoint="/api/v1/learn/conversations",
        method="GET",
        status_code=200,
        request_id=_resolve_request_id(request),
        action="learn_conversations_listed",
        log_metadata={
            "namespace": namespace,
            "conversation_count": len(rows),
            "student_id": subject,
            "course_id": token_payload.get("course_id"),
        },
    )
    return ConversationListResponse(
        namespace=namespace,
        conversations=[
            ConversationSummary(
                conversation_id=row["id"],
                title=row["title"],
                turn_count=row["turn_count"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            for row in rows
        ],
    )


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_my_conversation(
    conversation_id: UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    token_payload: dict[str, Any] = Depends(_validate_dashboard_token),
) -> Response:
    """Let a student erase one of their own conversations (REQ-057).

    Soft delete: the row keeps its retention trail, the turns stop being
    readable through the API, and the conversation is no longer offered for
    resumption. Scoped to the caller's own subject, so the 404 covers both
    "no such conversation" and "not yours" — a student must not be able to
    probe which conversation ids exist in their course.
    """
    namespace = _resolve_namespace_from_token(token_payload, request)
    subject = _require_subject(token_payload)
    conv_store = _get_conversation_store(request)

    deleted = await conv_store.soft_delete(
        conversation_id, namespace=namespace, owner_subject=subject
    )
    if not deleted:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_005,
            message=f"Conversation '{conversation_id}' not found.",
            remediation="It may already be deleted. Start a new conversation.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    background_tasks.add_task(
        _audit_log_event,
        key_id=_LEARN_SENTINEL_KEY_ID,
        endpoint=f"/api/v1/learn/conversations/{conversation_id}",
        method="DELETE",
        status_code=204,
        request_id=_resolve_request_id(request),
        action="learn_conversation_deleted",
        log_metadata={
            "namespace": namespace,
            "conversation_id": str(conversation_id),
            "student_id": subject,
            "course_id": token_payload.get("course_id"),
        },
    )
    return Response(status_code=204)


@router.get(
    "/conversations/{conversation_id}/turns",
    response_model=ConversationTurnsResponse,
)
async def get_conversation_turns(
    conversation_id: UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    token_payload: dict[str, Any] = Depends(_validate_dashboard_token),
) -> ConversationTurnsResponse:
    """Return decrypted turns of the caller's own conversation.

    Two checks, both required: the conversation must belong to the token's
    namespace, and to the token's subject. Namespace alone is not
    authorization — every student of a course holds a token for the same
    namespace (FEAT-027).

    Authorization is namespace-scoped: the conversation must match the namespace
    derived from the JWT (``namespace`` claim or ``course_id`` fallback). A
    mismatch returns 403 so the widget can distinguish "wrong course" from
    "deleted conversation" (404) and reset its local state accordingly.
    """
    namespace = _resolve_namespace_from_token(token_payload, request)
    subject = _require_subject(token_payload)
    conv_store = _get_conversation_store(request)

    # In-memory store (test/dev) does not support decryption — treat as 501-ish.
    if not hasattr(conv_store, "get_turns_detail"):
        err = ErrorResponse(
            category=ErrorCategory.CONFIGURATION,
            code=ERR_LEARN_001,
            message="Conversation store does not support turn retrieval.",
            remediation=(
                "Configure a persistent conversation store "
                "(VEKTRA_CONVERSATION_KEY must be set)."
            ),
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    meta = await conv_store.get_metadata(conversation_id)
    if meta is None or meta.get("deleted_at") is not None:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_005,
            message=f"Conversation '{conversation_id}' not found.",
            remediation="Start a new conversation from the widget.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    if meta["namespace_id"] != namespace:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_006,
            message="Conversation belongs to a different course.",
            remediation="Open the course this conversation was created in.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    # Namespace alone is not authorization: every student of a course holds a
    # token for the same namespace, so until FEAT-027 any of them could read
    # any conversation of that course given its id. A conversation is readable
    # by the subject it was created for, and by nobody else.
    #
    # A row without an owner is refused rather than waved through: those are
    # conversations created before ownership existed (or by an API-key caller
    # with no subject), and "unowned" must not resolve to "everyone's".
    owner = meta.get("owner_subject")
    if owner is None or owner != subject:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_007,
            message="Conversation belongs to another student.",
            remediation="Open one of your own conversations, or start a new one.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    turns = await conv_store.get_turns_detail(conversation_id)
    if turns is None:
        # Race: metadata said present, now it's gone. Same envelope as 404.
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_005,
            message=f"Conversation '{conversation_id}' not found.",
            remediation="Start a new conversation from the widget.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    items = [
        ConversationTurnItem(
            turn_number=t["turn_number"],
            question=t["question"],
            answer=t.get("answer"),
            created_at=t["created_at"],
            sources=[],
        )
        for t in turns
    ]

    # NFR-007: log sensitive content access (decrypted conversation turns).
    # Learn endpoints authenticate via JWT and do not carry a key_id, so we
    # use the sentinel defined for learn-originated rows. Fire the audit
    # unconditionally with a synthesized request_id if the middleware hasn't
    # set one — a missing correlation id must not silently skip the audit
    # row (compliance gap otherwise invisible).
    request_id = _resolve_request_id(request)
    background_tasks.add_task(
        _audit_log_event,
        key_id=_LEARN_SENTINEL_KEY_ID,
        endpoint=f"/api/v1/learn/conversations/{conversation_id}/turns",
        method="GET",
        status_code=200,
        request_id=request_id,
        action="learn_conversation_turns_read",
        log_metadata={
            "namespace": namespace,
            "conversation_id": str(conversation_id),
            "turn_count": len(items),
            "student_id": token_payload.get("sub"),
            "course_id": token_payload.get("course_id"),
        },
    )

    return ConversationTurnsResponse(
        conversation_id=conversation_id,
        namespace=namespace,
        turns=items,
    )


# ---------------------------------------------------------------------------
# Course-scoped query
# ---------------------------------------------------------------------------


@router.post("/query", response_model=None)
async def course_query(
    req: CourseQueryRequest,
    request: Request,
    token_payload: dict[str, Any] = Depends(_validate_dashboard_token),
    service: LearnService = Depends(_get_service),
    session: AsyncSession = Depends(_get_session),
) -> Any:
    """Course-scoped RAG query authenticated via JWT dashboard token.

    Extracts course_id and namespace from the token, scopes the query
    to the course, and delegates to the query pipeline.

    When VEKTRA_LEARN_REQUIRE_ENROLLMENT is false, enrollment lookup is
    skipped and namespace is derived from the JWT (namespace claim or
    course_id fallback). This supports LMS integrations where enrollment
    is managed externally.
    """
    course_id = token_payload.get("course_id")
    student_id = token_payload.get("sub", "")

    if not course_id:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_003,
            message="Dashboard token is missing 'course_id' claim.",
            remediation="Request a new dashboard token with a valid 'course_id'.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    require_enrollment = getattr(request.app.state, "learn_require_enrollment", True)

    if require_enrollment:
        # Look up namespace from enrollment
        enrollments = await service.list_enrollments(
            session, course_id=course_id, student_id=student_id, limit=1
        )
        if not enrollments:
            err = ErrorResponse(
                category=ErrorCategory.PERMANENT,
                code=ERR_LEARN_002,
                message=f"No enrollment found for student '{student_id}' in course '{course_id}'.",
                remediation="Ensure the student is enrolled before querying.",
            )
            raise HTTPException(
                status_code=http_status_for(err), detail=err.to_envelope()
            )
        namespace = enrollments[0].namespace
    else:
        # Trust JWT: use explicit namespace claim, or fall back to course_id
        namespace = token_payload.get("namespace") or course_id

    # Auto-generate conversation_id for multi-turn continuity (BUG-010).
    # The widget sends the first query without a conversation_id; we create
    # one server-side so the pipeline saves the turn and the response carries
    # the ID back to the client for subsequent queries.
    if req.conversation_id is None:
        req = req.model_copy(update={"conversation_id": uuid4()})

    # Ensure conversation row exists for persistent multi-turn (BUG-014).
    # The learn endpoint uses JWT auth (no API key), so key_id is a sentinel.
    registry = getattr(request.app.state, "registry", None)
    conv_store = None
    if registry is not None:
        try:
            conv_store = registry.get("conversation_store", "default")
        except ValueError:
            conv_store = None  # conversation store not registered

    # The conversation id comes from the client, and `ensure_conversation` does
    # nothing when the row already exists — so without this check a student who
    # sends someone else's id has that conversation's history loaded into their
    # own prompt, and their turn appended to it. Reading the turns has been
    # owner-scoped since FEAT-027; this is the same door on the query side.
    #
    # Raised outside the try/except below on purpose: a 403 must reach the
    # client, not be swallowed as a failed conversation write.
    #
    # A lookup that fails refuses the request. Letting it through hands the id
    # to the pipeline, which reads its history from the same store moments
    # later: one failed lookup would let someone else's conversation through.
    if conv_store is not None and req.conversation_id is not None:
        try:
            known, owner = await _conversation_owner(conv_store, req.conversation_id)
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "conversation_owner_check_failed", error=str(exc)
            )
            err = ErrorResponse(
                category=ErrorCategory.TRANSIENT,
                code=ERR_LEARN_008,
                message="Cannot verify conversation ownership.",
                remediation="Retry shortly.",
            )
            raise HTTPException(
                status_code=http_status_for(err), detail=err.to_envelope()
            ) from exc
        if known and owner != student_id:
            err = ErrorResponse(
                category=ErrorCategory.PERMANENT,
                code=ERR_LEARN_007,
                message="Conversation belongs to another student.",
                remediation="Omit conversation_id to start your own conversation.",
            )
            raise HTTPException(
                status_code=http_status_for(err), detail=err.to_envelope()
            )

    if conv_store is not None:
        try:
            if (
                hasattr(conv_store, "ensure_conversation")
                and req.conversation_id is not None
            ):
                await conv_store.ensure_conversation(
                    conversation_id=req.conversation_id,
                    namespace_id=namespace,
                    key_id=_LEARN_SENTINEL_KEY_ID,
                    # The learn endpoint has a subject and no API key, so this
                    # is the only place a conversation's owner can be recorded
                    # (FEAT-027). Written on creation only.
                    owner_subject=student_id or None,
                )
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "conversation_create_failed", error=str(exc)
            )

    # Build course-scoped query and delegate to pipeline
    query_req = build_course_query(req, namespace=namespace, course_id=course_id)

    # Resolve grounding mode: namespace config > env var > default (FEAT-020)
    _db_factory_gm = getattr(request.app.state, "db_session_factory", None)
    _default_mode = getattr(request.app.state, "grounding_mode_default", "strict")
    if _db_factory_gm:
        _gm = await resolve_grounding_mode(
            namespace, _db_factory_gm, default_mode=_default_mode
        )
    else:
        _gm = _default_mode
    query_req.grounding_mode = _gm

    # Resolve show_sources: namespace config > env var > default true (FEAT-014)
    _default_show_sources = getattr(
        request.app.state, "learn_show_sources_default", True
    )
    if _db_factory_gm:
        _show_sources = await resolve_show_sources(
            namespace, _db_factory_gm, default_value=_default_show_sources
        )
    else:
        _show_sources = _default_show_sources

    # Resolve citations: namespace config > default false (FEAT-021)
    if _db_factory_gm:
        query_req.citations_enabled = await resolve_citations_enabled(
            namespace, _db_factory_gm
        )

    if registry is None:
        err = ErrorResponse(
            category=ErrorCategory.TRANSIENT,
            code=ERR_LEARN_001,
            message="Query pipeline not available.",
            remediation="The service may be starting up. Try again shortly.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    try:
        pipeline = registry.get("query_pipeline", "default")
    except ValueError:
        err = ErrorResponse(
            category=ErrorCategory.TRANSIENT,
            code=ERR_LEARN_001,
            message="Query pipeline not configured.",
            remediation="The service may be starting up. Try again shortly.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())

    _store_traces = getattr(request.app.state, "store_traces_enabled", False) is True
    _analytics_svc = getattr(request.app.state, "analytics_service", None)
    _db_factory = getattr(request.app.state, "db_session_factory", None)

    if req.stream:
        stream_iter = await pipeline.execute_stream(query_req)
        return StreamingResponse(
            _learn_sse_generator(
                stream_iter,
                request,
                str(query_req.conversation_id),
                analytics_service=_analytics_svc,
                db_session_factory=_db_factory,
                namespace=namespace,
                store_traces=_store_traces,
                show_sources=_show_sources,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    response, trace = await pipeline.execute(query_req)

    # Persist trace (best-effort, BUG-013)
    if _store_traces and trace is not None and _analytics_svc and _db_factory:
        try:
            async with _db_factory() as sess:
                await _analytics_svc.store_trace(sess, trace, namespace=namespace)
                await sess.commit()
        except Exception:
            structlog.get_logger(__name__).warning(
                "trace_store_failed",
                response_id=str(trace.response_id) if trace is not None else None,
                exc_info=True,
            )

    return pipeline_response_to_course_response(response, show_sources=_show_sources)


# ---------------------------------------------------------------------------
# Study suggestions (FEAT-038, ADR-0034)
# ---------------------------------------------------------------------------

#: the rating replay guard of this process (ADR-0034 D4: best effort across workers)
_RATING_GUARD = ReplayGuard()


async def _suggestion_document_names(chunks: Any) -> dict[str, str]:
    """Filenames of the cited documents; an empty map on any failure (the citation then shows
    no name, the suggestion is still served). Same lookup as the tutor's FEAT-012 sources."""
    from sqlalchemy import text as _text

    from vektra_shared.db import get_session_factory

    ids = list({str(c.document_id) for c in chunks})
    if not ids:
        return {}
    try:
        factory = get_session_factory()
        async with factory() as sess:
            rows = await sess.execute(
                _text(
                    "SELECT id, filename, deleted_at FROM source_documents "
                    "WHERE id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": ids},
            )
            # as the tutor's sources (FEAT-012): a soft-deleted document still answers from
            # the index, so it is named, with the "(archived)" suffix (REQ-057)
            return {
                str(r[0]): f"{r[1]} (archived)" if r[2] is not None else str(r[1])
                for r in rows.all()
            }
    except Exception:
        return {}


#: bound of each step after the suggestion budget (counter, source visibility): the budget (<= 25 s)
#: plus these stays inside the adapter's 30 s wait
_AFTER_BUDGET_S = 2.0


async def _count(request: Request, course_id: str, column: str) -> None:
    """Best-effort content-free counter (REQ-106): a failure never changes the answer, and a slow
    database never holds it past ``_AFTER_BUDGET_S``."""
    factory = getattr(request.app.state, "db_session_factory", None)
    if factory is None:
        return

    async def _write() -> None:
        async with factory() as sess:
            await bump_counter(sess, course_id, column)
            await sess.commit()

    try:
        await asyncio.wait_for(_write(), timeout=_AFTER_BUDGET_S)
    except Exception as exc:
        structlog.get_logger(__name__).warning(
            "learn_suggestion_counter_failed", reason=type(exc).__name__
        )


def _token_course(token_payload: dict[str, Any]) -> str:
    course_id = token_payload.get("course_id")
    if not course_id:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_003,
            message="Dashboard token is missing 'course_id' claim.",
            remediation="Request a new dashboard token with a valid 'course_id'.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())
    return str(course_id)


async def _student_token_header(
    request: Request,
    x_vektra_learn_token: str | None = Header(None),
) -> dict[str, Any]:
    """The student's dashboard token, sent by the LMS adapter in ``X-Vektra-Learn-Token`` next
    to its own API key (ADR-0034 D2): it binds the request to one course, as for the tutor."""
    if not x_vektra_learn_token:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_003,
            message="Student dashboard token is missing (X-Vektra-Learn-Token).",
            remediation="The LMS adapter sends the student's dashboard token in X-Vektra-Learn-Token.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())
    try:
        return await _get_service(request).validate_token(x_vektra_learn_token)
    except jwt.InvalidTokenError as exc:
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_003,
            message=f"Invalid or expired dashboard token: {exc}",
            remediation="Request a new dashboard token via POST /api/v1/learn/tokens.",
        )
        raise HTTPException(
            status_code=http_status_for(err), detail=err.to_envelope()
        ) from exc


@router.post("/suggestions", response_model=SuggestionResponse)
async def study_suggestion(
    req: SuggestionRequest,
    request: Request,
    _key: ApiKeyInfo = Depends(require_scope("query")),
    token_payload: dict[str, Any] = Depends(_student_token_header),
    service: LearnService = Depends(_get_service),
    session: AsyncSession = Depends(_get_session),
) -> SuggestionResponse:
    """One study suggestion from the questions a student got wrong (FEAT-038, REQ-104).

    Server to server only: the LMS adapter authenticates with its API key (``query`` scope; the
    browser never holds one) and sends the student's dashboard token in ``X-Vektra-Learn-Token``,
    so a student cannot call it with arbitrary text from the page. The namespace
    is resolved as for ``/learn/query`` (the enrollment when it is required, else the token). The
    token's subject serves that lookup only: it is not logged or stored, and neither are the
    question texts or the suggestion (REQ-106). ``suggestion`` is
    null when the feature is off, nothing relevant is found, or anything fails.
    """
    course_id = _token_course(token_payload)
    state = request.app.state
    if not getattr(state, "learn_suggestions_enabled", False):
        return _NO_SUGGESTION
    if getattr(state, "learn_require_enrollment", True):
        # as /learn/query: the enrollment names the namespace; none -> no suggestion
        enrollments = await service.list_enrollments(
            session,
            course_id=course_id,
            student_id=str(token_payload.get("sub", "")),
            limit=1,
        )
        if not enrollments:
            return _NO_SUGGESTION
        namespace = enrollments[0].namespace
    else:
        namespace = str(token_payload.get("namespace") or course_id)
    registry = getattr(state, "registry", None)
    try:
        retriever = registry.get("query_pipeline", "default") if registry else None
        llm = registry.get("llm", "default") if registry else None
    except ValueError:
        retriever = llm = None
    if retriever is None or llm is None:
        await _count(request, course_id, "failed")
        return _NO_SUGGESTION
    timeout_s = float(getattr(state, "learn_suggestions_timeout_s", 20.0))
    result = await bounded(
        make_suggestion(
            req,
            namespace=namespace,
            retriever=retriever,
            llm=llm,
            model=str(getattr(state, "learn_suggestions_model", "") or ""),
            names=_suggestion_document_names,
            retrieval_budget_s=timeout_s * RETRIEVAL_BUDGET_SHARE,
        ),
        timeout_s,
    )
    column = {"produced": "produced", "none": "none_found"}.get(
        result.outcome, "failed"
    )
    await _count(request, course_id, column)
    structlog.get_logger(__name__).info(
        "learn_suggestion", outcome=result.outcome, items=len(req.items)
    )
    if result.outcome != "produced":
        return _NO_SUGGESTION
    # FEAT-014: the same source visibility as the tutor's answers in this namespace
    show_sources = bool(getattr(state, "learn_show_sources_default", True))
    factory = getattr(state, "db_session_factory", None)
    if factory is not None:
        try:
            show_sources = await asyncio.wait_for(
                resolve_show_sources(namespace, factory, default_value=show_sources),
                timeout=_AFTER_BUDGET_S,
            )
        except Exception:
            show_sources = False  # unknown: hide rather than show what may be hidden
    return SuggestionResponse(
        suggestion=result.text,
        sources=list(result.sources),
        rating_ref=issue_rating_ref(str(state.learn_suggestions_secret), course_id),
        show_sources=show_sources,
    )


@router.post("/suggestions/rating", status_code=204)
async def rate_study_suggestion(
    req: RatingRequest,
    request: Request,
    token_payload: dict[str, Any] = Depends(_validate_dashboard_token),
) -> None:
    """Thumbs up / down on a suggestion (ADR-0034 D4): one per reference, stored as a per-course
    counter only. A wrong, expired, other-course or already used reference is ``ERR-LEARN-009``."""
    course_id = _token_course(token_payload)
    state = request.app.state
    secret = getattr(state, "learn_suggestions_secret", None)
    checked = (
        verify_rating_ref(str(secret), req.rating_ref, course_id)
        if getattr(state, "learn_suggestions_enabled", False) and secret
        else None
    )
    if checked is None or not _RATING_GUARD.first_use(*checked):
        err = ErrorResponse(
            category=ErrorCategory.PERMANENT,
            code=ERR_LEARN_009,
            message="Suggestion rating reference is invalid, expired or already used.",
            remediation="Rate a suggestion once, within a day of receiving it.",
        )
        raise HTTPException(status_code=http_status_for(err), detail=err.to_envelope())
    await _count(request, course_id, "rated_up" if req.rating == "up" else "rated_down")
