"""What installing or previewing a skill sends."""

from typing import Optional

from pydantic import BaseModel, Field, model_validator

from app.schemas.common import ForbidExtra
from app.services.skills import sources as skill_sources


class InstallRequest(BaseModel):
    name: Optional[str] = None
    project: Optional[str] = Field(None, min_length=1, max_length=200)
    preview_id: Optional[str] = Field(None, max_length=64)
    skills: Optional[list[str]] = Field(None, max_length=skill_sources.MAX_SKILLS)
    replace: bool = False

    @model_validator(mode="after")
    def _one_source(self) -> "InstallRequest":
        if (self.name is None) == (self.preview_id is None):
            raise ValueError("Send either name (a catalog skill) or preview_id (a GitHub preview).")
        if self.preview_id is not None and not self.skills:
            raise ValueError("Choose at least one skill from the preview.")
        return self


class PreviewRequest(ForbidExtra):
    repo: str = Field(min_length=1, max_length=500)
    ref: Optional[str] = Field(None, max_length=200)
