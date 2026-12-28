"""What the Google Drive routes take."""

from pydantic import BaseModel


class CreateRemoteBody(BaseModel):
    name: str
    force: bool = False


class SubmitCodeBody(BaseModel):
    code: str


class MkdirBody(BaseModel):
    path: str


class RmdirBody(BaseModel):
    path: str
