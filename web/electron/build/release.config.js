// electron-builder --config entry for release builds (see RELEASING.md).
const { releaseConfig } = require("./releaseConfig");

module.exports = releaseConfig(require("../package.json").build, process.env);
