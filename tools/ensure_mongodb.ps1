#Requires -RunAsAdministrator
<#
.SYNOPSIS
  确保本机 MongoDB 以 Windows 服务常驻，崩溃后自动拉起。

.DESCRIPTION
  根因：常有人手动起 mongod（不带 --service），Windows 服务 MongoDB 却是 Stopped。
  进程一 OOM/退出，27017 就拒连，直到再手工启动。

  本脚本：停掉游离 mongod → 启动服务 → 配置失败自动重启 → ping 校验。
#>
$ErrorActionPreference = "Stop"
$ServiceName = "MongoDB"
$Port = 27017

function Test-MongoPort {
    try {
        $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        return [bool]$c
    } catch {
        return $false
    }
}

Write-Host "== MongoDB ensure =="

$svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if (-not $svc) {
    throw "找不到 Windows 服务 '$ServiceName'。请先用 mongod --install 注册服务。"
}

# 自动启动
if ($svc.StartType -ne "Automatic") {
    Set-Service -Name $ServiceName -StartupType Automatic
    Write-Host "已设为 Automatic 启动"
}

# 失败后自动重启：5s / 10s / 30s，24h 后重置计数
sc.exe failure $ServiceName reset= 86400 actions= restart/5000/restart/10000/restart/30000 | Out-Null
sc.exe failureflag $ServiceName 1 | Out-Null
Write-Host "已配置服务失败自动重启"

# 若有「非服务」mongod 占着端口，先停掉再交给服务管
$orphans = Get-CimInstance Win32_Process -Filter "Name='mongod.exe'" | Where-Object {
    ($_.CommandLine -notmatch "--service") -and ($_.CommandLine -match "mongod")
}
if ($orphans) {
    Write-Host "发现游离 mongod（非服务），准备结束以便服务接管："
    $orphans | ForEach-Object {
        Write-Host ("  pid={0} {1}" -f $_.ProcessId, $_.CommandLine)
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 2
}

$svc.Refresh()
if ($svc.Status -ne "Running") {
    Write-Host "启动服务 $ServiceName ..."
    Start-Service -Name $ServiceName
    $deadline = (Get-Date).AddSeconds(30)
    do {
        Start-Sleep -Seconds 1
        $svc.Refresh()
    } while ($svc.Status -ne "Running" -and (Get-Date) -lt $deadline)
}

$svc.Refresh()
if ($svc.Status -ne "Running") {
    throw "服务未能进入 Running（当前 $($svc.Status)）。请看 D:\mongodb-win32-x86_64-windows-8.2.1\log\mongod.log"
}

if (-not (Test-MongoPort)) {
    throw "服务已 Running，但端口 $Port 未监听"
}

Write-Host "OK: 服务=$($svc.Status) 端口=$Port 监听中"
Write-Host "提示: 以后不要再手动 mongod.exe --config ...；用 Start-Service MongoDB / 本脚本。"
