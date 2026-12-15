set -euo pipefail
sudo sysctl -qw kernel.apparmor_restrict_unprivileged_userns=0 || true
sudo apt-get update -qq; sudo apt-get install -y -qq tmux bubblewrap ripgrep >/dev/null
pipx install -q uv
for d in "${@:-work}"; do (cd "$d"; uv sync -q --extra all --group dev); done
