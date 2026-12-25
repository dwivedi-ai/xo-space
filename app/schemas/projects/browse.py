"""What the project list, tree, preview and file history answer."""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel


class Project(BaseModel):
    id: str
    display_name: str
    description: Optional[str] = None
    created_at: Optional[str] = None
    unscaffolded: bool


class ListProjectsResponse(BaseModel):
    items: list[Project]
    total: int


class TreeEntry(BaseModel):
    """One row of a project's file explorer.

    ``size_bytes`` is set for files, ``entries`` for directories, and both are
    optional: a broken symlink or a file deleted mid-listing still gets a row
    with a name, just without detail.
    """

    name: str
    relative_path: str
    is_dir: bool = False
    size_bytes: Optional[int] = None
    modified_at: Optional[str] = None
    entries: Optional[int] = None


class ProjectTreeResponse(BaseModel):
    project_id: str
    relative_path: str
    parent_relative_path: Optional[str] = None
    dirs: list[TreeEntry]
    files: list[TreeEntry]


class FilePreviewResponse(BaseModel):
    """One file's text. ``version`` (the SHA-256 of the file's bytes, whole)
    is what a save names as its ``base_version``; ``editable`` and
    ``not_editable_reason`` (``read_only_place`` | ``too_large`` |
    ``not_text`` | ``not_utf8`` | ``truncated`` | ``historical``) say whether
    the editor may open it; ``place`` (``ordinary`` | ``runs_code`` |
    ``read_only``) whether a save needs the person's confirmation. ``bom``:
    the file starts with a UTF-8 BOM, left out of ``content`` and kept by a
    save. ``line_endings``: ``lf`` | ``crlf`` | ``mixed`` | ``none``."""

    project_id: str
    relative_path: str
    name: str
    kind: str
    size_bytes: int
    modified_at: Optional[str] = None
    truncated: bool
    content: str
    version: Optional[str] = None
    editable: bool = False
    not_editable_reason: Optional[str] = None
    place: Optional[str] = None
    bom: bool = False
    line_endings: Optional[str] = None


class FileHistoryCommit(BaseModel):
    """One commit touching the file.

    ``additions``/``deletions`` are ``None`` when git has no counts to
    give: a binary file, or a commit that only renamed it. ``path`` is
    the file's name at that commit — echo it back as ``commit_path``
    back as ``commit_path`` when asking /file for that version, so
    renamed files resolve under the name the commit knew.
    """

    hash: str
    short_hash: str
    author: str
    date: Optional[str] = None
    subject: str
    additions: Optional[int] = None
    deletions: Optional[int] = None
    path: Optional[str] = None


class FileHistoryResponse(BaseModel):
    project_id: str
    relative_path: str
    is_repo: bool
    items: list[FileHistoryCommit]
    total: int
