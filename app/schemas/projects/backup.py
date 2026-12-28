"""What backing up and restoring projects sends."""

from __future__ import annotations

from pydantic import BaseModel, Field


class SetupBody(BaseModel):
    passphrase: str = Field(..., min_length=1,
                             description="Symmetric encryption passphrase. Required to restore on any machine.")
    confirm_rotation: bool = Field(
        False,
        description=(
            "Required to be true when overwriting an existing, different "
            "passphrase. Rotating the passphrase makes every previously-"
            "encrypted snapshot permanently unrecoverable."
        ),
    )


class BackupBody(BaseModel):
    note: str | None = Field(None, max_length=500,
                              description="Optional short note appended to the commit message.")


class RestoreBody(BaseModel):
    snapshot_id: str | None = Field(None,
                                     description="YYYYMMDD-HHMMSS snapshot id; defaults to latest.")
    force: bool = Field(False,
                         description="Overwrite the local project folder if it exists. Destructive.")


class RestoreAllBody(BaseModel):
    snapshot_id_map: dict[str, str] | None = Field(None,
                                                    description="Per-project snapshot pins; missing projects use latest.")
    force: bool = False
