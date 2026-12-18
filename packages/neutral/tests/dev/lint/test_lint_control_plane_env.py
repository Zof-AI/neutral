"""Tests for ``scripts/dev/lint/lint_control_plane_env.py``."""

from __future__ import annotations

import scripts.dev.lint.lint_control_plane_env as lint

_SOURCE = '''\
"""Mentions ``ZOF_CONTROL_PLANE_TOKEN`` in prose, which is fine."""
import os
from zof_neutral.util.env_credentials import INSTANCE_CREDENTIAL_ENV
from zof_neutral.util import env_credentials

token = os.environ.get("ZOF_CONTROL_PLANE_TOKEN")
os.environ["ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL"] = "x"
names = env_credentials.SERVER_ONLY_CREDENTIAL_ENV_VARS
url = os.environ.get("ZOF_CONTROL_PLANE_URL")
'''


def test_flags_reads_writes_and_constants_but_not_prose_or_other_names() -> None:
    assert lint.control_plane_env_uses(_SOURCE) == [
        (3, "INSTANCE_CREDENTIAL_ENV"),
        (6, "ZOF_CONTROL_PLANE_TOKEN"),
        (7, "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL"),
        (8, "SERVER_ONLY_CREDENTIAL_ENV_VARS"),
    ]


_BUILT_SOURCE = """\
import os
PREFIX = "ZOF_CONTROL_PLANE_"
KIND = "TOKEN"

a = os.environ.get(f"ZOF_CONTROL_PLANE_{KIND}")
b = os.environ.get("ZOF_CONTROL_PLANE_" + "TOKEN")
c = os.environ.get(PREFIX + "INSTANCE_CREDENTIAL")
d = os.environ.get(f"{PREFIX}{KIND}")
os.environ[f"ZOF_CONTROL_PLANE_{kind}"] = "x"
e = os.environ.get("ZOF_" + part + "_INSTANCE_CREDENTIAL")
f = os.environ.get(PREFIX + "URL")
g = os.environ.get(f"ZOF_NEUTRAL_{name.upper()}_PATH")
h = os.environ.get(f"{provider}_TOKEN")
message = f"Set ZOF_CONTROL_PLANE_TOKEN to {value}"
other = f"ZOF_CONTROL_PLANE_{kind}_HINT"
"""


def test_flags_names_built_with_f_strings_and_concatenation() -> None:
    assert lint.control_plane_env_uses(_BUILT_SOURCE) == [
        (5, "ZOF_CONTROL_PLANE_TOKEN"),
        (6, "ZOF_CONTROL_PLANE_TOKEN"),
        (7, "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL"),
        (8, "ZOF_CONTROL_PLANE_TOKEN"),
        (9, "ZOF_CONTROL_PLANE_{...}"),
        (10, "ZOF_{...}_INSTANCE_CREDENTIAL"),
    ]


def test_a_rebound_module_name_is_not_trusted_as_text() -> None:
    source = """\
import os
PREFIX = "ZOF_CONTROL_PLANE_"
PREFIX = "ZOF_NEUTRAL_"
token = os.environ.get(PREFIX + "TOKEN")
"""
    assert lint.control_plane_env_uses(source) == []


def test_the_repository_is_clean() -> None:
    assert lint.check() == []


def test_is_registered() -> None:
    from scripts.dev.lint.custom_lint import RULES

    assert lint.RULE_NAME in {rule.name for rule in RULES}
