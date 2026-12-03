"""The approval-gate contract the Zepto order path uses, re-exported from marketplace.approvals.

Zepto code relies on duck typing: any gate with require/consume and any exception
carrying a ``code`` from APPROVAL_CODES works.
"""
from __future__ import annotations

from marketplace.approvals import (Approval, ApprovalConsumed, ApprovalError, ApprovalExpired,  # noqa: F401
                                   ApprovalGate, ApprovalMismatch, ApprovalRequired)

SCOPE = 'zepto_cart'
_ERRORS = {cls.code: cls for cls in (ApprovalRequired, ApprovalMismatch, ApprovalExpired, ApprovalConsumed)}
APPROVAL_CODES = frozenset(_ERRORS)


def approval_error(code: str) -> ApprovalError:
    """The gate's error for ``code`` (used by in-memory test gates)."""
    if code not in _ERRORS:
        raise ValueError('Unknown approval error code: ' + code)
    return _ERRORS[code]()


def approval_code(error: BaseException) -> str | None:
    """The approval code of an error from any gate implementation, else None."""
    code = getattr(error, 'code', None)
    return code if code in APPROVAL_CODES else None
