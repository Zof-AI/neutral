// Product identity for the Neutral desktop app.
//
// One place for the name the OS shows (menus, About, dialogs, notifications),
// the bundle/app id, and the per-user settings folder. Release and dev builds
// differ so a dev build never reads or writes the installed app's settings.
// The CLI's own state under ~/.zof-neutral is not touched here.

"use strict";

const path = require("node:path");

const PRODUCT_NAME = "Neutral";
const DEV_PRODUCT_NAME = `${PRODUCT_NAME} Dev`;
const APP_ID = "ai.zof.neutral";
const DEV_APP_ID = `${APP_ID}-dev`;
// Where new versions are published; a copy that can't update itself sends people here.
const RELEASES_URL = "https://github.com/Zof-AI/neutral/releases";
// The settings folder keeps the app's first name, so renaming it loses no saved servers.
const SETTINGS_FOLDER = "Zof Neutral";

/** Name shown by the OS for this build. */
function appDisplayName(isDevBuild) {
  return isDevBuild ? DEV_PRODUCT_NAME : PRODUCT_NAME;
}

/** Bundle / AppUserModel id for this build. */
function appIdFor(isDevBuild) {
  return isDevBuild ? DEV_APP_ID : APP_ID;
}

/**
 * The per-user settings folder: <appData>/Zof Neutral (or "Zof Neutral Dev"), whatever the shown name.
 *
 * @param {string} appData Electron's `app.getPath("appData")`.
 * @param {boolean} isDevBuild
 */
function userDataDir(appData, isDevBuild) {
  if (typeof appData !== "string" || appData === "") {
    throw new TypeError("userDataDir needs the appData path");
  }
  return path.join(appData, isDevBuild ? `${SETTINGS_FOLDER} Dev` : SETTINGS_FOLDER);
}

module.exports = {
  PRODUCT_NAME,
  DEV_PRODUCT_NAME,
  RELEASES_URL,
  APP_ID,
  DEV_APP_ID,
  appDisplayName,
  appIdFor,
  userDataDir,
};
