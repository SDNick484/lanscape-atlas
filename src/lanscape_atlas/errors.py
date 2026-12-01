"""Domain exceptions and the one place that maps them to a client-facing answer.

``NotFound`` and ``Invalid`` are what the service layer (and the web helpers around
it) raise for an unknown id or a refused input. They subclass ``KeyError`` and
``ValueError`` so code written before them (``except ValueError``) still works, but
the web app, the MCP server and the pages treat only these two as the client's
mistake. A *bare* ``KeyError`` or ``ValueError`` is a bug: it is logged with its
traceback and answered with a generic 500 that does not echo the internal message.

``classify`` is the single mapping: every API route, page and MCP tool goes through it
(directly, or through ``web.app`` and ``mcp_server`` which call it). Add a new domain
failure here, not in a handler.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)

#: What a client sees for a bug. The detail is in the log, never in the response.
INTERNAL_ERROR_MESSAGE = "internal error"


class NotFound(KeyError):
    """An id or key that does not exist (404). ``str(exc)`` is the bare message."""

    def __str__(self) -> str:
        # str(KeyError("x")) is "'x'"; show the message itself.
        return str(self.args[0]) if self.args else "not found"


class Invalid(ValueError):
    """An input the service refuses (422); the message says what to fix."""


@dataclass(frozen=True)
class Classified:
    """How to answer for an exception: an HTTP status and the text to show."""

    status: int
    message: str


def message_of(exc: BaseException, default: str) -> str:
    """The exception's own message (``args[0]``), or ``default`` if it has none."""
    return str(exc.args[0]) if exc.args else default


def classify(exc: BaseException) -> Classified | None:
    """The client-facing answer for a domain failure, or ``None`` if ``exc`` is not one.

    ``NotFound`` is 404 and ``Invalid`` is 422, each with its own message. An
    ``OverflowError`` (an int too large for sqlite, raised straight from the driver)
    is 422 "integer out of range". Anything else, a bare ``KeyError`` or ``ValueError``
    included, returns ``None``: it is a bug, so use ``unexpected`` for the answer.
    """
    if isinstance(exc, NotFound):
        return Classified(404, message_of(exc, "not found"))
    if isinstance(exc, Invalid):
        return Classified(422, message_of(exc, "invalid request"))
    if isinstance(exc, OverflowError):
        return Classified(422, "integer out of range")
    return None


def unexpected(exc: BaseException, where: str) -> Classified:
    """Log ``exc`` with its traceback (``where`` names the route or tool); answer a generic 500."""
    log.error("unexpected %s in %s", type(exc).__name__, where, exc_info=exc)
    return Classified(500, INTERNAL_ERROR_MESSAGE)
