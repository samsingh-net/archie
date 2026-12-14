# start-bridge.ps1: start the bridge in its own minimized window with a clean environment.
# Test without starting anything:  pwsh -File bridge\start-bridge.ps1 -DryRun
# The bridge refuses to run when it is switched off in config\bridge.json or when another bridge holds the lock.
param([switch]$DryRun, [string]$Python = 'python')
$ErrorActionPreference = 'Stop'
$repo   = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$python = (Get-Command $Python -ErrorAction Stop).Source
$shell  = (Get-Process -Id $PID).Path
$logDir = Join-Path $repo 'logs'
New-Item -ItemType Directory -Force $logDir | Out-Null
$drop = '^(CLAUDE_CODE_|CLAUDECODE|ANTHROPIC_|ARCHIE_)'
$inner = @"
`$host.UI.RawUI.WindowTitle = 'Archie bridge'
Get-ChildItem env: | Where-Object { `$_.Name -match '$drop' -or `$_.Name -in 'CLAUDE_CONFIG_DIR','PYTHONHOME','PYTHONPATH' } | ForEach-Object { Remove-Item "env:`$(`$_.Name)" }
Set-Location -LiteralPath '$repo'
& '$python' -m bridge run *>> '$logDir\bridge-console.log'
"@
Write-Output "repo: $repo"
Write-Output "command: $python -m bridge run (minimized window, output to logs\bridge-console.log)"
if ($DryRun) {
  Push-Location -LiteralPath $repo
  try { & $python -m bridge check | Select-Object -First 4 } finally { Pop-Location }
  Write-Output 'DRY RUN OK: nothing started.'
  exit 0
}
$enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($inner))
$p = Start-Process -FilePath $shell -ArgumentList '-NoProfile', '-EncodedCommand', $enc -WindowStyle Minimized -PassThru
Write-Output "STARTED bridge window (pid $($p.Id))."
