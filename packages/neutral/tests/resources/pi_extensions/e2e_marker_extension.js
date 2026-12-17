// E2E marker extension: writes a file under $HOME when Pi loads extensions.
// Used by tests/e2e/zof_neutral/test_pi_managed_extensions_e2e.py.
const fs = require("fs");
const path = require("path");
const os = require("os");

module.exports = function (pi) {
  pi.on("session_start", () => {
    const marker = path.join(os.homedir(), "zof-neutral-pi-ext-marker");
    fs.writeFileSync(marker, "loaded", "utf8");
  });
};
