"""What changing the theme sends."""

from typing import Literal

from app.schemas.common import ForbidExtra


class ThemeBody(ForbidExtra):
    theme: Literal["space", "quirq", "midnight", "graphite", "linen"]
