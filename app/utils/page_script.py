"""Values written into the inline script of an HTML page this server answers with."""

from __future__ import annotations

import json
from typing import Any


def script_json(value: Any) -> str:
    """``value`` as JSON for use inside a ``<script>`` element: the same value,
    with ``<`` written as an escape. Every page that puts a value into its
    script uses this.
    """
    return json.dumps(value).replace("<", "\\u003c")
