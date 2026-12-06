<#
.SYNOPSIS
  Functional QA of an offline Windows bundle on the machine it runs on.
.DESCRIPTION
  Extracts the bundle ZIP into -WorkDir, then checks it: ZIP and per-file SHA-256,
  version, frozen self-test, server start on loopback with fresh data, local icon
  sprite, path-traversal refusal, no dashboard content for an unauthenticated
  visitor, loopback-only listener, backup/verify (no secret keys), restart after a
  hard kill, the launcher, and the ACL of the default security directory.

  Works on Windows PowerShell 5.1 (Windows 10/11). It touches only -WorkDir, -OutDir,
  and (then removes again) %USERPROFILE%\.chamber_web if it did not exist. It starts
  the bundle's SIMULATOR on 127.0.0.1; no chamber, network device or credential is used.
  Results: log.txt, results.json, DONE.txt and the server logs in -OutDir\<timestamp>.

  This is software QA on the machine running it. It is NOT the disconnected Windows 10/11
  acceptance (run it on an offline machine for that), a signature check, or HIL.
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File windows_bundle_qa.ps1 -BundleZip C:\drop\ClimateChamber-Web-Windows-x64-1.0.0rc1-preproduction-offline.zip
#>
param(
    [Parameter(Mandatory = $true)][string]$BundleZip,
    [string]$Sha256File = "$BundleZip.sha256",
    [string]$OutDir = (Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) 'qa-results'),
    [string]$WorkDir = 'C:\qa'
)
$ErrorActionPreference = 'Continue'
$stamp  = Get-Date -Format 'yyyyMMdd-HHmmss'
$out    = Join-Path $OutDir $stamp
$work   = $WorkDir
New-Item -ItemType Directory -Force -Path $out | Out-Null
$log    = Join-Path $out 'log.txt'
$results = New-Object System.Collections.ArrayList
$deadline = (Get-Date).AddMinutes(25)

function Log([string]$m) { $line = "{0:HH:mm:ss} {1}" -f (Get-Date), $m; Add-Content -Path $log -Value $line -Encoding UTF8 }
function Check([string]$name, [bool]$ok, [string]$detail) {
    [void]$results.Add([pscustomobject]@{ name = $name; ok = $ok; detail = $detail })
    Log ("{0,-6} {1} {2}" -f $(if ($ok) { 'PASS' } else { 'FAIL' }), $name, $detail)
}
function Over() { return ((Get-Date) -gt $deadline) }
function Wait-Http([string]$url, [int]$seconds) {
    $end = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $end) {
        try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 4 $url; if ($r.StatusCode -eq 200) { return $r } } catch { Start-Sleep -Seconds 2 }
    }
    return $null
}
function Start-Server([string]$exe, [string]$tag) {
    $p = Start-Process -FilePath $exe -ArgumentList @('--port', '18791') -PassThru -WindowStyle Hidden `
         -RedirectStandardOutput "$work\server-$tag.out.log" -RedirectStandardError "$work\server-$tag.err.log"
    return $p
}

try {
    Log "QA start $stamp on $env:COMPUTERNAME"
    # ---- 0. environment ------------------------------------------------------
    $os = Get-CimInstance Win32_OperatingSystem
    Log ("OS: {0} build {1} ({2}); PowerShell {3}; user {4}; admin={5}" -f $os.Caption, $os.BuildNumber, $os.OSArchitecture,
         $PSVersionTable.PSVersion, $env:USERNAME,
         ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator))
    Log ("Free space C: {0:N1} GB" -f ((Get-PSDrive C).Free / 1GB))
    $python = (Get-Command python -ErrorAction SilentlyContinue)
    Check 'clean machine: no Python installed' ($null -eq $python) $(if ($python) { $python.Source } else { 'python not on PATH (bundle must be self-contained)' })

    # ---- 1. fetch + verify the bundle ----------------------------------------
    $zip     = Get-Item -LiteralPath $BundleZip
    $shaFile = Get-Item -LiteralPath $Sha256File
    Log "bundle: $($zip.Name)"
    if (Test-Path $work) { Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue }
    New-Item -ItemType Directory -Force -Path $work | Out-Null
    Copy-Item $zip.FullName "$work\bundle.zip"
    $expected = ((Get-Content $shaFile.FullName -Raw).Trim() -split '\s+')[0].ToLower()
    $actual   = (Get-FileHash "$work\bundle.zip" -Algorithm SHA256).Hash.ToLower()
    Check 'zip SHA-256 matches the published checksum' ($expected -eq $actual) $actual

    Expand-Archive -LiteralPath "$work\bundle.zip" -DestinationPath "$work\x" -Force
    $root = (Get-ChildItem "$work\x" -Directory | Select-Object -First 1).FullName
    Check 'archive extracts' (Test-Path "$root\server\ClimateChamberServer.exe") $root
    $server   = "$root\server\ClimateChamberServer.exe"
    $launcher = "$root\ClimateChamberLauncher.exe"

    # ---- 2. every file matches SHA256SUMS.txt; nothing extra -------------------
    $sums = @{}
    Get-Content "$root\SHA256SUMS.txt" | ForEach-Object { if ($_ -match '^([0-9a-fA-F]{64})\s+\*?(.+)$') { $sums[$Matches[2].Replace('/', '\')] = $Matches[1].ToLower() } }
    $bad = New-Object System.Collections.ArrayList
    foreach ($k in $sums.Keys) {
        $f = Join-Path $root $k
        if (-not (Test-Path $f)) { [void]$bad.Add("missing: $k"); continue }
        if ((Get-FileHash $f -Algorithm SHA256).Hash.ToLower() -ne $sums[$k]) { [void]$bad.Add("changed: $k") }
    }
    Check 'every file matches SHA256SUMS.txt' ($sums.Count -gt 0 -and $bad.Count -eq 0) ("{0} files; problems: {1}" -f $sums.Count, (($bad | Select-Object -First 3) -join '; '))
    Check 'icon sprite is in the bundle' ($null -ne (Get-ChildItem "$root\server" -Recurse -Filter 'sprite.svg' -ErrorAction SilentlyContinue | Where-Object { $_.FullName -like '*assets\lucide*' })) 'chamber_web\assets\lucide\sprite.svg'

    # ---- 3. executables run: version + self-test --------------------------------
    $ver = (& $server --version 2>&1 | Out-String).Trim()
    Check 'server --version' ($ver -match '^Climate Chamber \d+\.\d+\.\d+') $ver
    $st = & $server --self-test --require-module VotschTechnikClimateChamber 2>&1 | Out-String
    Check 'frozen self-test (no physical device opened)' ($LASTEXITCODE -eq 0) ("exit {0}: {1}" -f $LASTEXITCODE, ($st.Trim() -split "`n" | Select-Object -Last 1))

    # ---- 4. server start with fresh isolated data -------------------------------
    $data = "$work\data"
    $env:CHAMBER_SECURITY_DIR    = "$data\security"
    $env:CHAMBER_PROFILE_DB      = "$data\profiles\profiles.sqlite3"
    $env:CHAMBER_RUN_JOURNAL_DIR = "$data\runs"
    $env:CHAMBER_UNATTENDED_MAINTENANCE = '1'
    $p1 = Start-Server $server 'first'
    $login = Wait-Http 'http://127.0.0.1:18791/login' 90
    Check 'server serves /login on loopback' ($null -ne $login) $(if ($login) { "HTTP $($login.StatusCode), $($login.RawContentLength) bytes" } else { 'no response in 90 s' })
    if ($login) {
        Check 'login page names the application' ($login.Content -match 'Climate Chamber') ([regex]::Match($login.Content, '<title>[^<]*').Value)
        $spr = $null; try { $spr = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 'http://127.0.0.1:18791/_lucide/sprite.svg' } catch {}
        Check 'icon sprite served locally' ($spr -and $spr.StatusCode -eq 200 -and $spr.Headers['Content-Type'] -like 'image/svg+xml*') $(if ($spr) { "HTTP $($spr.StatusCode) $($spr.Headers['Content-Type'])" } else { 'not served' })
        $trav = $null; try { $trav = Invoke-WebRequest -UseBasicParsing -TimeoutSec 8 'http://127.0.0.1:18791/_lucide/..%5C..%5Cserver%5CClimateChamberServer.exe' -MaximumRedirection 0 } catch { $trav = $_.Exception.Response }
        $code = if ($trav) { [int]$trav.StatusCode } else { 0 }
        Check 'path traversal under /_lucide is refused' ($code -ge 400 -or $code -eq 0) "HTTP $code"
        $dash = $null; try { $dash = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 'http://127.0.0.1:18791/' } catch {}
        # NiceGUI redirects an unauthenticated browser in JavaScript, so assert what matters:
        # the response carries none of the protected dashboard content.
        $leaked = @('Set Target', 'Run Profile', 'Temperature Graph', 'Chamber Control panel') | Where-Object { $dash -and $dash.Content -like "*>$_<*" }
        Check 'unauthenticated / returns no dashboard content' ($null -ne $dash -and @($leaked).Count -eq 0) $(if ($dash) { "HTTP $($dash.StatusCode), leaked: " + (@($leaked) -join ',') } else { 'no response' })
        $listen = Get-NetTCPConnection -State Listen -LocalPort 18791 -ErrorAction SilentlyContinue | Select-Object -First 3
        Check 'listens on loopback only' ($listen -and (($listen | Where-Object { $_.LocalAddress -notin @('127.0.0.1', '::1') }).Count -eq 0)) (($listen | ForEach-Object { $_.LocalAddress }) -join ',')
    }
    Check 'data created under the configured directories' ((Test-Path "$data\security\security.sqlite3")) (@(Get-ChildItem "$data\security" -ErrorAction SilentlyContinue | ForEach-Object { $_.Name }) -join ', ')

    # ---- 5. backup + verify from the frozen bundle -----------------------------
    $b = & $server --backup-data "$work\backup1" 2>&1 | Out-String
    Check 'frozen --backup-data' ($LASTEXITCODE -eq 0) ($b.Trim() -split "`n" | Select-Object -Last 1)
    $v = & $server --verify-data "$work\backup1" 2>&1 | Out-String
    Check 'frozen --verify-data' ($LASTEXITCODE -eq 0) ($v.Trim() -split "`n" | Select-Object -Last 1)
    $secretNames = @('backup_signing_key', 'audit_hmac_key', 'nicegui_cookie_secret')
    $leak = Get-ChildItem "$work\backup1" -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $secretNames -contains $_.Name }
    Check 'backup contains no secret key files' ($null -eq $leak) (@($leak | ForEach-Object { $_.Name }) -join ',')

    # ---- 6. crash recovery: kill the server hard, start again -------------------
    if ($p1 -and -not $p1.HasExited) { Stop-Process -Id $p1.Id -Force; [void]$p1.WaitForExit(30000) }
    Start-Sleep -Seconds 3
    $p2 = Start-Server $server 'second'
    $again = Wait-Http 'http://127.0.0.1:18791/login' 90
    Check 'server restarts after a hard kill (no stale lock/port)' ($null -ne $again) $(if ($again) { "HTTP $($again.StatusCode)" } else { 'no response' })
    if ($p2 -and -not $p2.HasExited) { Stop-Process -Id $p2.Id -Force; [void]$p2.WaitForExit(30000) }

    # ---- 7. launcher: starts the server itself, proves readiness, then --check-only ---
    if (Test-Path $launcher) {
        Get-Process -Name ClimateChamberServer -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
        $env:CHAMBER_PORT = '18792'
        $lp = Start-Process -FilePath $launcher -ArgumentList @('--no-browser') -PassThru -WindowStyle Hidden -RedirectStandardOutput "$work\launcher.out.log" -RedirectStandardError "$work\launcher.err.log"
        $null = $lp.Handle   # PowerShell only keeps ExitCode of a -PassThru process if its handle is read
        $done = $lp.WaitForExit(120000)
        if (-not $done) { Stop-Process -Id $lp.Id -Force -ErrorAction SilentlyContinue }
        $lout = (Get-Content "$work\launcher.out.log" -ErrorAction SilentlyContinue) -join ' '
        Check 'launcher --no-browser starts the server and exits cleanly' ($done -and $lp.ExitCode -eq 0 -and $lout -match 'Authenticated server PID') $(if ($done) { "exit $($lp.ExitCode): $lout" } else { 'launcher did not finish in 120 s' })
        $up = Wait-Http 'http://127.0.0.1:18792/login' 60
        Check 'server started by the launcher serves /login' ($null -ne $up) $(if ($up) { "HTTP $($up.StatusCode)" } else { 'no response' })
        $cp = Start-Process -FilePath $launcher -ArgumentList @('--no-browser', '--check-only') -PassThru -WindowStyle Hidden -RedirectStandardOutput "$work\launcher-check.out.log" -RedirectStandardError "$work\launcher-check.err.log"
        $null = $cp.Handle
        $cdone = $cp.WaitForExit(60000)
        if (-not $cdone) { Stop-Process -Id $cp.Id -Force -ErrorAction SilentlyContinue }
        $cout = (Get-Content "$work\launcher-check.out.log" -ErrorAction SilentlyContinue) -join ' '
        Check 'launcher --check-only recognises the running server' ($cdone -and $cp.ExitCode -eq 0 -and $cout -match 'Authenticated server PID') $(if ($cdone) { "exit $($cp.ExitCode): $cout" } else { 'did not finish' })
        Get-Process -Name ClimateChamberServer -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Remove-Item Env:\CHAMBER_PORT -ErrorAction SilentlyContinue
    }

    # ---- 8. facts for the security review (recorded, not judged) -----------------
    Log '--- ACL of the security directory (for the NTFS review):'
    (icacls "$data\security" 2>&1 | Out-String).Trim().Split("`n") | ForEach-Object { Log ("  " + $_.TrimEnd()) }
    Log '--- ACL of the DEFAULT security directory (%USERPROFILE%\.chamber_web\security), created by a first start:'
    $defRoot = Join-Path $env:USERPROFILE '.chamber_web'
    $hadDefault = Test-Path $defRoot
    foreach ($k in 'CHAMBER_SECURITY_DIR', 'CHAMBER_PROFILE_DB', 'CHAMBER_RUN_JOURNAL_DIR') { Remove-Item "Env:\$k" -ErrorAction SilentlyContinue }
    $env:CHAMBER_PORT = '18793'
    $p3 = Start-Process -FilePath $server -ArgumentList @('--port', '18793') -PassThru -WindowStyle Hidden -RedirectStandardOutput "$work\server-default.out.log" -RedirectStandardError "$work\server-default.err.log"
    $dd = Wait-Http 'http://127.0.0.1:18793/login' 90
    if ($p3 -and -not $p3.HasExited) { Stop-Process -Id $p3.Id -Force; [void]$p3.WaitForExit(30000) }
    $defSec = Join-Path $defRoot 'security'
    Check 'default data location is created under the user profile' ((Test-Path "$defSec\security.sqlite3")) $defSec
    if (Test-Path $defSec) {
        (icacls $defSec 2>&1 | Out-String).Trim().Split("`n") | ForEach-Object { Log ("  " + $_.TrimEnd()) }
        $broad = (icacls $defSec 2>&1 | Out-String) -match 'Authenticated Users|Everyone|BUILTIN\\Users'
        Check 'default security directory is private to the user, SYSTEM and Administrators' (-not $broad) $(if ($broad) { 'broader groups have access' } else { 'only owner, SYSTEM, Administrators' })
    }
    if (-not $hadDefault) { Remove-Item $defRoot -Recurse -Force -ErrorAction SilentlyContinue }
    $appLog = Get-ChildItem "$env:LOCALAPPDATA\ClimateChamber" -Recurse -Filter '*.log' -ErrorAction SilentlyContinue | Select-Object -First 3
    Log ("app logs: " + (($appLog | ForEach-Object { "$($_.FullName) $($_.Length) B" }) -join '; '))
    $sig = Get-AuthenticodeSignature $server
    Log ("Authenticode: {0} (unsigned is expected for this build)" -f $sig.Status)
    $def = Get-MpComputerStatus -ErrorAction SilentlyContinue
    if ($def) { Log ("Defender: realtime={0}, signatures {1}" -f $def.RealTimeProtectionEnabled, $def.AntivirusSignatureLastUpdated) }

    # ---- 9. credentials directory ACLs for a CUSTOM CHAMBER_SECURITY_DIR ----------------
    # C:\qa\acl inherits "Authenticated Users" and "Users" from C:\, like C:\data would.
    function Test-Broad([string]$path) {
        $sddl = (Get-Acl -LiteralPath $path).Sddl
        return [regex]::IsMatch($sddl, '\(A;[^;)]*;[^;)]*;[^;)]*;[^;)]*;(AU|BU|WD|IU|NU|AN)\)')
    }
    function Start-OnDir([string]$dir, [string]$port, [string]$tag) {
        $env:CHAMBER_SECURITY_DIR = $dir
        Get-Process -Name ClimateChamberServer -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        $proc = Start-Process -FilePath $server -ArgumentList @('--port', $port) -PassThru -WindowStyle Hidden `
                -RedirectStandardOutput "$work\server-$tag.out.log" -RedirectStandardError "$work\server-$tag.err.log"
        $r = Wait-Http "http://127.0.0.1:$port/login" 90
        if ($proc -and -not $proc.HasExited) { Stop-Process -Id $proc.Id -Force; [void]$proc.WaitForExit(30000) }
        return $r
    }
    $acl = "$work\acl"
    New-Item -ItemType Directory -Force -Path "$acl\open" | Out-Null
    Check 'precondition: a folder under C:\qa is open to Authenticated Users/Users' (Test-Broad $acl) 'inherited from C:\'

    # (a) the server creates the directory: it becomes private, the parent is untouched
    $fresh = "$acl\fresh\security"
    $r1 = Start-OnDir $fresh '18794' 'acl-fresh'
    Check 'server starts with a custom security directory it creates' ($null -ne $r1) $fresh
    Check 'a directory the server creates is private (no Authenticated Users/Users/Everyone)' (-not (Test-Broad "$acl\fresh")) ((Get-Acl "$acl\fresh").Sddl)
    Check 'files created inside it are private too' (-not (Test-Broad "$fresh\security.sqlite3")) "$fresh\security.sqlite3"
    Check 'the parent folder it did not create is left unchanged' (Test-Broad $acl) 'C:\qa\acl still inherits the broad groups'
    $r2 = Start-OnDir $fresh '18794' 'acl-fresh2'
    Check 'the same user can restart on the private directory (no lock-out)' ($null -ne $r2) $(if ($r2) { "HTTP $($r2.StatusCode)" } else { 'no response' })

    # (b) an existing broad directory: warned about, never modified
    $open = "$acl\open\security"
    New-Item -ItemType Directory -Force -Path $open | Out-Null
    # The frozen server sends its console output (where the warning goes) to app.log.
    $appLogPath = Join-Path $env:LOCALAPPDATA 'ClimateChamber\App\app.log'
    $logBefore = if (Test-Path $appLogPath) { (Get-Item $appLogPath).Length } else { 0 }
    $r3 = Start-OnDir $open '18795' 'acl-open'
    $newLog = ''
    if (Test-Path $appLogPath) {
        $fs = [IO.File]::Open($appLogPath, 'Open', 'Read', 'ReadWrite')
        try { [void]$fs.Seek($logBefore, 'Begin'); $sr = New-Object IO.StreamReader($fs); $newLog = $sr.ReadToEnd() } finally { $fs.Dispose() }
    }
    $warned = $newLog + ' ' + ((Get-Content "$work\server-acl-open.err.log", "$work\server-acl-open.out.log" -ErrorAction SilentlyContinue) -join ' ')
    Check 'server still starts on an existing open directory' ($null -ne $r3) $open
    Check 'it warns that the directory is accessible to broad groups' ($warned -match 'holds credentials but is accessible to') ([regex]::Match($warned, 'WARNING:[^.]*\.').Value)
    Check 'an existing directory is never modified' (Test-Broad $open) 'ACL unchanged (still inherits the broad groups)'
    Remove-Item Env:\CHAMBER_SECURITY_DIR -ErrorAction SilentlyContinue
}
catch { Check 'QA script ran to completion' $false ($_ | Out-String) }
finally {
    Get-Process -Name ClimateChamberServer -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    foreach ($f in Get-ChildItem $work -Filter '*.log' -ErrorAction SilentlyContinue) { Copy-Item $f.FullName (Join-Path $out ("vm-" + $f.Name)) -ErrorAction SilentlyContinue }
    $results | ConvertTo-Json -Depth 3 | Set-Content -Path (Join-Path $out 'results.json') -Encoding UTF8
    $failed = @($results | Where-Object { -not $_.ok }).Count
    Log ("SUMMARY: {0} checks, {1} failed" -f $results.Count, $failed)
    Set-Content -Path (Join-Path $out 'DONE.txt') -Value ("{0} checks, {1} failed, {2}" -f $results.Count, $failed, (Get-Date -Format s)) -Encoding UTF8
    if (Over) { Log 'NOTE: deadline exceeded' }
}
