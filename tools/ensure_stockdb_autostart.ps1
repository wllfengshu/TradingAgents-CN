#Requires -RunAsAdministrator
<#
.SYNOPSIS
  注册 stockdb.exe 为当前用户登录时自动启动（计划任务 + 校验）。
#>
$ErrorActionPreference = "Stop"
$StockDir = "D:\stockdb"
$Exe = Join-Path $StockDir "stockdb.exe"
$Cmd = Join-Path $StockDir "start_stockdb.cmd"
$TaskName = "ZStock-StockDB"

if (-not (Test-Path $Exe)) { throw "找不到 $Exe" }
if (-not (Test-Path $Cmd)) { throw "找不到 $Cmd（先确保 start_stockdb.cmd 已写好）" }

# 清掉同名旧任务
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue

$action = New-ScheduledTaskAction -Execute $Cmd -WorkingDirectory $StockDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "登录后启动 D:\stockdb\stockdb.exe（行情库 7899）" `
    -Force | Out-Null

# 顺手放一份 Startup 快捷方式（双保险；计划任务失败时仍能起）
$startup = [Environment]::GetFolderPath("Startup")
$lnkPath = Join-Path $startup "ZStock-StockDB.lnk"
$w = New-Object -ComObject WScript.Shell
$lnk = $w.CreateShortcut($lnkPath)
$lnk.TargetPath = $Cmd
$lnk.WorkingDirectory = $StockDir
$lnk.WindowStyle = 7
$lnk.Description = "Start stockdb for ZStock"
$lnk.Save()

Write-Host "OK: 计划任务=$TaskName  Startup=$lnkPath"
Get-ScheduledTask -TaskName $TaskName | Format-List TaskName,State
# 若当前没在跑，立即拉起一次
& $Cmd
Start-Sleep -Seconds 2
Get-Process stockdb -ErrorAction SilentlyContinue | Format-Table Id,StartTime -AutoSize
Test-NetConnection 127.0.0.1 -Port 7899 -WarningAction SilentlyContinue | Select-Object TcpTestSucceeded
