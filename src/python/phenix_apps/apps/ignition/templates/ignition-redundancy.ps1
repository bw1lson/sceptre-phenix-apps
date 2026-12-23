function Write-PhenixJson($Path, $Value) {
    $temporary = $Path + '.tmp'
    [IO.File]::WriteAllText($temporary, ($Value | ConvertTo-Json -Depth 10 -Compress), (New-Object Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $temporary -Destination $Path -Force
}

function Get-PhenixRemaining($Deadline) {
    $remaining = ($Deadline - [DateTime]::UtcNow).TotalSeconds
    if ($remaining -le 0) { throw [TimeoutException]::new('Redundancy setup deadline elapsed') }
    return [Math]::Max(1, [int][Math]::Ceiling($remaining))
}

function Get-PhenixGatewayInfo($Address, $Desired, $Deadline) {
    $hostAddress = $Address
    if ($Address.Contains(':')) { $hostAddress = '[' + $Address + ']' }
    $timeout = [Math]::Min($Desired.request_timeout, (Get-PhenixRemaining $Deadline))
    $response = Invoke-WebRequest -UseBasicParsing -Uri ("http://{0}:{1}/system/gwinfo" -f $hostAddress, $Desired.web_port) -TimeoutSec $timeout
    $content = $response.Content
    if ($content -is [byte[]]) { $content = [Text.Encoding]::UTF8.GetString($content) }
    $info = @{}
    foreach ($entry in $content.Split(';')) {
        $parts = $entry.Split([char[]]@('='), 2)
        if ($parts.Count -eq 2) {
            if ($info.ContainsKey($parts[0])) { throw 'Ambiguous native gateway-info response' }
            $info[$parts[0]] = $parts[1]
        }
    }
    if (-not $info.ContainsKey('ContextStatus')) { throw 'Invalid native gateway-info response' }
    if ($info.ContextStatus -eq 'RUNNING' -and $info.Version -notmatch '^8\.3\.') {
        throw 'Ignition redundancy requires Ignition 8.3'
    }
    return $info
}

function Stop-PhenixIgnition($Deadline) {
    $service = Get-Service -Name Ignition
    if ($service.Status -ne 'Stopped') {
        $service.Stop()
        $service.WaitForStatus('Stopped', [TimeSpan]::FromSeconds((Get-PhenixRemaining $Deadline)))
        $service.Refresh()
    }
    if ($service.Status -ne 'Stopped') { throw 'Ignition service did not stop; files were not changed' }
}

function Assert-PhenixIgnitionStopped {
    if ((Get-Service -Name Ignition).Status -ne 'Stopped') {
        throw 'Ignition must be stopped before changing identity or approvals'
    }
}

function Set-PhenixProperty($Xml, $Name, $Value) {
    $entry = @($Xml.properties.entry | Where-Object { $_ -and $_.GetAttribute('key') -eq $Name })
    if ($entry.Count -gt 1) { throw 'Duplicate native redundancy property' }
    if ($entry.Count -eq 0) {
        $item = $Xml.CreateElement('entry')
        $item.SetAttribute('key', $Name)
        $Xml.DocumentElement.AppendChild($item) | Out-Null
    } else { $item = $entry[0] }
    $item.InnerText = [string]$Value
}

function Set-PhenixRedundancySettings($Data, $Desired) {
    Assert-PhenixIgnitionStopped
    $path = Join-Path $Data 'redundancy.xml'
    $xml = New-Object Xml.XmlDocument
    $xml.XmlResolver = $null
    if (Test-Path -LiteralPath $path) {
        $xml.Load($path)
    } else {
        $xml.LoadXml('<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE properties SYSTEM "http://java.sun.com/dtd/properties.dtd"><properties/>')
    }
    if ($xml.DocumentElement.Name -ne 'properties') { throw 'Invalid native redundancy.xml' }
    $doctype = $xml.DocumentType
    $propertiesDtd = 'http://java.sun.com/dtd/properties.dtd'
    if ($doctype -and ($doctype.Name -ne 'properties' -or $doctype.SystemId -ne $propertiesDtd -or $doctype.PublicId -or $doctype.InternalSubset)) {
        throw 'Invalid native redundancy.xml DOCTYPE'
    }
    # Java properties reject an empty internal DTD subset; PowerShell $null becomes an empty string here.
    $nativeDoctype = $xml.CreateDocumentType('properties', [NullString]::Value, $propertiesDtd, [NullString]::Value)
    if ($doctype) {
        $xml.ReplaceChild($nativeDoctype, $doctype) | Out-Null
    } else {
        $xml.InsertBefore($nativeDoctype, $xml.DocumentElement) | Out-Null
    }
    Set-PhenixProperty $xml 'redundancy.noderole' $Desired.role
    Set-PhenixProperty $xml 'redundancy.gan.host' ''
    if ($Desired.role -eq 'Independent') {
        Set-PhenixProperty $xml 'redundancy.autodetectlocalinterface' 'true'
        Set-PhenixProperty $xml 'redundancy.bindinterface' ''
    } else {
        Set-PhenixProperty $xml 'redundancy.standbyactivitylevel' 'Cold'
        Set-PhenixProperty $xml 'redundancy.autodetectlocalinterface' 'false'
        Set-PhenixProperty $xml 'redundancy.bindinterface' $Desired.local_ip
        Set-PhenixProperty $xml 'redundancy.gan.port' $Desired.port
        Set-PhenixProperty $xml 'redundancy.gan.enableSsl' 'true'
        if ($Desired.role -eq 'Backup') {
            Set-PhenixProperty $xml 'redundancy.gan.host' $Desired.peer_ip
        }
        $ganPath = Join-Path $Data 'config\resources\core\ignition\gateway-network-settings\config.json'
        $gan = Get-Content -LiteralPath $ganPath -Raw | ConvertFrom-Json
        if ($gan.securityPolicy -ne 'ApprovedOnly') {
            throw 'Gateway Network securityPolicy must be ApprovedOnly; policy was not changed'
        }
        foreach ($field in @('requireSSL', 'requireTwoWayAuth', 'allowIncoming')) {
            $gan | Add-Member -NotePropertyName $field -NotePropertyValue $true -Force
        }
        Write-PhenixJson $ganPath $gan
    }
    $temporary = $path + '.tmp'
    $xml.Save($temporary)
    Move-Item -LiteralPath $temporary -Destination $path -Force
}

function Set-PhenixBackupIdentity($Data, $State, $Instance) {
    Assert-PhenixIgnitionStopped
    $path = Join-Path $Data 'config\local\ignition\gateway-network\uuid.txt'
    $uuid = [Guid]::Empty
    if ($State.instance -ne $Instance -or -not [Guid]::TryParse([string]$State.backup_uuid, [ref]$uuid) -or $uuid -eq [Guid]::Empty) {
        $uuid = [Guid]::NewGuid()
        $State.backup_uuid = $uuid.ToString()
    }
    $current = ''
    if (Test-Path -LiteralPath $path) { $current = (Get-Content -LiteralPath $path -Raw).Trim() }
    if ($current -ne $State.backup_uuid) {
        [IO.File]::WriteAllText($path, $State.backup_uuid, (New-Object Text.UTF8Encoding($false)))
    }
    $State.instance = $Instance
}

function Set-PhenixPeerFirewall($Desired) {
    foreach ($direction in @('Inbound', 'Outbound')) {
        $name = 'Phenix-Ignition-Redundancy-' + $direction
        $group = 'Phenix Ignition Redundancy'
        $existing = @(Get-NetFirewallRule | Where-Object { $_.Name -eq $name })
        if (@($existing | Where-Object { $_.Group -ne $group }).Count -gt 0) {
            throw 'Firewall rule name conflicts with an unmanaged rule'
        }
        if ($Desired.role -eq 'Independent') {
            $existing | Remove-NetFirewallRule
            continue
        }
        $parameters = @{
            Name=$name; Direction=$direction; Enabled='True'; Action='Allow'; Profile='Any'
            Protocol='TCP'; LocalAddress=$Desired.local_ip; RemoteAddress=$Desired.peer_ip
            LocalPort='Any'; RemotePort='Any'
        }
        if ($direction -eq 'Inbound') { $parameters.LocalPort = $Desired.port }
        else { $parameters.RemotePort = $Desired.port }
        if ($existing.Count -eq 0) {
            New-NetFirewallRule @parameters -DisplayName $name -Group $group | Out-Null
        } else { Set-NetFirewallRule @parameters | Out-Null }
    }
}

function Get-PhenixPeerCertificate($Desired, $Deadline) {
    # TLS callbacks run on a .NET worker without a PowerShell runspace.
    if (-not ('Phenix.IgnitionCertificateObserver' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Net.Security;
using System.Security.Cryptography.X509Certificates;
namespace Phenix {
    public sealed class IgnitionCertificateObserver {
        public X509Certificate2 Certificate;
        public RemoteCertificateValidationCallback Callback {
            get { return Observe; }
        }
        private bool Observe(object sender, X509Certificate certificate,
                             X509Chain chain, SslPolicyErrors errors) {
            if (certificate != null) {
                Certificate = new X509Certificate2(certificate);
            }
            return false;
        }
    }
}
'@
    }
    $observer = New-Object Phenix.IgnitionCertificateObserver
    $local = [Net.IPEndPoint]::new([Net.IPAddress]::Parse($Desired.local_ip), 0)
    $client = [Net.Sockets.TcpClient]::new($local)
    $ssl = $null
    try {
        $timeout = 1000 * [Math]::Min($Desired.request_timeout, (Get-PhenixRemaining $Deadline))
        $connection = $client.BeginConnect($Desired.peer_ip, $Desired.port, $null, $null)
        try {
            if (-not $connection.AsyncWaitHandle.WaitOne($timeout)) { throw [TimeoutException]::new('Peer TCP connection timed out') }
            $client.EndConnect($connection)
        } finally { $connection.AsyncWaitHandle.Close() }
        $ssl = [Net.Security.SslStream]::new($client.GetStream(), $false, $observer.Callback)
        $handshake = $ssl.BeginAuthenticateAsClient($Desired.peer_ip, $null, $null)
        try {
            if (-not $handshake.AsyncWaitHandle.WaitOne($timeout)) { throw [TimeoutException]::new('Peer TLS certificate probe timed out') }
            try { $ssl.EndAuthenticateAsClient($handshake) }
            catch [Security.Authentication.AuthenticationException] {
                if (-not $observer.Certificate) { throw }
            }
        } finally { $handshake.AsyncWaitHandle.Close() }
        if ($ssl.IsAuthenticated) { throw 'Certificate probe unexpectedly accepted a TLS session' }
        if (-not $observer.Certificate) { throw 'Peer did not propose a TLS certificate' }
        $now = [DateTime]::UtcNow
        if ($observer.Certificate.NotBefore.ToUniversalTime() -gt $now -or $observer.Certificate.NotAfter.ToUniversalTime() -lt $now) {
            $observer.Certificate.Dispose()
            throw 'Peer certificate is expired or not yet valid; check gateway clocks'
        }
        return $observer.Certificate
    } finally {
        if ($ssl) { $ssl.Dispose() }
        $client.Close()
    }
}

function Get-PhenixPendingCertificates($Data, $Thumbprint) {
    $candidates = @()
    foreach ($side in @('client', 'server')) {
        $root = Join-Path $Data ("config\local\ignition\gateway-network\{0}\security\pki" -f $side)
        $rejected = Join-Path $root 'rejected'
        if (-not (Test-Path -LiteralPath $rejected)) { continue }
        foreach ($file in Get-ChildItem -LiteralPath $rejected -File) {
            $certificate = [Security.Cryptography.X509Certificates.X509Certificate2]::new($file.FullName)
            try {
                if ($certificate.Thumbprint -eq $Thumbprint) {
                    $candidates += [pscustomobject]@{path=$file.FullName; root=$root}
                }
            } finally { $certificate.Dispose() }
        }
    }
    return $candidates
}

function Approve-PhenixCertificates($Pending, $Certificate) {
    Assert-PhenixIgnitionStopped
    foreach ($item in $Pending) {
        $current = [Security.Cryptography.X509Certificates.X509Certificate2]::new($item.path)
        try {
            if ($current.Thumbprint -ne $Certificate.Thumbprint) { throw 'Pending peer certificate changed during approval' }
        } finally { $current.Dispose() }
        $trusted = Join-Path $item.root 'trusted\certs'
        New-Item -ItemType Directory -Path $trusted -Force | Out-Null
        $destination = Join-Path $trusted ($Certificate.Thumbprint + '.der')
        [IO.File]::WriteAllBytes($destination, $Certificate.Export([Security.Cryptography.X509Certificates.X509ContentType]::Cert))
        Remove-Item -LiteralPath $item.path
    }
}

function Find-PhenixIncoming($Data, $PeerName) {
    $root = Join-Path $Data 'config\resources\core\ignition\gateway-network-incoming'
    if (-not (Test-Path -LiteralPath $root)) { return $null }
    $ownUuid = (Get-Content -LiteralPath (Join-Path $Data 'config\local\ignition\gateway-network\uuid.txt') -Raw).Trim()
    $candidates = @()
    foreach ($directory in Get-ChildItem -LiteralPath $root -Directory) {
        $path = Join-Path $directory.FullName 'config.json'
        if (-not (Test-Path -LiteralPath $path)) { continue }
        $config = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
        $id = ([string]$config.connectionId).Split('|')
        if ($id.Count -ne 2 -or ($id[0] -ne $PeerName -and $id[0] -ne ($PeerName + '-backup'))) { continue }
        $uuid = [Guid]::Empty
        if (-not [Guid]::TryParse($id[1], [ref]$uuid) -or $uuid -eq [Guid]::Empty -or $id[1] -eq $ownUuid) {
            throw 'Incoming peer has an invalid or duplicate Gateway Network UUID'
        }
        if ($directory.Name -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]+$') { throw 'Unsafe incoming resource name' }
        $candidates += [pscustomobject]@{id=$directory.Name; path=$path; config=$config}
    }
    if ($candidates.Count -gt 1) { throw 'Ambiguous pending incoming peer; remove stale duplicate connections' }
    if ($candidates.Count -eq 1) { return $candidates[0] }
    return $null
}

function Approve-PhenixIncoming($Incoming) {
    Assert-PhenixIgnitionStopped
    # Re-read after stopping, so a live resource update cannot be overwritten.
    $config = Get-Content -LiteralPath $Incoming.path -Raw | ConvertFrom-Json
    if ($config.connectionId -ne $Incoming.config.connectionId) { throw 'Incoming peer changed during approval' }
    if ($config.securityStatus -eq 'PendingApproval') {
        $config.securityStatus = 'Approved'
        Write-PhenixJson $Incoming.path $config
    } elseif ($config.securityStatus -ne 'Approved') { throw 'Incoming peer connection is denied or unsupported' }
}

function Remove-PhenixIncoming($Data, $Connections) {
    Assert-PhenixIgnitionStopped
    foreach ($connection in $Connections) {
        if ($connection.id -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]+$') { throw 'Unsafe managed incoming resource name' }
        $root = Join-Path $Data ('config\resources\core\ignition\gateway-network-incoming\' + $connection.id)
        $path = Join-Path $root 'config.json'
        if (-not (Test-Path -LiteralPath $path)) { continue }
        $config = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
        if ($config.connectionId -ne $connection.connection_id) {
            Write-Host '[ IGNITION REDUNDANCY ] Retaining an externally changed incoming connection'
            continue
        }
        Remove-Item -LiteralPath $path
        $resource = Join-Path $root 'resource.json'
        if (Test-Path -LiteralPath $resource) { Remove-Item -LiteralPath $resource }
        if (@(Get-ChildItem -LiteralPath $root -Force).Count -eq 0) { Remove-Item -LiteralPath $root }
    }
}

function Test-PhenixPairReady($Desired, $Local, $Peer, $Incoming) {
    if ($Local.ContextStatus -ne 'RUNNING' -or $Peer.ContextStatus -ne 'RUNNING') { return $false }
    $otherRole = 'Master'
    if ($Desired.role -eq 'Master') { $otherRole = 'Backup' }
    if ($Local.RedundancyStatus -ne $Desired.role -or $Peer.RedundancyStatus -ne $otherRole) { return $false }
    if ($Local.RedundantState -ne 'Good' -or $Peer.RedundantState -ne 'Good') { return $false }
    $levels = @($Local.RedundantNodeActiveStatus, $Peer.RedundantNodeActiveStatus) | Sort-Object
    if (($levels -join ',') -ne 'Active,Cold') { return $false }
    if ($Desired.role -eq 'Master' -and (-not $Incoming -or $Incoming.config.securityStatus -ne 'Approved')) { return $false }
    return @(Get-NetTCPConnection -State Established | Where-Object {
        $_.RemoteAddress -eq $Desired.peer_ip -and ($_.RemotePort -eq $Desired.port -or $_.LocalPort -eq $Desired.port)
    }).Count -gt 0
}

function Invoke-PhenixRedundancy(
    $Desired,
    $Data = 'C:\Program Files\Inductive Automation\Ignition\data',
    $StateRoot = 'C:\phenix'
) {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    $deadline = [DateTime]::UtcNow.AddSeconds($Desired.timeout)
    $statusPath = Join-Path $StateRoot 'ignition-redundancy-status.json'
    $statePath = Join-Path $StateRoot 'ignition-redundancy-state.json'
    $step = 'restore-readiness'
    $result = @{run_id=$Desired.run_id; hostname=$Desired.hostname; role=$Desired.role; status='starting'; step=$step}
    try {
        Write-PhenixJson $statusPath $result
        $previous = $null
        if (Test-Path -LiteralPath $statePath) {
            $previous = Get-Content -LiteralPath $statePath -Raw | ConvertFrom-Json
            if ($previous.marker -ne 'phenix-ignition-redundancy-v1') { throw 'Unrecognized redundancy ownership state' }
        }
        do {
            Get-PhenixRemaining $deadline | Out-Null
            try { $local = Get-PhenixGatewayInfo 'localhost' $Desired $deadline }
            catch [Net.WebException] {
                Start-Sleep -Seconds $Desired.poll_interval
                continue
            }
            if ($local.ContextStatus -eq 'RUNNING' -and @(Get-ChildItem -LiteralPath $Data -Filter '__restore_*.gwbk').Count -eq 0) { break }
            Start-Sleep -Seconds $Desired.poll_interval
        } while ($true)

        $step = 'service-stop'
        Stop-PhenixIgnition $deadline
        $state = [pscustomobject]@{
            marker='phenix-ignition-redundancy-v1'; instance=''; backup_uuid=''
            role=$Desired.role; peer=$Desired.peer; incoming=@()
        }
        if ($previous) {
            $state.instance = $previous.instance
            $state.backup_uuid = $previous.backup_uuid
            if ($previous.peer -ne $Desired.peer -or $previous.role -ne $Desired.role -or $Desired.role -eq 'Independent') {
                Remove-PhenixIncoming $Data $previous.incoming
            } else { $state.incoming = @($previous.incoming) }
        }
        if ($Desired.role -eq 'Backup') {
            $step = 'backup-identity'
            $instance = [string](Get-CimInstance Win32_ComputerSystemProduct).UUID
            $uuid = [Guid]::Empty
            if (-not [Guid]::TryParse($instance, [ref]$uuid) -or $uuid -eq [Guid]::Empty) { throw 'VM has no valid SMBIOS UUID for stable backup identity' }
            Set-PhenixBackupIdentity $Data $state $instance
            Write-PhenixJson $statePath $state
        }
        $step = 'native-configuration'
        Set-PhenixRedundancySettings $Data $Desired
        $step = 'firewall'
        Set-PhenixPeerFirewall $Desired
        Write-PhenixJson $statePath $state
        Start-Service -Name Ignition

        $step = 'gateway-readiness'
        while ($true) {
            Get-PhenixRemaining $deadline | Out-Null
            try {
                $step = 'gateway-readiness'
                $local = Get-PhenixGatewayInfo 'localhost' $Desired $deadline
                if ($Desired.role -eq 'Independent') {
                    if ($local.ContextStatus -eq 'RUNNING' -and $local.RedundancyStatus -eq 'Independent') {
                        $result.status = 'removed'
                        break
                    }
                    Start-Sleep -Seconds $Desired.poll_interval
                    continue
                }
                if ($Desired.role -eq 'Backup' -and $local.ContextStatus -eq 'RUNNING') {
                    $identityPath = Join-Path $Data 'config\local\ignition\gateway-network\uuid.txt'
                    if ((Get-Content -LiteralPath $identityPath -Raw).Trim() -ne $state.backup_uuid) {
                        $step = 'backup-identity-after-restore'
                        Stop-PhenixIgnition $deadline
                        Set-PhenixBackupIdentity $Data $state $instance
                        Set-PhenixRedundancySettings $Data $Desired
                        Write-PhenixJson $statePath $state
                        Start-Service -Name Ignition
                        Start-Sleep -Seconds $Desired.poll_interval
                        continue
                    }
                }
                $step = 'peer-readiness'
                $peer = Get-PhenixGatewayInfo $Desired.peer_ip $Desired $deadline
                if ($local.ContextStatus -ne 'RUNNING' -or $peer.ContextStatus -ne 'RUNNING') {
                    Start-Sleep -Seconds $Desired.poll_interval
                    continue
                }
                $step = 'peer-certificate'
                $certificate = Get-PhenixPeerCertificate $Desired $deadline
                try {
                    $pending = @(Get-PhenixPendingCertificates $Data $certificate.Thumbprint)
                    $incoming = $null
                    if ($Desired.role -eq 'Master') {
                        $step = 'incoming-approval'
                        if (-not $peer.PlatformName) { throw 'Peer gateway-info has no platform name' }
                        $incoming = Find-PhenixIncoming $Data $peer.PlatformName
                    }
                    if ($incoming -and $incoming.config.securityStatus -notin @('PendingApproval', 'Approved')) {
                        throw 'Incoming peer connection is denied or unsupported'
                    }
                    if ($pending.Count -gt 0 -or ($incoming -and $incoming.config.securityStatus -eq 'PendingApproval')) {
                        Stop-PhenixIgnition $deadline
                        Approve-PhenixCertificates $pending $certificate
                        if ($incoming) { Approve-PhenixIncoming $incoming }
                        Write-Host ("[ IGNITION REDUNDANCY ] {0}: approved proposed peer certificate {1}" -f $Desired.hostname, $certificate.Thumbprint)
                        if ($incoming) {
                            $state.incoming = @([pscustomobject]@{id=$incoming.id; connection_id=$incoming.config.connectionId})
                        }
                        Write-PhenixJson $statePath $state
                        Start-Service -Name Ignition
                    } else {
                        $step = 'native-sync'
                        if (-not (Test-PhenixPairReady $Desired $local $peer $incoming)) {
                            Start-Sleep -Seconds $Desired.poll_interval
                            continue
                        }
                        if ($incoming) {
                            $state.incoming = @([pscustomobject]@{id=$incoming.id; connection_id=$incoming.config.connectionId})
                            Write-PhenixJson $statePath $state
                        }
                        $result.status = 'ready'
                        break
                    }
                } finally { $certificate.Dispose() }
            } catch [Net.WebException] {
                Write-Host '[ IGNITION REDUNDANCY ] Waiting for native gateway-info'
            } catch [Net.Sockets.SocketException] {
                Write-Host '[ IGNITION REDUNDANCY ] Waiting for peer TLS listener'
            } catch [Security.Authentication.AuthenticationException] {
                Write-Host '[ IGNITION REDUNDANCY ] Waiting for proposed peer certificate'
            } catch [TimeoutException] {
                Get-PhenixRemaining $deadline | Out-Null
                Write-Host '[ IGNITION REDUNDANCY ] Retrying peer connection within setup deadline'
            }
            Start-Sleep -Seconds $Desired.poll_interval
        }
        $result.step = $result.status
        Write-PhenixJson $statusPath $result
        Write-Host ("[ IGNITION REDUNDANCY ] {0}: {1}" -f $Desired.hostname, $result.status)
    } catch {
        $result.status = 'failed'
        $result.step = $step
        $result.error_type = $_.Exception.GetType().Name
        Write-PhenixJson $statusPath $result
        Write-Host ("[ IGNITION REDUNDANCY ] {0}: {1}: {2}" -f $Desired.hostname, $step, $_.Exception.Message)
        throw
    }
}
