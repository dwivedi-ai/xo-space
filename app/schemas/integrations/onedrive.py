"""What the OneDrive routes take."""

from pydantic import BaseModel


class CreateRemoteBody(BaseModel):
    name: str
    force: bool = False


class SubmitCodeBody(BaseModel):
    code: str
