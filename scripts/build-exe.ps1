$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$BridgeDir = Join-Path $RepoRoot "bridge"
$VenvPython = Join-Path $BridgeDir ".venv\Scripts\python.exe"
$VendorBinDir = Join-Path $BridgeDir "vendor\bin"
$BundledCloudflared = Join-Path $VendorBinDir "cloudflared.exe"
$BundledFrpc = Join-Path $VendorBinDir "frpc.exe"
$FrpVersion = "0.61.1"

if (-not (Test-Path $VenvPython)) {
    throw "Bridge virtualenv not found at $VenvPython. Create it and run pip install -e '.[dev]' first."
}

New-Item -ItemType Directory -Force -Path $VendorBinDir | Out-Null

if (-not (Test-Path $BundledCloudflared)) {
    $SysCloudflared = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($SysCloudflared -and (Test-Path $SysCloudflared.Source)) {
        Write-Host "Copying local cloudflared from $($SysCloudflared.Source)..."
        Copy-Item $SysCloudflared.Source $BundledCloudflared -Force
    } else {
        Write-Host "Downloading official cloudflared-windows-amd64.exe for bundling..."
        Invoke-WebRequest `
            -Uri "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe" `
            -OutFile $BundledCloudflared
    }
}

if (-not (Test-Path $BundledFrpc)) {
    $SysFrpc = Get-Command frpc -ErrorAction SilentlyContinue
    if ($SysFrpc -and (Test-Path $SysFrpc.Source)) {
        Write-Host "Copying local frpc from $($SysFrpc.Source)..."
        Copy-Item $SysFrpc.Source $BundledFrpc -Force
    } else {
        Write-Host "Downloading official frpc v$FrpVersion (windows_amd64) for self-hosted relay bundling..."
        $TmpZip = Join-Path $env:TEMP "frp_${FrpVersion}_windows_amd64.zip"
        $TmpExtract = Join-Path $env:TEMP "frp_${FrpVersion}_extract"
        try {
            Invoke-WebRequest `
                -Uri "https://github.com/fatedier/frp/releases/download/v${FrpVersion}/frp_${FrpVersion}_windows_amd64.zip" `
                -OutFile $TmpZip
            if (Test-Path $TmpExtract) { Remove-Item -Recurse -Force $TmpExtract }
            Expand-Archive -Path $TmpZip -DestinationPath $TmpExtract -Force
            $ExtractedFrpc = Get-ChildItem -Path $TmpExtract -Recurse -Filter "frpc.exe" | Select-Object -First 1
            if ($ExtractedFrpc) {
                Copy-Item $ExtractedFrpc.FullName $BundledFrpc -Force
            }
        } catch {
            Write-Warning "Optional frpc download failed ($_); continuing without bundled frpc.exe."
        } finally {
            Remove-Item -Force -ErrorAction SilentlyContinue $TmpZip
            if (Test-Path $TmpExtract) { Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $TmpExtract }
        }
    }
}

Push-Location $BridgeDir
try {
    Write-Host "Building AntigravityGoBridge.exe (--onedir) via PyInstaller..."
    & $VenvPython -m PyInstaller antigravity-go-bridge.spec --noconfirm --clean
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller exited with code $LASTEXITCODE"
    }
    $OutExe = Join-Path $BridgeDir "dist\AntigravityGoBridge\AntigravityGoBridge.exe"
    $OutHarness = Join-Path $BridgeDir "dist\AntigravityGoBridge\_internal\google\antigravity\bin\localharness.exe"
    $OutCloudflared = Join-Path $BridgeDir "dist\AntigravityGoBridge\_internal\agy_bridge\bin\cloudflared.exe"
    if (-not (Test-Path $OutExe)) {
        throw "Expected executable not found: $OutExe"
    }
    if (-not (Test-Path $OutHarness)) {
        throw "Expected bundled localharness.exe not found: $OutHarness"
    }
    if (-not (Test-Path $OutCloudflared)) {
        throw "Expected bundled cloudflared.exe not found: $OutCloudflared"
    }
    Write-Host "`nBuild succeeded: $OutExe"
    Write-Host "Bundled cloudflared: $OutCloudflared"
    Write-Host "Distribute the entire folder: $(Split-Path -Parent $OutExe)"
} finally {
    Pop-Location
}
