"""Files that look like secrets: never copied, carried or landed, whatever .gitignore says."""

from __future__ import annotations

import fnmatch

SECRET_PATTERNS = (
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
)
# Git pathspecs: every secret-looking file, and everything else.
SECRETS = tuple(f":(glob,icase)**/{pattern}" for pattern in SECRET_PATTERNS)
NOT_SECRETS = tuple(f":(exclude,glob,icase)**/{pattern}" for pattern in SECRET_PATTERNS)


def _matches(parts: list[str], pattern: list[str]) -> bool:
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(_matches(parts[index:], pattern[1:]) for index in range(len(parts) + 1))
    return (
        bool(parts)
        and fnmatch.fnmatchcase(parts[0], pattern[0])
        and _matches(parts[1:], pattern[1:])
    )


def looks_secret(path: str) -> bool:
    """Whether *path*, relative to the repository, matches :data:`SECRETS` as git would."""
    parts = path.lower().split("/")
    return any(_matches(parts, ["**", *pattern.lower().split("/")]) for pattern in SECRET_PATTERNS)
