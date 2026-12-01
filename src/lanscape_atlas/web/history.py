"""The History page: change batches, paged, with undo.

``GET /history`` lists batches newest first (a batch is never split across pages) and
``POST /history/{id}/undo`` undoes one, keeping the actor filter and page number.
``UndoConflict`` renders inline as 409 and ``Invalid`` as 422.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, Response

from lanscape_atlas.errors import Invalid
from lanscape_atlas.service import UndoConflict
from lanscape_atlas.service import queries as q
from lanscape_atlas.web.common import (
    ACTOR,
    MAX_PAGE,
    Form,
    PathId,
    clean_text,
    exc_message,
    form_text,
    get_service,
    redirect,
    render,
)

# One page of History (batches, never split).
HISTORY_PAGE_SIZE = 50

router = APIRouter(include_in_schema=False)


@dataclass(frozen=True)
class BatchView:
    id: int
    actor: str
    at: str
    changes: list[q.ChangeView]
    undone: bool
    undoes: int | None
    can_undo: bool


def _history_page(
    request: Request,
    actor: str | None = None,
    flash: tuple[str, str] | None = None,
    status_code: int = 200,
    page: int = 1,
) -> HTMLResponse:
    svc = get_service(request)
    with svc.lock:
        total, ids = q.history_batch_ids(
            svc.conn,
            limit=HISTORY_PAGE_SIZE,
            offset=(page - 1) * HISTORY_PAGE_SIZE,
            actor=actor or None,
        )
        pages = max(1, -(-total // HISTORY_PAGE_SIZE))
        if page > pages:  # a stale link past the end shows the last page
            page = pages
            total, ids = q.history_batch_ids(
                svc.conn,
                limit=HISTORY_PAGE_SIZE,
                offset=(page - 1) * HISTORY_PAGE_SIZE,
                actor=actor or None,
            )
        changes = q.changes_in_batches(svc.conn, ids)
        links = q.undo_links(svc.conn, ids)
    grouped: dict[int, list[q.ChangeView]] = {}
    for ch in changes:
        grouped.setdefault(ch.batch_id, []).append(ch)
    undone = set(links.values())
    batches = []
    for bid, rows in sorted(grouped.items(), reverse=True):
        undoes = links.get(bid)
        is_undone = bid in undone
        batches.append(
            BatchView(
                id=bid,
                actor=rows[0].actor,
                at=rows[0].at,
                changes=list(reversed(rows)),
                undone=is_undone,
                undoes=undoes,
                # Ruling 36a: same rule as the service; undoing an undo is a redo.
                can_undo=not is_undone,
            )
        )
    return render(
        request,
        "history.html",
        {
            "nav": "history",
            "batches": batches,
            "actor": actor or "",
            "flash": flash,
            "total": total,
            "page": page,
            "pages": pages,
            "page_size": HISTORY_PAGE_SIZE,
            "first": (page - 1) * HISTORY_PAGE_SIZE + 1 if batches else 0,
            "last": (page - 1) * HISTORY_PAGE_SIZE + len(batches),
        },
        status_code,
    )


def _page_number(raw: str | None) -> int:
    """A page number from a form or query value; anything unusable is page 1."""
    try:
        return min(max(1, int(raw or "1")), MAX_PAGE)
    except ValueError:
        return 1


@router.get("/history", response_class=HTMLResponse)
def history_page(
    request: Request,
    actor: str | None = None,
    page: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 1,
) -> HTMLResponse:
    return _history_page(request, actor, page=page)


@router.post("/history/{batch_id}/undo", response_model=None)
def history_undo(request: Request, batch_id: PathId, form: Form) -> Response:
    # Keep the page's actor filter and page number (hidden form fields, else the query string).
    actor = clean_text(form_text(form, "actor")) or clean_text(request.query_params.get("actor"))
    page = _page_number(form_text(form, "page") or request.query_params.get("page"))
    try:
        get_service(request).undo(ACTOR, batch_id)
    except UndoConflict as e:
        if e.conflicting:
            ids = ", ".join(f"#{b}" for b in e.conflicting)
            msg = f"Cannot undo #{batch_id}: later changes touch the same data ({ids})."
            msg += " Undo those first."
        else:
            msg = f"#{batch_id}: {e}"
        return _history_page(request, actor, flash=("error", msg), status_code=409, page=page)
    except Invalid as e:
        flash = ("error", f"#{batch_id}: {exc_message(e)}")
        return _history_page(request, actor, flash=flash, status_code=422, page=page)
    params = {k: v for k, v in (("actor", actor), ("page", str(page) if page > 1 else "")) if v}
    suffix = "?" + urlencode(params) if params else ""
    return redirect(request, "/history" + suffix)
