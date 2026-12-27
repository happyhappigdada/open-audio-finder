# One-click installer for open-audio-finder (Windows PowerShell)
# Usage:
#   powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/happyhappigdada/open-audio-finder/main/scripts/install.ps1 | iex"
# Optional dynamic Playwright browser sniffer:
#   $env:OAF_DYNAMIC="1"; irm https://raw.githubusercontent.com/happyhappigdada/open-audio-finder/main/scripts/install.ps1 | iex

$ErrorActionPreference = "Stop"

$RepoGitUrl = if ($env:OAF_REPO_URL) { $env:OAF_REPO_URL } else { "git+https://github.com/happyhappigdada/open-audio-finder.git" }
$PythonVersion = if ($env:OAF_PYTHON_VERSION) { $env:OAF_PYTHON_VERSION } else { "3.12" }
$InstallDynamic = ($env:OAF_DYNAMIC -eq "1")

function Write-Info($msg) { Write-Host "[open-audio-finder] $msg" -ForegroundColor Cyan }
function Write-Warn($msg) { Write-Host "[open-audio-finder] $msg" -ForegroundColor Yellow }

function Refresh-LocalPath {
    $candidates = @(
        (Join-Path $env:USERPROFILE ".local\bin"),
        (Join-Path $env:USERPROFILE ".cargo\bin"),
        (Join-Path $env:LOCALAPPDATA "Programs\uv")
    )
    foreach ($dir in $candidates) {
        if ((Test-Path $dir) -and ($env:Path -notlike "*$dir*")) {
            $env:Path = "$dir;$env:Path"
        }
    }
}

Refresh-LocalPath

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Error "git is required to install from GitHub. Install Git for Windows first: https://git-scm.com/download/win (or run: winget install Git.Git)"
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Info "Installing uv (fast standalone Python & CLI manager)..."
    Invoke-RestMethod "https://astral.sh/uv/install.ps1" | Invoke-Expression
    Refresh-LocalPath
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Error "uv was installed, but could not be located in PATH. Please restart PowerShell and re-run this installer."
}

Write-Info "Installing open-audio-finder (Python $PythonVersion, isolated uv tool)..."
if ($InstallDynamic) {
    & uv tool install --force --upgrade --python $PythonVersion --with "playwright>=1.48.0" $RepoGitUrl
} else {
    & uv tool install --force --upgrade --python $PythonVersion $RepoGitUrl
}
if ($LASTEXITCODE -ne 0) {
    Write-Error "uv tool install failed with exit code $LASTEXITCODE"
}

try { & uv tool update-shell | Out-Null } catch {}
Refresh-LocalPath

if (Get-Command open-audio-finder -ErrorAction SilentlyContinue) {
    Write-Info "Installation complete!"
    & open-audio-finder version
    Write-Host ""
    Write-Host "Quick start:" -ForegroundColor Green
    Write-Host '  open-audio-finder search -q "Wilson Phillips Hold On" --intent song'
    Write-Host '  oaf build -q "邓丽君" --intent artist --out teresa.m3u8'
    Write-Host "  open-audio-finder update --with-seed"
} else {
    Write-Warn "Installed! Open a new PowerShell window so PATH refreshes, then run: open-audio-finder version"
}
