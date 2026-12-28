"""What the secrets routes take and answer."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel


class SecretSummary(BaseModel):
    key: str
    is_set: bool
    preview: Optional[str] = None


class ListSecretsResponse(BaseModel):
    items: list[SecretSummary]
    total: int


class RevealResponse(BaseModel):
    key: str
    value: str


class SecretItem(BaseModel):
    key: str
    value: str


class PutSecretsRequest(BaseModel):
    items: list[SecretItem]


class PatchSecretRequest(BaseModel):
    value: str


class DeleteSecretResponse(BaseModel):
    key: str
    deleted: bool
