#requires -Version 5.1
# Shared by the offline bundle builder, installer and upgrader.
$script:OfficeMsiName = 'LibreOffice_26.8.3_Win_x86-64.msi'
$script:OfficeMsiSha256 = '0e6918c273eabbdbbd800ee0dacbbf130a14c13c2e4cec861b06dd59e015bf94'
$script:OcrModelChecksums = [ordered]@{
    'ch_PP-OCRv4_det_infer.onnx' = @('d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9')
    'ch_PP-OCRv4_rec_infer.onnx' = @('48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b')
    'ppocr_keys_v1.txt'          = @(
        '28b2362ad4ab2dc38769aa72feb535e3a9ddb3fd2a7585a05920e6393b1dc7f7',
        'd917d7489d2c20d2e4cee8c17068f8ac54f6ee406a04bf5ac3b1ff5dc38e1e52'
    )
}

function Assert-BundleOcrModels([string]$ProviderPackageDir) {
    $modelsDir = Join-Path $ProviderPackageDir 'skills\document-desensitize\models'
    if (-not (Test-Path -LiteralPath $modelsDir -PathType Container)) {
        throw "Missing offline OCR desensitization models directory: $modelsDir"
    }
    foreach ($entry in $script:OcrModelChecksums.GetEnumerator()) {
        $modelPath = Join-Path $modelsDir $entry.Key
        if (-not (Test-Path -LiteralPath $modelPath -PathType Leaf)) {
            throw "Missing offline OCR desensitization model file: $modelPath"
        }
        $actualHash = (Get-FileHash -LiteralPath $modelPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($entry.Value -notcontains $actualHash) {
            throw "Offline OCR model checksum mismatch: $modelPath ($actualHash)"
        }
    }
}

function Get-BundleOfficeExecutable([string]$InstallRootHint = '') {
    $candidates = New-Object System.Collections.Generic.List[string]
    if (-not [string]::IsNullOrWhiteSpace($env:ATLASCLAW_SOFFICE_PATH)) {
        $candidates.Add($env:ATLASCLAW_SOFFICE_PATH.Trim().Trim('"'))
    }
    if (-not [string]::IsNullOrWhiteSpace($InstallRootHint)) {
        $candidates.Add((Join-Path $InstallRootHint 'service\LibreOffice\program\soffice.exe'))
    }
    foreach ($regPath in @(
        'HKLM:\SOFTWARE\LibreOffice\UNO\InstallPath',
        'HKLM:\SOFTWARE\WOW6432Node\LibreOffice\UNO\InstallPath',
        'HKCU:\SOFTWARE\LibreOffice\UNO\InstallPath'
    )) {
        try {
            $regItem = Get-Item -LiteralPath $regPath -ErrorAction SilentlyContinue
            if ($regItem) {
                $defaultVal = [string]$regItem.GetValue('')
                if (-not [string]::IsNullOrWhiteSpace($defaultVal)) {
                    $candidates.Add((Join-Path ($defaultVal.Trim().Trim('"')) 'soffice.exe'))
                }
            }
        } catch { }
    }
    foreach ($appReg in @(
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\soffice.exe',
        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\soffice.exe'
    )) {
        try {
            $regItem = Get-Item -LiteralPath $appReg -ErrorAction SilentlyContinue
            if ($regItem) {
                $defaultVal = [string]$regItem.GetValue('')
                if (-not [string]::IsNullOrWhiteSpace($defaultVal)) {
                    $candidates.Add($defaultVal.Trim().Trim('"'))
                }
            }
        } catch { }
    }
    foreach ($progBase in @($env:ProgramW6432, $env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if (-not [string]::IsNullOrWhiteSpace($progBase)) {
            $candidates.Add((Join-Path $progBase 'LibreOffice\program\soffice.exe'))
        }
    }
    foreach ($candidate in $candidates) {
        if (-not [string]::IsNullOrWhiteSpace($candidate) -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return $candidate
        }
    }
    foreach ($name in @('soffice.exe', 'libreoffice.exe')) {
        $command = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue
        if ($command) { return $command.Source }
    }
    return $null
}

function Assert-BundleOfficePayload([string]$Prerequisites) {
    $msi = Join-Path $Prerequisites $script:OfficeMsiName
    if (-not (Test-Path -LiteralPath $msi -PathType Leaf)) {
        throw "Missing offline Word/PDF conversion component: $msi. Extract the complete audit-report bundle."
    }
    if ((Get-FileHash -LiteralPath $msi -Algorithm SHA256).Hash -ine $script:OfficeMsiSha256) {
        throw "LibreOffice installer checksum mismatch: $msi"
    }
}

function Ensure-BundleOffice([string]$Prerequisites, [string]$InstallRootHint = '') {
    $office = Get-BundleOfficeExecutable $InstallRootHint
    if (-not $office) {
        Assert-BundleOfficePayload $Prerequisites
        $msi = Join-Path $Prerequisites $script:OfficeMsiName
        $log = Join-Path $env:TEMP ('atlasclaw-libreoffice-{0}.log' -f [Guid]::NewGuid().ToString('N'))
        $installLocArg = ''
        if (-not [string]::IsNullOrWhiteSpace($InstallRootHint)) {
            $targetOfficeDir = (Join-Path ([IO.Path]::GetFullPath($InstallRootHint)) 'service\LibreOffice').TrimEnd('\') + '\'
            $installLocArg = ' INSTALLLOCATION="{0}"' -f $targetOfficeDir
        }
        $arguments = ('/i "{0}" /qn /norestart /L*v "{1}" ALLUSERS=1 CREATEDESKTOPLINK=0 REGISTER_NO_MSO_TYPES=1 REGISTER_ALL_MSO_TYPES=0 ISCHECKFORPRODUCTUPDATES=0' -f $msi,$log) + $installLocArg
        $process = Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\msiexec.exe') -ArgumentList $arguments -WindowStyle Hidden -Wait -PassThru
        if ($process.ExitCode -eq 3010) { throw "LibreOffice requires a reboot. Reboot Windows and rerun the installer/upgrade. Log: $log" }
        if ($process.ExitCode -ne 0) { throw "LibreOffice installation failed ($($process.ExitCode)). Log: $log" }
        $office = Get-BundleOfficeExecutable $InstallRootHint
        if (-not $office) { throw 'LibreOffice installation completed but soffice.exe was not found.' }
    }
    # The GUI launcher can display a version dialog even with --headless.
    # Use the Windows console launcher so unattended setup cannot wait on a UI.
    $console = [IO.Path]::ChangeExtension($office, '.com')
    if (-not (Test-Path -LiteralPath $console -PathType Leaf)) {
        throw "LibreOffice console launcher is missing: $console"
    }
    $version = & $console --headless --version | Out-String
    if ($LASTEXITCODE -ne 0 -or $version -notmatch 'LibreOffice') {
        throw 'LibreOffice cannot start. Repair the document conversion component before continuing.'
    }
    Write-Host ('Document conversion ready: ' + $version.Trim())
}
