import inspect
from typing import get_args

from app.agents.shared import contract


def test_modes():
    assert set(get_args(contract.PermissionMode)) == {"ask", "accept_edits", "plan", "deny_unasked", "auto", "bypass"}
    assert contract.REVIEWED_BY_HOST == {"ask", "accept_edits", "plan", "deny_unasked"}


def test_update_takes_no_mode():
    assert "permission_mode" not in inspect.signature(contract.Session.update).parameters
