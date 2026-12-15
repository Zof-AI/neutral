"""Write apps/desktop/.oxlintrc.json: the web app's rules, minus the page-only one."""

import json
from pathlib import Path

web = json.loads(Path("apps/web/.oxlintrc.json").read_text())
config = {
    "$schema": "../web/node_modules/oxlint/configuration_schema.json",
    "plugins": web["plugins"],
    "categories": web["categories"],
    "rules": {**web["rules"], "no-restricted-globals": "off"},
    "ignorePatterns": ["dist", "dist-dev", "node_modules", "overlay", "server-selector-v2"],
}
Path("apps/desktop/.oxlintrc.json").write_text(
    json.dumps(config, indent=2, ensure_ascii=False) + "\n"
)
