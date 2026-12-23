"""Pair validation, reconciliation, and offline Windows bootstrap behavior."""

import base64
import json
import re
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from box import Box

from phenix_apps.apps.ignition.app import TEMPLATES_DIR, Ignition
from phenix_apps.apps.ignition.redundancy import (
    IgnitionMetadata,
    ManagedGateway,
    read_manifest,
    resolve_pairs,
    write_manifest,
)
from phenix_apps.common.metadata import parse_metadata
from phenix_apps.testing.readme import readme_yaml

pytestmark = pytest.mark.app_class(cls=Ignition, name="ignition")


def gateway(name, ip, **metadata):
    return Box(
        {
            "hostname": name,
            "metadata": {"type": "gateway", **metadata},
            "topology": {
                "general": {"hostname": name, "snapshot": True},
                "hardware": {"os_type": "windows"},
                "network": {
                    "interfaces": [{"name": "eth0", "type": "ethernet", "address": ip}]
                },
            },
        }
    )


def metadata(**overrides):
    return {
        "redundancy": [{"master": "OT-scada", "backup": "OT-scada-backup", **overrides}]
    }


def configure_app(app, **backup_config):
    app.app_dir = Path(app.app_dir)
    hosts = [
        gateway("OT-scada", "192.0.2.1"),
        gateway("OT-scada-backup", "192.0.2.2", **backup_config),
    ]
    app.metadata = Box(metadata())
    app.extract_nodes_type.side_effect = lambda role: hosts if role == "gateway" else []
    app.extract_node.side_effect = lambda name: next(
        (host.topology for host in hosts if host.hostname == name), None
    )
    return hosts


@pytest.mark.parametrize(
    "override",
    [
        {"backup": "OT-scada"},
        {"port": "8060"},
        {"port": True},
        {"port": 0},
        {"timeout": 0},
        {"timeout": "300"},
        {"client_grace": 0},
        {"client_grace": "600"},
        {"client_grace": True},
        {"command_grace": 0},
        {"command_grace": "60"},
        {"command_grace": True},
        {"poll_interval": 0},
        {"web_port": 65536},
        {"master": "../unsafe"},
        {"master_interface": "eth0;whoami"},
    ],
)
def test_invalid_pair_metadata_is_rejected(override):
    with pytest.raises(ValueError, match="invalid metadata"):
        parse_metadata(IgnitionMetadata, metadata(**override), "ignition", "app")


def test_overlapping_pairs_are_rejected_case_insensitively():
    value = metadata()
    value["redundancy"].append({"master": "ot-SCADA", "backup": "other-gateway"})
    with pytest.raises(ValueError, match="more than one role"):
        parse_metadata(IgnitionMetadata, value, "ignition", "app")


def test_multiple_independent_pairs():
    value = metadata()
    value["redundancy"].append({"master": "master-2", "backup": "backup-2"})
    hosts = {
        name: gateway(name, f"192.0.2.{index}")
        for index, name in enumerate(
            ("OT-scada", "OT-scada-backup", "master-2", "backup-2"), 1
        )
    }
    desired = resolve_pairs(
        parse_metadata(IgnitionMetadata, value, "ignition", "app"), hosts
    )
    assert {name: item.peer for name, item in desired.items()} == {
        "OT-scada": "OT-scada-backup",
        "OT-scada-backup": "OT-scada",
        "master-2": "backup-2",
        "backup-2": "master-2",
    }


def test_readme_redundancy_example_is_valid():
    examples = readme_yaml(TEMPLATES_DIR.parent / "README.md", "Spec / Configuration")
    app = next(
        value[0]
        for value in examples
        if isinstance(value, list) and "redundancy" in value[0].get("metadata", {})
    )
    config = parse_metadata(IgnitionMetadata, app["metadata"], "ignition", "app")
    hosts = {
        entry["hostname"]: gateway(entry["hostname"], f"192.0.2.{index}")
        for index, entry in enumerate(app["hosts"], 1)
    }
    assert set(resolve_pairs(config, hosts)) == {"OT-scada", "OT-scada-backup"}


@pytest.mark.parametrize("missing", ["host", "topology", "windows", "snapshot"])
def test_pair_requires_present_injectable_windows_hosts(mock_app, missing):
    hosts = configure_app(mock_app)
    if missing == "host":
        hosts.pop()
    elif missing == "topology":
        hosts[1].topology = None
    elif missing == "windows":
        hosts[1].topology.hardware.os_type = "linux"
    else:
        hosts[1].topology.general.snapshot = False
    with pytest.raises(ValueError, match="gateway"):
        mock_app._prepare_redundancy(hosts)
    mock_app.add_inject.assert_not_called()


def test_multinic_requires_selector_and_uses_selected_address(mock_app):
    hosts = configure_app(mock_app)
    hosts[1].topology.network.interfaces.append(
        Box({"name": "eth1", "address": "198.51.100.2"})
    )
    with pytest.raises(ValueError, match="select its interface"):
        mock_app._prepare_redundancy(hosts)
    mock_app.metadata = Box(metadata(backup_interface="eth1"))
    desired = mock_app._prepare_redundancy(hosts)
    assert desired["OT-scada"].peer_ip == "198.51.100.2"
    assert desired["OT-scada-backup"].local_ip == "198.51.100.2"


@pytest.mark.parametrize("ip", ["192.0.2.1", "127.0.0.1", "0.0.0.0", "224.0.0.1"])
def test_unusable_or_identical_peer_addresses(mock_app, ip):
    hosts = configure_app(mock_app)
    hosts[1].topology.network.interfaces[0].address = ip
    with pytest.raises(ValueError, match="IP"):
        mock_app._prepare_redundancy(hosts)


def test_peer_addresses_must_use_the_same_ip_version(mock_app):
    hosts = configure_app(mock_app)
    hosts[1].topology.network.interfaces[0].address = "2001:db8::2"
    with pytest.raises(ValueError, match="same IP version"):
        mock_app._prepare_redundancy(hosts)


@pytest.mark.parametrize(
    "config",
    [
        {"connected_rtus": ["rtu-1"]},
        {"gwbk": "/restore.gwbk"},
        {"api": True},
        {"historian": {"ip": "192.0.2.3", "user": "ignition", "database": "db"}},
        {"connected_rtus": ["rtu-1"], "perspective": True},
    ],
)
def test_backup_cannot_be_independently_configured(mock_app, config):
    hosts = configure_app(mock_app, **config)
    with pytest.raises(ValueError, match="native redundancy synchronize"):
        mock_app._prepare_redundancy(hosts)


def test_pair_only_gateways_get_bootstrap_and_no_device_trees(mock_app):
    configure_app(mock_app)
    mock_app.pre_start()
    desired = read_manifest(mock_app._redundancy_manifest)
    assert desired["OT-scada-backup"].role == "Backup"
    for name, item in desired.items():
        directory = Path(mock_app.app_dir, name)
        assert not (directory / "devices").exists()
        script = (directory / "99-ignition-redundancy.ps1").read_text()
        payload = re.search(r"FromBase64String\('([^']+)'\)", script).group(1)
        assert json.loads(base64.b64decode(payload)) == item.model_dump(mode="json")
        assert (
            "service did not stop before gateway restore"
            in (directory / "98-ignition.ps1").read_text()
        )
    assert {
        call.kwargs["inject"]["dst"] for call in mock_app.add_inject.call_args_list
    } == {
        "/phenix/startup/98-ignition.ps1",
        "/phenix/startup/99-ignition-redundancy.ps1",
        "/phenix/ignition-redundancy.ps1",
        "/phenix/ignition-redundancy-check.ps1",
    }


def test_master_gwbk_is_staged_before_pair_bootstrap(mock_app, tmp_path):
    hosts = configure_app(mock_app)
    gwbk = tmp_path / "master.gwbk"
    gwbk.write_bytes(b"fixture")
    hosts[0].metadata.gwbk = str(gwbk)
    mock_app.pre_start()
    calls = mock_app.add_inject.call_args_list
    destinations = [c.kwargs["inject"]["dst"] for c in calls]
    assert destinations.index("/restore.gwbk") < destinations.index(
        "/phenix/startup/99-ignition-redundancy.ps1"
    )


def test_removal_retains_cleanup_receipt_across_failed_start(mock_app):
    hosts = configure_app(mock_app)
    mock_app.pre_start()
    mock_app.metadata = Box({})
    # A former member is no longer listed as an app host, but remains a VM.
    mock_app.extract_nodes_type.side_effect = lambda role: []
    mock_app.pre_start()
    saved = read_manifest(mock_app._redundancy_manifest)
    assert {item.role for item in saved.values()} == {"Independent"}
    assert {item.peer for item in saved.values()} == {None}
    mock_app.pre_start()
    assert set(read_manifest(mock_app._redundancy_manifest)) == {
        host.hostname for host in hosts
    }


def test_pair_change_replaces_current_members_and_cleans_former_backup(mock_app):
    hosts = configure_app(mock_app)
    mock_app.pre_start()
    hosts.append(gateway("backup-new", "192.0.2.3"))
    mock_app.metadata = Box(metadata(backup="backup-new"))
    mock_app.pre_start()
    saved = read_manifest(mock_app._redundancy_manifest)
    assert saved["OT-scada"].peer == "backup-new"
    assert saved["OT-scada-backup"].role == "Independent"
    assert saved["backup-new"].role == "Backup"


def test_missing_former_vm_does_not_require_cleanup(mock_app):
    hosts = configure_app(mock_app)
    mock_app.pre_start()
    hosts.pop()
    mock_app.metadata = Box({})
    desired = mock_app._prepare_redundancy(hosts)
    assert set(desired) == {"OT-scada"}


def guest_results(mock_app, mocker, **changes):
    saved = read_manifest(mock_app._redundancy_manifest)
    mocker.patch("phenix_apps.apps.ignition.app.utils.mm_cc_filter")

    def result(mm, host, command, **kwargs):
        item = saved[host]
        status = {
            "run_id": str(item.run_id),
            "hostname": host,
            "role": item.role,
            "status": "removed" if item.role == "Independent" else "ready",
            **changes,
        }
        return {"exitcode": 0, "stdout": json.dumps(status)}

    return mocker.patch(
        "phenix_apps.apps.ignition.app.utils.mm_exec_wait", side_effect=result
    )


def test_post_start_reads_results_without_certificate_transfer(mock_app, mocker):
    configure_app(mock_app)
    mock_app.pre_start()
    mock_app.dryrun = False
    execute = guest_results(mock_app, mocker)
    mock_app.post_start()
    assert execute.call_count == 2
    assert all(
        "ignition-redundancy-check.ps1" in call.args[2]
        for call in execute.call_args_list
    )
    assert all(call.kwargs["client_grace"] == 600 for call in execute.call_args_list)
    assert all(call.kwargs["timeout"] == 362 for call in execute.call_args_list)


def test_post_start_allows_command_overhead_separately_from_guest_timeout(
    mock_app, mocker
):
    configure_app(mock_app)
    mock_app.metadata = Box(
        metadata(timeout=40, client_grace=900, command_grace=75, poll_interval=3)
    )
    mock_app.pre_start()
    mock_app.dryrun = False
    execute = guest_results(mock_app, mocker)
    mock_app.post_start()
    assert all(
        call.kwargs["client_grace"] == 900
        and call.kwargs["timeout"] == 118
        and "-Timeout 40 " in call.args[2]
        for call in execute.call_args_list
    )


def test_legacy_manifest_without_grace_fields_loads(mock_app):
    configure_app(mock_app)
    mock_app.pre_start()
    path = mock_app._redundancy_manifest
    entries = json.loads(path.read_text())
    for entry in entries:
        entry.pop("client_grace")
        entry.pop("command_grace")
    path.write_text(json.dumps(entries))
    assert all(item.client_grace == 600 for item in read_manifest(path).values())
    assert all(item.command_grace == 60 for item in read_manifest(path).values())
    assert mock_app.post_start() is None


@pytest.mark.parametrize(
    "changes",
    [
        {"run_id": str(uuid4())},
        {"status": "starting"},
        {"status": "failed", "step": "incoming-approval"},
        {"role": "Independent"},
        {"hostname": "other-gateway"},
    ],
)
def test_post_start_rejects_stale_or_failed_results(mock_app, mocker, changes):
    configure_app(mock_app)
    mock_app.pre_start()
    mock_app.dryrun = False
    guest_results(mock_app, mocker, **changes)
    with pytest.raises(RuntimeError, match="setup failed"):
        mock_app.post_start()
    assert len(read_manifest(mock_app._redundancy_manifest)) == 2


@pytest.mark.parametrize(
    "changes", [{"timeout": 400}, {"client_grace": 900}, {"command_grace": 120}]
)
def test_changed_yaml_cannot_verify_old_bootstrap(mock_app, changes):
    configure_app(mock_app)
    mock_app.pre_start()
    mock_app.metadata = Box(metadata(**changes))
    with pytest.raises(ValueError, match="changed after pre-start"):
        mock_app.post_start()


def test_successful_removal_drops_only_owned_injections(mock_app, mocker):
    hosts = configure_app(mock_app)
    mock_app.pre_start()
    for host in hosts:
        host.topology.injections = [
            {
                "src": str(
                    Path(mock_app.app_dir, host.hostname, "99-ignition-redundancy.ps1")
                ),
                "dst": "/phenix/startup/99-ignition-redundancy.ps1",
            },
            {"src": "/user/start.ps1", "dst": "/phenix/startup/user.ps1"},
        ]
    mock_app.metadata = Box({})
    mock_app.pre_start()
    mock_app.dryrun = False
    guest_results(mock_app, mocker)
    mock_app.post_start()
    assert read_manifest(mock_app._redundancy_manifest) == {}
    assert all(
        host.topology.injections
        == [{"src": "/user/start.ps1", "dst": "/phenix/startup/user.ps1"}]
        for host in hosts
    )


def test_corrupt_manifest_is_not_silently_discarded(tmp_path):
    path = tmp_path / "redundancy.json"
    path.write_text("invalid")
    with pytest.raises(ValueError, match="manifest cannot be read"):
        read_manifest(path)


def test_manifest_roundtrip_and_duplicate_rejection(tmp_path):
    path = tmp_path / "redundancy.json"
    item = ManagedGateway(hostname="OT-scada", role="Master")
    write_manifest(path, {"OT-scada": item})
    assert read_manifest(path) == {"OT-scada": item}
    path.write_text(json.dumps([item.model_dump(mode="json")] * 2))
    with pytest.raises(ValueError, match="duplicate gateways"):
        read_manifest(path)


@pytest.fixture
def powershell():
    executable = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not executable:
        pytest.skip("PowerShell is required for offline Windows helper tests")
    return executable


def run_powershell(powershell, script, tmp_path):
    library = TEMPLATES_DIR / "ignition-redundancy.ps1"
    prefix = f"$ErrorActionPreference='Stop'; . '{library}'; $root='{tmp_path}'; "
    encoded = base64.b64encode((prefix + script).encode("utf-16-le")).decode()
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_windows_backup_identity_is_stable_and_repairs_restore(powershell, tmp_path):
    output = run_powershell(
        powershell,
        r"""
function Get-Service { [pscustomobject]@{Status='Stopped'} }
$dir=Join-Path $root 'config/local/ignition/gateway-network'
New-Item -ItemType Directory -Path $dir -Force | Out-Null
$path=Join-Path $dir 'uuid.txt'
$original=[Guid]::NewGuid().ToString()
[IO.File]::WriteAllText($path,$original)
$instance=[Guid]::NewGuid().ToString()
$state=[pscustomobject]@{instance='';backup_uuid=''}
Set-PhenixBackupIdentity $root $state $instance
$assigned=(Get-Content $path -Raw)
if($assigned -eq $original){throw 'Cloned identity was not replaced'}
Set-PhenixBackupIdentity $root $state $instance
if((Get-Content $path -Raw) -ne $assigned){throw 'Identity rotated on retry'}
[IO.File]::WriteAllText($path,$original)
Set-PhenixBackupIdentity $root $state $instance
if((Get-Content $path -Raw) -ne $assigned){throw 'Restore was not repaired'}
Set-PhenixBackupIdentity $root $state ([Guid]::NewGuid().ToString())
if((Get-Content $path -Raw) -eq $assigned){throw 'New VM retained cloned marker'}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_refuses_identity_write_while_service_running(powershell, tmp_path):
    output = run_powershell(
        powershell,
        r"""
function Get-Service { [pscustomobject]@{Status='Running'} }
$state=[pscustomobject]@{instance='';backup_uuid=''}
try {
    Set-PhenixBackupIdentity $root $state ([Guid]::NewGuid().ToString())
    throw 'Unexpected write'
} catch {
    if($_.Exception.Message -notmatch 'must be stopped'){throw}
}
if(Test-Path (Join-Path $root 'config')){throw 'Files changed'}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_native_settings_preserve_policy_and_unrelated_keys(
    powershell, tmp_path
):
    output = run_powershell(
        powershell,
        r"""
function Get-Service { [pscustomobject]@{Status='Stopped'} }
$dir=Join-Path $root 'config/resources/core/ignition/gateway-network-settings'
New-Item -ItemType Directory -Path $dir -Force | Out-Null
$ganPath=Join-Path $dir 'config.json'
Write-PhenixJson $ganPath @{securityPolicy='ApprovedOnly';whitelist=@('other');receiveQueueMax=42}
$xmlPath=Join-Path $root 'redundancy.xml'
[IO.File]::WriteAllText($xmlPath,'<?xml version="1.0"?><!DOCTYPE properties SYSTEM "http://java.sun.com/dtd/properties.dtd"><properties><entry key="unrelated">keep</entry></properties>')
$desired=[pscustomobject]@{role='Backup';local_ip='192.0.2.2';peer_ip='192.0.2.1';port=8060}
Set-PhenixRedundancySettings $root $desired
$text=Get-Content $xmlPath -Raw
if($text -notmatch '<!DOCTYPE properties SYSTEM "http://java.sun.com/dtd/properties.dtd">'){throw 'Invalid Java properties DOCTYPE'}
$xml=[xml](Get-Content $xmlPath -Raw)
$values=@{}
foreach($entry in $xml.properties.entry){$values[$entry.key]=$entry.InnerText}
if($values['redundancy.noderole'] -ne 'Backup' -or $values['redundancy.gan.host'] -ne '192.0.2.1'){throw 'Wrong native settings'}
if($values['unrelated'] -ne 'keep'){throw 'Unrelated XML lost'}
$gan=Get-Content $ganPath -Raw|ConvertFrom-Json
if($gan.securityPolicy -ne 'ApprovedOnly' -or -not $gan.requireSSL -or -not $gan.requireTwoWayAuth -or $gan.receiveQueueMax -ne 42 -or $gan.whitelist[0] -ne 'other'){throw 'Policy or unrelated settings changed'}
$desired.role='Independent'
Set-PhenixRedundancySettings $root $desired
$xml=[xml](Get-Content $xmlPath -Raw)
$role=$xml.properties.entry|Where-Object{$_.key -eq 'redundancy.noderole'}
$hostEntry=$xml.properties.entry|Where-Object{$_.key -eq 'redundancy.gan.host'}
if($role.InnerText -ne 'Independent' -or $hostEntry.InnerText -ne ''){throw 'Pair was not removed'}
if((Get-Content $xmlPath -Raw) -notmatch '<!DOCTYPE properties SYSTEM "http://java.sun.com/dtd/properties.dtd">'){throw 'Invalid DOCTYPE on retry'}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_native_settings_create_java_properties_document(powershell, tmp_path):
    output = run_powershell(
        powershell,
        r"""
function Get-Service { [pscustomobject]@{Status='Stopped'} }
$desired=[pscustomobject]@{role='Independent'}
Set-PhenixRedundancySettings $root $desired
$text=Get-Content (Join-Path $root 'redundancy.xml') -Raw
if($text -notmatch '<!DOCTYPE properties SYSTEM "http://java.sun.com/dtd/properties.dtd">'){throw 'Invalid Java properties DOCTYPE'}
if(([xml]$text).properties.entry[0].InnerText -ne 'Independent'){throw 'Wrong role'}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_native_settings_reject_unexpected_doctype(powershell, tmp_path):
    output = run_powershell(
        powershell,
        r"""
function Get-Service { [pscustomobject]@{Status='Stopped'} }
$path=Join-Path $root 'redundancy.xml'
$original='<?xml version="1.0"?><!DOCTYPE properties SYSTEM "http://example.invalid/unexpected.dtd"><properties/>'
[IO.File]::WriteAllText($path,$original)
try {
    Set-PhenixRedundancySettings $root ([pscustomobject]@{role='Independent'})
    throw 'Unexpected DOCTYPE accepted'
} catch {
    if($_.Exception.Message -notmatch 'Invalid native redundancy.xml DOCTYPE'){throw}
}
if([IO.File]::ReadAllText($path) -ne $original){throw 'Invalid document changed'}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_incoming_approval_is_scoped_and_detects_ambiguity(
    powershell, tmp_path
):
    output = run_powershell(
        powershell,
        r"""
function Get-Service { [pscustomobject]@{Status='Stopped'} }
$gan=Join-Path $root 'config/local/ignition/gateway-network'
New-Item -ItemType Directory -Path $gan -Force|Out-Null
[IO.File]::WriteAllText((Join-Path $gan 'uuid.txt'),[Guid]::NewGuid().ToString())
$incomingRoot=Join-Path $root 'config/resources/core/ignition/gateway-network-incoming'
foreach($name in @('peer-backup','peer-backup-other')){
    $dir=Join-Path $incomingRoot $name
    New-Item -ItemType Directory -Path $dir -Force|Out-Null
    Write-PhenixJson (Join-Path $dir 'config.json') @{connectionId=($name+'|'+[Guid]::NewGuid());securityStatus='PendingApproval';other='keep'}
}
$incoming=Find-PhenixIncoming $root 'peer'
Approve-PhenixIncoming $incoming
$approved=Get-Content $incoming.path -Raw|ConvertFrom-Json
if($approved.securityStatus -ne 'Approved' -or $approved.other -ne 'keep'){throw 'Approval failed'}
$unrelatedPath=Join-Path $incomingRoot 'peer-backup-other/config.json'
if((Get-Content $unrelatedPath -Raw|ConvertFrom-Json).securityStatus -ne 'PendingApproval'){throw 'Unrelated peer approved'}
$duplicate=Join-Path $incomingRoot 'duplicate'
New-Item -ItemType Directory -Path $duplicate|Out-Null
Write-PhenixJson (Join-Path $duplicate 'config.json') @{connectionId=('peer|'+[Guid]::NewGuid());securityStatus='PendingApproval'}
try {Find-PhenixIncoming $root 'peer'|Out-Null;throw 'Ambiguity ignored'} catch {if($_.Exception.Message -notmatch 'Ambiguous'){throw}}
Remove-PhenixIncoming $root @([pscustomobject]@{id=$incoming.id;connection_id=$approved.connectionId})
if(Test-Path $incoming.path){throw 'Managed peer not removed'}
if(-not(Test-Path $unrelatedPath)){throw 'Unrelated peer removed'}
$legacy=Find-PhenixIncoming $root 'peer'
if($legacy.id -ne 'duplicate'){throw 'Exact peer name not matched'}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_native_good_state_alone_is_not_ready(powershell, tmp_path):
    output = run_powershell(
        powershell,
        r"""
function Get-NetTCPConnection { @() }
$desired=[pscustomobject]@{role='Master';peer_ip='192.0.2.2';port=8060}
$local=@{ContextStatus='RUNNING';RedundancyStatus='Master';RedundantState='Good';RedundantNodeActiveStatus='Active'}
$peer=@{ContextStatus='RUNNING';RedundancyStatus='Backup';RedundantState='Good';RedundantNodeActiveStatus='Cold'}
$incoming=[pscustomobject]@{config=[pscustomobject]@{securityStatus='Approved'}}
if(Test-PhenixPairReady $desired $local $peer $incoming){throw 'No socket accepted'}
function Get-NetTCPConnection { [pscustomobject]@{RemoteAddress='192.0.2.2';RemotePort=65000;LocalPort=8060} }
if(-not(Test-PhenixPairReady $desired $local $peer $incoming)){throw 'Healthy pair rejected'}
$peer.RedundantState='OutOfDate'
if(Test-PhenixPairReady $desired $local $peer $incoming){throw 'Unsynchronized pair accepted'}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_firewall_updates_only_owned_rules(powershell, tmp_path):
    output = run_powershell(
        powershell,
        r"""
$script:rules=@{}
$script:calls=@()
function Get-NetFirewallRule { $script:rules.Values }
function New-NetFirewallRule {
    param($Name,$DisplayName,$Group,$Direction,$Enabled,$Action,$Profile,$Protocol,$LocalAddress,$RemoteAddress,$LocalPort,$RemotePort)
    $script:rules[$Name]=[pscustomobject]@{Name=$Name;Group=$Group}
    $script:calls+=@{operation='new';local=$LocalAddress;remote=$RemoteAddress;localPort=$LocalPort;remotePort=$RemotePort}
}
function Set-NetFirewallRule {
    param($Name,$Direction,$Enabled,$Action,$Profile,$Protocol,$LocalAddress,$RemoteAddress,$LocalPort,$RemotePort)
    $script:calls+=@{operation='set';local=$LocalAddress;remote=$RemoteAddress;localPort=$LocalPort;remotePort=$RemotePort}
}
function Remove-NetFirewallRule {
    param([Parameter(ValueFromPipeline=$true)]$InputObject)
    process {$script:rules.Remove($InputObject.Name)}
}
$script:rules['unrelated']=[pscustomobject]@{Name='unrelated';Group='User'}
$desired=[pscustomobject]@{role='Master';local_ip='192.0.2.1';peer_ip='192.0.2.2';port=8060}
Set-PhenixPeerFirewall $desired
Set-PhenixPeerFirewall $desired
if(($script:calls.operation -join ',') -ne 'new,new,set,set'){throw 'Rules not idempotent'}
if(@($script:calls|Where-Object{$_.local -ne '192.0.2.1' -or $_.remote -ne '192.0.2.2'}).Count){throw 'Rules not peer scoped'}
$desired.role='Independent'
Set-PhenixPeerFirewall $desired
if($script:rules.Count -ne 1 -or -not $script:rules.ContainsKey('unrelated')){throw 'Unrelated rule removed'}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_gateway_info_decodes_native_binary_response(powershell, tmp_path):
    output = run_powershell(
        powershell,
        r"""
function Invoke-WebRequest {
    [pscustomobject]@{Content=[Text.Encoding]::UTF8.GetBytes($script:response)}
}
$desired=[pscustomobject]@{request_timeout=5;web_port=8088}
$script:response='ContextStatus=RUNNING;Version=8.3.1;PlatformName=peer=test;RedundancyStatus=Backup;RedundantState=Good;RedundantNodeActiveStatus=Cold;'
$info=Get-PhenixGatewayInfo 'localhost' $desired ([DateTime]::UtcNow.AddSeconds(30))
if($info.RedundancyStatus -ne 'Backup' -or $info.PlatformName -ne 'peer=test'){throw 'Native status was not decoded'}
foreach($case in @(
    @{response='ContextStatus=RUNNING;Version=8.3.1;ContextStatus=RUNNING';error='Ambiguous native gateway-info response'},
    @{response='Version=8.3.1';error='Invalid native gateway-info response'},
    @{response='ContextStatus=RUNNING;Version=8.1.1';error='Ignition redundancy requires Ignition 8.3'}
)) {
    $script:response=$case.response
    try { Get-PhenixGatewayInfo 'localhost' $desired ([DateTime]::UtcNow.AddSeconds(30)); throw 'Expected an error' }
    catch { if($_.Exception.Message -ne $case.error){throw} }
}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_service_stop_uses_bounded_wait(powershell, tmp_path):
    output = run_powershell(
        powershell,
        r"""
$script:service=[pscustomobject]@{Status='Running'}
$script:service | Add-Member ScriptMethod Stop { $this.Status='StopPending' }
$script:service | Add-Member ScriptMethod WaitForStatus {
    param($status,$timeout)
    if($status -ne 'Stopped' -or $timeout.TotalSeconds -gt 2){throw 'Unbounded stop'}
    $this.Status='Stopped'
}
$script:service | Add-Member ScriptMethod Refresh { }
function Get-Service { $script:service }
function Stop-Service { throw 'Blocking Stop-Service must not be used' }
Stop-PhenixIgnition ([DateTime]::UtcNow.AddSeconds(2))
if($script:service.Status -ne 'Stopped'){throw 'Service was not stopped'}
Stop-PhenixIgnition ([DateTime]::UtcNow.AddSeconds(2))
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_failed_stop_reports_failure_without_identity_changes(
    powershell, tmp_path
):
    output = run_powershell(
        powershell,
        r"""
function Get-PhenixGatewayInfo {
    @{ContextStatus='RUNNING';Version='8.3.1';RedundancyStatus='Independent'}
}
function Stop-PhenixIgnition { throw 'Ignition service did not stop' }
$desired=[pscustomobject]@{run_id='current';hostname='backup';role='Backup';timeout=30;poll_interval=1}
try {Invoke-PhenixRedundancy $desired $root $root;throw 'Stop failure ignored'} catch {if($_.Exception.Message -notmatch 'did not stop'){throw}}
$status=Get-Content (Join-Path $root 'ignition-redundancy-status.json') -Raw|ConvertFrom-Json
if($status.run_id -ne 'current' -or $status.status -ne 'failed' -or $status.step -ne 'service-stop'){throw 'Failure not reported'}
if(Test-Path (Join-Path $root 'ignition-redundancy-state.json')){throw 'Identity state changed after failed stop'}
'OK'
""",
        tmp_path,
    )
    assert output.endswith("OK")


def test_windows_pending_certificate_approval_ignores_unrelated_certificates(
    powershell, tmp_path
):
    output = run_powershell(
        powershell,
        r"""
function Get-Service { [pscustomobject]@{Status='Stopped'} }
function Certificate($name) {
    $rsa=[Security.Cryptography.RSA]::Create(2048)
    $request=[Security.Cryptography.X509Certificates.CertificateRequest]::new(('CN='+$name),$rsa,[Security.Cryptography.HashAlgorithmName]::SHA256,[Security.Cryptography.RSASignaturePadding]::Pkcs1)
    return $request.CreateSelfSigned([DateTimeOffset]::UtcNow.AddDays(-1),[DateTimeOffset]::UtcNow.AddDays(30))
}
$peer=Certificate 'peer'
$other=Certificate 'other'
foreach($side in @('client','server')){
    $dir=Join-Path $root ('config/local/ignition/gateway-network/'+$side+'/security/pki/rejected')
    New-Item -ItemType Directory -Path $dir -Force|Out-Null
    [IO.File]::WriteAllBytes((Join-Path $dir 'peer.der'),$peer.Export([Security.Cryptography.X509Certificates.X509ContentType]::Cert))
    [IO.File]::WriteAllBytes((Join-Path $dir 'other.der'),$other.Export([Security.Cryptography.X509Certificates.X509ContentType]::Cert))
}
$pending=@(Get-PhenixPendingCertificates $root $peer.Thumbprint)
if($pending.Count -ne 2){throw 'Wrong pending certificate selection'}
Approve-PhenixCertificates $pending $peer
foreach($side in @('client','server')){
    $dir=Join-Path $root ('config/local/ignition/gateway-network/'+$side+'/security/pki')
    if(-not(Test-Path (Join-Path $dir ('trusted/certs/'+$peer.Thumbprint+'.der')))){throw 'Peer not trusted'}
    if(-not(Test-Path (Join-Path $dir 'rejected/other.der'))){throw 'Unrelated certificate removed'}
}
if(@(Get-PhenixPendingCertificates $root $peer.Thumbprint).Count){throw 'Approval not idempotent'}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_probe_captures_certificate_without_trusting_tls_handshake(
    powershell, tmp_path
):
    output = run_powershell(
        powershell,
        r"""
Add-Type -TypeDefinition @'
using System;
using System.Net;
using System.Net.Sockets;
using System.Net.Security;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Threading;
public sealed class TestTlsServer : IDisposable {
    private readonly TcpListener listener;
    private readonly Thread thread;
    public readonly X509Certificate2 Certificate;
    public bool Rejected;
    public int Port { get { return ((IPEndPoint)listener.LocalEndpoint).Port; } }
    public TestTlsServer() {
        var rsa = RSA.Create(2048);
        var request = new CertificateRequest("CN=peer", rsa, HashAlgorithmName.SHA256, RSASignaturePadding.Pkcs1);
        Certificate = request.CreateSelfSigned(DateTimeOffset.UtcNow.AddDays(-1), DateTimeOffset.UtcNow.AddDays(1));
        listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        thread = new Thread(() => {
            try {
                using(var client = listener.AcceptTcpClient())
                using(var ssl = new SslStream(client.GetStream())) {
                    try {
                        ssl.AuthenticateAsServer(Certificate, false, SslProtocols.Tls12, false);
                        Rejected = ssl.ReadByte() == -1;
                    }
                    catch(AuthenticationException) { Rejected = true; }
                    catch(System.IO.IOException) { Rejected = true; }
                }
            } catch(SocketException) { }
        });
        thread.IsBackground = true;
        thread.Start();
    }
    public void Dispose() { listener.Stop(); thread.Join(5000); Certificate.Dispose(); }
}
'@
$server=[TestTlsServer]::new()
try {
    $desired=[pscustomobject]@{peer_ip='127.0.0.1';local_ip='127.0.0.1';port=$server.Port;request_timeout=5}
    $certificate=Get-PhenixPeerCertificate $desired ([DateTime]::UtcNow.AddSeconds(20))
    if($certificate.Thumbprint -ne $server.Certificate.Thumbprint){throw 'Wrong certificate observed'}
    $certificate.Dispose()
} finally { $server.Dispose() }
if(-not $server.Rejected){throw 'Probe accepted an untrusted TLS session'}
'OK'
""",
        tmp_path,
    )
    assert output == "OK"


def test_windows_backup_identity_survives_failed_configuration_retry(
    powershell, tmp_path
):
    output = run_powershell(
        powershell,
        r"""
$script:instance=[Guid]::NewGuid().ToString()
$dir=Join-Path $root 'config/local/ignition/gateway-network'
New-Item -ItemType Directory -Path $dir -Force|Out-Null
function Get-Service { [pscustomobject]@{Status='Stopped'} }
function Stop-PhenixIgnition { }
function Get-CimInstance { [pscustomobject]@{UUID=$script:instance} }
function Get-PhenixGatewayInfo { @{ContextStatus='RUNNING';Version='8.3.1'} }
function Set-PhenixRedundancySettings { throw 'Native configuration failed' }
$desired=[pscustomobject]@{run_id='current';hostname='backup';role='Backup';peer='master';timeout=30;poll_interval=1}
$assigned=''
foreach($attempt in 1..2) {
    try {Invoke-PhenixRedundancy $desired $root $root;throw 'Failure ignored'}
    catch {if($_.Exception.Message -notmatch 'Native configuration failed'){throw}}
    $state=Get-Content (Join-Path $root 'ignition-redundancy-state.json') -Raw|ConvertFrom-Json
    $identity=(Get-Content (Join-Path $dir 'uuid.txt') -Raw).Trim()
    if($state.backup_uuid -ne $identity){throw 'Identity was not persisted'}
    if($attempt -eq 1){$assigned=$identity}
    elseif($identity -ne $assigned){throw 'Failed retry rotated identity'}
}
'OK'
""",
        tmp_path,
    )
    assert output.endswith("OK")


def test_windows_bootstrap_repairs_identity_overwritten_by_initial_sync(
    powershell, tmp_path
):
    output = run_powershell(
        powershell,
        r"""
$script:starts=0
$script:assigned=''
$script:instance=[Guid]::NewGuid().ToString()
$dir=Join-Path $root 'config/local/ignition/gateway-network'
New-Item -ItemType Directory -Path $dir -Force|Out-Null
$script:identityPath=Join-Path $dir 'uuid.txt'
[IO.File]::WriteAllText($script:identityPath,[Guid]::NewGuid().ToString())
function Get-Service { [pscustomobject]@{Status='Stopped'} }
function Stop-PhenixIgnition { }
function Get-CimInstance { [pscustomobject]@{UUID=$script:instance} }
function Set-PhenixRedundancySettings { }
function Set-PhenixPeerFirewall { }
function Start-Service {
    $script:starts++
    if($script:starts -eq 1){
        $script:assigned=Get-Content $script:identityPath -Raw
        [IO.File]::WriteAllText($script:identityPath,[Guid]::NewGuid().ToString())
    }
}
function Get-PhenixGatewayInfo {
    param($Address,$Desired,$Deadline)
    $role='Master'
    if($Address -eq 'localhost'){$role='Backup'}
    @{ContextStatus='RUNNING';Version='8.3.1';RedundancyStatus=$role;PlatformName='peer'}
}
function Get-PhenixPeerCertificate {
    $rsa=[Security.Cryptography.RSA]::Create(2048)
    $request=[Security.Cryptography.X509Certificates.CertificateRequest]::new('CN=peer',$rsa,[Security.Cryptography.HashAlgorithmName]::SHA256,[Security.Cryptography.RSASignaturePadding]::Pkcs1)
    $request.CreateSelfSigned([DateTimeOffset]::UtcNow.AddDays(-1),[DateTimeOffset]::UtcNow.AddDays(1))
}
function Get-PhenixPendingCertificates { @() }
function Test-PhenixPairReady { $true }
$desired=[pscustomobject]@{run_id='current';hostname='backup';role='Backup';peer='master';peer_ip='192.0.2.1';timeout=20;poll_interval=1}
Invoke-PhenixRedundancy $desired $root $root
$status=Get-Content (Join-Path $root 'ignition-redundancy-status.json') -Raw|ConvertFrom-Json
if($status.status -ne 'ready' -or $script:starts -ne 2 -or (Get-Content $script:identityPath -Raw) -ne $script:assigned){throw 'Initial-sync identity repair failed'}
'OK'
""",
        tmp_path,
    )
    assert output.endswith("OK")
