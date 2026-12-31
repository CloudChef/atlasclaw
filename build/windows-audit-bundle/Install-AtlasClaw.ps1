#requires -Version 5.1
#requires -RunAsAdministrator
<#
解压 audit-report-bundle.zip（例如解压到 D:\atlasclaw）后，在管理员 64 位 Windows PowerShell 中执行：
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\Install-AtlasClaw.ps1"
或指定任意目标安装目录（支持 D:\atlasclaw 或 D:/atlasclaw 等任意本地盘路径）：
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\Install-AtlasClaw.ps1" -InstallRoot "D:\atlasclaw"
默认安装到脚本所在目录，运行文件仅放在 atlasclaw 和 service 两个目录。
dependence 仅用于安装；安装成功后可以删除。
支持首次安装和失败后重复执行，保留已有配置、密码和数据库。
-CheckOnly 仅检查，不执行安装。重复执行时沿用现有端口。
如需改端口：在命令末尾加 -Port 8281 -MySQLPort 3307。
#>
[CmdletBinding()]
param(
    [string]$InstallRoot,
    [ValidateRange(1,65535)][int]$Port = 80,
    [ValidateRange(1024,65535)][int]$MySQLPort = 3306,
    [Security.SecureString]$MySQLRootPassword,
    [Security.SecureString]$AdminPassword,
    [switch]$CheckOnly
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$utf8 = New-Object Text.UTF8Encoding($false)
$OutputEncoding = $utf8
[Console]::OutputEncoding = $utf8
$env:PYTHONUTF8 = '1'

function Invoke-Checked([string]$File, [string[]]$Arguments) {
    & $File @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed: $File (exit code $LASTEXITCODE)" }
}
function Convert-Secret([Security.SecureString]$Value) {
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Value)
    try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}
function Get-PasswordProblem([Security.SecureString]$Value, [switch]$Admin) {
    if ($null -eq $Value -or $Value.Length -eq 0) { return 'Password must not be empty.' }
    $plain = Convert-Secret $Value
    try {
        if ([string]::IsNullOrWhiteSpace($plain)) { return 'Password must not be empty.' }
        if ($Admin) {
            if ([Text.Encoding]::UTF8.GetByteCount($plain) -gt 72) { return 'Admin password must not exceed 72 UTF-8 bytes.' }
        } elseif ($plain -match '[\x00-\x1f\x7f]') { return 'MySQL root password must not contain control characters.' }
    } finally { $plain = $null }
    return $null
}
function Read-InstallPassword([Security.SecureString]$Value, [string]$Prompt, [switch]$Admin) {
    while ($true) {
        if ($null -eq $Value) { $Value = Read-Host $Prompt -AsSecureString }
        $problem = Get-PasswordProblem -Value $Value -Admin:$Admin
        if ([string]::IsNullOrEmpty($problem)) { return $Value }
        Write-Host "$problem Please enter it again." -ForegroundColor Yellow
        $Value = $null
    }
}
function Test-ExistingDatabaseReady {
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf) -or -not (Test-Path -LiteralPath $appPython -PathType Leaf)) { return $false }
    $dbService = Get-Service AtlasClawMySQL -ErrorAction SilentlyContinue
    if (-not $dbService -or $dbService.Status -ne 'Running') { return $false }
    # Read-only readiness check. A partial Python installation may not have PyMySQL yet.
    $oldPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & $appPython -B -c 'import pymysql' 2>$null | Out-Null
        $canProbe = $LASTEXITCODE -eq 0
    } finally { $ErrorActionPreference = $oldPreference }
    if (-not $canProbe) { return $false }
    try { return (Test-AppDatabase) } catch { return $false }
}
function Get-InstallCredentials([Security.SecureString]$AdminValue, [Security.SecureString]$RootValue) {
    if (-not (Test-Path -LiteralPath $configPath -PathType Leaf)) {
        Write-Host 'Enter passwords now. Installation will start only after validation.' -ForegroundColor Cyan
        $AdminValue = Read-InstallPassword -Value $AdminValue -Prompt 'AtlasClaw admin password' -Admin
    }
    if (-not (Test-ExistingDatabaseReady)) {
        $RootValue = Read-InstallPassword -Value $RootValue -Prompt 'MySQL root password (use the existing password when resuming)'
    } else { Write-Host 'Existing database login is ready; no password input is needed.' }
    return [pscustomobject]@{ AdminPassword=$AdminValue; MySQLRootPassword=$RootValue }
}
function Quote-Sql([string]$Value) {
    "'" + $Value.Replace('\','\\').Replace("'","''") + "'"
}
function Get-OwnedService([string]$Name, [string]$Executable, [string]$DefaultsFile) {
    $found = Get-CimInstance Win32_Service -Filter "Name='$Name'"
    if ($found) {
        # Keep quoted paths as single arguments, including spaces inside defaults-file.
        $arguments = @([regex]::Matches($found.PathName,'(?:[^\s"]+|"[^"]*")+') | ForEach-Object { $_.Value.Replace('"','') })
        if ($arguments.Count -eq 0 -or $arguments[0] -ine $Executable) {
            throw "$Name belongs to another installation: $($found.PathName). Use its original installation directory."
        }
        if ($DefaultsFile) {
            $defaults = @($arguments | Where-Object { $_.StartsWith('--defaults-file=',[StringComparison]::OrdinalIgnoreCase) })
            if ($defaults.Count -ne 1 -or $defaults[0] -ine "--defaults-file=$DefaultsFile") {
                throw "$Name uses a different MySQL configuration."
            }
        }
    }
    return $found
}
function Assert-PortOwner([int]$Number, $ServiceInfo) {
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Number -ErrorAction SilentlyContinue)
    if (-not $listeners) { return }
    if (-not $ServiceInfo -or $ServiceInfo.ProcessId -eq 0) { throw "Port $Number is used by another process." }
    $parents = @{}
    Get-CimInstance Win32_Process | ForEach-Object { $parents[[int]$_.ProcessId] = [int]$_.ParentProcessId }
    foreach ($listener in $listeners) {
        $owner = [int]$listener.OwningProcess
        $visited = @{}
        while ($owner -ne [int]$ServiceInfo.ProcessId -and $parents.ContainsKey($owner) -and -not $visited.ContainsKey($owner)) {
            $visited[$owner] = $true
            $owner = $parents[$owner]
        }
        if ($owner -ne [int]$ServiceInfo.ProcessId) { throw "Port $Number is used by another process." }
    }
}
function Copy-MissingPayload([string]$Source, [string]$Destination, [string[]]$ExcludeNames = @()) {
    [IO.Directory]::CreateDirectory($Destination) | Out-Null
    foreach ($item in Get-ChildItem -LiteralPath $Source -Force) {
        if ($item.Name -in $ExcludeNames) { continue }
        $target = Join-Path $Destination $item.Name
        if ($item.PSIsContainer) { Copy-MissingPayload $item.FullName $target }
        elseif (-not (Test-Path -LiteralPath $target)) {
            $pending = $target + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
            try {
                Copy-Item -LiteralPath $item.FullName -Destination $pending
                [IO.File]::Move($pending,$target)
            } finally {
                if (Test-Path -LiteralPath $pending) { Remove-Item -LiteralPath $pending -Force }
            }
        }
    }
}
function Test-AppDatabase {
    $probe = @'
import json,sys,pymysql
c=json.load(open(sys.argv[1],encoding="utf-8"))["database"]["mysql"]
try:
    x=pymysql.connect(host=c["host"],port=c["port"],user=c["user"],password=c["password"],database=c["database"],connect_timeout=5,read_timeout=5,write_timeout=5)
    with x.cursor() as u: u.execute("SELECT 1"); assert u.fetchone()==(1,)
    x.close()
except pymysql.MySQLError:
    sys.exit(3)
'@
    $probe | & $appPython -B - $configPath
    if ($LASTEXITCODE -notin @(0,3)) { throw 'Could not run the database connection check.' }
    return ($LASTEXITCODE -eq 0)
}
function Invoke-RootSql([string]$Password, [string]$Statement, [switch]$Probe) {
    # The temporary file is inside the restricted config directory; no password on the command line.
    $clientFile = Join-Path $app ('config\bootstrap-' + [Guid]::NewGuid().ToString('N') + '.ini')
    $clientPassword = $Password.Replace('\','\\').Replace('"','\"')
    $clientText = @"
[client]
user=root
host=127.0.0.1
port=$MySQLPort
protocol=TCP
password="$clientPassword"
"@
    $created = $false
    try {
        $stream = [IO.File]::Open($clientFile,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
        $created = $true
        try { $content=$utf8.GetBytes($clientText); $stream.Write($content,0,$content.Length) } finally { $stream.Dispose() }
        $mysqlArgs = @("--defaults-file=$clientFile",'--no-login-paths','--ssl-mode=DISABLED','--get-server-public-key','--connect-expired-password','--connect-timeout=10','--default-character-set=utf8mb4','--batch','--binary-mode')
        if ($Probe) {
            # Windows PowerShell treats native stderr as an error; capture it for this expected authentication probe.
            $oldPreference = $ErrorActionPreference
            try { $ErrorActionPreference='Continue'; $ignored = $Statement | & $mysql @mysqlArgs 2>&1; $code=$LASTEXITCODE }
            finally { $ErrorActionPreference=$oldPreference }
            return ($code -eq 0)
        }
        $Statement | & $mysql @mysqlArgs
        if ($LASTEXITCODE -ne 0) { throw 'MySQL account/database setup failed; existing data has been retained.' }
    } finally {
        if ($created) { Remove-Item -LiteralPath $clientFile -Force }
        $clientText=$null; $clientPassword=$null
    }
}
function Test-PythonDependencies {
    $probe = @'
import sys,importlib.metadata as metadata
missing=[]
for line in open(sys.argv[1],encoding="utf-8-sig"):
    line=line.strip()
    if not line or line.startswith("#"): continue
    name,sep,version=line.partition("==")
    if not sep or not name or not version or ";" in version:
        print("Unsupported locked requirement: "+line)
        sys.exit(4)
    try:
        if metadata.version(name)!=version: missing.append(name)
    except metadata.PackageNotFoundError: missing.append(name)
if missing:
    print("Dependencies to install: "+", ".join(missing))
    sys.exit(3)
'@
    $probe | & $appPython -B - (Join-Path $app 'requirements.txt') | ForEach-Object { Write-Host $_ }
    if ($LASTEXITCODE -notin @(0,3)) { throw 'Could not inspect installed Python dependencies.' }
    return ($LASTEXITCODE -eq 0)
}
function Get-PayloadFile([string]$RelativePath) {
    $file = Join-Path $DependencyRoot $RelativePath
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "Missing installation payload: $RelativePath. Extract the dependence directory next to this script to repair/install missing components."
    }
    return $file
}
function Initialize-Configuration {
    param([string]$InstallRoot, [int]$Port, [int]$MySQLPort,
          [Security.SecureString]$DatabasePassword, [Security.SecureString]$AdminPassword)
$app = Join-Path $InstallRoot 'atlasclaw'
$configDir = Join-Path $app 'config'
$configPath = Join-Path $configDir 'atlasclaw.json'
$myIni = Join-Path $configDir 'my.ini'
$serviceXml = Join-Path $InstallRoot 'service\AtlasClawService.xml'
$envPython = Join-Path $app 'env\Scripts\python.exe'
$mysqlHome = Join-Path $InstallRoot 'service\mysql-8.4.13.1-winx64'
foreach ($required in @((Join-Path $app 'app\atlasclaw\main.py'), $envPython, (Join-Path $mysqlHome 'bin\mysqld.exe'), (Join-Path $InstallRoot 'service\AtlasClawService.exe'))) {
    if (-not (Test-Path -LiteralPath $required -PathType Leaf)) { throw "Required file missing: $required" }
}
$existingConfig = Test-Path -LiteralPath $configPath -PathType Leaf
if ($existingConfig) {
    $saved = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($saved.database.type -ne 'mysql' -or $saved.database.mysql.host -ne '127.0.0.1' -or
        $saved.database.mysql.database -ne 'atlasclaw' -or $saved.database.mysql.user -ne 'atlasclaw' -or
        [int]$saved.database.mysql.port -ne $MySQLPort) { throw 'Existing database configuration does not match this installation.' }
} else {
    if (Test-Path -LiteralPath (Join-Path $app 'data\mysql\mysql.ibd')) { throw 'Database exists but application configuration is missing. Restore its original configuration before continuing.' }
    if ($null -eq $DatabasePassword -or $DatabasePassword.Length -eq 0) { throw 'Generated application database credentials are missing.' }
    if ($null -eq $AdminPassword -or $AdminPassword.Length -eq 0) { throw 'Admin password was not collected before installation. Run the installer again.' }
}
function Convert-Secret([Security.SecureString]$Value) {
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Value)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}
if (-not $existingConfig) {
    $dbPassword = Convert-Secret $DatabasePassword
    $adminPasswordPlain = Convert-Secret $AdminPassword
    if ([string]::IsNullOrWhiteSpace($dbPassword) -or [string]::IsNullOrWhiteSpace($adminPasswordPlain)) { throw 'Passwords must not be empty.' }
    if ($dbPassword -cnotmatch '\A[A-Za-z0-9_.~-]+\z') { throw 'The generated database password contains unsupported URL characters.' }
    if ([Text.Encoding]::UTF8.GetByteCount($adminPasswordPlain) -gt 72) { throw 'The admin password must fit within 72 UTF-8 bytes.' }
}
$utf8 = New-Object Text.UTF8Encoding($false)
function Write-NewConfig([string]$Path, [string]$Content) {
    $pending = $Path + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
    try {
        [IO.File]::WriteAllText($pending,$Content,$utf8)
        [IO.File]::Move($pending,$Path)
    } finally {
        if (Test-Path -LiteralPath $pending) { Remove-Item -LiteralPath $pending -Force }
    }
}
$serviceConfigurationChanged = $false
$workspace = Join-Path $app 'workspace'
$logs = Join-Path $app 'logs'
$data = Join-Path $app 'data'
$mysqlData = Join-Path $data 'mysql'
foreach ($directory in @($configDir,$workspace,$logs,$data,$mysqlData)) {
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
}
# Keep the generated credentials readable only by this installer, administrators and SYSTEM.
$currentSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
& icacls.exe $configDir /inheritance:r /grant:r ("${currentSid}:(OI)(CI)F" -replace '^','*') '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not secure the configuration directory.' }
if (-not $existingConfig) {
$config = [ordered]@{
    base_path = ''
    workspace = @{ path = $workspace.Replace('\','/') }
    database = @{
        type = 'mysql'
        mysql = @{ host='127.0.0.1'; port=$MySQLPort; database='atlasclaw'; user='atlasclaw'; password=$dbPassword; charset='utf8mb4'; tls=$false }
        pool_size = 5; max_overflow = 10; echo = $false
    }
    providers_root = (Join-Path $app 'extensions\providers').Replace('\','/')
    skills_root = (Join-Path $app 'extensions\skills').Replace('\','/')
    channels_root = (Join-Path $app 'extensions\channels').Replace('\','/')
    skills = @{ enabled_skills = @() }
    model = @{
        primary='configure-model'; fallbacks=@(); temperature=0.2
        tokens=@(@{id='configure-model'; provider='openai'; model='configure-model'; base_url='http://127.0.0.1:11434/v1'; api_key='REPLACE_WITH_MODEL_API_KEY'; api_type='openai'})
    }
    auth = @{ enabled=$true; provider='local'; local=@{enabled=$true; default_admin_username='admin'; default_admin_password=$adminPasswordPlain}; jwt=@{secret_key='${ATLASCLAW_JWT_SECRET}'} }
    service_providers = @{}
    webhook = @{ enabled=$false }
}
Write-NewConfig $configPath ($config | ConvertTo-Json -Depth 15)
} else {
    Write-Host 'Reusing application configuration, passwords and model settings.'
}
$myIniText = @"
[mysqld]
basedir="$($mysqlHome.Replace('\','/'))"
datadir="$($mysqlData.Replace('\','/'))"
port=$MySQLPort
bind-address=127.0.0.1
mysqlx=OFF
character-set-server=utf8mb4
collation-server=utf8mb4_unicode_ci
log-error="$((Join-Path $logs 'mysql.log').Replace('\','/'))"
[client]
port=$MySQLPort
default-character-set=utf8mb4
"@
if (-not (Test-Path -LiteralPath $myIni)) { Write-NewConfig $myIni $myIniText }
function Escape-Xml([string]$Value) { return [Security.SecurityElement]::Escape($Value) }
if ($existingConfig) { $providerSrc = [string]$saved.providers_root }
else { $providerSrc = [string]$config.providers_root }
$service = @"
<service>
  <id>AtlasClaw</id>
  <name>AtlasClaw</name>
  <description>AtlasClaw Python application service</description>
  <executable>$(Escape-Xml $envPython)</executable>
  <arguments>-m uvicorn app.atlasclaw.main:app --host 0.0.0.0 --port $Port --workers 1 --loop asyncio</arguments>
  <workingdirectory>$(Escape-Xml $app)</workingdirectory>
  <env name="ATLASCLAW_CONFIG" value="$(Escape-Xml $configPath)" />
  <env name="PYTHONPATH" value="$(Escape-Xml $providerSrc)" />
  <env name="PYTHONUTF8" value="1" />
  <env name="MYSQL_TLS" value="false" />
  <env name="ATLASCLAW_SOFFICE_TIMEOUT_SECONDS" value="300" />
  <startmode>Automatic</startmode>
  <depend>AtlasClawMySQL</depend>
  <onfailure action="restart" delay="15 sec" />
  <stoptimeout>30 sec</stoptimeout>
  <logpath>$(Escape-Xml $logs)</logpath>
  <log mode="roll-by-size">
    <sizeThreshold>10240</sizeThreshold>
    <keepFiles>5</keepFiles>
  </log>
</service>
"@
if (-not (Test-Path -LiteralPath $serviceXml)) {
    Write-NewConfig $serviceXml $service
    $serviceConfigurationChanged = $true
}
$dbPassword = $null
$adminPasswordPlain = $null
Write-Host "Configuration prepared in $InstallRoot"
Write-Host 'Configuration ready; the installer will continue with MySQL and service checks.'
Write-Output $serviceConfigurationChanged

}
function Assert-InstallTarget([string]$SourceRoot, [string]$Root, [int]$AppPort, [int]$DbPort) {
    if ($SourceRoot.StartsWith('\\') -or $Root.StartsWith('\\')) { throw 'Use a local drive, not a network share.' }
    $payloadPath = $SourceRoot.TrimEnd('\')
    if ($Root.TrimEnd('\') -ieq $payloadPath -or $Root.StartsWith($payloadPath+'\',[StringComparison]::OrdinalIgnoreCase)) {
        throw 'The installation directory must be outside dependence; that directory is disposable after installation.'
    }
    if (-not (Test-Path -LiteralPath ([IO.Path]::GetPathRoot($Root)) -PathType Container)) { throw 'The installation drive does not exist.' }
    if ($AppPort -eq $DbPort) { throw 'AtlasClaw and MySQL must use different ports.' }
    if ($HasDependency) {
        foreach ($name in @('atlasclaw\app\atlasclaw\main.py','atlasclaw\app\atlasclaw\db\reencrypt_secrets.py','atlasclaw\alembic.ini','atlasclaw\requirements.txt','prerequisites\VC_redist.x64.exe','prerequisites\python-3.14.10-amd64.exe','prerequisites\mysql-8.4.13.1-winx64.zip','service\AtlasClawService.exe')) {
            if (-not (Test-Path -LiteralPath (Join-Path $SourceRoot $name) -PathType Leaf)) { throw "Missing dependence file: $name. Extract the complete audit-report-bundle.zip first." }
        }
        if (-not (Test-Path -LiteralPath (Join-Path $SourceRoot 'atlasclaw\vendor') -PathType Container)) { throw 'Missing offline Python dependencies.' }
        foreach ($name in @('atlasclaw\config','atlasclaw\data','atlasclaw\env','atlasclaw\runtime','atlasclaw\logs','atlasclaw\workspace','service\AtlasClawService.xml','service\python','service\mysql-8.4.13.1-winx64')) {
            if (Test-Path -LiteralPath (Join-Path $SourceRoot $name)) { throw "dependence contains existing installation data: $name. Use a fresh extraction." }
        }
    } else {
        foreach ($name in @('atlasclaw\app\atlasclaw\main.py','atlasclaw\alembic.ini','atlasclaw\requirements.txt','service\python\python.exe','atlasclaw\env\Scripts\python.exe','service\mysql-8.4.13.1-winx64\bin\mysqld.exe','service\mysql-8.4.13.1-winx64\bin\mysql.exe','atlasclaw\config\atlasclaw.json','atlasclaw\config\my.ini','atlasclaw\data\mysql\mysql.ibd','service\AtlasClawService.exe','service\AtlasClawService.xml')) {
            if (-not (Test-Path -LiteralPath (Join-Path $Root $name) -PathType Leaf)) {
                throw "Installed component is missing: $name. Restore dependence next to this script before continuing."
            }
        }
    }
    if (Test-Path -LiteralPath $Root) {
        if (-not (Test-Path -LiteralPath $Root -PathType Container)) { throw "Installation path is not a directory: $Root" }
        foreach ($entry in Get-ChildItem -LiteralPath $Root -Force) {
            if ($entry.PSIsContainer -and $entry.Name -in @('atlasclaw','service')) { continue }
            if ($Root.TrimEnd('\') -ieq $PackageRoot.TrimEnd('\') -and
                (($entry.PSIsContainer -and $entry.Name -eq 'dependence') -or
                 ($entry.PSIsContainer -and $entry.Name -eq 'upgrade-payload') -or
                 (-not $entry.PSIsContainer -and (
                     $entry.Name -in @([IO.Path]::GetFileName($scriptFile),'Upgrade-AtlasClaw.ps1','Office-Prerequisite.ps1','README.md','audit-report-bundle.zip','atlasclaw.zip') -or
                     $entry.Name -like 'audit-report-bundle*.zip'
                 )))) { continue }
            throw "Unrecognized target entry: $($entry.FullName). Use the original directory for this layout, or an empty directory for a new installation."
        }
        $existingRequirements = Join-Path $Root 'atlasclaw\requirements.txt'
        if ($HasDependency -and (Test-Path -LiteralPath $existingRequirements) -and
            (Get-FileHash -LiteralPath $existingRequirements).Hash -ne (Get-FileHash -LiteralPath (Join-Path $SourceRoot 'atlasclaw\requirements.txt')).Hash) {
            throw 'This is a different application package. This installer resumes installations; it does not perform upgrades.'
        }
    }
    $appService = Get-OwnedService 'AtlasClaw' (Join-Path $Root 'service\AtlasClawService.exe')
    $dbService = Get-OwnedService 'AtlasClawMySQL' (Join-Path $Root 'service\mysql-8.4.13.1-winx64\bin\mysqld.exe') (Join-Path $Root 'atlasclaw\config\my.ini')
    Assert-PortOwner $AppPort $appService
    Assert-PortOwner $DbPort $dbService
}

# 1. 检查环境，输入两次密码；应用数据库密码自动生成。
if (-not [Environment]::Is64BitProcess) { throw 'Open Windows PowerShell without (x86), as Administrator, then run this script again.' }
# Windows PowerShell 5.1 may leave $PSScriptRoot empty in parameter defaults.
# Resolve the script location here, after parameter binding, independently of CWD.
$scriptFile = $PSCommandPath
if ([string]::IsNullOrWhiteSpace($scriptFile)) { $scriptFile = $MyInvocation.MyCommand.Path }
if ([string]::IsNullOrWhiteSpace($scriptFile)) { throw 'Run the saved Install-AtlasClaw.ps1 file.' }
$PackageRoot = [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($scriptFile))
. (Join-Path $PackageRoot 'Office-Prerequisite.ps1')
$DependencyRoot = Join-Path $PackageRoot 'dependence'
$HasDependency = Test-Path -LiteralPath $DependencyRoot -PathType Container
if ([string]::IsNullOrWhiteSpace($InstallRoot)) { $InstallRoot = $PackageRoot }
elseif (-not [IO.Path]::IsPathRooted($InstallRoot)) { $InstallRoot = Join-Path $PackageRoot $InstallRoot }
$InstallRoot = [IO.Path]::GetFullPath($InstallRoot)
$app = Join-Path $InstallRoot 'atlasclaw'
$serviceRoot = Join-Path $InstallRoot 'service'
$python = Join-Path $serviceRoot 'python\python.exe'
$appPython = Join-Path $app 'env\Scripts\python.exe'
$mysqlHome = Join-Path $serviceRoot 'mysql-8.4.13.1-winx64'
$mysqld = Join-Path $mysqlHome 'bin\mysqld.exe'
$mysql = Join-Path $mysqlHome 'bin\mysql.exe'
$myIni = Join-Path $app 'config\my.ini'
$service = Join-Path $InstallRoot 'service\AtlasClawService.exe'
$configPath = Join-Path $app 'config\atlasclaw.json'
$serviceXml = Join-Path $InstallRoot 'service\AtlasClawService.xml'
$mysqlData = Join-Path $app 'data\mysql'
if (Test-Path -LiteralPath $configPath) {
    $saved = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($saved.database.type -ne 'mysql' -or $saved.database.mysql.host -ne '127.0.0.1' -or $saved.database.mysql.database -ne 'atlasclaw' -or $saved.database.mysql.user -ne 'atlasclaw') { throw 'Existing configuration is not for this local AtlasClaw MySQL installation.' }
    if ([string]::IsNullOrWhiteSpace($saved.database.mysql.password)) { throw 'Existing database credentials are missing.' }
    if ($PSBoundParameters.ContainsKey('MySQLPort') -and $MySQLPort -ne [int]$saved.database.mysql.port) { throw 'MySQLPort differs from the existing configuration. Omit it to reuse the existing port.' }
    $MySQLPort = [int]$saved.database.mysql.port
    if ($saved.workspace.path.Replace('/','\').TrimEnd('\') -ine (Join-Path $app 'workspace')) { throw 'Configuration belongs to a different installation directory. Installed directories cannot be moved.' }
} elseif ((Test-Path -LiteralPath $mysqlData) -and (Get-ChildItem -LiteralPath $mysqlData -Force | Select-Object -First 1)) {
    throw 'Existing database has no application configuration. Restore its original config; do not reinitialize MySQL.'
}
if (Test-Path -LiteralPath $serviceXml) {
    [xml]$savedService = Get-Content -LiteralPath $serviceXml -Raw -Encoding UTF8
    if ($savedService.service.executable -ine $appPython -or $savedService.service.workingdirectory -ine $app) { throw 'Service configuration belongs to a different installation directory.' }
    if ($savedService.service.arguments -notmatch '(?:^|\s)--port\s+(\d+)(?:\s|$)') { throw 'Cannot determine the existing AtlasClaw port.' }
    $savedPort = [int]$Matches[1]
    if ($PSBoundParameters.ContainsKey('Port') -and $Port -ne $savedPort) { throw 'Port differs from the existing service configuration. Omit it to reuse the existing port.' }
    $Port = $savedPort
}
if ($Port -lt 1 -or $Port -gt 65535 -or $MySQLPort -lt 1024 -or $MySQLPort -gt 65535) { throw 'Invalid port in existing configuration.' }
if (Test-Path -LiteralPath $myIni) {
    $iniText = [IO.File]::ReadAllText($myIni)
    foreach ($expected in @(('basedir="'+$mysqlHome.Replace('\','/')+'"'),('datadir="'+$mysqlData.Replace('\','/')+'"'),"port=$MySQLPort")) {
        if ($iniText -notmatch ('(?m)^'+[regex]::Escape($expected)+'\s*$')) { throw "Existing MySQL configuration does not match the target directory/port." }
    }
}
Assert-InstallTarget $DependencyRoot $InstallRoot $Port $MySQLPort
if ($HasDependency) { Assert-BundleOcrModels (Join-Path $DependencyRoot 'atlasclaw\extensions\providers\audit-report') }
else { Assert-BundleOcrModels (Join-Path $InstallRoot 'atlasclaw\extensions\providers\audit-report') }
if ($HasDependency -or -not (Get-BundleOfficeExecutable $InstallRoot)) { Assert-BundleOfficePayload (Join-Path $DependencyRoot 'prerequisites') }
Write-Host "Package directory: $PackageRoot"
Write-Host "Installation directory: $InstallRoot"
Write-Host "AtlasClaw port: $Port; MySQL port: $MySQLPort"
if ($CheckOnly) { Write-Output 'CHECK_OK (no installation performed)'; return }
$env:PYTHONUTF8 = '1'
$env:MYSQL_TLS = 'false'
$credentials = Get-InstallCredentials -AdminValue $AdminPassword -RootValue $MySQLRootPassword
$AdminPassword = $credentials.AdminPassword
$MySQLRootPassword = $credentials.MySQLRootPassword
$credentials = $null

# 2. 复用已有运行环境；缺失时才安装。
Write-Host '[1/6] Checking VC++ runtime and Python...'
# Enable long paths before starting Python or creating nested audit artifacts.
$fileSystemKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem'
$longPathsChanged = (Get-ItemProperty -LiteralPath $fileSystemKey -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled -ne 1
New-ItemProperty -LiteralPath $fileSystemKey -Name LongPathsEnabled -PropertyType DWord -Value 1 -Force | Out-Null
if ((Get-ItemPropertyValue -LiteralPath $fileSystemKey -Name LongPathsEnabled) -ne 1) { throw 'Windows long-path support could not be enabled.' }
Write-Host 'Windows long-path support enabled.'
$vc = Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64' -ErrorAction SilentlyContinue
if (-not $vc -or $vc.Installed -ne 1) {
    $p = Start-Process -FilePath (Get-PayloadFile 'prerequisites\VC_redist.x64.exe') -ArgumentList '/install /quiet /norestart' -WindowStyle Hidden -Wait -PassThru
    if ($p.ExitCode -eq 3010) { throw 'VC++ runtime requires a reboot. Reboot Windows, then run this script again.' }
    if ($p.ExitCode -notin @(0,1638)) { throw "VC++ runtime installation failed: $($p.ExitCode)" }
}
Ensure-BundleOffice (Join-Path $DependencyRoot 'prerequisites') $InstallRoot
[IO.Directory]::CreateDirectory($serviceRoot) | Out-Null
if (-not (Test-Path -LiteralPath $python)) {
    $pythonArgs = '/quiet /norestart InstallAllUsers=0 PrependPath=0 Include_launcher=0 Include_test=0 Include_pip=1 TargetDir="{0}\python"' -f $serviceRoot
    $p = Start-Process -FilePath (Get-PayloadFile 'prerequisites\python-3.14.10-amd64.exe') -ArgumentList $pythonArgs -WindowStyle Hidden -Wait -PassThru
    if ($p.ExitCode -eq 3010) { throw 'Python requires a reboot. Reboot Windows, then run this script again.' }
    if ($p.ExitCode -ne 0) { throw "Python installation failed: $($p.ExitCode)" }
}
Invoke-Checked $python @('-B','-c',"import sys,struct; assert sys.version_info[:3] == (3,14,10) and struct.calcsize('P') == 8")
if ($HasDependency) {
    Copy-MissingPayload (Join-Path $DependencyRoot 'atlasclaw') $app @('vendor')
    Copy-MissingPayload (Join-Path $DependencyRoot 'service') (Join-Path $InstallRoot 'service')
}
Assert-BundleOcrModels (Join-Path $app 'extensions\providers\audit-report')

# 3. pip 会跳过版本匹配的已安装依赖；首次安装不预编译上万个 pyc 文件。
Write-Host '[2/6] Checking/installing offline Python dependencies...'
if (-not (Test-Path -LiteralPath $appPython)) { Invoke-Checked $python @('-m','venv',(Join-Path $app 'env')) }
$oldPreference = $ErrorActionPreference
try {
    $ErrorActionPreference = 'Continue'
    & $appPython -B -m pip --version 2>$null | Out-Null
    $pipMissing = $LASTEXITCODE -ne 0
} finally { $ErrorActionPreference = $oldPreference }
if ($pipMissing) { Invoke-Checked $appPython @('-m','ensurepip','--upgrade','--default-pip') }
if ($HasDependency) {
    $wheels = Join-Path $DependencyRoot 'atlasclaw\vendor'
    if (-not (Test-Path -LiteralPath $wheels -PathType Container)) { throw 'Python dependencies need repair. Restore dependence next to this script, then rerun.' }
    Invoke-Checked $appPython @('-m','pip','install','--quiet','--no-index','--no-cache-dir','--disable-pip-version-check','--no-compile','--only-binary=:all:','--find-links',$wheels,'-r',(Join-Path $app 'requirements.in'),'-r',(Join-Path $app 'requirements.txt'))
} elseif (-not (Test-PythonDependencies)) { throw 'Python dependencies need repair. Restore the dependence directory and rerun.' }
else { Write-Host 'Reusing the installed Python dependencies; no offline wheelhouse is available.' }
Invoke-Checked $appPython @('-m','pip','check')
if (-not (Get-Service AtlasClawMySQL -ErrorAction SilentlyContinue) -and $HasDependency) {
    # Before service registration, repeat extraction to finish any interrupted archive extraction.
    Expand-Archive -LiteralPath (Get-PayloadFile 'prerequisites\mysql-8.4.13.1-winx64.zip') -DestinationPath $serviceRoot -Force
} elseif (-not (Test-Path -LiteralPath $mysqld) -or -not (Test-Path -LiteralPath $mysql)) {
    throw 'MySQL binaries are missing for an existing service. Restore the binaries before continuing.'
}
Invoke-Checked $mysqld @('--version')

# 4. 配置仅生成一次，数据库仅在数据目录为空时初始化。
Write-Host '[3/6] Checking configuration and MySQL...'
$dbSecret = $null
if (-not (Test-Path -LiteralPath $configPath)) {
    $bytes = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    $dbSecret = ConvertTo-SecureString ([BitConverter]::ToString($bytes).Replace('-','')) -AsPlainText -Force
}
$serviceConfigurationChanged = Initialize-Configuration -InstallRoot $InstallRoot -Port $Port -MySQLPort $MySQLPort -DatabasePassword $dbSecret -AdminPassword $AdminPassword
if (-not (Test-Path -LiteralPath (Join-Path $mysqlData 'mysql.ibd'))) {
    if (Get-ChildItem -LiteralPath $mysqlData -Force | Select-Object -First 1) { throw 'MySQL initialization was interrupted and its data directory is not empty. Data was retained; inspect it before recovery. The installer will not initialize over existing files.' }
    Write-Host 'Initializing MySQL for the first time; this may take a few minutes...'
    Invoke-Checked $mysqld @("--defaults-file=$myIni",'--initialize')
} else {
    Write-Host 'Reusing the existing MySQL data directory.'
}
if (-not (Get-Service AtlasClawMySQL -ErrorAction SilentlyContinue)) {
    Invoke-Checked $mysqld @('--install','AtlasClawMySQL',"--defaults-file=$myIni")
}
Set-Service -Name AtlasClawMySQL -StartupType Automatic
if ((Get-Service AtlasClawMySQL).Status -ne 'Running') { Start-Service -Name AtlasClawMySQL }
(Get-Service AtlasClawMySQL).WaitForStatus('Running',[TimeSpan]::FromSeconds(60))
# Service state can become Running before its TCP listener is ready.
$ready = $false
for ($i=0; $i -lt 60; $i++) {
    if (Get-NetTCPConnection -State Listen -LocalPort $MySQLPort -ErrorAction SilentlyContinue) { $ready=$true; break }
    Start-Sleep -Seconds 1
}
if (-not $ready) { throw 'MySQL did not open its TCP port; inspect atlasclaw\logs\mysql.log.' }
if (Test-AppDatabase) {
    Write-Host 'Database and application account are ready; reusing existing credentials.'
} else {
    if ($null -eq $MySQLRootPassword -or $MySQLRootPassword.Length -eq 0) { throw 'Database login became unavailable after preflight. Run the installer again to enter credentials before installation.' }
    $rootPlain = Convert-Secret $MySQLRootPassword
    if ([string]::IsNullOrWhiteSpace($rootPlain) -or $rootPlain -match '[\x00-\x1f\x7f]') { throw 'MySQL root password must not be empty or contain control characters.' }
    try {
        if (-not (Invoke-RootSql $rootPlain 'SELECT 1;' -Probe)) {
            $match = Select-String -LiteralPath (Join-Path $app 'logs\mysql.log') -Pattern 'A temporary password is generated for root@localhost: (.+)$' | Select-Object -Last 1
            if (-not $match) { throw 'Root login failed. Enter the existing MySQL root password when rerunning; credentials/data have not been reset.' }
            $temporaryPassword = $match.Matches[0].Groups[1].Value
            Invoke-RootSql $temporaryPassword ("ALTER USER 'root'@'localhost' IDENTIFIED BY " + (Quote-Sql $rootPlain) + ';')
        }
        $dbPlain = (Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json).database.mysql.password
        $sql = @"
CREATE DATABASE IF NOT EXISTS atlasclaw CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS 'atlasclaw'@'localhost' IDENTIFIED BY $(Quote-Sql $dbPlain);
GRANT ALL PRIVILEGES ON atlasclaw.* TO 'atlasclaw'@'localhost';
"@
        Invoke-RootSql $rootPlain $sql
    } finally {
        $sql=$null; $rootPlain=$null; $dbPlain=$null; $temporaryPassword=$null
    }
    if (-not (Test-AppDatabase)) { throw 'Application database login failed. Existing user passwords were not overwritten; restore the matching application configuration.' }
}

# Merge Provider settings without replacing operator configuration.
$bundleHelper = Join-Path $app 'scripts\configure_bundle.py'
if (-not (Test-Path -LiteralPath $bundleHelper -PathType Leaf)) { throw 'Missing audit-report bundle configurator.' }
$mergeOutput = & $appPython -B $bundleHelper --config $configPath --app-root $app
if ($LASTEXITCODE -ne 0) { throw 'Audit-report bundle configuration failed.' }
$mergeResult = $mergeOutput | ConvertFrom-Json
$bundleConfigChanged = [bool]$mergeResult.changed
# 5. Apply migrations, then register AtlasClaw as a Windows service.
Write-Host '[4/6] Applying database migrations...'
$env:ATLASCLAW_CONFIG = Join-Path $app 'config\atlasclaw.json'
$env:PYTHONPATH = [string]$mergeResult.providers_root
Push-Location -LiteralPath $app
try {
    Invoke-Checked $appPython @('-m','alembic','-c',(Join-Path $app 'alembic.ini'),'upgrade','head')
    Invoke-Checked $appPython @('-B','-m','app.atlasclaw.db.reencrypt_secrets','--config',$configPath,'--apply')
    Invoke-Checked $appPython @('-B','-m','app.atlasclaw.db.reencrypt_secrets','--config',$configPath,'--check')
}
finally { Pop-Location }
Invoke-Checked $appPython @((Join-Path $app 'scripts\provider_db_init.py'),'--config',$configPath,'--provider','audit-report')
Invoke-Checked $appPython @((Join-Path $app 'scripts\verify_bundle_database.py'),'--config',$configPath,'--provider','audit-report')
Write-Host '[5/6] Installing and starting AtlasClaw service...'
if (-not (Get-Service AtlasClaw -ErrorAction SilentlyContinue)) { Invoke-Checked $service @('install') }
Set-Service -Name AtlasClaw -StartupType Automatic
if ((Get-Service AtlasClaw).Status -ne 'Running') { Start-Service -Name AtlasClaw }
else {
    $runningHealthy = $false
    try { $runningHealthy = (Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 5).status -eq 'healthy' } catch { }
    if ($serviceConfigurationChanged -or $bundleConfigChanged -or $longPathsChanged -or -not $runningHealthy) {
        Write-Host 'Reloading AtlasClaw after configuration repair or a failed health check...'
        Restart-Service -Name AtlasClaw
    }
}

# 6. 只有健康检查通过才报告成功。
Write-Host '[6/6] Waiting for AtlasClaw health check...'
$healthy = $false
for ($attempt=0; $attempt -lt 90; $attempt++) {
    try {
        $response = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 2
        if ($response.status -eq 'healthy' -and (Get-Service -Name AtlasClaw).Status -eq 'Running' -and (Get-Service -Name AtlasClawMySQL).Status -eq 'Running') { $healthy=$true; break }
    } catch { }
    if ($attempt % 10 -eq 0) { Write-Host "Waiting for http://127.0.0.1:$Port/api/health ..." }
    Start-Sleep -Seconds 1
}
if (-not $healthy) { throw "AtlasClaw health check failed. Inspect $app\logs. Existing services/data have been retained." }
Get-Service -Name AtlasClawMySQL,AtlasClaw | Format-Table Name,Status,StartType
Write-Host "Installed successfully: http://localhost:$Port"
Write-Host 'Login: admin / the admin password you entered.'
Write-Host 'Next: configure your model and Provider credentials in the web interface.'
Write-Host 'Installation complete. The dependence directory is now optional and can be deleted; keep atlasclaw and service.'


