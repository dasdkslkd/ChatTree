#Requires -Version 7.6
<#
.SYNOPSIS
    将仓库最新构建产物覆盖更新到本机 ChatTree 安装目录。

.DESCRIPTION
    1. 关闭正在运行的 ChatTree / launcher（否则 exe 被占用无法覆盖）
    2. 重新构建前端 (frontend\dist)、launcher 二进制 (dist\chattree-launcher.exe) 与 app.asar
    3. 覆盖安装目录 resources 下的 chattree-launcher.exe、app.asar 与 frontend\

.PARAMETER InstallDir
    本机安装目录，默认 d:\tool\chattree

.PARAMETER SkipBuild
    跳过构建，仅用现有产物覆盖（适合只改了已构建产物、或想手动构建后单独复制）

.PARAMETER Force
    不询问，直接关闭正在运行的 ChatTree 进程
#>
[CmdletBinding()]
param(
    [string]$InstallDir = 'd:\tool\chattree',
    [switch]$SkipBuild,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$FrontendDist = Join-Path $RepoRoot 'frontend\dist'
$LauncherExe = Join-Path $RepoRoot 'dist\chattree-launcher.exe'
$ResourcesDir = Join-Path $InstallDir 'resources'
$UserDataDir = Join-Path $env:APPDATA 'chattree'

if (-not (Test-Path $InstallDir)) { throw "安装目录不存在: $InstallDir" }
if (-not (Test-Path $ResourcesDir)) { throw "安装目录缺少 resources: $ResourcesDir" }

# 1. 关闭正在运行的 ChatTree / launcher，避免文件占用
$running = Get-Process -Name 'ChatTree', 'chattree-launcher' -ErrorAction SilentlyContinue
if ($running) {
    $running | Select-Object ProcessName, Id | Format-Table | Out-String | Write-Host
    if (-not $Force) {
        $answer = Read-Host '检测到 ChatTree 正在运行，将关闭以上进程。继续? (y/N)'
        if ($answer -notmatch '^[yY]') { throw '已取消更新' }
    }
    $running | Stop-Process -Force
    Start-Sleep -Seconds 1
}

# 清理 Chromium HTTP 缓存，避免已缓存的旧 index.html 继续引用已删除的 hash 资源。
foreach ($cachePath in @(
    (Join-Path $UserDataDir 'Cache'),
    (Join-Path $UserDataDir 'Code Cache'),
    (Join-Path $UserDataDir 'GPUCache'),
    (Join-Path $UserDataDir 'Network\Cache')
)) {
    if (Test-Path $cachePath) { Remove-Item $cachePath -Recurse -Force }
}

# 2. 构建前端、launcher 与 app.asar（launcher 内已包含整个后端；app.asar 内是 Electron 主进程/壳层）
if (-not $SkipBuild) {
    $systemProxy = [System.Net.WebRequest]::GetSystemWebProxy()
    $httpTarget = [uri]'http://github.com/'
    $httpsTarget = [uri]'https://github.com/'
    $httpProxy = if ($systemProxy.IsBypassed($httpTarget)) { $null } else { $systemProxy.GetProxy($httpTarget).AbsoluteUri }
    $httpsProxy = if ($systemProxy.IsBypassed($httpsTarget)) { $null } else { $systemProxy.GetProxy($httpsTarget).AbsoluteUri }
    $previousProxy = @{}
    foreach ($name in @('HTTP_PROXY', 'HTTPS_PROXY', 'ELECTRON_GET_USE_PROXY')) {
        $previousProxy[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    }
    [Environment]::SetEnvironmentVariable('HTTP_PROXY', $httpProxy, 'Process')
    [Environment]::SetEnvironmentVariable('HTTPS_PROXY', $httpsProxy, 'Process')
    [Environment]::SetEnvironmentVariable('ELECTRON_GET_USE_PROXY', $(if ($httpsProxy) { '1' } else { $null }), 'Process')
    try {
        Push-Location $RepoRoot
        try {
            npm --prefix frontend run build
            if ($LASTEXITCODE -ne 0) { throw 'frontend 构建失败' }
            python scripts\build_launcher_binary.py --clean
            if ($LASTEXITCODE -ne 0) { throw 'launcher 构建失败' }
        }
        finally {
            Pop-Location
        }
        Push-Location (Join-Path $RepoRoot 'frontend')
        try {
            npx electron-builder --dir
            if ($LASTEXITCODE -ne 0) { throw 'app.asar 构建失败' }
        }
        finally {
            Pop-Location
        }
    }
    finally {
        foreach ($name in $previousProxy.Keys) {
            [Environment]::SetEnvironmentVariable($name, $previousProxy[$name], 'Process')
        }
    }
}

# 3. 校验构建产物
$AppAsar = Join-Path $RepoRoot 'dist-electron\win-unpacked\resources\app.asar'
if (-not (Test-Path $FrontendDist)) { throw "缺少前端产物: $FrontendDist" }
if (-not (Test-Path $LauncherExe)) { throw "缺少 launcher 产物: $LauncherExe" }
if (-not (Test-Path $AppAsar)) { throw "缺少 app.asar 产物: $AppAsar" }

# 4. 覆盖更新（删除旧 frontend 目录避免残留过期哈希资源）
Copy-Item $LauncherExe (Join-Path $ResourcesDir 'chattree-launcher.exe') -Force
Copy-Item $AppAsar (Join-Path $ResourcesDir 'app.asar') -Force
$targetFrontend = Join-Path $ResourcesDir 'frontend'
if (Test-Path $targetFrontend) { Remove-Item $targetFrontend -Recurse -Force }
Copy-Item $FrontendDist $targetFrontend -Recurse -Force

Write-Host "已更新到 $InstallDir"
