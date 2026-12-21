#Requires -Version 5.1
<#
.SYNOPSIS
  본인 작업 중인 frontend/backend(예: feature/002-base)를 전혀 건드리지 않고,
  상대방(A)의 MR 브랜치를 별도 git worktree(.worktrees/<branch>)로 꺼내 로컬 재현 환경을 준비합니다.
#>
param(
    [string]$Branch = "feature/001-us2",
    [switch]$Clean
)

$ErrorActionPreference = "Stop"
$ProbeRoot = Split-Path -Parent $PSScriptRoot
$FinalRoot = Split-Path -Parent $ProbeRoot
$Slug = ($Branch -replace '[^A-Za-z0-9_-]', '-')
$WtRoot = Join-Path $ProbeRoot ".worktrees\$Slug"

$FeRepo = Join-Path $FinalRoot "frontend"
$BeRepo = Join-Path $FinalRoot "backend"
$FeWt = Join-Path $WtRoot "frontend"
$BeWt = Join-Path $WtRoot "backend"

if ($Clean) {
    $FeNm = Join-Path $FeWt "node_modules"
    if (Test-Path $FeNm) {
        $Item = Get-Item $FeNm -Force
        if ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            cmd /c rmdir "$FeNm" | Out-Null
        }
    }
    if (Test-Path $FeWt) { git -C $FeRepo worktree remove --force $FeWt }
    if (Test-Path $BeWt) { git -C $BeRepo worktree remove --force $BeWt }
    if (Test-Path $WtRoot) { Remove-Item -Recurse -Force $WtRoot }
    Write-Host "[OK] 리뷰용 worktree 정리 완료: $WtRoot" -ForegroundColor Green
    exit 0
}

New-Item -ItemType Directory -Force -Path $WtRoot | Out-Null

Write-Host "[*] 원격 MR 브랜치(origin/$Branch) fetch 중 (현재 작업 트리 영향 없음)..." -ForegroundColor Cyan
git -C $FeRepo fetch origin $Branch
git -C $BeRepo fetch origin $Branch

if (-not (Test-Path $FeWt)) {
    git -C $FeRepo worktree add --detach $FeWt "origin/$Branch"
}
if (-not (Test-Path $BeWt)) {
    git -C $BeRepo worktree add --detach $BeWt "origin/$Branch"
}

$Jdk21 = Join-Path $env:USERPROFILE ".jdks\ms-21.0.12.1"
Write-Host "`n[OK] 격리된 MR 리뷰 worktree 준비 완료!" -ForegroundColor Green
Write-Host "  - Frontend worktree: $FeWt"
Write-Host "  - Backend worktree : $BeWt"
Write-Host "`n실행 순서 (새 터미널):" -ForegroundColor Yellow
if (Test-Path $Jdk21) {
    Write-Host "  1) `$env:JAVA_HOME = '$Jdk21'"
}
Write-Host "  2) Docker Desktop 실행 확인 후:"
Write-Host "     cd '$BeWt'; docker compose up -d db; .\gradlew bootRun --args='--spring.profiles.active=local'"
Write-Host "  3) 다른 터미널에서 화면 실행 (VITE_USE_MOCK=false):"
Write-Host "     cd '$FeWt'; cmd /c npm ci; `$env:VITE_USE_MOCK='false'; cmd /c npm run dev"
Write-Host "  4) 자동 재현 실행:"
Write-Host "     cd '$ProbeRoot'; python probe.py mr-001 --url http://localhost:5173 --no-auto-server"
Write-Host "`n리뷰 완료 후 정리: powershell -ExecutionPolicy Bypass -File .\scripts\setup-review-worktree.ps1 -Branch $Branch -Clean"
