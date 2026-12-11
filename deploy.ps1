param(
    [string]$ClientId = "",
    [string]$SecretToken = "",
    [ValidateSet("http_pull", "websocket", "local_only")]
    [string]$ErpMode = "http_pull",
    [string]$ErpBaseUrl = "",
    [string]$ErpWsUrl = "",
    [int]$Port = 8787,
    [int]$MaxConcurrency = 3,
    [string]$PipIndexUrl = "",
    [switch]$InstallAutoStart,
    [switch]$StartNow,
    [switch]$ForceConfig
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

Write-Host "==============================================" -ForegroundColor Cyan
Write-Host "  AiFactory One-Click Deploy (Windows)" -ForegroundColor Cyan
Write-Host "==============================================" -ForegroundColor Cyan

# 1. Check Python & Git
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) {
    Write-Error "Python not found in PATH. Please install Python 3.9+ first."
}
$pyVer = & python --version 2>&1
Write-Host "[OK] Python detected: $pyVer ($($pyCmd.Source))" -ForegroundColor Green

$gitCmd = Get-Command git -ErrorAction SilentlyContinue
if ($gitCmd) {
    $gitVer = & git --version 2>&1
    Write-Host "[OK] Git detected: $gitVer" -ForegroundColor Green
} else {
    Write-Warning "Git not found in PATH. Git auto-update strategy will be unavailable."
}

# 2. Detect available AI CLIs (agy / codex)
$detectedProviders = @()
$agyBin = ""
$agyCandidate = Join-Path $env:USERPROFILE ".gemini\bin\agy.exe"
if (Test-Path $agyCandidate) {
    $agyBin = $agyCandidate
} else {
    $agyFound = Get-Command agy -ErrorAction SilentlyContinue
    if ($agyFound) { $agyBin = $agyFound.Source }
}
if ($agyBin) {
    $detectedProviders += "agy"
    Write-Host "[OK] agy CLI detected: $agyBin" -ForegroundColor Green
}

$codexBin = ""
foreach ($c in @("codex", "codex.cmd", "codex.exe")) {
    $codexFound = Get-Command $c -ErrorAction SilentlyContinue
    if ($codexFound) { $codexBin = $codexFound.Source; break }
}
if ($codexBin) {
    $detectedProviders += "codex"
    Write-Host "[OK] codex CLI detected: $codexBin" -ForegroundColor Green
}

if ($detectedProviders.Count -eq 0) {
    Write-Warning "No AI CLI (agy / codex) detected in PATH yet. You can configure paths later in config/local.json."
    $defaultProvider = "codex"
} else {
    $defaultProvider = $detectedProviders[0]
    Write-Host "[INFO] Auto-selected default_provider = $defaultProvider" -ForegroundColor Yellow
}

# 3. Create .venv & install requirements
$venvPy = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$venvPip = Join-Path $ProjectRoot ".venv\Scripts\pip.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "[STEP] Creating virtual environment (.venv)..." -ForegroundColor Cyan
    & python -m venv .venv
}
Write-Host "[STEP] Installing Python dependencies..." -ForegroundColor Cyan
$pipArgs = @("install", "-r", "requirements.txt")
if ($PipIndexUrl) {
    $pipArgs += @("-i", $PipIndexUrl)
}
& $venvPy -m pip install --upgrade pip
& $venvPip @pipArgs
Write-Host "[OK] Dependencies installed." -ForegroundColor Green

# 4. Generate config/local.json (preserve existing unless -ForceConfig)
$localConfigPath = Join-Path $ProjectRoot "config\local.json"
if ((Test-Path $localConfigPath) -and (-not $ForceConfig)) {
    Write-Host "[SKIP] config/local.json already exists (use -ForceConfig to overwrite)." -ForegroundColor Yellow
} else {
    if (-not $ClientId) {
        $ClientId = ($env:COMPUTERNAME.ToLower() -replace '[^a-z0-9_-]', '-')
    }
    if (-not $SecretToken) {
        $bytes = New-Object byte[] 24
        [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
        $SecretToken = -join ($bytes | ForEach-Object { $_.ToString("x2") })
        Write-Host "[INFO] Generated random secret_token (configure this same token in ERP): $SecretToken" -ForegroundColor Yellow
    }

    $cfgObj = @{
        server = @{
            host = "127.0.0.1"
            port = $Port
            auth_enabled = $true
        }
        client = @{
            client_id = $ClientId
            secret_token = $SecretToken
        }
        erp = @{
            mode = $ErpMode
            base_url = $ErpBaseUrl
            ws_url = $ErpWsUrl
        }
        worker = @{
            max_concurrency = $MaxConcurrency
        }
        drivers = @{
            default_provider = $defaultProvider
            agy = @{ binary = $agyBin }
            codex = @{ binary = $codexBin }
        }
    }
    $cfgJson = $cfgObj | ConvertTo-Json -Depth 6
    [System.IO.File]::WriteAllText($localConfigPath, $cfgJson, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "[OK] Generated config/local.json (client_id=$ClientId, mode=$ErpMode, provider=$defaultProvider)" -ForegroundColor Green
}

# 5. Syntax & import smoke check
Write-Host "[STEP] Running startup self-check..." -ForegroundColor Cyan
& $venvPy -c "from app.main import app; from app.drivers.factory import CliDriverFactory; print('Loaded providers:', CliDriverFactory.list_providers())"
Write-Host "[OK] Self-check passed." -ForegroundColor Green

# 6. Optional Windows Auto-Start Scheduled Task
if ($InstallAutoStart) {
    $taskName = "AiFactoryGateway"
    $startBat = Join-Path $ProjectRoot "start.bat"
    Write-Host "[STEP] Registering Windows Scheduled Task '$taskName' (runs at logon)..." -ForegroundColor Cyan
    $action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$startBat`"" -WorkingDirectory $ProjectRoot
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    Write-Host "[OK] Scheduled Task '$taskName' registered." -ForegroundColor Green
}

# 7. Optional immediate launch
if ($StartNow) {
    Write-Host "[STEP] Starting AiFactory gateway in background..." -ForegroundColor Cyan
    Start-Process -FilePath (Join-Path $ProjectRoot "start.bat") -WorkingDirectory $ProjectRoot -WindowStyle Minimized
    Write-Host "[OK] Service started. Check health: http://127.0.0.1:$Port/api/v1/health" -ForegroundColor Green
} else {
    Write-Host ""
    Write-Host "Deploy complete! Run .\start.bat to launch the gateway." -ForegroundColor Cyan
}
