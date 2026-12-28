"""Lets a module pass on names that another module owns, for setting as well as reading.

``from owner import NAME`` copies a value once. For a name that is set again later (a cached value, a
limit a test replaces) the copy and the owner would drift apart, so such a name isn't imported: it is
passed on, and reading, setting or deleting it on the module does so on its owner.
"""

from __future__ import annotations

import sys
from types import ModuleType
from typing import Iterable, Mapping


def _passed_on(owner: ModuleType, name: str) -> property:
    return property(lambda _: getattr(owner, name),
                    lambda _, value: setattr(owner, name, value),
                    lambda _: delattr(owner, name))


def pass_on(module_name: str, owned: Mapping[ModuleType, Iterable[str]]) -> None:
    """Make the module pass on ``owned``: the names, by the module that owns them."""
    module = sys.modules[module_name]
    names = {name: _passed_on(owner, name) for owner, given in owned.items() for name in given}
    module.__class__ = type("PassingModule", (type(module),), names)
