#requires -Version 5.1
#requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$InstallRoot,
    [Parameter(Mandatory=$true)][string]$Package,
    [switch]$CheckOnly,
    [switch]$Force
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Office-Prerequisite.ps1')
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
function Get-ActiveAuditTaskCount([string]$PythonExe, [string]$ConfigFile) {
    $probe = @'
import json,sys
try:
    import pymysql
except Exception:
    print("0")
    sys.exit(0)
try:
    cfg=json.load(open(sys.argv[1],encoding="utf-8-sig"))
    m=(cfg.get("database") or {}).get("mysql") or {}
    if not m.get("host") or not m.get("database"):
        print("0"); sys.exit(0)
    conn=pymysql.connect(host=m["host"],port=int(m.get("port",3306)),user=m["user"],password=m["password"],database=m["database"],connect_timeout=4,read_timeout=4)
    with conn.cursor() as cur:
        cur.execute("SHOW TABLES LIKE 'ac_%_documents_%'")
        doc_tables=[r[0] for r in cur.fetchall() if "_library_documents_" not in r[0]]
        if not doc_tables:
            print("0"); conn.close(); sys.exit(0)
        total_active=0
        for tbl in doc_tables:
            cur.execute(f"SELECT COUNT(1) FROM `{tbl}` WHERE status IN ('running','preparing')")
            row=cur.fetchone()
            total_active += (int(row[0]) if row else 0)
        print(total_active)
    conn.close()
except Exception:
    print("0")
'@
    $oldPref = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $out = ($probe | & $PythonExe -B - $ConfigFile 2>$null | Out-String).Trim()
        $parsed = 0
        if ([int]::TryParse($out, [ref]$parsed)) { return $parsed }
        return 0
    } finally {
        $ErrorActionPreference = $oldPref
    }
}
function Remove-ObsoleteCodeFiles([string]$PayloadDir, [string]$DestDir) {
    if (-not (Test-Path -LiteralPath $PayloadDir -PathType Container) -or -not (Test-Path -LiteralPath $DestDir -PathType Container)) { return }
    Get-ChildItem -LiteralPath $DestDir -Force -Recurse -File -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_.Extension -notin @('.py', '.pyc')) { return }
        if ($_.Extension -eq '.pyc') {
            Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
            return
        }
        $rel = $_.FullName.Substring($DestDir.Length).TrimStart('\')
        $expectedSrc = Join-Path $PayloadDir $rel
        if (-not (Test-Path -LiteralPath $expectedSrc -PathType Leaf)) {
            [void](Assert-ContainedPath $DestDir $_.FullName)
            Remove-Item -LiteralPath $_.FullName -Force
        }
    }
}
function Sync-ServiceEnvironmentXml([string]$XmlPath, [string]$InstallRootPath) {
    [xml]$doc = Get-Content -LiteralPath $XmlPath -Raw -Encoding UTF8
    $changedXml = $false
    $rootPrefix = ([IO.Path]::GetFullPath($InstallRootPath)).TrimEnd('\') + '\'
    foreach ($envNode in @($doc.service.env)) {
        if ($null -ne $envNode -and $envNode.name -eq 'ATLASCLAW_OCR_MODEL_DIR') {
            $val = [string]$envNode.value
            $insideRoot = $false
            if (-not [string]::IsNullOrWhiteSpace($val)) {
                try {
                    $valFull = [IO.Path]::GetFullPath($val)
                    $insideRoot = $valFull.StartsWith($rootPrefix, [StringComparison]::OrdinalIgnoreCase) -and (Test-Path -LiteralPath $valFull -PathType Container)
                } catch { $insideRoot = $false }
            }
            if (-not $insideRoot) {
                [void]$doc.service.RemoveChild($envNode)
                $changedXml = $true
            }
        }
    }
    $sofficeTimeoutNodes = @($doc.service.env | Where-Object { $null -ne $_ -and $_.name -eq 'ATLASCLAW_SOFFICE_TIMEOUT_SECONDS' })
    if ($sofficeTimeoutNodes.Count -eq 0) {
        $newEnv = $doc.CreateElement('env')
        $newEnv.SetAttribute('name', 'ATLASCLAW_SOFFICE_TIMEOUT_SECONDS')
        $newEnv.SetAttribute('value', '300')
        [void]$doc.service.AppendChild($newEnv)
        $changedXml = $true
    }
    if ($changedXml) {
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        $pendingXml = $XmlPath + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
        try {
            $sw = New-Object System.IO.StreamWriter($pendingXml, $false, $utf8NoBom)
            try { $doc.Save($sw) } finally { $sw.Dispose() }
            Copy-Item -LiteralPath $pendingXml -Destination $XmlPath -Force
        } finally {
            if (Test-Path -LiteralPath $pendingXml) { Remove-Item -LiteralPath $pendingXml -Force }
        }
    }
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
$serviceArgs = @([regex]::Matches($imagePath, '(?:[^\s"]+|"[^"]*")+') | ForEach-Object { $_.Value.Replace('"', '') })
if ($serviceArgs.Count -eq 0 -or [string]::IsNullOrWhiteSpace($serviceArgs[0])) { throw 'Cannot safely parse the registered service executable path.' }
if ([IO.Path]::GetFullPath($serviceArgs[0]) -ine [IO.Path]::GetFullPath($service)) { throw 'Registered service executable belongs to another install root.' }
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
foreach ($name in @('app','app\atlasclaw\db\reencrypt_secrets.py','migrations','scripts','extensions\audit-report','alembic.ini','requirements.in','requirements.txt','vendor')) {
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
Assert-BundleOcrModels $payloadProvider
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
Assert-BundleOfficePayload (Join-Path $packageRoot 'dependence\prerequisites')
if ($CheckOnly) {
    Invoke-Checked $python @('-m','pip','check')
    Write-Output 'CHECK_OK (no files changed)'
    return
}
Ensure-BundleOffice (Join-Path $packageRoot 'dependence\prerequisites') $root
# Audit snapshots and evidence paths can exceed the legacy Windows MAX_PATH.
# Newly started Python processes read this setting; the service restarts below.
$fileSystemKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem'
New-ItemProperty -LiteralPath $fileSystemKey -Name LongPathsEnabled -PropertyType DWord -Value 1 -Force | Out-Null
if ((Get-ItemPropertyValue -LiteralPath $fileSystemKey -Name LongPathsEnabled) -ne 1) { throw 'Windows long-path support could not be enabled.' }
Write-Output 'Windows long-path support enabled.'
if ((Get-Service AtlasClaw).Status -eq 'Running') {
    if (-not $Force) {
        $activeTasks = Get-ActiveAuditTaskCount $python $config
        if ($activeTasks -gt 0) {
            throw "Refusing to interrupt $activeTasks active running/preparing audit task(s). Wait for completion or pass -Force to upgrade immediately."
        }
    }
    Stop-Service AtlasClaw
    (Get-Service AtlasClaw).WaitForStatus('Stopped',[TimeSpan]::FromSeconds(60))
}
Sync-ServiceEnvironmentXml $serviceXml $root
Invoke-Checked $python @('-m','pip','install','--quiet','--no-index','--no-cache-dir','--disable-pip-version-check','--no-compile','--only-binary=:all:','--find-links',(Join-Path $payload 'vendor'),'-r',(Join-Path $payload 'requirements.in'),'-r',(Join-Path $payload 'requirements.txt'))
Invoke-Checked $python @('-m','pip','check')
foreach ($codePair in @(
    @{ Src=(Join-Path $payload 'app\atlasclaw'); Dst=(Join-Path $app 'app\atlasclaw') },
    @{ Src=(Join-Path $payload 'extensions\audit-report\api'); Dst=(Join-Path $expectedProvider 'api') },
    @{ Src=(Join-Path $payload 'extensions\audit-report\db'); Dst=(Join-Path $expectedProvider 'db') },
    @{ Src=(Join-Path $payload 'extensions\audit-report\skills'); Dst=(Join-Path $expectedProvider 'skills') }
)) {
    Remove-ObsoleteCodeFiles $codePair.Src $codePair.Dst
}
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
$configDir = Split-Path -Parent $config
$currentSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
& icacls.exe $configDir /inheritance:r /grant:r ("${currentSid}:(OI)(CI)F" -replace '^','*') '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not secure the configuration directory.' }
$env:ATLASCLAW_CONFIG = $config
$env:PYTHONPATH = $providersPath
Push-Location $app
try {
    Invoke-Checked $python @('-B',(Join-Path $app 'scripts\configure_bundle.py'),'--config',$config,'--app-root',$app)
    Invoke-Checked $python @('-B','-m','alembic','-c',(Join-Path $app 'alembic.ini'),'upgrade','head')
    Invoke-Checked $python @('-B','-m','app.atlasclaw.db.reencrypt_secrets','--config',$config,'--apply')
    Invoke-Checked $python @('-B','-m','app.atlasclaw.db.reencrypt_secrets','--config',$config,'--check')
    Invoke-Checked $python @('-B',(Join-Path $app 'scripts\provider_db_init.py'),'--config',$config,'--provider','audit-report')
    Invoke-Checked $python @('-B',(Join-Path $app 'scripts\verify_bundle_database.py'),'--config',$config,'--provider','audit-report')
} finally { Pop-Location }
Assert-BundleOcrModels $expectedProvider
Set-Service AtlasClaw -StartupType Automatic
Start-Service AtlasClaw
$healthy = $false
for ($i=0; $i -lt 90; $i++) {
    try { if ((Invoke-RestMethod -Uri "http://127.0.0.1:$port/api/health" -TimeoutSec 2).status -eq 'healthy') { $healthy=$true; break } } catch { }
    Start-Sleep -Seconds 1
}
if (-not $healthy) { throw 'Upgrade files and migrations were applied, but AtlasClaw health check failed. Inspect logs before retrying.' }
Write-Output "Upgrade complete: $root"
