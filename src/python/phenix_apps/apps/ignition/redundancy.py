"""Windows redundancy metadata and persisted bootstrap reconciliation."""

import json
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from box import Box
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from phenix_apps.common.metadata import Hostname, Interface, MetadataBlock


class RedundancyPair(MetadataBlock):
    master: Hostname
    backup: Hostname
    master_interface: Interface | None = None
    backup_interface: Interface | None = None
    port: Annotated[int, Field(ge=1, le=65535)] = 8060
    timeout: Annotated[int, Field(ge=1)] = 300
    client_grace: Annotated[int, Field(ge=1)] = 600
    command_grace: Annotated[int, Field(ge=1)] = 60
    poll_interval: Annotated[int, Field(ge=1)] = 2
    request_timeout: Annotated[int, Field(ge=1)] = 5
    web_port: Annotated[int, Field(ge=1, le=65535)] = 8088


class IgnitionMetadata(MetadataBlock):
    redundancy: list[RedundancyPair] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_members(self) -> "IgnitionMetadata":
        seen: set[str] = set()
        for pair in self.redundancy:
            for host in (pair.master, pair.backup):
                if host.casefold() in seen:
                    raise ValueError(
                        f"redundancy gateway '{host}' appears in more than one role"
                    )
                seen.add(host.casefold())
        return self


class ManagedGateway(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    hostname: Hostname
    role: Literal["Master", "Backup", "Independent"]
    peer: Hostname | None = None
    local_ip: str | None = None
    peer_ip: str | None = None
    port: Annotated[int, Field(ge=1, le=65535)] = 8060
    timeout: Annotated[int, Field(ge=1)] = 300
    client_grace: Annotated[int, Field(ge=1)] = 600
    command_grace: Annotated[int, Field(ge=1)] = 60
    poll_interval: Annotated[int, Field(ge=1)] = 2
    request_timeout: Annotated[int, Field(ge=1)] = 5
    web_port: Annotated[int, Field(ge=1, le=65535)] = 8088
    run_id: UUID = Field(default_factory=uuid4)


def validate_gateway(node: Box) -> None:
    hostname = node.general.hostname
    if (
        node.get("external")
        or (node.get("hardware") or {}).get("os_type", "").lower() != "windows"
        or (node.get("general") or {}).get("snapshot") is False
        or "disable-injects" in (node.get("labels") or {})
    ):
        raise ValueError(
            f"ignition redundancy gateway '{hostname}' requires injectable Windows"
        )


def gateway_address(node: Box, interface: str | None) -> str:
    validate_gateway(node)
    hostname = node.general.hostname
    interfaces = (node.get("network") or {}).get("interfaces") or []
    candidates = [
        iface
        for iface in interfaces
        if iface.get("type", "ethernet") == "ethernet"
        and (iface.get("name") == interface if interface else iface.get("address"))
    ]
    if len(candidates) != 1 or not candidates[0].get("address"):
        raise ValueError(
            f"ignition redundancy gateway '{hostname}' requires one addressed "
            f"Ethernet interface; select its interface explicitly"
        )
    address: IPv4Address | IPv6Address = ip_address(candidates[0]["address"])
    if address.is_loopback or address.is_unspecified or address.is_multicast:
        raise ValueError(f"ignition redundancy gateway '{hostname}' has unusable IP")
    return str(address)


def resolve_pairs(
    config: IgnitionMetadata, gateways: dict[str, Box]
) -> dict[str, ManagedGateway]:
    desired: dict[str, ManagedGateway] = {}
    for pair in config.redundancy:
        addresses = []
        for name, interface in (
            (pair.master, pair.master_interface),
            (pair.backup, pair.backup_interface),
        ):
            host = gateways.get(name)
            if host is None or not host.get("topology"):
                raise ValueError(
                    f"ignition redundancy gateway '{name}' must be a gateway "
                    "host present in the topology"
                )
            addresses.append(gateway_address(host.topology, interface))
        if addresses[0] == addresses[1]:
            raise ValueError("ignition redundancy peers must have different IPs")
        if ip_address(addresses[0]).version != ip_address(addresses[1]).version:
            raise ValueError("ignition redundancy peers must use the same IP version")
        members: tuple[tuple[str, str, Literal["Master", "Backup"]], ...] = (
            (pair.master, pair.backup, "Master"),
            (pair.backup, pair.master, "Backup"),
        )
        for index, (name, peer, role) in enumerate(members):
            desired[name] = ManagedGateway(
                hostname=name,
                peer=peer,
                role=role,
                local_ip=addresses[index],
                peer_ip=addresses[1 - index],
                port=pair.port,
                timeout=pair.timeout,
                client_grace=pair.client_grace,
                command_grace=pair.command_grace,
                poll_interval=pair.poll_interval,
                request_timeout=pair.request_timeout,
                web_port=pair.web_port,
            )
    return desired


def read_manifest(path: Path) -> dict[str, ManagedGateway]:
    if not path.exists():
        return {}
    try:
        entries = TypeAdapter(list[ManagedGateway]).validate_json(path.read_text())
    except (ValueError, OSError):
        raise ValueError(
            "ignition redundancy manifest cannot be read; preserve it and "
            "repair the saved bootstrap state"
        ) from None
    if len({item.hostname for item in entries}) != len(entries):
        raise ValueError("ignition redundancy manifest has duplicate gateways")
    return {item.hostname: item for item in entries}


def write_manifest(path: Path, desired: dict[str, ManagedGateway]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps([item.model_dump(mode="json") for item in desired.values()])
    )
    temporary.replace(path)


def same_configuration(
    first: dict[str, ManagedGateway], second: dict[str, ManagedGateway]
) -> bool:
    def active(items: dict[str, ManagedGateway]) -> dict:
        return {
            name: item.model_dump(exclude={"run_id"})
            for name, item in items.items()
            if item.role != "Independent"
        }

    return active(first) == active(second)
