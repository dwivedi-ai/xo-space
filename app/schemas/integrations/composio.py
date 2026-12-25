"""What connecting apps through Composio sends."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel


class ApiKeyBody(BaseModel):
    api_key: str


class ConnectBody(BaseModel):
    auth_scheme: str = "OAUTH2"
    redirect_uri: Optional[str] = None
    # `alias` labels the account ("work-gmail"); `allow_multiple` is what makes this a
    # second account rather than a replacement of the existing one.
    alias: Optional[str] = None
    allow_multiple: bool = False


class DisconnectBody(BaseModel):
    connected_account_id: str


class ScopeBody(BaseModel):
    """This workspace's opinion about one toolkit. Omitted fields are left alone."""

    enabled: Optional[bool] = None
    connected_account_ids: Optional[list[str]] = None


class PrefsBody(BaseModel):
    actions: dict[str, bool]
