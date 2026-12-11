# Builds the onedir converter and stages it into the plugin's bin/.
# Usage:  powershell -ExecutionPolicy Bypass -File build.ps1
#
# The PyInstaller spec resolves its data paths from the current directory, so the
# build MUST run from inside spp_downgrader/ — the Push-Location below guarantees it.
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
Push-Location (Join-Path $root "spp_downgrader")
try {
    # `python -m PyInstaller` works whether or not the console script is on PATH.
    python -m PyInstaller uspp_tool.spec --noconfirm
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }
    $dist = Join-Path $root "spp_downgrader\dist\uspp_tool"
    $exe = Join-Path $dist "uspp_tool.exe"
    if (-not (Test-Path -LiteralPath $exe)) { throw "build failed: $exe not found" }
    $bin = Join-Path $root "universal_spp_plugin\bin"
    $target = Join-Path $bin "uspp_tool"
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    $stage = Join-Path $bin (".uspp-stage-" + [guid]::NewGuid().ToString("N"))
    $backup = Join-Path $bin (".uspp-backup-" + [guid]::NewGuid().ToString("N"))
    $resolvedBin = (Resolve-Path -LiteralPath $bin).Path
    foreach ($candidate in @($target, $stage, $backup)) {
        $resolvedCandidate = [IO.Path]::GetFullPath($candidate)
        if (-not $resolvedCandidate.StartsWith($resolvedBin + [IO.Path]::DirectorySeparatorChar)) {
            throw "refusing to stage converter outside plugin bin: $resolvedCandidate"
        }
    }
    $backedUp = $false
    try {
        Copy-Item -LiteralPath $dist -Destination $stage -Recurse
        if (Test-Path -LiteralPath $target) {
            Rename-Item -LiteralPath $target -NewName ([IO.Path]::GetFileName($backup))
            $backedUp = $true
        }
        try {
            Rename-Item -LiteralPath $stage -NewName "uspp_tool"
        } catch {
            try {
                if ($backedUp) { Rename-Item -LiteralPath $backup -NewName "uspp_tool" }
            } catch {
                throw "Converter replacement and rollback failed; backup is at $backup"
            }
            throw
        }
        if ($backedUp) { Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction Continue }
    } finally {
        if (Test-Path -LiteralPath $stage) {
            Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    $legacy = Join-Path $bin "uspp_tool.exe"
    if (Test-Path -LiteralPath $legacy) {
        $resolvedLegacy = (Resolve-Path -LiteralPath $legacy).Path
        $resolvedBin = (Resolve-Path -LiteralPath $bin).Path
        if (-not $resolvedLegacy.StartsWith($resolvedBin + [IO.Path]::DirectorySeparatorChar)) {
            throw "refusing to remove legacy converter outside plugin bin: $resolvedLegacy"
        }
        Remove-Item -LiteralPath $resolvedLegacy -Force
    }
    Write-Host "OK -> universal_spp_plugin\bin\uspp_tool\uspp_tool.exe"
} finally {
    Pop-Location
}
