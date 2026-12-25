from app.agents.shared.acp.history import ActivitySource
from . import history


class Source(ActivitySource):
    name = "grok_build"
    files = staticmethod(history.files)
    decode = staticmethod(history.decode)
