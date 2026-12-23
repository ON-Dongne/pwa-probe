#Requires -Version 5.1
<#
.SYNOPSIS
  ON동네 PWA Tier-2(OS 레벨 ADB 검증)용 포터블 Android Emulator + AVD(API 34, 360x800) 설치 스크립트.
  Android Studio나 관리자 권한 없이 pwa-probe/.tools 아래에 cmdline-tools, emulator, system-image, AVD를 구성합니다.
#>
param(
    [string]$AvdName = "ondongne_api34",
    [string]$SystemImage = "system-images;android-34;google_apis;x86_64"
)

$ErrorActionPreference = "Stop"
$ProbeRoot = Split-Path -Parent $PSScriptRoot
$ToolsDir = Join-Path $ProbeRoot ".tools"
$SdkRoot = Join-Path $ToolsDir "android-sdk"
$AvdHome = Join-Path $ToolsDir "avd"
$CmdlineLatest = Join-Path $SdkRoot "cmdline-tools\latest"
$SdkManager = Join-Path $CmdlineLatest "bin\sdkmanager.bat"
$AvdManager = Join-Path $CmdlineLatest "bin\avdmanager.bat"

$Jdk21 = Join-Path $env:USERPROFILE ".jdks\ms-21.0.12.1"
if ((-not $env:JAVA_HOME) -and (Test-Path $Jdk21)) {
    $env:JAVA_HOME = $Jdk21
}
if ($env:JAVA_HOME) {
    $env:PATH = "$($env:JAVA_HOME)\bin;$env:PATH"
}
$env:ANDROID_SDK_ROOT = $SdkRoot
$env:ANDROID_HOME = $SdkRoot
$env:ANDROID_AVD_HOME = $AvdHome

New-Item -ItemType Directory -Force -Path (Join-Path $SdkRoot "cmdline-tools") | Out-Null
New-Item -ItemType Directory -Force -Path $AvdHome | Out-Null

if (-not (Test-Path $SdkManager)) {
    $ZipUrl = "https://dl.google.com/android/repository/commandlinetools-win-11076708_latest.zip"
    $ZipPath = Join-Path $SdkRoot "cmdline-tools.zip"
    $ExtractTmp = Join-Path $SdkRoot "_extract_tmp"
    Write-Host "[*] Google Android Command-line Tools 다운로드 중..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri $ZipUrl -OutFile $ZipPath -UseBasicParsing
    if (Test-Path $ExtractTmp) { Remove-Item $ExtractTmp -Recurse -Force }
    python -m zipfile -e $ZipPath $ExtractTmp
    if (Test-Path $CmdlineLatest) { Remove-Item $CmdlineLatest -Recurse -Force }
    Move-Item (Join-Path $ExtractTmp "cmdline-tools") $CmdlineLatest
    Remove-Item $ExtractTmp -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item $ZipPath -Force
}

Write-Host "[*] SDK 라이선스 승인 및 에뮬레이터 패키지 설치 중 ($SystemImage)..." -ForegroundColor Cyan
$YesLines = ("y`n" * 40)
$YesLines | & cmd.exe /c $SdkManager "--sdk_root=$SdkRoot" --licenses | Out-Null
$YesLines | & cmd.exe /c $SdkManager "--sdk_root=$SdkRoot" "platform-tools" "emulator" "platforms;android-34" $SystemImage
if ($LASTEXITCODE -ne 0) {
    throw "sdkmanager 패키지 설치 실패 (exit=$LASTEXITCODE)"
}

Write-Host "[*] AVD($AvdName, 1080x2400 @ 480dpi = 360x800 CSS px) 생성 중..." -ForegroundColor Cyan
"no`n" | & cmd.exe /c $AvdManager create avd -n $AvdName -k $SystemImage -d "pixel_5" --force
if ($LASTEXITCODE -ne 0) {
    throw "avdmanager AVD 생성 실패 (exit=$LASTEXITCODE)"
}

$ConfigIni = Join-Path $AvdHome "$AvdName.avd\config.ini"
if (Test-Path $ConfigIni) {
    $Content = Get-Content $ConfigIni -Raw -Encoding UTF8
    $Overrides = @{
        "hw.lcd.width" = "1080"
        "hw.lcd.height" = "2400"
        "hw.lcd.density" = "480"
        "hw.ramSize" = "3072"
        "hw.cpu.ncore" = "4"
        "hw.gps" = "yes"
        "hw.keyboard" = "yes"
        "hw.audioInput" = "no"
        "hw.audioOutput" = "no"
        "showDeviceFrame" = "no"
    }
    foreach ($Key in $Overrides.Keys) {
        $Val = $Overrides[$Key]
        if ($Content -match "(?m)^$([regex]::Escape($Key))=") {
            $Content = [regex]::Replace($Content, "(?m)^$([regex]::Escape($Key))=.*$", "$Key=$Val")
        } else {
            $Content = $Content.TrimEnd() + "`n$Key=$Val`n"
        }
    }
    Set-Content -Path $ConfigIni -Value $Content -Encoding UTF8
}

Write-Host "[OK] 포터블 Android Emulator + AVD($AvdName) 준비 완료!" -ForegroundColor Green
Write-Host "  실행 예시: python probe.py os-e2e --target adb --auto-emulator --cleanup-adb" -ForegroundColor Yellow
