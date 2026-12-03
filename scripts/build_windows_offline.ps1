#requires -Version 5.1
<#
.SYNOPSIS
  W01-A: Build simulated Windows x64 NiceGUI server + launcher offline ZIP.
.DESCRIPTION
  Native internet-connected Windows build host required. The target bundle
  does not call pip/uv/Git/CDN; full W02 air-gapped certification is pending.
.PARAMETER SimulationOnly
  Exclude the external vendor driver for a smaller, NON-RELEASE test artifact.
  Default includes pinned Vötsch dependency but DOES NOT enable hardware I/O.
.PARAMETER UseReviewedClosure
  Install the runtime from the REVIEWED, hash-locked dependency closure
  (requirements-w02-runtime.lock) out of a verified wheelhouse, with no index
  access at all. The frozen bundle then contains exactly the reviewed
  artifacts, and its SBOM and license inventory describe that closure instead
  of the build environment. Without this switch the historical connected
  resolution is used and the build environment inventory is reported.
.PARAMETER Variant
  W01 (default): simulated, loopback-only feasibility bundle.
  PreProduction: the FULL server with G08 authentication, G07 recording,
  STOP fencing and the optional supervised H02 physical profile path. It
  embeds an integrity-manifested build-revision.json so permit-bound profile
  admission can identify the exact GUI/driver revisions without a git
  checkout. NOT a certified release.
#>
[CmdletBinding()]
param(
    [switch]$Clean,
    [string]$OutputDir = "dist",
    [ValidateSet("Portable")][string]$Configuration = "Portable",
    [ValidatePattern('^[0-9A-Za-z][0-9A-Za-z.+-]{0,48}$')][string]$Version = "0.1.0-w01",
    [string]$Python = "python",
    [switch]$SimulationOnly,
    [switch]$UseReviewedClosure,
    [string]$WheelhouseDir = "",
    [string]$BuildWheelhouseDir = "",
    [ValidateSet("W01", "PreProduction")][string]$Variant = "W01"
)
$ErrorActionPreference = "Stop"
if ($env:OS -ne "Windows_NT") { throw "Build offline bundle natively on Windows." }
if (-not [Environment]::Is64BitOperatingSystem) { throw "Windows x64 is required." }
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ([IO.Path]::IsPathRooted($OutputDir)) { $output = [IO.Path]::GetFullPath($OutputDir) }
else { $output = [IO.Path]::GetFullPath((Join-Path (Get-Location).Path $OutputDir)) }
New-Item -Path $output -ItemType Directory -Force | Out-Null
$variantKey = if ($Variant -eq "PreProduction") { "preproduction" } else { "w01" }
$preProduction = $Variant -eq "PreProduction"
$name = if ($preProduction) {
    "ClimateChamber-Web-Windows-x64-$Version-preproduction-offline"
} else {
    "ClimateChamber-Web-Windows-x64-$Version-offline"
}
$zip = Join-Path $output ($name + ".zip")
$checksum = $zip + ".sha256"
if ($Clean) { Remove-Item $zip, $checksum -Force -ErrorAction SilentlyContinue }
if (Test-Path $zip) { throw "Output ZIP exists: $zip (use -Clean or a different version)" }
$work = Join-Path $env:TEMP ("chamber-offline-" + [guid]::NewGuid().ToString("N"))
$stampFile = Join-Path $repo "chamber_web/build-revision.json"
$createdStamp = $false
New-Item -ItemType Directory -Path $work | Out-Null
function Native([string]$command, [string[]]$arguments) {
    & $command @arguments
    if ($LASTEXITCODE -ne 0) { throw "Native command failed ($LASTEXITCODE): $command $($arguments -join ' ')" }
}
try {
    $bundle = Join-Path $work $name
    $server = Join-Path $bundle "server"
    New-Item -Path $server -ItemType Directory -Force | Out-Null
    Native $Python @("-m", "venv", (Join-Path $work "venv"))
    $py = Join-Path $work "venv/Scripts/python.exe"
    $closureLock = Join-Path $repo "requirements-w02-runtime.lock"
    $closureManifest = Join-Path $repo "w02-closure-manifest.json"
    $buildRequirements = Join-Path $repo "requirements-w02-build.txt"
    $buildLock = Join-Path $repo "requirements-w02-build.lock"
    $buildManifest = Join-Path $repo "w02-build-closure-manifest.json"
    $freezerLock = Join-Path $work "requirements-w02-freezer.lock"
    $wheelhouse = if ($WheelhouseDir) { $WheelhouseDir } else { Join-Path $work "wheelhouse" }
    $buildWheelhouse = if ($BuildWheelhouseDir) { $BuildWheelhouseDir } else { Join-Path $work "build-wheelhouse" }
    if ($UseReviewedClosure) {
        # The reviewed closure: hash-locked, complete, and installed with NO
        # index access. Hydrate the exact audited wheel URLs and SHA-256 values
        # rather than re-resolving latest transitive versions from PyPI. The
        # vendored driver is still rebuilt from its pinned commit, and verified
        # against its committed hash before freezing.
        if (-not (Test-Path $closureLock)) { throw "The reviewed closure lock is missing" }
        if (-not (Test-Path $closureManifest)) { throw "The reviewed closure manifest is missing" }
        if (-not (Test-Path $buildLock)) { throw "The reviewed build-tool lock is missing" }
        if (-not (Test-Path $buildManifest)) { throw "The reviewed build-tool manifest is missing" }
        New-Item -Path $wheelhouse -ItemType Directory -Force | Out-Null
        # Bootstrap with stdlib only: exact reviewed wheel URLs and hashes,
        # never pip's resolver.  An operator may instead provide an already
        # populated wheelhouse, which is verified below before use.
        if (-not $BuildWheelhouseDir) {
            Native $Python @((Join-Path $repo "scripts/w02_build_bootstrap.py"),
                              "--requirements", $buildRequirements,
                              "--lock", $buildLock,
                              "--manifest", $buildManifest,
                              "--wheelhouse", $buildWheelhouse)
        }
        # A separate tool environment keeps the build requirements (the pinned
        # build backend, the marker parser) out of the runtime environment that
        # is frozen into the bundle.
        Native $Python @("-m", "venv", (Join-Path $work "closure-venv"))
        $closurePy = Join-Path $work "closure-venv/Scripts/python.exe"
        Native $closurePy @("-m", "pip", "install", "--disable-pip-version-check",
                            "--no-index", "--find-links", $buildWheelhouse,
                            "--require-hashes", "-r", $buildLock)
        Push-Location $repo
        try {
            Native $closurePy @("-m", "scripts.w02_closure", "verify",
                                "--wheelhouse", $buildWheelhouse,
                                "--lock", $buildLock,
                                "--manifest", $buildManifest,
                                "--target", "win_amd64-cp312")
            Native $closurePy @("-m", "scripts.w02_closure", "hydrate",
                                "--requirements", (Join-Path $repo "requirements-web.txt"),
                                "--vcs-requirement", (Join-Path $repo "requirements-hardware.txt"),
                                "--wheelhouse", $wheelhouse,
                                "--lock", $closureLock,
                                "--manifest", $closureManifest,
                                "--target", "win_amd64-cp312")
            # Fail closed unless every wheel matches the reviewed closure.
            Native $closurePy @("-m", "scripts.w02_closure", "verify",
                                "--wheelhouse", $wheelhouse, "--lock", $closureLock,
                                "--manifest", $closureManifest, "--target", "win_amd64-cp312")
        }
        finally { Pop-Location }
        Native $py @("-m", "pip", "install", "--disable-pip-version-check",
                     "--no-index", "--find-links", $wheelhouse, "--require-hashes",
                     "-r", $closureLock)
        # PyInstaller freezes whatever this interpreter can import, so only
        # the freezer subset of the reviewed build closure (PyInstaller and its
        # own dependencies) is installed here. Build-only tooling such as
        # cryptography/cffi stays in closure-venv and out of the bundle. This
        # command cannot contact an index.
        Push-Location $repo
        try {
            Native $closurePy @("-m", "scripts.w02_freezer", "lock",
                                "--build-lock", $buildLock, "--out", $freezerLock)
        }
        finally { Pop-Location }
        Native $py @("-m", "pip", "install", "--disable-pip-version-check",
                     "--no-index", "--find-links", $buildWheelhouse,
                     "--require-hashes", "-r", $freezerLock)
        # Fail closed unless the freeze environment is exactly the reviewed
        # runtime closure plus the freezer subset.
        Push-Location $repo
        try {
            Native $py @("-m", "scripts.w02_freezer", "check-env",
                         "--runtime-lock", $closureLock, "--freezer-lock", $freezerLock)
        }
        finally { Pop-Location }
    }
    else {
        Native $py @("-m", "pip", "install", "--disable-pip-version-check", "-r",
                     (Join-Path $repo "requirements-web.txt"))
        if (-not $SimulationOnly) {
            # Fails closed if native Git or the exact pinned driver revision is unavailable.
            Native $py @("-m", "pip", "install", "--disable-pip-version-check", "-r",
                         (Join-Path $repo "requirements-hardware.txt"))
        }
    }
    if (-not $UseReviewedClosure) {
        # Historical connected feasibility/developer path only.  The reviewed
        # release path above installs PyInstaller from the hash-locked build
        # wheelhouse and never resolves from an index.
        Native $py @("-m", "pip", "install", "--disable-pip-version-check", "pyinstaller==6.16.0")
    }
    if ($preProduction) {
        # H02 admission binds the exact GUI and driver revisions. A frozen
        # bundle has no git checkout (and a hash-locked wheelhouse may lose the
        # driver's direct_url.json), so record an integrity-manifested stamp
        # from this clean build tree before freezing.
        Native $py @((Join-Path $repo "scripts/build_revision.py"),
                     "--out", $stampFile)
        $createdStamp = $true
    }
    $serverEntry = if ($preProduction) {
        Join-Path $repo "scripts/preproduction_server.py"
    } else {
        Join-Path $repo "scripts/windows_server.py"
    }
    $freeze = @(
        "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir",
        "--name", "ClimateChamberServer", "--paths", $repo,
        "--paths", (Join-Path $repo "plugins/votsch"),
        "--paths", (Join-Path $repo "plugins/automotive_standards"),
        "--collect-data", "chamber_library_automotive",
        "--distpath", (Join-Path $work "frozen"), "--workpath", (Join-Path $work "build"),
        "--specpath", $work, "--collect-all", "nicegui", "--collect-data", "chamber_web",
        "--hidden-import", "chamber_web.adapters.fake",
        "--hidden-import", "chamber_web.adapters.alternate_stub",
        "--hidden-import", "chamber_web.adapters.votsch",
        "--hidden-import", "chamber_adapter_votsch.adapter",
        "--hidden-import", "chamber_adapter_votsch.backend",
        "--hidden-import", "chamber_web.libraries.registry",
        "--hidden-import", "chamber_library_automotive.library",
        "--hidden-import", "chamber_library_automotive.templates",
        "--hidden-import", "chamber_library_automotive.parametric",
        "--hidden-import", "chamber_library_automotive.family",
        "--hidden-import", "chamber_library_automotive.partial",
        "--hidden-import", "chamber_web.adapters.registry"
    )
    if (-not $SimulationOnly) { $freeze += @("--collect-all", "VotschTechnikClimateChamber") }
    $freeze += $serverEntry
    Native $py $freeze
    if ($UseReviewedClosure) {
        Push-Location $repo
        try {
            Native $py @("-m", "scripts.w02_freezer", "check-bundle",
                         "--bundle", (Join-Path $work "frozen/ClimateChamberServer"))
        }
        finally { Pop-Location }
    }
    Copy-Item (Join-Path $work "frozen/ClimateChamberServer/*") $server -Recurse -Force
    $serverExe = Join-Path $server "ClimateChamberServer.exe"
    if (-not (Test-Path $serverExe)) { throw "Frozen server executable is missing" }
    $testFlags = @("--self-test")
    if (-not $SimulationOnly) { $testFlags += @("--require-module", "VotschTechnikClimateChamber") }
    Native $serverExe $testFlags

    # Script A is a genuinely separate maintained thin-launcher build. The
    # reviewed path must pass the same hash-locked build tools through to its
    # private build venv; otherwise a nested connected PyInstaller resolution
    # would silently reopen the closure.
    $launcherEntry = if ($preProduction) { "scripts/preproduction_launcher.py" } else { "scripts/windows_launcher.py" }
    if ($UseReviewedClosure) {
        & (Join-Path $repo "scripts/build_windows_launcher.ps1") -Clean -OutputDir $bundle `
            -Configuration $Configuration -Version $Version -Python $Python `
            -Entry $launcherEntry -Variant $variantKey `
            -BuildWheelhouseDir $buildWheelhouse -BuildLock $freezerLock
    }
    else {
        & (Join-Path $repo "scripts/build_windows_launcher.ps1") -Clean -OutputDir $bundle `
            -Configuration $Configuration -Version $Version -Python $Python `
            -Entry $launcherEntry -Variant $variantKey
    }
    if (-not $?) { throw "Launcher build failed" }
    if ($preProduction) {
        Copy-Item (Join-Path $repo "README_PREPRODUCTION_WINDOWS.md") $bundle
        Copy-Item (Join-Path $repo "scripts/chamber.env.example") $bundle
    } else {
        Copy-Item (Join-Path $repo "README_OFFLINE_WINDOWS.md") $bundle
    }
    Copy-Item (Join-Path $repo "scripts/create_windows_shortcuts.ps1") $bundle
    $manifestArgs = @((Join-Path $repo "scripts/windows_manifest.py"),
        "--bundle", $bundle, "--create", "--version", $Version,
        "--variant", $variantKey,
        "--requirements-web", (Join-Path $repo "requirements-web.txt"),
        "--requirements-hardware", (Join-Path $repo "requirements-hardware.txt"))
    if (-not $SimulationOnly) { $manifestArgs += "--include-driver" }
    if ($UseReviewedClosure) {
        # The SBOM and the license inventory describe the reviewed runtime
        # closure, not the build environment, and the closure digest is
        # recorded with the manifest.
        $manifestArgs += @("--closure-manifest", $closureManifest,
                            "--closure-lock", $closureLock)
    }
    Native $py $manifestArgs
    # Fresh extraction and integrity verification before accepting the archive.
    Compress-Archive -Path $bundle -DestinationPath $zip -CompressionLevel Optimal
    $scratch = Join-Path $work "verify"
    Expand-Archive -LiteralPath $zip -DestinationPath $scratch
    Native $py @((Join-Path $repo "scripts/windows_manifest.py"), "--bundle",
                 (Join-Path $scratch $name), "--verify")
    ((Get-FileHash -Algorithm SHA256 $zip).Hash.ToLowerInvariant() +
      "  " + [IO.Path]::GetFileName($zip)) | Set-Content -Encoding ASCII $checksum
    if ($preProduction) {
        Write-Host "Pre-production runtime: supervised physical capability included; NOT certified"
    } else {
        Write-Host "Simulation-only runtime: physical chamber I/O DISABLED"
    }
    Write-Host "Offline bundle: $zip"
    Write-Host "SHA256: $checksum"
}
finally {
    if ($createdStamp) { Remove-Item $stampFile -Force -ErrorAction SilentlyContinue }
    Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue
}
