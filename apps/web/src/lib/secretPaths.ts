// Mirrors SECRET_PATTERNS in packages/neutral/src/zof_neutral/runner/neutral_room_secrets.py
// (a Python test keeps them equal): files a room never copies, carries in or lands.
export const SECRET_PATTERNS = [
  ".env",
  ".env.*",
  "*.pem",
  "*.key",
  "*.p8",
  "*.p12",
  "*.pfx",
  "*.jks",
  "*.keystore",
  "*.ppk",
  "*.asc",
  "*.gpg",
  "id_rsa*",
  "id_dsa*",
  "id_ecdsa*",
  "id_ed25519*",
  ".ssh/**",
  ".gnupg/**",
  ".aws/**",
  ".azure/**",
  ".config/gcloud/**",
  ".kube/**",
  "kubeconfig*",
  "credentials",
  "credentials.json",
  "*credentials*.json",
  "service-account*.json",
  "client_secret*.json",
  ".npmrc",
  ".yarnrc.yml",
  ".pypirc",
  ".netrc",
  "_netrc",
  ".git-credentials",
  ".docker/config.json",
  ".cargo/credentials*",
  ".gem/credentials",
  ".composer/auth.json",
  "*.tfstate",
  "*.tfstate.*",
  "*.tfvars",
] as const;

const segment = (name: string, pattern: string) =>
  new RegExp(
    `^${pattern
      .replace(/[.+^${}()|[\]\\]/g, "\\$&")
      .replace(/\*/g, ".*")
      .replace(/\?/g, ".")}$`,
  ).test(name);

function matches(parts: readonly string[], pattern: readonly string[]): boolean {
  if (pattern.length === 0) return parts.length === 0;
  const [head, ...rest] = pattern;
  if (head === "**")
    return parts.some((_, index) => matches(parts.slice(index), rest)) || matches([], rest);
  return parts.length > 0 && segment(parts[0]!, head!) && matches(parts.slice(1), rest);
}

/** Whether `path` looks like a secret, matched anywhere in the tree as the room's git does. */
export function looksSecret(path: string): boolean {
  const parts = path.replace(/\/+$/, "").toLowerCase().split("/");
  return SECRET_PATTERNS.some((pattern) =>
    matches(parts, ["**", ...pattern.toLowerCase().split("/")]),
  );
}
