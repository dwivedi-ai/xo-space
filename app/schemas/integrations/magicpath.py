"""What signing in to MagicPath sends."""

from pydantic import BaseModel, Field


class LoginBody(BaseModel):
    # Raw authorization code, or the full callback URL pasted from the browser.
    # None/blank selects the login-URL bootstrap response instead of an exchange.
    code: str | None = Field(default=None, max_length=16384)
