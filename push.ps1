#!/usr/bin/env pwsh
# push.ps1 — Quick commit & push helper for ZePlay
# Usage: .\push.ps1 "your commit message"

param(
    [Parameter(Mandatory = $true)]
    [string]$Message
)

Set-Location $PSScriptRoot

$status = git status --short
if (-not $status) {
    Write-Host "Nothing to commit. Working tree clean." -ForegroundColor Yellow
    exit 0
}

# Show exactly what would be committed before staging anything: a blind `git add -A`
# is how logs, Redis dumps, videos and stray folders ended up in the repo before.
Write-Host "These changes will be committed:" -ForegroundColor Cyan
$status | ForEach-Object { Write-Host "  $_" }
$answer = Read-Host "Commit and push all of these? (y/N)"
if ($answer -notmatch '^(y|yes)$') {
    Write-Host "Aborted. Stage files yourself with 'git add <path>' and commit manually." -ForegroundColor Yellow
    exit 1
}

git add -A
git commit -m $Message
git push origin main

Write-Host "`n✅ Pushed to https://github.com/syedasjadabbas/ZePlay" -ForegroundColor Green
