"""What signing in to GitHub with a token sends."""

from pydantic import BaseModel


class TokenBody(BaseModel):
    token: str
