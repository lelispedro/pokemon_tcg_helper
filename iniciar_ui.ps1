<#
.SYNOPSIS
    Launcher 1-clique para a interface web do pokemon_tcg_helper.
.DESCRIPTION
    Garante que o Chrome CDP e o servidor FastAPI local estejam ativos e abre a UI em modo app.
#>

$ErrorActionPreference = "Stop"
$RepoRoot = $PSScriptRoot
$UiHealthUrl = "http://127.0.0.1:8000/api/health"
$UiUrl = "http://127.0.0.1:8000"

function Test-HttpOk {
    param([string]$Url)
    try {
        $null = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        return $true
    } catch {
        return $false
    }
}

function Find-ChromeExe {
    $candidates = @(
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
        "$env:LocalAppData\Google\Chrome\Application\chrome.exe"
    )
    return ($candidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1)
}

# 1. Ler CDP_ENDPOINT do .env (padrão http://127.0.0.1:9222)
$CdpEndpoint = "http://127.0.0.1:9222"
$EnvFile = Join-Path $RepoRoot ".env"
if (Test-Path $EnvFile) {
    foreach ($line in Get-Content $EnvFile -Encoding UTF8) {
        if ($line -match '^\s*CDP_ENDPOINT\s*=\s*(.+?)\s*$') {
            $val = $Matches[1].Trim().Trim('"').Trim("'")
            if ($val) { $CdpEndpoint = $val }
            break
        }
    }
}

$CdpUri = [System.Uri]$CdpEndpoint
$CdpPort = if ($CdpUri.Port -gt 0) { $CdpUri.Port } else { 9222 }
$CdpCheckUrl = "http://127.0.0.1:$CdpPort/json/version"
$ChromeExe = Find-ChromeExe

# 2. Se o servidor UI ainda não está rodando, garante Chrome CDP e sobe o servidor
if (-not (Test-HttpOk -Url $UiHealthUrl)) {
    if (-not (Test-HttpOk -Url $CdpCheckUrl) -and $ChromeExe) {
        $ProfileDir = Join-Path $env:LocalAppData "PokemonTCG_ChromeProfile"
        if (-not (Test-Path $ProfileDir)) {
            New-Item -ItemType Directory -Path $ProfileDir -Force | Out-Null
        }
        Start-Process -FilePath $ChromeExe -ArgumentList @(
            "--remote-debugging-port=$CdpPort",
            "--user-data-dir=`"$ProfileDir`""
        ) | Out-Null
        for ($i = 0; $i -lt 10; $i++) {
            Start-Sleep -Milliseconds 400
            if (Test-HttpOk -Url $CdpCheckUrl) { break }
        }
    }

    $PythonW = Join-Path $RepoRoot ".venv\Scripts\pythonw.exe"
    $PythonExe = if (Test-Path $PythonW) { $PythonW } else { Join-Path $RepoRoot ".venv\Scripts\python.exe" }
    Start-Process -FilePath $PythonExe -ArgumentList @("-m", "pokemon_tcg", "ui", "--no-browser") -WorkingDirectory $RepoRoot | Out-Null

    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-HttpOk -Url $UiHealthUrl) { break }
    }

    if (-not (Test-HttpOk -Url $UiHealthUrl)) {
        $LogFile = Join-Path $RepoRoot "data\ui_server.log"
        $Msg = "O servidor local do Pokemon TCG Helper não iniciou.`n`nVerifique os logs em:`n$LogFile"
        (New-Object -ComObject WScript.Shell).Popup($Msg, 0, "Pokemon TCG Helper", 16) | Out-Null
        exit 1
    }
}

# 3. Abrir interface web em modo app (ou navegador padrão)
if ($ChromeExe) {
    Start-Process -FilePath $ChromeExe -ArgumentList @("--app=$UiUrl") | Out-Null
} else {
    Start-Process $UiUrl | Out-Null
}
