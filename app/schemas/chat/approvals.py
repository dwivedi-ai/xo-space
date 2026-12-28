"""What answering an approval sends."""

from __future__ import annotations

from typing import Any, Literal, Optional, Union

from pydantic import Field

from app.schemas.common import ForbidExtra


class DecisionBody(ForbidExtra):
    decision: Literal["allow", "deny", "answer", "approve", "send_back", "done", "cant", "continue", "wait", "move"]
    scope: Optional[Literal["once", "thread", "rule"]] = None
    option: Optional[str] = Field(None, max_length=200)
    answer: Optional[Union[str, dict[str, Union[str, list[str]]]]] = None
    note: Optional[str] = Field(None, max_length=4000)
    edited_input: Optional[dict[str, Any]] = None
    rule_sentence: Optional[str] = Field(None, max_length=2000)
    idempotency_key: str = Field(min_length=1, max_length=200)
