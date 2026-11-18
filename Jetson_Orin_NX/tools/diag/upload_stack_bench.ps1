# upload_stack_bench.ps1 — 把新栈台架脚本上传到 Jetson 并做远端校验
#
# 只做文件传输与语法检查：不启停服务、不执行 stack_start/stop、不改 unit。
# 默认目标目录 /tmp/claude/armgo2；上传后核对 SHA256，再在 Jetson 上 bash -n。
#
# 用法（仓库根目录，一行）：
#   powershell -ExecutionPolicy Bypass -File .\Jetson_Orin_NX\tools\diag\upload_stack_bench.ps1 -Target nvidia@<jetson-ip>
#
# 可选：
#   -IdentityFile C:\Users\...\.ssh\id_ed25519_jetson_go2
#   -RemoteDir /tmp/claude/armgo2
#   -SkipSyntaxCheck
#   -DryRun

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Target,

    [string]$IdentityFile = (Join-Path $HOME '.ssh\id_ed25519_jetson_go2'),

    [string]$RemoteDir = '/tmp/claude/armgo2',

    [switch]$SkipSyntaxCheck,

    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

function Fail([string]$Message) {
    Write-Host ('[FAIL] ' + $Message) -ForegroundColor Red
    exit 1
}

function Info([string]$Message) {
    Write-Host ('[info] ' + $Message)
}

function Ok([string]$Message) {
    Write-Host ('[ OK ] ' + $Message) -ForegroundColor Green
}

$diagDir = $PSScriptRoot
$repoRoot = Resolve-Path (Join-Path $diagDir '..\..\..')
$files = @(
    (Join-Path $diagDir 'stack_preflight.sh'),
    (Join-Path $diagDir 'stack_start.sh'),
    (Join-Path $diagDir 'stack_stop.sh'),
    (Join-Path $diagDir 'acceptance_10min.sh'),
    (Join-Path $diagDir 'single_master_preflight.sh'),
    (Join-Path $diagDir 'bench_checklist_newstack.md')
)

foreach ($f in $files) {
    if (-not (Test-Path -LiteralPath $f -PathType Leaf)) {
        Fail ('缺少文件：' + $f)
    }
}

if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
    Fail '找不到 ssh.exe（OpenSSH Client 未安装或不在 PATH）'
}
if (-not (Get-Command scp -ErrorAction SilentlyContinue)) {
    Fail '找不到 scp.exe（OpenSSH Client 未安装或不在 PATH）'
}
if (-not (Test-Path -LiteralPath $IdentityFile -PathType Leaf)) {
    Fail ('私钥不存在：' + $IdentityFile + '（用 -IdentityFile 指定）')
}

$remoteFiles = @()
foreach ($f in $files) {
    $remoteFiles += (Join-Path $RemoteDir (Split-Path -Leaf $f))
}

Info ('仓库根：' + $repoRoot)
Info ('目标：' + $Target + ':' + $RemoteDir)
Info ('私钥：' + $IdentityFile)

$localHashes = @{}
foreach ($f in $files) {
    $h = (Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash.ToLowerInvariant()
    $localHashes[(Split-Path -Leaf $f)] = $h
    Info ('本地 SHA256 ' + (Split-Path -Leaf $f) + ' = ' + $h)
}

$mkdirCmd = 'mkdir -p ' + $RemoteDir + ' && echo REMOTE_DIR_OK'
$scpArgs = @('-i', $IdentityFile, '-o', 'StrictHostKeyChecking=accept-new')
foreach ($f in $files) {
    $scpArgs += $f
}
$scpArgs += ($Target + ':' + $RemoteDir + '/')

$shellFiles = @('stack_preflight.sh', 'stack_start.sh', 'stack_stop.sh', 'acceptance_10min.sh', 'single_master_preflight.sh')
$syntaxParts = @()
foreach ($s in $shellFiles) { $syntaxParts += ('bash -n ' + $s) }
$syntaxCmd = 'cd ' + $RemoteDir + ' && ' + ($syntaxParts -join ' && ') + ' && echo SYNTAX_OK'
$remoteNames = @()
foreach ($f in $files) {
    $remoteNames += (Split-Path -Leaf $f)
}
$hashCmd = 'cd ' + $RemoteDir + ' && sha256sum ' + ($remoteNames -join ' ')

if ($DryRun) {
    Info 'DryRun：只打印，不执行'
    Write-Host ('ssh -i "' + $IdentityFile + '" ' + $Target + ' "' + $mkdirCmd + '"')
    Write-Host ('scp ' + ($scpArgs -join ' '))
    Write-Host ('ssh -i "' + $IdentityFile + '" ' + $Target + ' "' + $hashCmd + '"')
    if (-not $SkipSyntaxCheck) {
        Write-Host ('ssh -i "' + $IdentityFile + '" ' + $Target + ' "' + $syntaxCmd + '"')
    }
    exit 0
}

Info '建远端目录'
& ssh -i $IdentityFile -o StrictHostKeyChecking=accept-new $Target $mkdirCmd
if ($LASTEXITCODE -ne 0) {
    Fail ('ssh 建目录失败，exit=' + $LASTEXITCODE)
}
Ok '远端目录就绪'

Info '上传文件'
& scp @scpArgs
if ($LASTEXITCODE -ne 0) {
    Fail ('scp 上传失败，exit=' + $LASTEXITCODE)
}
Ok ('已上传 ' + $files.Count + ' 个文件')

Info '核对远端 SHA256'
$remoteHashLines = & ssh -i $IdentityFile -o StrictHostKeyChecking=accept-new $Target $hashCmd
if ($LASTEXITCODE -ne 0) {
    Fail ('远端 sha256sum 失败，exit=' + $LASTEXITCODE)
}
$remoteHashes = @{}
foreach ($line in $remoteHashLines) {
    $parts = ($line.Trim() -split '\s+')
    if ($parts.Count -ge 2) {
        $remoteHashes[$parts[1]] = $parts[0].ToLowerInvariant()
    }
}
foreach ($name in $localHashes.Keys) {
    if (-not $remoteHashes.ContainsKey($name)) {
        Fail ('远端没有 ' + $name + ' 的哈希')
    }
    if ($remoteHashes[$name] -ne $localHashes[$name]) {
        Fail ('哈希不一致：' + $name + ' local=' + $localHashes[$name] + ' remote=' + $remoteHashes[$name])
    }
    Ok ('哈希一致：' + $name)
}

if (-not $SkipSyntaxCheck) {
    Info '远端 bash -n'
    & ssh -i $IdentityFile -o StrictHostKeyChecking=accept-new $Target $syntaxCmd
    if ($LASTEXITCODE -ne 0) {
        Fail ('远端 bash -n 失败，exit=' + $LASTEXITCODE)
    }
    Ok '远端脚本语法通过'
}

Write-Host ''
Ok '上传与校验完成；本脚本没有启停任何服务'
Write-Host ('远端目录：' + $RemoteDir)
Write-Host '下一步（在 Jetson 的 tmux ops 里人工执行，不由本脚本代跑）：'
Write-Host ('  cd ' + $RemoteDir)
Write-Host '  bash single_master_preflight.sh --baseline-out /tmp/claude/armgo2/pcan-before.txt  # 停旧栈后的空窗里跑'
Write-Host '  bash stack_start.sh --yes        # 只读台架'
Write-Host '  bash stack_start.sh --mode write # 写台架，需输 WRITE-BENCH-4'
Write-Host '  bash acceptance_10min.sh 10      # 10 min 双总线验收'
Write-Host '  bash stack_stop.sh --now         # 急停'
