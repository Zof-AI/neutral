"""The web's template tests read the server's JSON Schema keywords from one shared file."""

from __future__ import annotations

import json

from tests._helpers.repo_paths import REPO_ROOT
from zof_neutral.workspace.spaces.service import _SCHEMA_KEYS

_KEYWORDS_FILE = REPO_ROOT / "apps/web/src/spaces/templates/spaceSchemaKeywords.json"


def test_the_shared_keyword_file_matches_what_the_server_accepts() -> None:
    assert sorted(json.loads(_KEYWORDS_FILE.read_text())) == sorted(_SCHEMA_KEYS)
