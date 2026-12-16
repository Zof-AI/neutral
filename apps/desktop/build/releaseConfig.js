// Signing for release builds, driven only by environment variable names so the
// repo holds no signing identities. package.json stays the unsigned default.

const AZURE_OIDC_ENV = ["AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_SUBSCRIPTION_ID"];

const SIGNING_ENV = {
  // CSC_* is the Developer ID Application certificate; APPLE_API_KEY is the
  // path to the App Store Connect .p8 key that notarytool uses.
  mac: ["CSC_LINK", "CSC_KEY_PASSWORD", "APPLE_API_KEY", "APPLE_API_KEY_ID", "APPLE_API_ISSUER"],
  win: [
    "AZURE_TRUSTED_SIGNING_ENDPOINT",
    "AZURE_TRUSTED_SIGNING_ACCOUNT",
    "AZURE_TRUSTED_SIGNING_CERTIFICATE_PROFILE",
    "AZURE_TRUSTED_SIGNING_PUBLISHER",
    ...AZURE_OIDC_ENV,
  ],
  // AppImage and deb ship unsigned; the feed's sha512 is their integrity check.
  linux: [],
};

const FEED_ENV = ["UPDATE_FEED_STORAGE_ACCOUNT", "UPDATE_FEED_CONTAINER", ...AZURE_OIDC_ENV];

const PLATFORMS = Object.keys(SIGNING_ENV);
const TAG_PREFIX = "refs/tags/desktop-v";

function missingEnv(names, env) {
  return names.filter((name) => !String(env[name] ?? "").trim());
}

function signingStatus(platform, env) {
  const names = SIGNING_ENV[platform];
  if (!names)
    throw new Error(`Unknown platform "${platform}"; expected one of ${PLATFORMS.join(", ")}.`);
  const missing = missingEnv(names, env);
  return {
    signed: names.length > 0 && missing.length === 0,
    partial: missing.length > 0 && missing.length < names.length,
    missing,
  };
}

// Problems that stop a release job; an empty list means it may go ahead.
function releaseProblems({ platform, env, requireSigning, ref, version }) {
  const problems = [];
  if (ref?.startsWith("refs/tags/") && ref !== `${TAG_PREFIX}${version}`) {
    problems.push(
      `Tag ${ref.slice("refs/tags/".length)} does not match package.json version ${version}; tag desktop-v${version}.`,
    );
  }
  if (!platform) return problems;
  const status = signingStatus(platform, env);
  if (status.partial && requireSigning) {
    problems.push(`${platform} signing is half configured; missing ${status.missing.join(", ")}.`);
  } else if (requireSigning && SIGNING_ENV[platform].length > 0 && !status.signed) {
    problems.push(
      `A release must be signed, but ${platform} signing is not configured; missing ${status.missing.join(", ")}.`,
    );
  }
  return problems;
}

function isPublishRef(ref) {
  return typeof ref === "string" && ref.startsWith(TAG_PREFIX);
}

// The electron-builder config for a release: package.json's, plus signing for
// each platform whose variables are all set. Half-set signing is an error unless
// the run publishes nothing, where that platform is built unsigned.
function releaseConfig(base, env, { allowPartial = false } = {}) {
  const config = structuredClone(base);
  const mac = signingStatus("mac", env);
  const win = signingStatus("win", env);
  for (const [platform, status] of [
    ["mac", mac],
    ["win", win],
  ]) {
    if (status.partial && !allowPartial) {
      throw new Error(
        `${platform} signing is half configured; missing ${status.missing.join(", ")}.`,
      );
    }
  }
  if (mac.signed) {
    // No identity means electron-builder signs with the CSC_LINK certificate.
    delete config.mac.identity;
    config.mac.notarize = true;
    config.dmg = { ...config.dmg, sign: true };
  }
  if (win.signed) {
    config.win = {
      ...config.win,
      azureSignOptions: {
        endpoint: env.AZURE_TRUSTED_SIGNING_ENDPOINT,
        codeSigningAccountName: env.AZURE_TRUSTED_SIGNING_ACCOUNT,
        certificateProfileName: env.AZURE_TRUSTED_SIGNING_CERTIFICATE_PROFILE,
        publisherName: env.AZURE_TRUSTED_SIGNING_PUBLISHER,
      },
    };
  }
  return config;
}

module.exports = {
  FEED_ENV,
  PLATFORMS,
  SIGNING_ENV,
  isPublishRef,
  missingEnv,
  releaseConfig,
  releaseProblems,
  signingStatus,
};
