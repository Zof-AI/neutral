"""Spaces: small web apps agents build for people, kept beside their sessions.

* :mod:`~zof_neutral.workspace.spaces.service` — one viewer's operations, used by the
  ``/v1/spaces`` routes (:mod:`zof_neutral.server.spaces`).
* :mod:`~zof_neutral.workspace.spaces.access` — :class:`SpaceAccess`, who may do what.
* :mod:`~zof_neutral.workspace.spaces.documents` — revisioned records on create-only files.
* :mod:`~zof_neutral.workspace.spaces.constraints` — guides and cross-record rules.
* :mod:`~zof_neutral.workspace.spaces.actions` — declared actions and the action ledger.
* :mod:`~zof_neutral.workspace.spaces.progress` — action progress from session state.

Storage is a :class:`~zof_neutral.stores.space_store.SpaceStore`. See
``designs/SPACES.md``.
"""
