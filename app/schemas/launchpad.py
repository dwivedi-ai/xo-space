"""What deploying a project sends."""

from __future__ import annotations

import re
from typing import Optional

from pydantic import Field, field_validator, model_validator

from app.schemas.common import ForbidExtra
from app.services.launchpad import launchpad

APP_NAME = r"^[a-z0-9](?:[a-z0-9-]{0,23}[a-z0-9])?$"
#: An app the owner lets a push deploy (``needs other_apps``' ``data.apps[].id``): a slug, or a workflow file name.
ALLOWED_APP = re.compile(r"[a-z0-9][a-z0-9.-]{0,127}\Z")
MAX_ENV = 200
MAX_ENV_VALUE = 32 * 1024


class DeployRequest(ForbidExtra):
    name: Optional[str] = Field(None, pattern=APP_NAME)
    port: Optional[int] = Field(None, ge=1, le=65535)
    health_path: Optional[str] = Field(None, max_length=200)
    create_repo: bool = False
    repo_name: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9._-]{1,100}$")
    #: Confirms deploy.json's repo when it is not one of the project's own remotes (``needs confirm_repo``).
    use_repo: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
    recreate: bool = False
    rebuild: bool = False
    #: Pushes even though the push deploys these apps outside the owner's Launchpad account (``needs other_apps``:
    #: each app's ``id`` from ``data.apps``, a slug or a workflow file name). For this deploy only.
    allow_apps: list[str] = Field(default_factory=list, max_length=50)
    size: Optional[str] = Field(None, max_length=20)
    storage_path: Optional[str] = Field(None, max_length=200)
    storage_size: Optional[int] = Field(None, ge=1, le=20)
    env: dict[str, str] = Field(default_factory=dict)
    sensitive: list[str] = Field(default_factory=list, max_length=MAX_ENV)

    @field_validator("size")
    @classmethod
    def _size(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        name = launchpad.size_name(value)
        if name is None:
            raise ValueError("one of " + ", ".join(launchpad.size_names()) + " (or mini, small, medium, large)")
        return name

    @field_validator("storage_path")
    @classmethod
    def _storage_path(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and not launchpad.storage_ok(value):
            raise ValueError("an absolute path other than /, without .. or spaces")
        return value

    @model_validator(mode="after")
    def _storage(self) -> "DeployRequest":
        if self.storage_size is not None and not self.storage_path:
            raise ValueError("storage_size needs storage_path")
        return self

    @field_validator("health_path")
    @classmethod
    def _health(cls, value: Optional[str]) -> Optional[str]:
        if value not in (None, "") and not launchpad.HEALTH_RE.fullmatch(value):
            raise ValueError("must start with / and contain no spaces; empty for a port check")
        return value

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > MAX_ENV:
            raise ValueError(f"at most {MAX_ENV} variables")
        for key, item in value.items():
            if not launchpad.ENV_RE.fullmatch(key):
                raise ValueError("names are letters, digits and _, not starting with a digit")
            if len(item) > MAX_ENV_VALUE:
                raise ValueError(f"the value of {key} is too long")
        return value

    @field_validator("sensitive")
    @classmethod
    def _sensitive(cls, value: list[str]) -> list[str]:
        for key in value:
            if not launchpad.ENV_RE.fullmatch(key):
                raise ValueError("names are letters, digits and _, not starting with a digit")
        return value

    @field_validator("allow_apps")
    @classmethod
    def _allow_apps(cls, value: list[str]) -> list[str]:
        for app in value:
            if not ALLOWED_APP.fullmatch(app):
                raise ValueError("an app id from data.apps: a slug or a launchpad-*.yml file name")
        return value


class LinkRequest(ForbidExtra):
    app: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*$")


class AgentRequest(ForbidExtra):
    note: Optional[str] = Field(None, max_length=4000)
    client_id: Optional[str] = Field(None, min_length=1, max_length=120, pattern=r"^[A-Za-z0-9._:-]+$")
