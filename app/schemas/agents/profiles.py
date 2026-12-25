"""What adding or changing an agent sends."""

from __future__ import annotations

from pydantic import BaseModel, Field, create_model

from services.cowork_agent.adapters.loader import list_capability_providers, load_capability


class CreateAgentBody(BaseModel):
    """Payload for POST /api/agents."""

    name: str = Field(..., min_length=1, max_length=200)
    id: str | None = Field(None, max_length=80)
    description: str | None = Field(None, max_length=4000)
    workspace: str | None = Field(None, max_length=2048)
    # Target backend; defaults to the active agent when omitted. Validated at
    # dispatch against the installed adapters (via load_capability), so no
    # backend name is hardcoded here.
    backend: str | None = Field(None, max_length=80)


class _CommonAgentFields(BaseModel):
    name: str | None = Field(None, max_length=200)
    description: str | None = Field(None, max_length=4000)
    workspace: str | None = Field(None, max_length=2048)
    model: str | None = Field(None, max_length=400)


def _own_fields() -> dict:
    """Each backend's own PATCH fields (``PatchFields`` in its ``agents`` module): name -> (type, field)."""
    fields: dict = {}
    for name in list_capability_providers("agents"):
        own = getattr(load_capability("agents", agent=name), "PatchFields", None)
        for field, info in (own.model_fields if own else {}).items():
            fields[field] = (info.annotation, info)
    return fields


UpdateAgentBody = create_model(
    "UpdateAgentBody", __base__=_CommonAgentFields, __module__=__name__,
    __doc__="PATCH /api/agents/{id} — only fields present in the JSON body are applied.", **_own_fields())
