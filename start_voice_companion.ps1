param(
  [int]$Port = 0,
  [int]$Width = 460,
  [int]$Height = 720,
  [string]$Title = 'parasite',
  [switch]$NoBrowser,
  [switch]$Framed
)

$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

$argsList = @('-B', (Join-Path $root 'launcher.py'), '--port', $Port, '--width', $Width, '--height', $Height, '--title', $Title)
if ($NoBrowser) {
  $argsList += '--no-browser'
}
if ($Framed) {
  $argsList += '--framed'
}

& python @argsList
