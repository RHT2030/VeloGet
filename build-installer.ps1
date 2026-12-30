$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$Version = '2.0.4'
$project = (Resolve-Path -LiteralPath $PSScriptRoot).ProviderPath
$build = Join-Path $project 'build'
$release = Join-Path $project 'release'
$payload = Join-Path $build 'installer-payload/VeloGet'
$toolsDir = Join-Path $build 'installer-tools'
$wix = Join-Path $toolsDir 'wix.exe'

if (!(Test-Path -LiteralPath (Join-Path $payload 'VeloGet.exe'))) {
    throw 'Build the desktop bundle first with .\build.ps1.'
}

$dotnetCmd = Get-Command dotnet -ErrorAction Stop
$env:DOTNET_ROOT = Split-Path $dotnetCmd.Source
$env:DOTNET_ROLL_FORWARD = 'Major'

New-Item -ItemType Directory -Path $toolsDir -Force | Out-Null
if (!(Test-Path -LiteralPath $wix)) {
    dotnet tool install wix --version 5.0.2 --tool-path $toolsDir
    if ($LASTEXITCODE) { throw "Failed to install WiX 5.0.2 (exit code $LASTEXITCODE)." }
}

$msiPath = Join-Path $release "VeloGet-Setup-$Version-x64.msi"
New-Item -ItemType Directory -Path $release -Force | Out-Null

Push-Location -LiteralPath $build
try {
    $installedExt = & $wix extension list 2>&1 | Out-String
    if ($installedExt -notmatch 'WixToolset\.UI\.wixext') {
        & $wix extension add WixToolset.UI.wixext/5.0.2
        if ($LASTEXITCODE) { throw "Failed to add WixToolset.UI.wixext (exit code $LASTEXITCODE)." }
    }
    if ($installedExt -notmatch 'WixToolset\.Util\.wixext') {
        & $wix extension add WixToolset.Util.wixext/5.0.2
        if ($LASTEXITCODE) { throw "Failed to add WixToolset.Util.wixext (exit code $LASTEXITCODE)." }
    }

    if (Test-Path -LiteralPath $msiPath) { Remove-Item -LiteralPath $msiPath -Force }
    & $wix build (Join-Path $project 'installer.wxs') `
        -arch x64 `
        -ext WixToolset.UI.wixext `
        -ext WixToolset.Util.wixext `
        -d "Payload=$payload" `
        -intermediateFolder (Join-Path $build 'msi') `
        -pdbtype none `
        -out $msiPath
    if ($LASTEXITCODE) { throw "WiX exited with code $LASTEXITCODE" }
} finally {
    Pop-Location
}

Get-FileHash -LiteralPath $msiPath -Algorithm SHA256 | Format-List
