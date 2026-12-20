#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$DependenceRoot,
    [Parameter(Mandatory=$true)][string]$CoreRoot,
    [Parameter(Mandatory=$true)][string]$ProvidersRoot,
    [Parameter(Mandatory=$true)][string]$OutputRoot
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'Office-Prerequisite.ps1')
function Copy-Tree([string]$Source, [string]$Destination) {
    if (-not (Test-Path -LiteralPath $Source -PathType Container)) { throw "Missing source directory: $Source" }
    [IO.Directory]::CreateDirectory($Destination) | Out-Null
    Get-ChildItem -LiteralPath $Source -Force -Recurse | ForEach-Object {
        if ($_.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Refusing reparse point: $($_.FullName)" }
        $relative = $_.FullName.Substring($Source.Length).TrimStart('\')
        $parts = $relative -split '\\'
        if ($parts -contains '__pycache__' -or $parts -contains '.pytest_cache' -or $parts -contains 'node_modules' -or $parts -contains '.git' -or $parts -contains '.venv' -or $parts -contains 'venv' -or $parts -contains 'env' -or $parts -contains 'data' -or $parts -contains 'workspace' -or $parts -contains 'logs' -or $parts -contains 'config' -or $parts -contains 'test' -or $parts -contains 'tests' -or $parts -contains '.cache' -or $parts -contains 'evidence' -or $parts -contains 'evidence-output') { return }
        if ($_.Name -like '*.pyc' -or $_.Name -like '.env*' -or $_.Name -like '*.log' -or $_.Name -like '*.db' -or $_.Name -like '*.sqlite' -or $_.Name -like '*.sqlite3' -or $_.Name -like '*.bak' -or $_.Name -like '*.tmp') { return }
        $target = Join-Path $Destination $relative
        if ($_.PSIsContainer) { [IO.Directory]::CreateDirectory($target) | Out-Null }
        else { [IO.Directory]::CreateDirectory((Split-Path -Parent $target)) | Out-Null; [IO.File]::Copy($_.FullName,$target,$true) }
    }
}
function Copy-File([string]$Source, [string]$Destination) {
    if (-not (Test-Path -LiteralPath $Source -PathType Leaf)) { throw "Missing required file: $Source" }
    [IO.Directory]::CreateDirectory((Split-Path -Parent $Destination)) | Out-Null
    Copy-Item -LiteralPath $Source -Destination $Destination -Force
}
$base = [IO.Path]::GetFullPath($DependenceRoot)
$core = [IO.Path]::GetFullPath($CoreRoot)
$providers = [IO.Path]::GetFullPath($ProvidersRoot)
$output = [IO.Path]::GetFullPath($OutputRoot)
foreach ($dir in @($base,$core,$providers)) { if (-not (Test-Path -LiteralPath $dir -PathType Container)) { throw "Directory not found: $dir" } }
foreach ($name in @('atlasclaw','prerequisites','service')) { if (-not (Test-Path -LiteralPath (Join-Path $base $name) -PathType Container)) { throw "Clean dependence root missing $name" } }
if (Test-Path -LiteralPath $output) {
    if (Get-ChildItem -LiteralPath $output -Force | Select-Object -First 1) { throw 'OutputRoot must be absent or empty; builder never deletes output contents.' }
} else { [IO.Directory]::CreateDirectory($output) | Out-Null }
Assert-BundleOfficePayload (Join-Path $base 'prerequisites')
$package = Join-Path $output 'audit-report-bundle'
$runtime = Join-Path $package 'dependence\atlasclaw'
$upgrade = Join-Path $package 'upgrade-payload'
[IO.Directory]::CreateDirectory($runtime) | Out-Null
# Carry forward only offline dependencies from the clean baseline. Never carry
# its old app source, config, service XML, Python runtime, or customer data.
Copy-Tree (Join-Path $base 'atlasclaw\vendor') (Join-Path $runtime 'vendor')
Copy-File (Join-Path $base 'atlasclaw\requirements.txt') (Join-Path $runtime 'requirements.txt')
foreach ($name in @('VC_redist.x64.exe','python-3.14.10-amd64.exe','mysql-8.4.13.1-winx64.zip',$script:OfficeMsiName)) {
    Copy-File (Join-Path $base "prerequisites\$name") (Join-Path $package "dependence\prerequisites\$name")
}
foreach ($name in @('AtlasClawService.exe','LICENSE-WinSW.txt')) {
    Copy-File (Join-Path $base "service\$name") (Join-Path $package "dependence\service\$name")
}
# Core is copied only from explicit source allowlists; repository metadata,
# local artifacts, and configs cannot enter the customer package.
foreach ($name in @('app\atlasclaw','app\frontend','migrations','scripts')) {
    Copy-Tree (Join-Path $core $name) (Join-Path $runtime $name)
}
foreach ($name in @('app\__init__.py','alembic.ini','LICENSE')) {
    $source = Join-Path $core $name
    if (Test-Path -LiteralPath $source -PathType Leaf) { Copy-File $source (Join-Path $runtime $name) }
}
Copy-File (Join-Path $core 'requirements.txt') (Join-Path $runtime 'requirements.in')
Copy-Tree (Join-Path $providers 'providers\audit-report') (Join-Path $runtime 'extensions\providers\audit-report')
Assert-BundleOcrModels (Join-Path $runtime 'extensions\providers\audit-report')
$helper = Join-Path $PSScriptRoot 'configure_bundle.py'
Copy-File $helper (Join-Path $runtime 'scripts\configure_bundle.py')
Copy-File (Join-Path $PSScriptRoot 'verify_bundle_database.py') (Join-Path $runtime 'scripts\verify_bundle_database.py')
foreach ($name in @('Install-AtlasClaw.ps1','Upgrade-AtlasClaw.ps1','Office-Prerequisite.ps1','README.md')) {
    Copy-File (Join-Path $PSScriptRoot $name) (Join-Path $package $name)
}
# Upgrade allowlist omits data, config, workspace, env, logs and service files.
foreach ($name in @('app\atlasclaw','app\frontend','migrations','scripts')) {
    Copy-Tree (Join-Path $runtime $name) (Join-Path $upgrade $name)
}
Copy-File (Join-Path $runtime 'app\__init__.py') (Join-Path $upgrade 'app\__init__.py')
Copy-Tree (Join-Path $runtime 'extensions\providers\audit-report') (Join-Path $upgrade 'extensions\audit-report')
Assert-BundleOcrModels (Join-Path $upgrade 'extensions\audit-report')
Copy-Tree (Join-Path $runtime 'vendor') (Join-Path $upgrade 'vendor')
foreach ($name in @('alembic.ini','requirements.in','requirements.txt')) { Copy-File (Join-Path $runtime $name) (Join-Path $upgrade $name) }
$zip = Join-Path $output 'audit-report-bundle.zip'
if (Test-Path -LiteralPath $zip) { throw "ZIP already exists: $zip" }
Add-Type -AssemblyName System.IO.Compression.FileSystem
$tempZip = Join-Path $output ('.audit-report-bundle.{0}.tmp.zip' -f [Guid]::NewGuid().ToString('N'))
try {
    # CreateFromDirectory streams each file and stores the package contents at
    # the archive root, matching the previous Compress-Archive layout.
    [IO.Compression.ZipFile]::CreateFromDirectory(
        $package,
        $tempZip,
        [IO.Compression.CompressionLevel]::Optimal,
        $false
    )
    if (Test-Path -LiteralPath $zip) { throw "ZIP already exists: $zip" }
    [IO.File]::Move($tempZip, $zip)
} catch {
    if (Test-Path -LiteralPath $tempZip) { Remove-Item -LiteralPath $tempZip -Force }
    throw
}
Write-Output "Package: $package"
Write-Output "ZIP: $zip"
