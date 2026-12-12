# Check the Authenticode signatures of a Windows installer and of every .exe and .dll
# packed in it.
#
#     pwsh desktop/packaging/verify_windows.ps1 <installer> [-Require]
#
# 7-Zip unpacks the NSIS installer. Each file's signature is read as Windows reads
# it; a signature counts only when Windows finds it valid and it carries a
# timestamp, since the signing certificate lasts three days and only the timestamp
# keeps the signature good after that. Without -Require the script only reports, as
# an unsigned build's run does; with it, it fails when the installer or any file in
# it does not count. The report goes to the job summary on a runner.
param(
    [Parameter(Mandatory)] [string] $Installer,
    [switch] $Require
)
$ErrorActionPreference = 'Stop'

$unpacked = Join-Path ([IO.Path]::GetTempPath()) "hertzforge-installer-$PID"
& 7z x -y "-o$unpacked" $Installer | Out-Null
if ($LASTEXITCODE -ne 0) { throw "7-Zip could not unpack $Installer" }

$files = @(Get-Item $Installer) +
    @(Get-ChildItem $unpacked -Recurse -File -Include *.exe, *.dll | Sort-Object FullName)
# A check that found nothing to judge must not pass: the app and its control service
# are always in the installer.
$bad = @()
foreach ($expected in 'hertzforge.exe', 'sds-control.exe') {
    if (-not ($files | Where-Object { $_.Name -eq $expected })) { $bad += "$expected (not in the installer)" }
}
$signers = @{}
foreach ($file in $files) {
    $signature = Get-AuthenticodeSignature -LiteralPath $file.FullName
    $timestamped = $null -ne $signature.TimeStamperCertificate
    if ($signature.Status -eq 'Valid' -and $timestamped) {
        $subject = $signature.SignerCertificate.Subject
        $signers[$subject] = 1 + $signers[$subject]
    } else {
        $why = if ($signature.Status -ne 'Valid') { $signature.Status } else { 'no timestamp' }
        $name = $file.FullName.Replace($unpacked, '')
        $bad += "$name ($why)"
    }
}

$report = @("## Windows signatures", "", "$($files.Count) files: the installer and the .exe and .dll files in it.", "")
foreach ($subject in $signers.Keys | Sort-Object) {
    $report += "- $($signers[$subject]) signed and timestamped by $subject"
}
$report += "- $($bad.Count) not signed, not valid or not timestamped"
if ($bad.Count -gt 0) { $report += ''; $report += $bad | ForEach-Object { "    $_" } }
$report | Write-Output
if ($env:GITHUB_STEP_SUMMARY) { $report | Add-Content -Path $env:GITHUB_STEP_SUMMARY }
Remove-Item -Recurse -Force $unpacked

if ($Require -and $bad.Count -gt 0) {
    Write-Error "$($bad.Count) of $($files.Count) files are not signed with a timestamp"
    exit 1
}
