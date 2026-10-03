#Requires -Version 7.6
<#
.SYNOPSIS
    一键启动 ChatTree 开发版（Electron 桌面应用）。
.DESCRIPTION
    将 CHATTREE_HOME 与 CHATTREE_CLIENT_HOME 指向仓库 tmp 目录，
    并为开发版分配独立本地 Server 端口，避免与安装版冲突，
    然后运行 npm run electron:dev。
#>
$ErrorActionPreference = 'Stop'
$env:CHATTREE_HOME = Join-Path $PSScriptRoot 'tmp'
$env:CHATTREE_CLIENT_HOME = Join-Path $PSScriptRoot 'tmp\client'
$env:CHATTREE_LOCAL_SERVER_PORT = '8011'

# 同步已持久化的 local profile 端口，确保开发版始终使用独立端口
$profilesPath = Join-Path $env:CHATTREE_CLIENT_HOME 'profiles.json'
if (Test-Path $profilesPath) {
    $doc = Get-Content $profilesPath -Raw | ConvertFrom-Json
    foreach ($profile in $doc.profiles) {
        if ($profile.id -eq 'local' -and $profile.kind -eq 'local') {
            $profile.local.server_port = 8011
        }
    }
    $json = $doc | ConvertTo-Json -Depth 10
    [System.IO.File]::WriteAllText(
        $profilesPath,
        $json,
        (New-Object System.Text.UTF8Encoding($false))
    )
}

npm --prefix frontend run electron:dev
exit $LASTEXITCODE