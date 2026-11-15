param(
    [string]$Session = "",
    [string]$Dest = "D:\CodexCache\arm_sessions",
    [string]$Target = "nvidia@192.168.31.114"
)
$ErrorActionPreference = "Stop"
$key = Join-Path $env:USERPROFILE ".ssh\id_ed25519_jetson_go2"
$root = "/home/nvidia/arm_sessions"

if (-not $Session) {
    $Session = (ssh -i $key $Target "ls -dt $root/2* | head -1 | xargs basename").Trim()
}
if (-not $Session) { throw "no session found on Jetson" }
Write-Host "session: $Session"

# Export on Jetson first (raw bins stay there; CSV/NPZ are what you analyse)
$cmd = "cd ~/ROS2/arm_ws && PYTHONPATH=src/arm_communication:src/arm_protocol:src/arm_controller:src/imu_core python3 -m arm_communication.export_session $root/$Session --registry config/registry.json"
ssh -i $key $Target $cmd
if ($LASTEXITCODE -ne 0) { throw "export failed on Jetson" }

$out = Join-Path $Dest $Session
New-Item -ItemType Directory -Force -Path $out | Out-Null
scp -i $key -r "${Target}:$root/$Session/export" "$out\"
if ($LASTEXITCODE -ne 0) { throw "scp failed" }
Write-Host "done -> $out\export"
Get-ChildItem (Join-Path $out "export") | Select-Object Name, Length
