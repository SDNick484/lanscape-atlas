"""``lanscape_atlas.errors``: the one mapping from domain exceptions to a client answer."""

from __future__ import annotations

import logging

import pytest

from lanscape_atlas.errors import (
    INTERNAL_ERROR_MESSAGE,
    Invalid,
    NotFound,
    classify,
    message_of,
    unexpected,
)


def test_subclasses_keep_old_except_clauses_working() -> None:
    assert issubclass(NotFound, KeyError) and issubclass(Invalid, ValueError)


def test_not_found_str_is_the_bare_message() -> None:
    assert str(NotFound("no device with id 5")) == "no device with id 5"
    assert str(NotFound()) == "not found"


def test_classify_domain_errors() -> None:
    nf = classify(NotFound("no device with id 5"))
    assert nf is not None and (nf.status, nf.message) == (404, "no device with id 5")
    inv = classify(Invalid("trust must be one of ['new']"))
    assert inv is not None and (inv.status, inv.message) == (422, "trust must be one of ['new']")
    assert classify(NotFound()) is not None and classify(Invalid()) is not None
    over = classify(OverflowError("Python int too large to convert to SQLite INTEGER"))
    assert over is not None and (over.status, over.message) == (422, "integer out of range")


@pytest.mark.parametrize("exc", [KeyError("k"), ValueError("v"), RuntimeError("r")])
def test_classify_leaves_bare_errors_unmapped(exc: Exception) -> None:
    assert classify(exc) is None


def test_unexpected_logs_with_traceback_and_hides_the_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    exc = KeyError("secret_column")
    with caplog.at_level(logging.ERROR, logger="lanscape_atlas.errors"):
        answer = unexpected(exc, "GET /x")
    assert (answer.status, answer.message) == (500, INTERNAL_ERROR_MESSAGE)
    assert "secret_column" not in answer.message
    (record,) = caplog.records
    assert record.exc_info is not None and record.exc_info[1] is exc


def test_message_of_prefers_the_first_arg() -> None:
    assert message_of(KeyError("x"), "d") == "x"
    assert message_of(ValueError(), "d") == "d"
