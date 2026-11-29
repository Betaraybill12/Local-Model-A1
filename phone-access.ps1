$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (!(Test-Path 'server.py')) { throw 'Extract the launcher beside Molecule server.py first.' }
$python = (Get-Command py -ErrorAction SilentlyContinue)
if (!$python) { $python = Get-Command python }
$addresses = @(foreach ($adapter in [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
    if ($adapter.OperationalStatus -ne 'Up' -or $adapter.NetworkInterfaceType -eq 'Loopback') { continue }
    foreach ($entry in $adapter.GetIPProperties().UnicastAddresses) {
        if ($entry.Address.AddressFamily -eq 'InterNetwork') {
            [pscustomobject]@{ Adapter = $adapter.Name; IP = $entry.Address.ToString() }
        }
    }
})
if (!$addresses.Count) { throw 'No active IPv4 address found. Connect the PC to your home Wi-Fi or Ethernet and run the launcher again.' }
for ($i = 0; $i -lt $addresses.Count; $i++) {
    Write-Host "[$($i + 1)] $($addresses[$i].Adapter)  $($addresses[$i].IP)"
}
do {
    $answer = Read-Host 'Choose the number of your trusted home Wi-Fi or Ethernet connection'
    $choice = 0
} until ([int]::TryParse($answer, [ref]$choice) -and $choice -ge 1 -and $choice -le $addresses.Count)
$ip = $addresses[$choice - 1].IP
$store = 'Cert:\CurrentUser\My'
$dir = Join-Path $env:LOCALAPPDATA 'Molecule\PhoneTLS'
New-Item -ItemType Directory -Force $dir | Out-Null
$root = Get-ChildItem $store | Where-Object { $_.FriendlyName -eq 'Molecule Phone CA v3' -and $_.HasPrivateKey -and $_.NotAfter -gt (Get-Date).AddDays(100) } | Sort-Object NotAfter -Descending | Select-Object -First 1
if (!$root) {
    $root = New-SelfSignedCertificate -Type Custom -Subject 'CN=Molecule Phone CA' -FriendlyName 'Molecule Phone CA v3' -CertStoreLocation $store -KeyAlgorithm RSA -KeyLength 2048 -HashAlgorithm SHA256 -KeyExportPolicy NonExportable -KeyUsage CertSign,CRLSign -TextExtension '2.5.29.19={critical}{text}ca=1&pathlength=0' -NotAfter (Get-Date).AddYears(5)
}
$label = "Molecule LAN $ip $($root.Thumbprint)"
$leaf = Get-ChildItem $store | Where-Object { $_.FriendlyName -eq $label -and $_.HasPrivateKey -and $_.NotAfter -gt (Get-Date).AddDays(7) } | Select-Object -First 1
if (!$leaf) {
    $leaf = New-SelfSignedCertificate -Type Custom -Subject "CN=$ip" -FriendlyName $label -Signer $root -CertStoreLocation $store -Provider 'Microsoft Software Key Storage Provider' -KeyAlgorithm RSA -KeyLength 2048 -KeyExportPolicy Exportable -HashAlgorithm SHA256 -KeyUsage DigitalSignature,KeyEncipherment -TextExtension @("2.5.29.17={text}IPAddress=$ip",'2.5.29.37={text}1.3.6.1.5.5.7.3.1') -NotAfter (Get-Date).AddDays(90)
}
function Write-Pem($path, $label, [byte[]]$bytes) {
    $encoded = [Convert]::ToBase64String($bytes, [Base64FormattingOptions]::InsertLineBreaks)
    [IO.File]::WriteAllText($path, "-----BEGIN $label-----`r`n$encoded`r`n-----END $label-----`r`n")
}
$cert = Join-Path $dir "$ip.pem"
$key = Join-Path $dir "$ip-key.pem"
$rsa = [System.Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($leaf)
try {
    Write-Pem $key 'PRIVATE KEY' ($rsa.Key.Export([System.Security.Cryptography.CngKeyBlobFormat]::Pkcs8PrivateBlob))
} finally { $rsa.Dispose() }
Write-Pem $cert 'CERTIFICATE' $leaf.RawData
$public = Join-Path $PSScriptRoot 'Molecule-iPhone.cer'
[IO.File]::WriteAllBytes($public, $root.RawData)
Write-Host "On first setup, transfer only $public to your iPhone and install it."
Write-Host 'Enable its trust under Settings > General > About > Certificate Trust Settings.'
Write-Host "On the same Wi-Fi, open https://${ip}:8091 in Safari. Keep this window open."
& $python.Source server.py --host $ip --port 8091 --tls-cert $cert --tls-key $key
