# Neutral installer for Windows:
#   powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Zof-AI/neutral/main/scripts/install.ps1 | iex"
# Installs uv if it is missing, then `uv tool install zof-neutral` from PyPI.
# Set $env:ZOF_NEUTRAL_VERSION to pin a release, or $env:ZOF_NEUTRAL_EXTRAS (e.g. "databricks") to add extras.

$ErrorActionPreference = "Stop"

function Find-Uv {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($dir in @("$env:USERPROFILE\.local\bin", "$env:USERPROFILE\.cargo\bin")) {
        $candidate = Join-Path $dir "uv.exe"
        if (Test-Path $candidate) { return $candidate }
    }
    return $null
}

$uv = Find-Uv
if (-not $uv) {
    Write-Host "==> Installing uv"
    powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    $uv = Find-Uv
    if (-not $uv) {
        throw "uv was installed but not found. Open a new terminal and run: uv tool install zof-neutral"
    }
}

$target = "zof-neutral"
if ($env:ZOF_NEUTRAL_EXTRAS) { $target += "[$($env:ZOF_NEUTRAL_EXTRAS)]" }
if ($env:ZOF_NEUTRAL_VERSION) { $target += "==$($env:ZOF_NEUTRAL_VERSION)" }

Write-Host "==> Installing Neutral ($target)"
& $uv tool install --force --python 3.12 $target
if ($LASTEXITCODE -ne 0) { throw "uv tool install $target failed (exit $LASTEXITCODE)." }

& $uv tool update-shell | Out-Null
$bin = (& $uv tool dir --bin).Trim()
$cli = Join-Path $bin "zof-neutral.exe"
& $cli --version
if ($LASTEXITCODE -ne 0) { throw "Neutral installed, but $cli did not run." }

Write-Host ""
Write-Host "Neutral installed successfully. Open a new terminal, then run:"
Write-Host "  zof-neutral            # first run sets up a model and a local web UI"
Write-Host "  zof-neutral server     # run the server and web app"
Write-Host "To remove it but keep your data: zof-neutral uninstall --yes"
