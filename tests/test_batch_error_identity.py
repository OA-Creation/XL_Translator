"""Batch-format errors keep their public identity after moving below the flows."""

import pickle

import pytest

from core import batch_errors, numbered_batch
from core.call_ledger import REASON_BAD_FORMAT, REASON_COUNT_MISMATCH
from core.context_pack import _format_failure
from engines import base_engine


def test_old_import_paths_export_the_same_exception_types() -> None:
    assert numbered_batch.NumberedParseError is batch_errors.NumberedParseError
    assert numbered_batch.PartialBatchError is batch_errors.PartialBatchError
    assert base_engine.ResponseParseError is batch_errors.ResponseParseError


@pytest.mark.parametrize("error_type", [batch_errors.NumberedParseError, batch_errors.ResponseParseError])
def test_parse_errors_preserve_defaults_and_explicit_reasons(
    error_type: type[batch_errors.NumberedParseError] | type[batch_errors.ResponseParseError],
) -> None:
    default = error_type("bad response")
    assert str(default) == "bad response"
    assert default.ledger_reason == REASON_BAD_FORMAT
    mismatch = error_type("missing response", ledger_reason=REASON_COUNT_MISMATCH)
    assert mismatch.ledger_reason == REASON_COUNT_MISMATCH
    assert _format_failure(default)
    assert _format_failure(mismatch)
    assert type(pickle.loads(pickle.dumps(default))) is error_type


def test_partial_error_preserves_copies_and_classification() -> None:
    partial, missing = {"source": "translation"}, ["other"]
    error = batch_errors.PartialBatchError("partial response", partial=partial, missing=missing)
    partial.clear()
    missing.clear()
    assert str(error) == "partial response"
    assert error.partial == {"source": "translation"}
    assert error.missing == ["other"]
    assert error.partial_adopted
    assert error.ledger_reason == REASON_COUNT_MISMATCH
    assert _format_failure(error)


@pytest.mark.parametrize("error", [ValueError("bad response"), RuntimeError("unavailable"), TypeError("invalid")])
def test_unrelated_errors_are_not_format_failures(error: Exception) -> None:
    assert not _format_failure(error)
