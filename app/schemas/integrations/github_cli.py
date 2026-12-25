"""What GitHub's command-line sign-in sends."""

from pydantic import BaseModel


class CliSessionBody(BaseModel):
    session_id: str
