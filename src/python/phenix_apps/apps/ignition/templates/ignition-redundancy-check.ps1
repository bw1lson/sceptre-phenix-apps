param(
    [Parameter(Mandatory=$true)][string]$RunId,
    [Parameter(Mandatory=$true)][int]$Timeout,
    [Parameter(Mandatory=$true)][int]$PollInterval
)
$ErrorActionPreference = 'Stop'
$deadline = [DateTime]::UtcNow.AddSeconds($Timeout)
$path = 'C:\phenix\ignition-redundancy-status.json'
while ([DateTime]::UtcNow -lt $deadline) {
    if (Test-Path -LiteralPath $path) {
        $result = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
        if ($result.run_id -eq $RunId -and $result.status -in @('ready', 'removed', 'failed')) {
            $result | ConvertTo-Json -Compress
            if ($result.status -in @('ready', 'removed')) { exit 0 }
            exit 1
        }
    }
    Start-Sleep -Seconds $PollInterval
}
@{run_id=$RunId; status='failed'; step='startup-result-timeout'} | ConvertTo-Json -Compress
exit 1
