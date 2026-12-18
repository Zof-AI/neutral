// electron-builder --config entry for previews (see RELEASING.md).
const { previewConfig } = require("./releaseConfig");
const { build, version } = require("../package.json");

module.exports = previewConfig(build, version, process.env.PREVIEW_NUMBER, process.env);
