@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
echo ==== 自动查找 Jetson tcp_gateway (8888) ====
echo 正在扫描本机所有网段的 8888 端口，稍等约 20 秒...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$found=$null; $nets=Get-NetIPAddress -AddressFamily IPv4 | Where-Object {$_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*'}; foreach($n in $nets){ $p=$n.IPAddress.Split('.'); $pre=$p[0]+'.'+$p[1]+'.'+$p[2]+'.'; 1..254 | ForEach-Object { $ip=$pre+$_; $t=New-Object Net.Sockets.TcpClient; try{ $r=$t.BeginConnect($ip,8888,$null,$null); if($r.AsyncWaitHandle.WaitOne(120) -and $t.Connected){ Write-Host ('找到: '+$ip+':8888') -ForegroundColor Green; if(-not $found){$found=$ip} } }catch{} finally{$t.Close()} } }; if($found){ Set-Content -LiteralPath '%~dp0jetson-addr.txt' -Value ($found+':8888') -Encoding UTF8; Write-Host ('已写入 jetson-addr.txt -> '+$found+':8888') -ForegroundColor Cyan } else { Write-Host '没找到 8888 端口。检查：1) Jetson 是否开机 2) 电脑与 Jetson 是否同网 3) Jetson 上 arm-gateway 是否 active' -ForegroundColor Red }"
echo.
pause
