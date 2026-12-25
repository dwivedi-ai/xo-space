"""What the agents did: the watcher, and the views it writes.

``watcher.py`` runs once per tick (``app/workers/activity.py``): it reads the
agents' own sessions through each agent's ``activity_source`` and writes the
project records (``app/services/projects/metadata/``) and the Space's views
(``views.py``). The files are read with ``app/core/storage/reader.py``; the routes
ask for them through the scope handles in ``app/services/projects/scopes.py``.
"""
