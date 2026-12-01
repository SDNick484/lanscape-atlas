"""What every page module shares: templating, CSRF, form helpers and the id types.

Pages are not behind the API token (the reverse proxy authenticates), so every
state-changing POST carries a CSRF token (Ruling 34): a random ``atlas_csrf``
cookie set on page GETs, echoed as a hidden ``csrf`` form field or an
``X-CSRF-Token`` header (HTMX ``hx-headers``), compared in constant time.

The JSON API modules (``api``, ``ble_api``, ``floorplan_api``) take ``get_service``,
``PathId`` and ``QueryId`` from here as well, so the sqlite id range and the way a route
finds the Service are defined once.
"""

from __future__ import annotations

import hmac
import json
import secrets
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData

from lanscape_atlas.errors import message_of
from lanscape_atlas.service import Service

ACTOR = "user"
CSRF_COOKIE = "atlas_csrf"
CSRF_FIELD = "csrf"
CSRF_HEADER = "x-csrf-token"
# token_urlsafe(32) is 43 chars; shorter cookies were not minted here and are refused.
CSRF_MIN_LEN = 32

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")

# sqlite's INTEGER range. Out of range -> 422, never an OverflowError 500.
MAX_ID = 2**63 - 1
PathId = Annotated[int, PathParam(ge=1, le=MAX_ID)]
QueryId = Annotated[int | None, Query(ge=1, le=MAX_ID)]
# Longest page number accepted from a query string or form.
MAX_PAGE = 1_000_000
# Dropdown sources (Inbox claim targets, Status scanner links) take at most this many devices.
DEVICE_LIMIT = 1000


def get_service(request: Request) -> Service:
    svc: Service = request.app.state.service
    return svc


# --------------------------------------------------------------- templating


def _fmt_value(value: Any) -> str:
    if value is None:
        return "∅"
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True)


def _day(ts: str | None) -> str:
    return ts[:10] if ts else ""


def _short_ts(ts: str | None) -> str:
    """``2026-01-01T00:09:45Z`` -> ``2026-01-01 00:09``."""
    if not ts:
        return ""
    return ts[:16].replace("T", " ")


templates.env.filters["fmt_value"] = _fmt_value
templates.env.filters["day"] = _day
templates.env.filters["ts"] = _short_ts


def _csrf_token(request: Request) -> tuple[str, bool]:
    """The request's CSRF token and whether it is new (cookie must be set)."""
    cached: str | None = getattr(request.state, "csrf", None)
    existing = request.cookies.get(CSRF_COOKIE)
    if cached is not None:
        return cached, cached != existing
    if existing and len(existing) >= CSRF_MIN_LEN:
        token, new = existing, False
    else:
        token, new = secrets.token_urlsafe(32), True
    request.state.csrf = token
    return token, new


def render(
    request: Request, name: str, context: dict[str, Any] | None = None, status_code: int = 200
) -> HTMLResponse:
    token, new = _csrf_token(request)
    ctx = {"csrf": token, "root": request.scope.get("root_path", ""), "flash": None}
    ctx.update(context or {})
    response: HTMLResponse = templates.TemplateResponse(request, name, ctx, status_code=status_code)
    if new:
        response.set_cookie(
            CSRF_COOKIE,
            token,
            httponly=True,
            samesite="strict",
            path="/",
            secure=request.url.scheme == "https",
        )
    return response


def error_page(request: Request, status_code: int, message: str) -> HTMLResponse:
    """A full HTML error page (used by the app-level handlers for page paths)."""
    return render(request, "error.html", {"status": status_code, "message": message}, status_code)


def redirect(request: Request, path: str) -> RedirectResponse:
    return RedirectResponse(request.scope.get("root_path", "") + path, status_code=303)


def exc_message(exc: BaseException) -> str:
    """The text to show for a domain error: its own message, else the exception's name."""
    return message_of(exc, type(exc).__name__)


# --------------------------------------------------------------------- CSRF


def _check_csrf(request: Request, sent: str) -> None:
    cookie = request.cookies.get(CSRF_COOKIE, "")
    if (
        len(cookie) < CSRF_MIN_LEN
        or not sent
        or not hmac.compare_digest(cookie.encode(), sent.encode())
    ):
        raise HTTPException(status_code=403, detail="Missing or invalid CSRF token.")


async def csrf_form(request: Request) -> FormData:
    """Dependency for every form page POST: parse the form and enforce the CSRF token."""
    form = await request.form()
    sent = form.get(CSRF_FIELD)
    if not isinstance(sent, str) or not sent:
        sent = request.headers.get(CSRF_HEADER, "")
    _check_csrf(request, sent)
    return form


def csrf_header(request: Request) -> None:
    """Dependency for JSON page POSTs: the token travels only in ``X-CSRF-Token``."""
    _check_csrf(request, request.headers.get(CSRF_HEADER, ""))


Form = Annotated[FormData, Depends(csrf_form)]
CsrfHeader = Depends(csrf_header)


# -------------------------------------------------------------- form helpers


def form_text(form: FormData, key: str) -> str | None:
    value = form.get(key)
    return value if isinstance(value, str) else None


def clean_text(value: str | None) -> str | None:
    """Form text -> ``None`` when blank, else trimmed; for routing decisions only.

    Stored text is normalised and bounded by the Service, not here.
    """
    if value is None:
        return None
    value = value.strip()
    return value or None
