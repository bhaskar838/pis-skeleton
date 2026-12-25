# Builds the MSI of a release from the programs `scripts/go.sh agent` made for it (ADR-0183), with WiX 7. Its licence
# (the Open Source Maintenance Fee) is accepted for DCS by who runs this: see docs/runbooks/bridge-release.md.
#   pwsh build.ps1 -Version 1.2.0 -Programs <folder> -Out <folder>
# Signed when DCS_BRIDGE_CERTIFICATE names a certificate (sign.ps1).
param(
  [Parameter(Mandatory)][string]$Version,
  [Parameter(Mandatory)][string]$Programs,
  [Parameter(Mandatory)][string]$Out
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
# Windows knows three numbers. A candidate has its release's: the release replaces it.
if ($Version -notmatch '^(\d{1,3}\.\d{1,3}\.\d{1,5})(-[0-9A-Za-z.-]+)?$') { throw "$Version is not a version Windows can hold" }
$numbers = $Matches[1]
$Programs = (Resolve-Path $Programs).Path
$null = New-Item -ItemType Directory -Force $Out
$msi = Join-Path (Resolve-Path $Out).Path "DCS-Bridge-$Version-x64.msi"
Push-Location $PSScriptRoot
try {
  dotnet tool restore
  dotnet wix eula accept wix7
  foreach ($extension in 'UI', 'Util') { dotnet wix extension add "WixToolset.$extension.wixext/7.0.1" }
  dotnet wix build dcs-bridge.wxs -arch x64 -ext WixToolset.UI.wixext -ext WixToolset.Util.wixext `
    -d "Version=$numbers" -d "Programs=$Programs" -pdbtype none -out $msi
} finally { Pop-Location }
if ($env:DCS_BRIDGE_CERTIFICATE) { & (Join-Path $PSScriptRoot 'sign.ps1') $msi }
Write-Output $msi
