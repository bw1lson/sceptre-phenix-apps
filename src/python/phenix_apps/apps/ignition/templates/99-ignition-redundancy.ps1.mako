$ErrorActionPreference = 'Stop'
. C:\phenix\ignition-redundancy.ps1
$desired = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('${desired_b64}')) | ConvertFrom-Json
Invoke-PhenixRedundancy -Desired $desired
