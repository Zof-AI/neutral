"""The web's secret-looking file list mirrors the room's, so the Files tree marks the same files."""

import re
from pathlib import Path

from zof_neutral.runner.neutral_room_secrets import SECRET_PATTERNS

_WEB = Path(__file__).parents[4] / "apps" / "web" / "src" / "lib" / "secretPaths.ts"


def test_the_web_list_equals_the_rooms():
    listed = re.search(r"SECRET_PATTERNS = \[(.*?)\] as const", _WEB.read_text(), re.DOTALL)
    assert listed is not None
    assert tuple(re.findall(r'"([^"]+)"', listed.group(1))) == SECRET_PATTERNS
