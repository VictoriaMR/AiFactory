<# :
@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s = [System.IO.File]::ReadAllText('%~f0', [System.Text.Encoding]::UTF8); Invoke-Expression $s"
exit /b %errorlevel%
#>

$ErrorActionPreference = "Stop"
$root = (Get-Location).Path
$bootPath = Join-Path $root "config.json"
$boot = if (Test-Path $bootPath) { Get-Content $bootPath -Raw -Encoding UTF8 | ConvertFrom-Json } else { $null }

Write-Host "==============================================" -ForegroundColor Cyan
Write-Host "  AiFactory Bootstrap & Start (Windows)" -ForegroundColor Cyan
Write-Host "==============================================" -ForegroundColor Cyan

$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) { throw "Python 3.9+ not found in PATH." }
$gitCmd = Get-Command git -ErrorAction SilentlyContinue

if (Test-Path (Join-Path $root ".git")) {
    $appDir = $root
} elseif ($boot -and $boot.app_dir) {
    $appDir = if ([System.IO.Path]::IsPathRooted($boot.app_dir)) { $boot.app_dir } else { Join-Path $root $boot.app_dir }
} else {
    $appDir = Join-Path $root "repo"
}

$branch   = if ($boot -and $boot.branch)   { [string]$boot.branch }   else { "main" }
$repoUrl  = if ($boot -and $boot.repo_url) { [string]$boot.repo_url } else { "" }
$autoPull = if ($boot -and ($null -ne $boot.auto_pull_on_start)) { [bool]$boot.auto_pull_on_start } else { $true }

# 1. git clone (first run) or git pull (subsequent / reboot runs)
if (-not (Test-Path (Join-Path $appDir ".git"))) {
    if (-not $repoUrl) { throw "Not a git repo and repo_url is empty in config.json." }
    if (-not $gitCmd)  { throw "git not found in PATH." }
    Write-Host "[STEP] Cloning $repoUrl ($branch) -> $appDir" -ForegroundColor Cyan
    & git clone -b $branch $repoUrl $appDir
    if ($LASTEXITCODE -ne 0) { throw "git clone failed." }
} elseif ($autoPull -and $gitCmd) {
    Write-Host "[STEP] Pulling latest code ($branch) in $appDir" -ForegroundColor Cyan
    Push-Location $appDir
    try {
        & git fetch --tags origin
        if ($LASTEXITCODE -eq 0) {
            & git reset --hard "origin/$branch"
        } else {
            Write-Warning "git fetch failed (offline?); starting with existing local code."
        }
    } finally {
        Pop-Location
    }
}

Set-Location $appDir

# 2. Ensure .venv & sync requirements.txt only when changed
$venvPy  = Join-Path $appDir ".venv\Scripts\python.exe"
$venvPip = Join-Path $appDir ".venv\Scripts\pip.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "[STEP] Creating .venv..." -ForegroundColor Cyan
    & python -m venv .venv
    & $venvPy -m pip install --upgrade pip
}

$reqPath  = Join-Path $appDir "requirements.txt"
$hashFile = Join-Path $appDir ".venv\.req_hash"
$curHash  = (Get-FileHash $reqPath -Algorithm SHA256).Hash
$oldHash  = if (Test-Path $hashFile) { (Get-Content $hashFile -Raw).Trim() } else { "" }
if ($curHash -ne $oldHash) {
    Write-Host "[STEP] Installing/updating Python dependencies..." -ForegroundColor Cyan
    $pipArgs = @("install", "-r", $reqPath)
    if ($boot -and $boot.pip_index_url) { $pipArgs += @("-i", [string]$boot.pip_index_url) }
    & $venvPip @pipArgs
    if ($LASTEXITCODE -ne 0) { throw "pip install failed." }
    Set-Content -Path $hashFile -Value $curHash -Encoding ASCII
} else {
    Write-Host "[OK] Dependencies up to date." -ForegroundColor Green
}

# 3. Sync config.json -> config/local.json (dynamically preserving all configured AI CLI drivers)
if ($boot) {
    $driversOut = @{}
    if ($boot.drivers) {
        foreach ($prop in $boot.drivers.PSObject.Properties) {
            if ($prop.Name -notin @("agy_binary", "codex_binary")) {
                $driversOut[$prop.Name] = $prop.Value
            }
        }
    }

    # Resolve agy binary (explicit valid path > auto-detect current machine)
    $agyCfg = if ($driversOut.ContainsKey("agy") -and $driversOut["agy"]) { $driversOut["agy"] } else { [pscustomobject]@{} }
    $agyBin = if ($agyCfg.binary -and (Test-Path ([string]$agyCfg.binary))) { [string]$agyCfg.binary } else { "" }
    if (-not $agyBin) {
        $cand = Join-Path $env:USERPROFILE ".gemini\bin\agy.exe"
        if (Test-Path $cand) { $agyBin = $cand }
        else { $f = Get-Command agy -ErrorAction SilentlyContinue; if ($f) { $agyBin = $f.Source } }
    }
    $agyMap = @{ enabled = $(if ($null -ne $agyCfg.enabled) { [bool]$agyCfg.enabled } else { $true }); binary = $agyBin }
    if ($agyCfg.default_model) { $agyMap["default_model"] = [string]$agyCfg.default_model }
    $driversOut["agy"] = $agyMap

    # Resolve codex binary (explicit valid path > auto-detect current machine)
    $codexCfg = if ($driversOut.ContainsKey("codex") -and $driversOut["codex"]) { $driversOut["codex"] } else { [pscustomobject]@{} }
    $codexBin = if ($codexCfg.binary -and (Test-Path ([string]$codexCfg.binary))) { [string]$codexCfg.binary } else { "" }
    if (-not $codexBin) {
        foreach ($c in @("codex", "codex.cmd", "codex.exe")) {
            $f = Get-Command $c -ErrorAction SilentlyContinue
            if ($f) { $codexBin = $f.Source; break }
        }
    }
    $codexMap = @{ enabled = $(if ($null -ne $codexCfg.enabled) { [bool]$codexCfg.enabled } else { $true }); binary = $codexBin }
    if ($codexCfg.default_model) { $codexMap["default_model"] = [string]$codexCfg.default_model }
    $driversOut["codex"] = $codexMap

    $defProv = if ($driversOut.ContainsKey("default_provider") -and $driversOut["default_provider"]) {
        [string]$driversOut["default_provider"]
    } elseif ($agyBin) { "agy" } elseif ($codexBin) { "codex" } else { "agy" }
    $driversOut["default_provider"] = $defProv

    # Per-machine identity stored inside repo/config/client_identity.json (never written to outer template config.json)
    $identityPath = Join-Path $appDir "config\client_identity.json"
    $identity = $null
    if (Test-Path $identityPath) {
        try { $identity = Get-Content -Raw -Encoding UTF8 $identityPath | ConvertFrom-Json } catch {}
    }
    $cid = if ($identity -and $identity.client_id) { [string]$identity.client_id } elseif ($boot.client -and $boot.client.client_id) { [string]$boot.client.client_id } else { "" }
    $tok = if ($identity -and $identity.secret_token) { [string]$identity.secret_token } elseif ($boot.client -and $boot.client.secret_token) { [string]$boot.client.secret_token } else { "" }

    if (-not $cid -or -not $tok) {
        $lanIp = "127.0.0.1"
        try {
            $udp = New-Object System.Net.Sockets.UdpClient
            $udp.Connect("8.8.8.8", 80)
            $lanIp = $udp.Client.LocalEndPoint.Address.IPAddressToString
            $udp.Close()
        } catch {}
        if (-not $cid) {
            $hostSlug = ($env:COMPUTERNAME.ToLower() -replace "[^a-z0-9_-]", "-")
            $ipSlug = ($lanIp -replace "[^0-9]", "-")
            $cid = "$hostSlug-$ipSlug"
            if ($cid.Length -gt 64) { $cid = $cid.Substring(0, 64) }
        }
        if (-not $tok) {
            $bytes = New-Object byte[] 24
            [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
            $tok = -join ($bytes | ForEach-Object { $_.ToString("x2") })
        }
        $idObj = @{
            client_id    = $cid
            secret_token = $tok
            hostname     = $env:COMPUTERNAME
            ip           = $lanIp
            created_at   = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
        }
        $idDir = Split-Path -Parent $identityPath
        if (-not (Test-Path $idDir)) { New-Item -ItemType Directory -Path $idDir -Force | Out-Null }
        [System.IO.File]::WriteAllText($identityPath, ($idObj | ConvertTo-Json -Depth 4), (New-Object System.Text.UTF8Encoding($false)))
        Write-Host "[INFO] Initialized machine identity in repo/config/client_identity.json (client_id=$cid, ip=$lanIp)" -ForegroundColor Yellow
    }

    $localCfg = @{
        server = @{
            host         = if ($boot.server -and $boot.server.host) { [string]$boot.server.host } else { "0.0.0.0" }
            port         = if ($boot.server -and $boot.server.port) { [int]$boot.server.port } else { 8787 }
            auth_enabled = if ($boot.server -and ($null -ne $boot.server.auth_enabled)) { [bool]$boot.server.auth_enabled } else { $true }
        }
        client = @{
            client_id    = $cid
            secret_token = $tok
        }
        erp = @{
            base_url   = if ($boot.erp -and $boot.erp.base_url) { [string]$boot.erp.base_url } else { "https://erp.baycheer.cn/" }
            app_id     = if ($boot.erp -and $boot.erp.app_id) { [string]$boot.erp.app_id } else { "" }
            app_token  = if ($boot.erp -and $boot.erp.app_token) { [string]$boot.erp.app_token } else { "" }
            verify_ssl = if ($boot.erp -and ($null -ne $boot.erp.verify_ssl)) { [bool]$boot.erp.verify_ssl } else { $true }
        }
        worker = @{
            max_concurrency  = if ($boot.worker -and $boot.worker.max_concurrency) { [int]$boot.worker.max_concurrency } else { 1 }
            cooldown_seconds = if ($boot.worker -and ($null -ne $boot.worker.cooldown_seconds)) { [double]$boot.worker.cooldown_seconds } else { 2 }
        }
        drivers = $driversOut
    }
    $localPath = Join-Path $appDir "config\local.json"
    [System.IO.File]::WriteAllText($localPath, ($localCfg | ConvertTo-Json -Depth 8), (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "[OK] Synced config/local.json (client_id=$cid, provider=$defProv)" -ForegroundColor Green
}

Write-Host "[STEP] Launching AiFactory supervisor..." -ForegroundColor Cyan
& $venvPy (Join-Path $appDir "run_supervisor.py")
exit $LASTEXITCODE
