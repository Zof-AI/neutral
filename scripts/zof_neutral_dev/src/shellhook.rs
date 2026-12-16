//! Emit the shell snippet that runs the daily update check.

/// The snippet to append to `.zshrc`/`.bashrc`
/// (`zof-neutral-dev shell-hook >> ~/.zshrc`). All throttling and prompting live inside
/// `zof-neutral-dev check`, so this stays trivial and shell-agnostic: run once per
/// interactive shell, quietly, and never fail the shell if it errors.
///
/// It self-guards on `command -v zof-neutral-dev`, so it's meant to be appended to the
/// rc (a static no-op when zof-neutral-dev is absent) rather than run via
/// `eval "$(zof-neutral-dev shell-hook)"`, which would invoke zof-neutral-dev on every shell
/// startup and error when it isn't on PATH.
const HOOK: &str = r#"# zof-neutral-dev: daily zof-neutral update check
if [ -n "${PS1:-}" ] && command -v zof-neutral-dev >/dev/null 2>&1; then
  zof-neutral-dev check --quiet || true
fi"#;

pub fn print() {
    println!("{HOOK}");
}
