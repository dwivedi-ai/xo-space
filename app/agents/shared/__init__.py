"""
The broker's chat/session engine — agent-agnostic runtime that turns an
HTTP request into normalized chat events and persists session metadata.

- messages      : normalized MessageResponse shapes + converters
- sessions_io   : session listing / file lookup over the project layout

None of these name a specific agent; they resolve behavior via the adapters
capability loader.
"""
