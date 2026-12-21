<#
.SYNOPSIS
    Inicializa o ambiente no mesmo terminal: sobe o Chrome com CDP e ativa a .venv.
.DESCRIPTION
    Use com dot-sourcing para manter a .venv ativa no terminal atual:
        . .\iniciar.ps1
#>

$ErrorActionPreference = "Stop"
$RepoRoot = $PSScriptRoot

# 1. Ler CDP_ENDPOINT do .env (ou usar padrão 9222)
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

# 2. Verificar se o Chrome CDP já está ativo; caso contrário, iniciar com perfil dedicado
function Test-ChromeCdp {
    param([string]$Url)
    try {
        $null = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        return $true
    } catch {
        return $false
    }
}

if (Test-ChromeCdp -Url $CdpCheckUrl) {
    Write-Host "[OK] Chrome CDP já está ativo na porta $CdpPort ($CdpEndpoint)." -ForegroundColor Green
} else {
    $ChromeCandidates = @(
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
        "$env:LocalAppData\Google\Chrome\Application\chrome.exe"
    )
    $ChromeExe = $ChromeCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1

    if (-not $ChromeExe) {
        Write-Warning "chrome.exe não encontrado nos caminhos padrão. Abra o Chrome manualmente com --remote-debugging-port=$CdpPort"
    } else {
        $ProfileDir = Join-Path $env:LocalAppData "PokemonTCG_ChromeProfile"
        if (-not (Test-Path $ProfileDir)) {
            New-Item -ItemType Directory -Path $ProfileDir -Force | Out-Null
        }

        Write-Host "[..] Iniciando Chrome na porta $CdpPort (perfil: $ProfileDir)..." -ForegroundColor Cyan
        Start-Process -FilePath $ChromeExe -ArgumentList @(
            "--remote-debugging-port=$CdpPort",
            "--user-data-dir=`"$ProfileDir`""
        ) | Out-Null

        $Pronto = $false
        for ($i = 0; $i -lt 12; $i++) {
            Start-Sleep -Milliseconds 500
            if (Test-ChromeCdp -Url $CdpCheckUrl) {
                $Pronto = $true
                break
            }
        }

        if ($Pronto) {
            Write-Host "[OK] Chrome CDP pronto na porta $CdpPort." -ForegroundColor Green
        } else {
            Write-Warning "Chrome iniciado, mas a porta $CdpPort ainda não respondeu. Verifique se a janela abriu corretamente."
        }
    }
}

# 3. Ativar .venv no terminal atual
$ActivateScript = Join-Path $RepoRoot ".venv\Scripts\Activate.ps1"
if (-not (Test-Path $ActivateScript)) {
    Write-Warning "Ambiente virtual não encontrado em: $ActivateScript"
} else {
    . $ActivateScript
    Write-Host "[OK] Ambiente virtual (.venv) ativado." -ForegroundColor Green
    if ($MyInvocation.InvocationName -ne ".") {
        Write-Host "[DICA] Para manter a .venv ativa após sair, execute com ponto na frente: . .\iniciar.ps1" -ForegroundColor Yellow
    }
}
