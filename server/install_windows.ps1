# Native Windows (win_amd64) Server installation for Lumine 2 (RTX 30/40/50 series).
# Zero WSL2, zero CUDA Toolkit, zero Visual Studio/MSVC required.
# Uses uv to bootstrap standalone Python 3.13 into server/.venv-windows and installs
# official PyPI wheels (torch+cu130, triton-windows, portable Triton/SDPA kernels).
[CmdletBinding()]
param(
    [switch]$SkipSmoke
)
$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { throw 'Run server/install_windows.ps1 in Windows PowerShell.' }

function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program failed (exit $LASTEXITCODE). Fix the error above and rerun install_windows.ps1." }
}

$cache = Join-Path $PSScriptRoot '.install-cache-windows'
$venvDir = Join-Path $PSScriptRoot '.venv-windows'
$serverPython = Join-Path $venvDir 'Scripts\python.exe'
$clientUv = Join-Path (Split-Path $PSScriptRoot -Parent) 'client\.install-cache\uv\uv.exe'

$storage = @{
    UV_PYTHON_INSTALL_DIR = (Join-Path $cache 'python')
    UV_CACHE_DIR          = (Join-Path $cache 'uv-cache')
    PIP_CACHE_DIR         = (Join-Path $cache 'pip')
    TRITON_CACHE_DIR      = (Join-Path $cache 'triton')
    XDG_CACHE_HOME        = (Join-Path $cache 'xdg')
    TEMP                  = (Join-Path $cache 'tmp')
    TMP                   = (Join-Path $cache 'tmp')
}
$previousStorage = @{}
foreach ($name in $storage.Keys) {
    $previousStorage[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
$previousManagedPython = $env:UV_MANAGED_PYTHON

try {
    foreach ($name in $storage.Keys) {
        New-Item -ItemType Directory -Force -Path $storage[$name] | Out-Null
        [Environment]::SetEnvironmentVariable($name, $storage[$name], 'Process')
    }
    $env:UV_MANAGED_PYTHON = '1'

    Write-Host '[1/3] Preparing native Windows Python 3.13 environment (server/.venv-windows)...'
    $uv = $null
    $uvCommand = Get-Command uv -ErrorAction SilentlyContinue
    if ($uvCommand) {
        $uv = $uvCommand.Source
    } elseif (Test-Path -LiteralPath $clientUv) {
        $uv = $clientUv
    } elseif (Test-Path -LiteralPath (Join-Path $cache 'uv\uv.exe')) {
        $uv = Join-Path $cache 'uv\uv.exe'
    } else {
        $installer = Join-Path $cache 'install-uv.ps1'
        Invoke-WebRequest 'https://astral.sh/uv/install.ps1' -UseBasicParsing -OutFile $installer
        $oldInstallDir = $env:UV_INSTALL_DIR
        $oldNoModifyPath = $env:UV_NO_MODIFY_PATH
        try {
            $env:UV_INSTALL_DIR = Join-Path $cache 'uv'
            $env:UV_NO_MODIFY_PATH = '1'
            Invoke-Checked powershell.exe @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $installer)
            $uv = Join-Path $env:UV_INSTALL_DIR 'uv.exe'
        } finally {
            $env:UV_INSTALL_DIR = $oldInstallDir
            $env:UV_NO_MODIFY_PATH = $oldNoModifyPath
        }
    }

    if (-not (Test-Path -LiteralPath $serverPython)) {
        Invoke-Checked $uv @('venv', '--python', '3.13', '--seed', $venvDir)
    }

    Invoke-Checked $serverPython @('-c', "import sys; assert sys.platform == 'win32' and sys.version_info >= (3, 13), 'Windows Python 3.13+ required'")

    Write-Host '[2/3] Installing PyTorch (CUDA 13.0), triton-windows, and Lumine 2 Server (official PyPI wheels)...'
    Invoke-Checked $uv @(
        'pip', 'install',
        '--python', $serverPython,
        'torch==2.12.0', 'torchvision==0.27.0',
        '--index-url', 'https://download.pytorch.org/whl/cu130'
    )
    Invoke-Checked $uv @(
        'pip', 'install',
        '--python', $serverPython,
        '-e', $PSScriptRoot,
        '--extra-index-url', 'https://download.pytorch.org/whl/cu130',
        '--index-strategy', 'unsafe-best-match'
    )

    if (-not $SkipSmoke) {
        Write-Host '[3/3] Running GPU kernel smoke test (no model weights required)...'
        Invoke-Checked $serverPython @('-m', 'sash.check_install', '--smoke')
    } else {
        Write-Host '[3/3] Skipping GPU smoke test (-SkipSmoke specified).'
    }

    Write-Host ''
    Write-Host 'Native Windows Server installation complete!'
    Write-Host 'Start via Start-Lumine2.bat or: $env:MODEL_PATH="..\model"; .\.venv-windows\Scripts\python.exe -m sash.server --port 8000'
} finally {
    foreach ($name in $previousStorage.Keys) {
        if ($null -eq $previousStorage[$name]) {
            Remove-Item "Env:$name" -ErrorAction SilentlyContinue
        } else {
            [Environment]::SetEnvironmentVariable($name, $previousStorage[$name], 'Process')
        }
    }
    $env:UV_MANAGED_PYTHON = $previousManagedPython
}
