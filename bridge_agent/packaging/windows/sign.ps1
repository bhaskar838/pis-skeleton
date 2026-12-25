# Signs one file, as Windows reads signatures (Authenticode), and checks that Windows takes it. DCS_BRIDGE_CERTIFICATE is
# the certificate's thumbprint, in this account's or this machine's store: the founder's certificate for a release, one
# made for the test in CI. DCS_BRIDGE_TIMESTAMP is a timestamp server's address: with it a signature holds when the
# certificate has ended.
#   pwsh sign.ps1 <file>
param([Parameter(Mandatory)][string]$File)
$ErrorActionPreference = 'Stop'
if (-not $env:DCS_BRIDGE_CERTIFICATE) { throw 'DCS_BRIDGE_CERTIFICATE names no certificate' }
$certificate = Get-ChildItem Cert:\CurrentUser\My, Cert:\LocalMachine\My -CodeSigningCert |
  Where-Object Thumbprint -EQ $env:DCS_BRIDGE_CERTIFICATE | Select-Object -First 1
if (-not $certificate) { throw 'no certificate for signing programs has that thumbprint' }
$with = @{ FilePath = $File; Certificate = $certificate; HashAlgorithm = 'SHA256'; IncludeChain = 'NotRoot' }
if ($env:DCS_BRIDGE_TIMESTAMP) { $with.TimestampServer = $env:DCS_BRIDGE_TIMESTAMP }
$null = Set-AuthenticodeSignature @with
$signature = Get-AuthenticodeSignature -FilePath $File
if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Thumbprint -ne $certificate.Thumbprint) {
  throw "${File}: $($signature.StatusMessage)"
}
