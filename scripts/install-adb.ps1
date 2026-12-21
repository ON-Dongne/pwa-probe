#Requires -Version 5.1
<#
.SYNOPSIS
  ON동네 PWA 실기기 테스트를 위한 Google Android Platform-Tools(adb) 로컬 포터블 설치 스크립트.
  관리자 권한 없이 pwa-probe/.tools/platform-tools 아래에 공식 platform-tools를 내려받거나 winget으로 설치합니다.
#>
param(
    [switch]$UseWinget
)

$ErrorActionPreference = "Stop"
$ProbeRoot = Split-Path -Parent $PSScriptRoot
$ToolsDir = Join-Path $ProbeRoot ".tools"
$AdbExe = Join-Path $ToolsDir "platform-tools\adb.exe"

if (Get-Command adb -ErrorAction SilentlyContinue) {
    Write-Host "[OK] 이미 PATH에 adb가 설치되어 있습니다: $((Get-Command adb).Source)" -ForegroundColor Green
    adb version
    adb devices -l
    exit 0
}

if (Test-Path $AdbExe) {
    Write-Host "[OK] 로컬 포터블 adb가 이미 설치되어 있습니다: $AdbExe" -ForegroundColor Green
    & $AdbExe version
    & $AdbExe devices -l
    exit 0
}

if ($UseWinget -and (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Host "[*] winget으로 Google.PlatformTools 설치 중..." -ForegroundColor Cyan
    winget install --id Google.PlatformTools --accept-package-agreements --accept-source-agreements
    exit $LASTEXITCODE
}

Write-Host "[*] Google 공식 Android SDK Platform-Tools(Windows) 포터블 다운로드 중..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $ToolsDir | Out-Null
$ZipPath = Join-Path $ToolsDir "platform-tools-latest-windows.zip"
$Url = "https://dl.google.com/android/repository/platform-tools-latest-windows.zip"

Invoke-WebRequest -Uri $Url -OutFile $ZipPath -UseBasicParsing
python -m zipfile -e $ZipPath $ToolsDir
Remove-Item $ZipPath -Force

if (Test-Path $AdbExe) {
    Write-Host "[OK] 포터블 adb 설치 완료: $AdbExe" -ForegroundColor Green
    & $AdbExe version
    Write-Host "`n다음 단계:" -ForegroundColor Yellow
    Write-Host "  1. 안드로이드 휴대폰 [설정 > 개발자 옵션 > USB 디버깅] 활성화 후 USB 연결"
    Write-Host "  2. python probe.py doctor --target adb"
    Write-Host "  3. python probe.py all --target adb"
} else {
    throw "adb.exe 압축 해제 확인에 실패했습니다."
}
