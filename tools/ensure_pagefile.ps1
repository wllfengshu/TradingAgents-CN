#Requires -RunAsAdministrator
<#
.SYNOPSIS
  修复本机损坏/缺失的页面文件（pagefile），避免 0xc000012d 提交限额崩溃。
#>
$ErrorActionPreference = "Stop"
$log = "E:\TradingAgents-CN\logs\ensure_pagefile.log"
function Log([string]$m) {
    $line = "{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m
    Add-Content -Path $log -Value $line -Encoding UTF8
    Write-Host $line
}

New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
Log "== ensure pagefile start =="

# 1) 关闭自动管理
$cs = Get-WmiObject Win32_ComputerSystem -EnableAllPrivileges
if ($cs.AutomaticManagedPagefile) {
    $cs.AutomaticManagedPagefile = $false
    $null = $cs.Put()
    Log "AutomaticManagedPagefile -> false"
}

# 2) 删掉所有旧 PageFileSetting（含坏的 ?:\pagefile.sys）
Get-WmiObject Win32_PageFileSetting -ErrorAction SilentlyContinue | ForEach-Object {
    Log ("remove PageFileSetting name={0}" -f $_.Name)
    $_.Delete() | Out-Null
}

# 3) 注册表写入（重启后生效）
$path = 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management'
Set-ItemProperty -Path $path -Name PagingFiles -Type MultiString -Value @("C:\pagefile.sys 16384 32768")
Set-ItemProperty -Path $path -Name ExistingPageFiles -Type MultiString -Value @("\??\C:\pagefile.sys") -ErrorAction SilentlyContinue
Log "registry PagingFiles=C:\pagefile.sys 16384 32768"

# 4) 再写 WMI 设置（部分系统重启前就能看到）
try {
    $n = ([WMIClass]"Win32_PageFileSetting").CreateInstance()
    $n.Name = "C:\pagefile.sys"
    $n.InitialSize = 16384
    $n.MaximumSize = 32768
    $null = $n.Put()
    Log "WMI PageFileSetting created"
} catch {
    Log ("WMI PageFileSetting put skipped: {0}" -f $_.Exception.Message)
}

$reg = (Get-ItemProperty $path).PagingFiles
Log ("verify registry: {0}" -f ($reg -join " | "))
Get-WmiObject Win32_PageFileSetting -ErrorAction SilentlyContinue | ForEach-Object {
    Log ("verify WMI: {0} init={1} max={2}" -f $_.Name, $_.InitialSize, $_.MaximumSize)
}
Log "DONE. 必须重启 Windows 后 pagefile 才会真正生效。"
Log "重启后可用: (Get-CimInstance Win32_PageFileUsage) 核对 CurrentUsage"
