"""Gateway authentication, trusted actor headers and sanitized HTTP failures."""

import hmac
import re
import time
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.middleware.base import RequestResponseEndpoint

from marketplace.discovery.application import detail as discovery_detail
from marketplace.discovery.application import search as discovery_search
from marketplace.discovery.domain import criteria as discovery_criteria
from marketplace.discovery.domain import location
from marketplace.http.logging import (
    bind_correlation_id,
    log_http_outcome,
    reset_correlation_id,
)
from marketplace.http.settings import MarketplaceHttpSettings
from marketplace.identity.application import ports, rate_limits
from marketplace.identity.domain import permissions, values
from marketplace.listings.application import ports as listing_ports
from marketplace.listings.application import revalidation_ports
from marketplace.listings.domain import lifecycle, moderation, money, submission
from marketplace.listings.domain.values import ListingValidationError

_TRACE = "X-Correlation-Id"
_NOTIFICATION_PATHS = frozenset({"/api/v1/internal/notifications/revalidate"})
_DETAIL_PATH_PREFIX = "/api/v1/discovery/listings/"
_ACTOR_HEADER_PREFIX = "x-actor-telegram-"
_ERRORS = {
    values.IdentityValidationError: (400, "VALIDATION_ERROR"),
    ListingValidationError: (400, "VALIDATION_ERROR"),
    money.MoneyValidationError: (400, "VALIDATION_ERROR"),
    location.LocationValidationError: (400, "VALIDATION_ERROR"),
    location.UnknownCityError: (400, "VALIDATION_ERROR"),
    location.InactiveCityError: (400, "VALIDATION_ERROR"),
    discovery_criteria.SearchCriteriaValidationError: (400, "VALIDATION_ERROR"),
    revalidation_ports.RevalidationValidationError: (400, "VALIDATION_ERROR"),
    RequestValidationError: (422, "VALIDATION_ERROR"),
    values.ActorMismatchError: (403, "ACTOR_MISMATCH"),
    values.RequiredLegalRecordsError: (403, "LEGAL_RECORDS_REQUIRED"),
    discovery_search.SearchLegalRecordsRequiredError: (403, "LEGAL_RECORDS_REQUIRED"),
    discovery_detail.DetailLegalRecordsRequiredError: (403, "LEGAL_RECORDS_REQUIRED"),
    PermissionError: (403, "FORBIDDEN"),
    moderation.SelfModerationDeniedError: (403, "FORBIDDEN"),
    ports.AuthorizationDeniedError: (403, "FORBIDDEN"),
    ports.ProfileAccessDeniedError: (403, "FORBIDDEN"),
    ports.ProtectedReadAccessDeniedError: (403, "FORBIDDEN"),
    listing_ports.ListingAccessDeniedError: (403, "FORBIDDEN"),
    permissions.ProtectedSuperModeratorTargetError: (403, "FORBIDDEN"),
    ports.UnregisteredUserError: (404, "UNREGISTERED"),
    listing_ports.ListingNotFoundError: (404, "NOT_FOUND"),
    moderation.SubmissionNotFoundError: (404, "NOT_FOUND"),
    discovery_detail.DetailNotFoundError: (404, "NOT_FOUND"),
    values.DuplicateRegistrationError: (409, "DUPLICATE_REGISTRATION"),
    ports.ConcurrentIdentityUpdateError: (409, "CONFLICT"),
    listing_ports.ConcurrentListingUpdateError: (409, "CONFLICT"),
    permissions.SuperModeratorAlreadyExistsError: (409, "CONFLICT"),
    submission.ListingSubmissionStateError: (409, "CONFLICT"),
    moderation.ModerationConflictError: (409, "CONFLICT"),
    lifecycle.ListingLifecycleStateError: (409, "CONFLICT"),
    rate_limits.RateLimitExceededError: (429, "RATE_LIMITED"),
    rate_limits.RateLimiterUnavailableError: (503, "UNAVAILABLE"),
    discovery_search.SearchUnavailableError: (503, "UNAVAILABLE"),
    discovery_detail.DetailUnavailableError: (503, "UNAVAILABLE"),
    revalidation_ports.RevalidationStorageUnavailableError: (503, "UNAVAILABLE"),
    revalidation_ports.CorruptedRevalidationStateError: (500, "UNAVAILABLE"),
}


def resolve_correlation_id(raw: str | None) -> str:
    if raw and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", raw):
        return raw
    return str(uuid4())


def authenticate(headers: Headers, settings: MarketplaceHttpSettings) -> str:
    credentials = headers.getlist("authorization")
    if len(credentials) == 1 and credentials[0].startswith("Bearer "):
        token = credentials[0].removeprefix("Bearer ")
        if token.isascii():
            is_gw = hmac.compare_digest(token, settings.gateway_service_token)
            ntf = settings.notification_service_token
            is_ntf = ntf is not None and hmac.compare_digest(token, ntf)
            if is_gw:
                return "telegram_gateway"
            if is_ntf:
                return "notification_service"
    raise HTTPException(401)


def _authorize_scope(caller: str, path: str, headers: Headers) -> None:
    if caller == "notification_service":
        if path not in _NOTIFICATION_PATHS or any(
            name.lower().startswith(_ACTOR_HEADER_PREFIX) for name in headers
        ):
            raise HTTPException(403)
        return
    if path == "/api/v1/internal" or path.startswith("/api/v1/internal/"):
        raise HTTPException(403)


def trusted_actor(headers: Headers) -> values.TrustedTelegramIdentity:
    ids = headers.getlist("x-actor-telegram-user-id")
    names = headers.getlist("x-actor-telegram-username")
    if len(ids) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", ids[0]):
        raise values.IdentityValidationError
    actor_id = int(ids[0])
    if actor_id >= 2**63 or len(names) > 1:
        raise values.IdentityValidationError
    username = names[0] if names else None
    if username is not None and not re.fullmatch(r"@?[A-Za-z0-9_]+", username):
        raise values.IdentityValidationError
    return values.TrustedTelegramIdentity(values.TelegramUserId(actor_id), username)


def error_response(
    request: Request, status: int, code: str, message: str
) -> JSONResponse:
    request.state.error_code = code
    error = {
        "code": code,
        "message": message,
        "correlation_id": request.state.correlation_id,
    }
    return JSONResponse({"error": error}, status_code=status)


async def _failure(request: Request, exc: Exception) -> JSONResponse:
    if isinstance(exc, HTTPException):
        status = exc.status_code
        code = {401: "UNAUTHORIZED_SERVICE", 403: "FORBIDDEN"}.get(
            status, "VALIDATION_ERROR"
        )
        if status >= 500:
            code = "UNAVAILABLE"
    else:
        status, code = _ERRORS.get(type(exc), (500, "UNAVAILABLE"))
    message = (
        "Internal service error"
        if status == 500
        else code.replace("_", " ").capitalize()
    )
    response = error_response(request, status, code, message)
    if status in (500, 503):
        request.state.failure_type = type(exc).__name__
    if isinstance(exc, rate_limits.RateLimitExceededError):
        response.headers["Retry-After"] = str(exc.retry_after_seconds)
    if status == 401:
        response.headers["WWW-Authenticate"] = "Bearer"
    if isinstance(exc, HTTPException) and status == 405 and exc.headers:
        if "Allow" in exc.headers:
            response.headers["Allow"] = exc.headers["Allow"]
    return response


def _normalized_path(request: Request) -> str:
    path: str = request.scope["path"]
    root: str = request.scope.get("root_path", "")
    if root and path.startswith(root + "/"):
        return path.removeprefix(root)
    return path


async def _dispatch(
    request: Request,
    call_next: RequestResponseEndpoint,
    settings: MarketplaceHttpSettings,
) -> Response:
    try:
        path = _normalized_path(request)
        if path.startswith("/api/v1/"):
            caller = authenticate(request.headers, settings)
            request.state.caller = caller
            _authorize_scope(caller, path, request.headers)
        return await call_next(request)
    except Exception as exc:
        # Handle unexpected failures here so the server never logs a raw traceback.
        return await _failure(request, exc)


def install_security(app: FastAPI, settings: MarketplaceHttpSettings) -> None:
    app.add_exception_handler(HTTPException, _failure)
    app.add_exception_handler(RequestValidationError, _failure)

    @app.middleware("http")
    async def gateway_boundary(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        started = time.monotonic()
        traces = request.headers.getlist(_TRACE)
        trace = resolve_correlation_id(traces[0] if len(traces) == 1 else None)
        request.state.correlation_id = trace
        token = bind_correlation_id(trace)
        try:
            response = await _dispatch(request, call_next, settings)
            response.headers[_TRACE] = trace
            if _normalized_path(request).startswith(_DETAIL_PATH_PREFIX):
                response.headers["Cache-Control"] = "no-store"
            log_http_outcome(
                method=request.method,
                route=getattr(request.scope.get("route"), "path", "unmatched"),
                status_code=response.status_code,
                caller=getattr(request.state, "caller", "anonymous"),
                error_code=getattr(request.state, "error_code", None),
                duration_ms=(time.monotonic() - started) * 1000,
                failure_type=getattr(request.state, "failure_type", None),
            )
            return response
        finally:
            reset_correlation_id(token)
