"""What adding or changing an agent sends."""

from pydantic import BaseModel, Field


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


class UpdateAgentBody(BaseModel):
    """PATCH /api/agents/{id} — only fields present in the JSON body are applied."""

    name: str | None = Field(None, max_length=200)
    description: str | None = Field(None, max_length=4000)
    workspace: str | None = Field(None, max_length=2048)
    model: str | None = Field(None, max_length=400)
    identity_name: str | None = Field(None, max_length=200)
    identity_emoji: str | None = Field(None, max_length=32)
    # Hermes-only today: writes to ``<profile>/SOUL.md``. OpenClaw uses
    # ``identity_*`` for the same role; claude_code doesn't take it.
    system_prompt: str | None = Field(None, max_length=64_000)
