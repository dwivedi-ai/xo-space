"""What adding or removing a project sends."""

from pydantic import StrictBool, StrictStr

from app.schemas.common import ForbidExtra


class CloneProject(ForbidExtra):
    project_id: StrictStr
    repository_url: StrictStr
    #: As on ``POST /api/files/mkdir`` with ``scaffold``: written to
    #: ``.xo/project.json``; blank or absent means the folder name / no brief.
    display_name: StrictStr | None = None
    description: StrictStr | None = None
    #: False: answer 202 with a clone job at once (``/api/xo-projects/clones/{id}``).
    wait: StrictBool = True


class RemoveProject(ForbidExtra):
    confirm_project_id: StrictStr
