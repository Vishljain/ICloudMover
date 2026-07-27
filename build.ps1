# Builds iCloudMover.exe (single file, no console window).
# Usage:  powershell -ExecutionPolicy Bypass -File build.ps1

Set-Location $PSScriptRoot

# `pip show` reports availability via exit code without writing a traceback to
# stderr, which PowerShell would otherwise surface as a NativeCommandError.
python -m pip show pyinstaller | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing PyInstaller..." -ForegroundColor Cyan
    python -m pip install --quiet pyinstaller
    if ($LASTEXITCODE -ne 0) {
        # A machine-wide Python install needs admin to write Scripts\; --user does not.
        Write-Host "Retrying as a per-user install..." -ForegroundColor Cyan
        python -m pip install --quiet --user pyinstaller
    }
    if ($LASTEXITCODE -ne 0) { Write-Host "pip install failed." -ForegroundColor Red; exit 1 }
}

# A previous run still holding the exe makes PyInstaller fail with "Access is
# denied" at the very last step. Clear it out first and say so plainly.
Get-Process -Name iCloudMover -ErrorAction SilentlyContinue | Stop-Process -Force
if (Test-Path ".\dist\iCloudMover.exe") {
    Remove-Item ".\dist\iCloudMover.exe" -Force -ErrorAction SilentlyContinue
    if (Test-Path ".\dist\iCloudMover.exe") {
        Write-Host "dist\iCloudMover.exe is locked by another process. Close it and retry." -ForegroundColor Red
        exit 1
    }
}

Write-Host "Building..." -ForegroundColor Cyan
python -m PyInstaller `
    --noconfirm `
    --onefile `
    --windowed `
    --name iCloudMover `
    --collect-submodules icloud_mover `
    main.py

# Test-Path alone would happily "succeed" on a stale exe from an earlier build.
if ($LASTEXITCODE -ne 0) {
    Write-Host "`nPyInstaller exited with code $LASTEXITCODE - see the output above." -ForegroundColor Red
    exit 1
}

if (Test-Path ".\dist\iCloudMover.exe") {
    $size = [math]::Round((Get-Item ".\dist\iCloudMover.exe").Length / 1MB, 1)
    Write-Host "`nBuilt dist\iCloudMover.exe ($size MB)" -ForegroundColor Green
    Write-Host "Copy that single file anywhere - it needs no Python install."
} else {
    Write-Host "Build failed; see the PyInstaller output above." -ForegroundColor Red
    exit 1
}
