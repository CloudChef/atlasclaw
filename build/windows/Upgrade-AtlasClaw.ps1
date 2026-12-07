#requires -Version 5.1
#requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$InstallRoot,
    [Parameter(Mandatory=$true)][string]$Package,
    [switch]$CheckOnly
)
$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
function Assert-ContainedPath([string]$Base, [string]$Candidate) {
    $baseFull = [IO.Path]::GetFullPath($Base).TrimEnd('\') + '\'
    $candidateFull = [IO.Path]::GetFullPath($Candidate)
    if (-not $candidateFull.StartsWith($baseFull, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Path escapes install root: $Candidate"
    }
    return $candidateFull
}
function Invoke-Checked([string]$File, [string[]]$Arguments) {
    & $File @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed: $File (exit code $LASTEXITCODE)" }
}
$root = [IO.Path]::GetFullPath($InstallRoot)
$app = Join-Path $root 'atlasclaw'
$service = Join-Path $root 'service\AtlasClawService.exe'
$serviceXml = Join-Path $root 'service\AtlasClawService.xml'
$config = Join-Path $app 'config\atlasclaw.json'
foreach ($required in @($config,$service,$serviceXml)) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "Not a complete AtlasClaw installation: missing $required" }
}
$serviceInfo = Get-CimInstance Win32_Service -Filter "Name='AtlasClaw'"
if (-not $serviceInfo) { throw 'AtlasClaw Windows service is not registered.' }
[xml]$xml = Get-Content -LiteralPath $serviceXml -Raw -Encoding UTF8
$configuredExe = [IO.Path]::GetFullPath([string]$xml.service.executable)
if ($configuredExe -ine [IO.Path]::GetFullPath((Join-Path $app 'env\Scripts\python.exe')) -and
    $configuredExe -ine [IO.Path]::GetFullPath((Join-Path $app 'runtime\python.exe')) -and
    $configuredExe -ine [IO.Path]::GetFullPath((Join-Path $app 'runtime\Scripts\python.exe')) -and
    $configuredExe -ine [IO.Path]::GetFullPath((Join-Path $app 'runtime\Scripts\pythonw.exe'))) {
    throw 'Service XML does not use a supported AtlasClaw runtime under this install root.'
}
$imagePath = [string]$serviceInfo.PathName
if ($imagePath -notmatch '^\s*"([^"]+)"') { throw 'Cannot safely parse the registered service executable path.' }
if ([IO.Path]::GetFullPath($Matches[1]) -ine [IO.Path]::GetFullPath($service)) { throw 'Registered service executable belongs to another install root.' }
if ([IO.Path]::GetFullPath([string]$xml.service.workingdirectory) -ine [IO.Path]::GetFullPath($app)) { throw 'Service XML working directory does not match this installation.' }
foreach ($entry in @($xml.service.env)) {
    if ($entry.name -eq 'ATLASCLAW_CONFIG' -and [IO.Path]::GetFullPath([string]$entry.value) -ine [IO.Path]::GetFullPath($config)) { throw 'Service XML ATLASCLAW_CONFIG does not match this installation.' }
}
$portMatch = [regex]::Match([string]$xml.service.arguments, '(?:^|\s)--port\s+(\d+)(?:\s|$)')
if (-not $portMatch.Success) { throw 'Cannot determine AtlasClaw port from service XML.' }
$port = [int]$portMatch.Groups[1].Value
foreach ($entry in @($xml.service.env)) {
    if (-not [string]::IsNullOrWhiteSpace([string]$entry.name)) { [Environment]::SetEnvironmentVariable([string]$entry.name,[string]$entry.value,'Process') }
}
$python = $configuredExe
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw "Service Python is missing: $python" }
$cfg = Get-Content -LiteralPath $config -Raw -Encoding UTF8 | ConvertFrom-Json
$providersPath = $null
$packageRoot = [IO.Path]::GetFullPath($Package)
if (-not (Test-Path -LiteralPath $packageRoot -PathType Container)) { throw "Package directory not found: $packageRoot" }
$payload = Join-Path $packageRoot 'upgrade-payload'
foreach ($name in @('app','migrations','scripts','extensions\audit-report','alembic.ini','requirements.in','requirements.txt','vendor')) {
    if (-not (Test-Path -LiteralPath (Join-Path $payload $name))) { throw "Upgrade payload missing allowlisted path: $name" }
}
# Validate all destinations before stopping the service.
$helperCheck = @(& $python -B (Join-Path $payload 'scripts\configure_bundle.py') --config $config --app-root $app --provider-package (Join-Path $payload 'extensions\audit-report') --check)
if ($LASTEXITCODE -ne 0) { throw 'Audit-report package or target configuration preflight failed.' }
$checkResult = ($helperCheck -join "`n") | ConvertFrom-Json
$providersPath = [string]$checkResult.providers_root
if ([string]::IsNullOrWhiteSpace($providersPath)) { throw 'Configurator did not resolve providers_root.' }
$expectedProvider = [IO.Path]::GetFullPath((Join-Path $providersPath 'audit-report'))
$payloadProvider = [IO.Path]::GetFullPath((Join-Path $payload 'extensions\audit-report'))
if (-not (Test-Path -LiteralPath $payloadProvider -PathType Container)) { throw 'Audit-report payload package is missing.' }
$copyPlan = @(
    @{ Source=(Join-Path $payload 'app'); Destination=(Join-Path $app 'app') },
    @{ Source=(Join-Path $payload 'migrations'); Destination=(Join-Path $app 'migrations') },
    @{ Source=(Join-Path $payload 'scripts'); Destination=(Join-Path $app 'scripts') },
    @{ Source=(Join-Path $payload 'extensions\audit-report'); Destination=(Join-Path $providersPath 'audit-report') },
    @{ Source=(Join-Path $payload 'alembic.ini'); Destination=(Join-Path $app 'alembic.ini') },
    @{ Source=(Join-Path $payload 'requirements.in'); Destination=(Join-Path $app 'requirements.in') },
    @{ Source=(Join-Path $payload 'requirements.txt'); Destination=(Join-Path $app 'requirements.txt') },
    @{ Source=(Join-Path $payload 'vendor'); Destination=(Join-Path $app 'vendor') }
)
foreach ($item in $copyPlan) {
    if ($item.Source -notlike '*extensions\audit-report' -and $item.Source -notlike '*extensions/audit-report') {
        [void](Assert-ContainedPath $app $item.Destination)
    }
    if (Test-Path -LiteralPath $item.Destination) {
        @(Get-Item -LiteralPath $item.Destination -Force) + @(Get-ChildItem -LiteralPath $item.Destination -Force -Recurse -ErrorAction SilentlyContinue) | ForEach-Object {
            if ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Refusing reparse point destination: $($_.FullName)" }
        }
    }
    @(Get-Item -LiteralPath $item.Source -Force) + @(Get-ChildItem -LiteralPath $item.Source -Force -Recurse) | ForEach-Object {
        if ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Refusing reparse point payload: $($_.FullName)" }
    }
}
$configEnv = @($xml.service.env | Where-Object { $_.name -eq 'ATLASCLAW_CONFIG' })
if ($configEnv.Count -ne 1 -or [IO.Path]::GetFullPath([string]$configEnv[0].value) -ine [IO.Path]::GetFullPath($config)) { throw 'Service XML must set ATLASCLAW_CONFIG to the installation config.' }
Invoke-Checked $python @('-m','pip','install','--dry-run','--no-index','--no-cache-dir','--disable-pip-version-check','--only-binary=:all:','--ignore-installed','--find-links',(Join-Path $payload 'vendor'),'-r',(Join-Path $payload 'requirements.in'),'-r',(Join-Path $payload 'requirements.txt'))
if ($CheckOnly) {
    Invoke-Checked $python @('-m','pip','check')
    Write-Output 'CHECK_OK (no files changed)'
    return
}
if ((Get-Service AtlasClaw).Status -eq 'Running') { Stop-Service AtlasClaw; (Get-Service AtlasClaw).WaitForStatus('Stopped',[TimeSpan]::FromSeconds(60)) }
Invoke-Checked $python @('-m','pip','install','--quiet','--no-index','--no-cache-dir','--disable-pip-version-check','--no-compile','--only-binary=:all:','--find-links',(Join-Path $payload 'vendor'),'-r',(Join-Path $payload 'requirements.in'),'-r',(Join-Path $payload 'requirements.txt'))
Invoke-Checked $python @('-m','pip','check')
foreach ($item in $copyPlan) {
    $parent = Split-Path -Parent $item.Destination
    [IO.Directory]::CreateDirectory($parent) | Out-Null
    if (Test-Path -LiteralPath $item.Source -PathType Container) {
        [IO.Directory]::CreateDirectory($item.Destination) | Out-Null
        Get-ChildItem -LiteralPath $item.Source -Force -Recurse | ForEach-Object {
            if ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Refusing reparse point in payload: $($_.FullName)" }
            $relative = $_.FullName.Substring($item.Source.Length).TrimStart('\')
            $dest = Assert-ContainedPath $item.Destination (Join-Path $item.Destination $relative)
            if ($_.PSIsContainer) { [IO.Directory]::CreateDirectory($dest) | Out-Null }
            else { [IO.File]::Copy($_.FullName,$dest,$true) }
        }
    } else { [IO.File]::Copy($item.Source,$item.Destination,$true) }
}
$env:ATLASCLAW_CONFIG = $config
$env:PYTHONPATH = $providersPath
Push-Location $app
try {
    Invoke-Checked $python @('-B',(Join-Path $app 'scripts\configure_bundle.py'),'--config',$config,'--app-root',$app)
    Invoke-Checked $python @('-B','-m','alembic','-c',(Join-Path $app 'alembic.ini'),'upgrade','head')
    Invoke-Checked $python @('-B',(Join-Path $app 'scripts\provider_db_init.py'),'--config',$config,'--provider','audit-report')
    Invoke-Checked $python @('-B',(Join-Path $app 'scripts\provider_db_init.py'),'--verify-only','--config',$config,'--provider','audit-report')
} finally { Pop-Location }
Set-Service AtlasClaw -StartupType Automatic
Start-Service AtlasClaw
$healthy = $false
for ($i=0; $i -lt 90; $i++) {
    try { if ((Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/health" -TimeoutSec 2).status -eq 'healthy') { $healthy=$true; break } } catch { }
    Start-Sleep -Seconds 1
}
if (-not $healthy) { throw 'Upgrade files and migrations were applied, but AtlasClaw health check failed. Inspect logs before retrying.' }
Write-Output "Upgrade complete: $root"
