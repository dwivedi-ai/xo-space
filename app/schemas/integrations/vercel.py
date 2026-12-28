"""What signing in to Vercel sends."""

from pydantic import BaseModel, Field


class TokenBody(BaseModel):
    token: str = Field(max_length=4096)


class ExchangeBody(BaseModel):
    """The finish step. `callback_url` is the whole URL from the address bar;
    `code` accepts one too, since that is the field people paste into."""

    code: str | None = Field(default=None, max_length=8192)
    state: str | None = Field(default=None, max_length=4096)
    callback_url: str | None = Field(default=None, max_length=8192)
