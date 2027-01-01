# Fabrique installeur\sortie\Restauration-Super8.exe (environ 25 Mo) à partir des sources.
$ErrorActionPreference = 'Stop'
$ici = $PSScriptRoot; $src = Split-Path $ici; $out = Join-Path $ici 'sortie'
Remove-Item $out -Recurse -Force -ErrorAction SilentlyContinue
$tas = Join-Path $out 'app'; New-Item -ItemType Directory -Force "$tas\rife" | Out-Null
foreach ($f in 'moteur.py','interface.py','envoi.py','photo.py','requirements.txt','installeur\LICENCES.txt') { Copy-Item (Join-Path $src $f) $tas }
foreach ($f in '__init__.py','ifnet.py','warplayer.py','flownet_v4.25.pkl') { Copy-Item "$src\rife\$f" "$tas\rife" }
Add-Type -AssemblyName System.IO.Compression.FileSystem
[IO.Compression.ZipFile]::CreateFromDirectory($tas, "$out\app.zip")
& "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe" /nologo /codepage:65001 /target:exe /optimize `
  /out:"$out\Restauration-Super8.exe" "/resource:$out\app.zip,app.zip" `
  /r:System.IO.Compression.dll /r:System.IO.Compression.FileSystem.dll "$ici\Installeur.cs"
if ($LASTEXITCODE) { throw 'Compilation échouée' }
Get-Item "$out\Restauration-Super8.exe" | Select-Object Name, Length
Get-FileHash "$out\Restauration-Super8.exe" -Algorithm SHA256 | Select-Object Hash
