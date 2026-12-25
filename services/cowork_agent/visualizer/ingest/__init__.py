"""Ingest layer — reads raw runtime logs, produces normalised events.

Two modules:

* :mod:`events` — frozen dataclasses for every event type a sink
  needs. The shape is sink-oriented, not jsonl-shape-oriented.
* :mod:`jsonl_tail` — seek-tail with offset persistence. Per-file
  state; survives restarts via ``~/.quirq/projects/offsets.json``.

Turning a raw log line into an :class:`events.Event` lives in the
**source** layer (each agent's ``visualizer_source`` capability), not
here, and so does pairing related lines. A source drops every field
that isn't on the allowlist in docs/watcher-design.md §5.2.
"""
