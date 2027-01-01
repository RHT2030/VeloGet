$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$WaylineRoot = (Resolve-Path -LiteralPath $PSScriptRoot).ProviderPath
$WaylineBuild = Join-Path $WaylineRoot 'build'
$WaylineRelease = Join-Path $WaylineBuild 'installer-payload'
foreach ($WaylineDirectory in @($WaylineBuild, $WaylineRelease, (Join-Path $WaylineRelease 'VeloGet'))) {
    if (Test-Path -LiteralPath $WaylineDirectory) {
        $WaylineItem = Get-Item -LiteralPath $WaylineDirectory -Force
        if ($WaylineItem.FullName -ne $WaylineDirectory -or ($WaylineItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Unexpected build destination: $WaylineDirectory"
        }
    }
}

New-Item -ItemType Directory -Path $WaylineBuild, $WaylineRelease -Force | Out-Null
$env:PYINSTALLER_CONFIG_DIR = Join-Path $WaylineBuild 'cache'
$WaylineIcon = Join-Path $WaylineRoot 'assets/veloget.ico'
$WaylineArtwork = Join-Path $WaylineRoot 'assets/veloget.png'
$WaylineControls = Join-Path $WaylineRoot 'assets/controls'
$WaylineVersion = Join-Path $WaylineRoot 'windows-version.txt'
$WaylineExtensionSource = Join-Path $WaylineRoot 'browser-extension'
$WaylineManifests = [ordered]@{ Chromium = 'manifest.json'; Firefox = 'manifest.firefox.json' }
foreach ($WaylineManifestName in $WaylineManifests.Values) {
    if (!(Test-Path -LiteralPath (Join-Path $WaylineExtensionSource $WaylineManifestName) -PathType Leaf)) {
        throw "The browser extension manifest is missing: $WaylineManifestName"
    }
}
Push-Location -LiteralPath $WaylineRoot
try {
    python -m PyInstaller --noconfirm --windowed --onedir `
        --name 'VeloGet' --hidden-import libtorrent `
        --icon $WaylineIcon `
        --version-file $WaylineVersion `
        --add-data "$WaylineArtwork;assets" --add-data "$WaylineIcon;assets" --add-data "$WaylineControls;assets/controls" `
        --specpath $WaylineBuild --workpath $WaylineBuild --distpath $WaylineRelease `
        'main.py'
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller exited with code $LASTEXITCODE" }

    $WaylineApp = Join-Path $WaylineRelease 'VeloGet'
    $WaylineExtensions = Join-Path $WaylineApp 'Browser Extensions'
    foreach ($WaylineFamily in $WaylineManifests.Keys) {
        $WaylineExtension = Join-Path $WaylineExtensions $WaylineFamily
        New-Item -ItemType Directory -Path $WaylineExtension -Force | Out-Null
        foreach ($WaylineFile in (Get-ChildItem -LiteralPath $WaylineExtensionSource)) {
            if ($WaylineFile.Name -notin @('manifest.json', 'manifest.firefox.json', 'README.md')) {
                Copy-Item -LiteralPath $WaylineFile.FullName -Destination $WaylineExtension -Recurse
            }
        }
        $WaylineManifest = Join-Path $WaylineExtensionSource $WaylineManifests[$WaylineFamily]
        Copy-Item -LiteralPath $WaylineManifest -Destination (Join-Path $WaylineExtension 'manifest.json')
        Compress-Archive -Path (Join-Path $WaylineExtension '*') `
            -DestinationPath (Join-Path $WaylineExtensions "VeloGet-$WaylineFamily.zip") -Force
    }
    Copy-Item -LiteralPath (Join-Path $WaylineExtensionSource 'README.md') -Destination $WaylineExtensions
    Copy-Item -LiteralPath 'README.md' -Destination $WaylineApp
    Copy-Item -LiteralPath 'THIRD-PARTY.md' -Destination $WaylineApp
    Copy-Item -LiteralPath 'licenses' -Destination $WaylineApp -Recurse
    Copy-Item -LiteralPath 'IDM-PARITY.md' -Destination $WaylineApp
    if (Test-Path -LiteralPath 'LICENSE') {
        Copy-Item -LiteralPath 'LICENSE' -Destination $WaylineApp
    }
    Get-Item -LiteralPath (Join-Path $WaylineApp 'VeloGet.exe')
} finally {
    Pop-Location
}
