# Windows Xray 代理初始化。NODE_LINK 由 proxy_config.py 转换为 Xray 配置。
# 检测成功后将 IS_PROXY / PROXY_SERVER 写入 GITHUB_ENV，供浏览器使用。
$ErrorActionPreference = "Stop"

function Write-EnvLine([string]$line) {
    if ($env:GITHUB_ENV) {
        [System.IO.File]::AppendAllText($env:GITHUB_ENV, $line + "`n", [System.Text.UTF8Encoding]::new($false))
    } else {
        Write-Host "[ENV] $line"
    }
}

Write-EnvLine "IS_PROXY=false"
Write-EnvLine "PROXY_SERVER="
if ([string]::IsNullOrWhiteSpace($env:NODE_LINK)) {
    Write-Host "[INFO] NODE_LINK 为空，使用直连"
    exit 0
}

$runtimeDir = Join-Path $PSScriptRoot ".xray"
$configPath = Join-Path $runtimeDir "config.json"
$stdoutPath = Join-Path $runtimeDir "xray.log"
$stderrPath = Join-Path $runtimeDir "xray.err"
$proc = $null

function Show-XrayLogs {
    foreach ($path in @($stdoutPath, $stderrPath)) {
        if (Test-Path $path) {
            Get-Content $path -Tail 20 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host $_ }
        }
    }
}

try {
    New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null
    & python (Join-Path $PSScriptRoot "proxy_config.py") --output $configPath
    if ($LASTEXITCODE -ne 0) {
        throw "Xray 配置生成失败，请检查 NODE_LINK 和 NODE_CERT_SHA256"
    }

    # 默认固定本次成功下载的官方版本，避免自动升级改变配置格式。
    $version = if ($env:XRAY_VERSION) { $env:XRAY_VERSION.Trim() } else { "v26.12.22" }
    $zipPath = Join-Path $runtimeDir "Xray-windows-64.zip"
    if ([string]::IsNullOrWhiteSpace($version)) { $version = "v26.12.22" }
    if ($version -eq "latest") {
        $version = "latest"
        $zipUrl = "https://github.com/XTLS/Xray-core/releases/latest/download/Xray-windows-64.zip"
    } else {
        if (-not $version.StartsWith("v")) { $version = "v$version" }
        if ($version -notmatch '^v\d+\.\d+\.\d+$') {
            throw "XRAY_VERSION 应为 latest 或官方 Releases 中已发布的版本号"
        }
        $zipUrl = "https://github.com/XTLS/Xray-core/releases/download/$version/Xray-windows-64.zip"
    }
    Write-Host "[INFO] 下载 Xray $version (Windows x64)"
    try {
        Invoke-WebRequest -Uri $zipUrl -OutFile $zipPath -TimeoutSec 180
    } catch {
        if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -eq 404) {
            throw "Xray 下载返回 404 (版本: $version)。请将仓库变量 XRAY_VERSION 清空或设为 latest，并确认官方发布包含 Xray-windows-64.zip"
        }
        throw
    }
    Expand-Archive -Path $zipPath -DestinationPath $runtimeDir -Force
    $exePath = Join-Path $runtimeDir "xray.exe"
    if (-not (Test-Path $exePath -PathType Leaf)) {
        throw "解压后未找到 xray.exe"
    }

    & $exePath version
    & $exePath run -test -c $configPath
    if ($LASTEXITCODE -ne 0) {
        throw "Xray 配置校验失败"
    }

    $proc = Start-Process -FilePath $exePath -ArgumentList @("run", "-c", "config.json") `
        -WorkingDirectory $runtimeDir -RedirectStandardOutput $stdoutPath `
        -RedirectStandardError $stderrPath -WindowStyle Hidden -PassThru
    Start-Sleep -Seconds 2
    $proc.Refresh()
    if ($proc.HasExited) {
        throw "Xray 启动失败 (exit code $($proc.ExitCode))"
    }

    for ($i = 1; $i -le 3; $i++) {
        $out = & curl.exe --proxy "http://127.0.0.1:1081" --fail --silent `
            --connect-timeout 10 --max-time 20 "https://api.ipify.org" 2>$null
        $curlExitCode = $LASTEXITCODE
        $ip = $null
        $ipText = ([string]($out -join "")).Trim()
        if ($curlExitCode -eq 0 -and [System.Net.IPAddress]::TryParse($ipText, [ref]$ip)) {
            Write-Host "[INFO] Xray 代理可用，出口 IP: $ipText"
            Write-EnvLine "IS_PROXY=true"
            Write-EnvLine "PROXY_SERVER=http://127.0.0.1:1081"
            exit 0
        }
        $proc.Refresh()
        if ($proc.HasExited) { throw "Xray 在检测过程中退出" }
        Write-Host "[WARN] 代理连接检测失败 ($i/3)"
        if ($i -lt 3) { Start-Sleep -Seconds 3 }
    }
    throw "Xray 已启动但代理无法访问外网，请检查节点参数、证书指纹和服务端端口"
} catch {
    Write-Host "[ERROR] $($_.Exception.Message)"
    Show-XrayLogs
    if ($proc -and -not $proc.HasExited) {
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    }
    exit 1
}
