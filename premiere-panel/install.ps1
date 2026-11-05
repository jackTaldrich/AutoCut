# Windows: installs the panel for the current user and enables unsigned CEP panels.
$dest = Join-Path $env:APPDATA "Adobe\CEP\extensions\com.autocut.panel"
New-Item -ItemType Directory -Force $dest | Out-Null
Copy-Item -Recurse -Force "$PSScriptRoot\CSXS","$PSScriptRoot\jsx","$PSScriptRoot\client" $dest
foreach ($v in 9..12) {
  New-Item -Force "HKCU:\Software\Adobe\CSXS.$v" | Out-Null
  Set-ItemProperty "HKCU:\Software\Adobe\CSXS.$v" -Name PlayerDebugMode -Value "1"
}
Write-Host "Installed to $dest. Restart Premiere, then Window > Extensions > AutoCut."
