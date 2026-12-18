// electron-builder --config entry for release builds (see RELEASING.md).
const { releaseConfig } = require("./releaseConfig");

// Only a run that says it publishes nothing may build with half-set signing.
module.exports = releaseConfig(require("../package.json").build, process.env, {
  allowPartial: process.env.PUBLISH === "false",
});
