param(
    [Parameter(Mandatory = $true)]
    [string]$SourceRoot,
    [Parameter(Mandatory = $true)]
    [string]$ConfigRoot,
    [Parameter(Mandatory = $true)]
    [string]$StateRoot,
    [Parameter(Mandatory = $true)]
    [string]$OutputRoot,
    [ValidateSet('Release', 'Debug')]
    [string]$Configuration = 'Release'
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$source = (Resolve-Path -LiteralPath $SourceRoot).ProviderPath
$configSource = (Resolve-Path -LiteralPath $ConfigRoot).ProviderPath
$stateSource = (Resolve-Path -LiteralPath $StateRoot).ProviderPath
$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputRoot)

if (Test-Path -LiteralPath $output) {
    throw "输出目录已存在 $output"
}
foreach ($path in @($source, $configSource, $stateSource)) {
    if (-not (Test-Path -LiteralPath $path -PathType Container)) {
        throw "输入目录不存在 $path"
    }
    if ($output.StartsWith($path.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw "输出目录不能位于构建输入内 $path"
    }
}

$launcher = '蒂亚拉小助手 NEXT.exe'
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$launcherSource = Join-Path $source 'tools\Launcher.cs'
$iconPath = Join-Path $source 'tiara\ui\tiara.ico'
foreach ($path in @($compiler, $launcherSource, $iconPath)) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "缺少启动器构建文件 $path" }
}
$required = @(
    'runtime',
    'platform-tools',
    'assets',
    'tiara'
)
foreach ($item in $required) {
    if (-not (Test-Path -LiteralPath (Join-Path $source $item))) {
        throw "构建输入缺失 $item"
    }
}

foreach ($file in @('tiara\__main__.py', 'runtime\python.exe', 'runtime\pythonw.exe', 'platform-tools\adb.exe')) {
    if (-not (Test-Path -LiteralPath (Join-Path $source $file) -PathType Leaf)) {
        throw "缺少便携版文件 $file"
    }
}

New-Item -ItemType Directory -Path $output | Out-Null
foreach ($item in $required) {
    if ($item -eq 'tiara') { continue }
    Copy-Item -LiteralPath (Join-Path $source $item) -Destination $output -Recurse -Force
}
$exePath = Join-Path $output $launcher
& $compiler /nologo /target:winexe /optimize+ "/win32icon:$iconPath" "/out:$exePath" $launcherSource
if ($LASTEXITCODE -ne 0) { throw '启动器编译失败' }
foreach ($file in (Get-ChildItem -LiteralPath (Join-Path $source 'tiara') -Recurse -File -Include '*.py', 'tiara.ico')) {
    $relative = [IO.Path]::GetRelativePath($source, $file.FullName)
    if ($relative -match '(^|\\)(__pycache__|tests|tools|\.git)(\\|$)') { continue }
    $target = Join-Path $output $relative
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target)) | Out-Null
    Copy-Item -LiteralPath $file.FullName -Destination $target
}
$templatePath = Join-Path $source 'templates'
if (Test-Path -LiteralPath $templatePath -PathType Container) {
    Copy-Item -LiteralPath $templatePath -Destination $output -Recurse -Force
}

$configPath = Join-Path $configSource 'config.json'
$configTarget = Join-Path $output 'config.json'
if (Test-Path -LiteralPath $configPath) {
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) { throw "配置不是文件 $configPath" }
    Copy-Item -LiteralPath $configPath -Destination $configTarget
    if ((Get-FileHash -LiteralPath $configPath).Hash -ne (Get-FileHash -LiteralPath $configTarget).Hash) {
        throw '配置复制校验失败'
    }
} else {
    & (Join-Path $output 'runtime\python.exe') -I -B -c 'import sys; from tiara.config import default_config, save_config; save_config(sys.argv[1], default_config())' $configTarget
    if ($LASTEXITCODE -ne 0) { throw '默认配置生成失败' }
}
foreach ($name in @('state.json', '.daily-attempts')) {
    $inputPath = Join-Path $stateSource $name
    if (Test-Path -LiteralPath $inputPath) {
        Copy-Item -LiteralPath $inputPath -Destination $output -Recurse -Force
    }
}

$logs = Join-Path $output 'logs'
New-Item -ItemType Directory -Force -Path (Join-Path $logs 'runs') | Out-Null
New-Item -ItemType File -Force -Path (Join-Path $logs 'error.log') | Out-Null
$consoleScript = @'
@echo off
setlocal
set "ROOT=%~dp0"
"%ROOT%runtime\python.exe" -m tiara -o %*
set "EXITCODE=%ERRORLEVEL%"
endlocal & exit /b %EXITCODE%
'@
Set-Content -LiteralPath (Join-Path $output 'run-console.cmd') -Value $consoleScript -Encoding ascii

Write-Output "便携目录 $output"
exit 0
