"""Config models and loading."""

import logging
import os
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .logger import LoggingConfig

logger = logging.getLogger(__name__)

DEFAULT_INVENTORY_URL = "https://raw.githubusercontent.com/kism/ansible-playbooks/refs/heads/main/inventory/main.yml"


class Inventory(BaseModel):
    """One ansible inventory to present as a CMDB."""

    model_config = ConfigDict(extra="forbid")

    inventory_url: str = Field(min_length=1)
    schema_mapping: dict[str, str] = Field(min_length=1)


def _default_cmdb() -> dict[str, Inventory]:
    """Example inventory, written out when no config file exists anywhere."""
    return {
        "test_main": Inventory(
            inventory_url=DEFAULT_INVENTORY_URL,
            schema_mapping={"ansible_host": "Hostname", "ansible_host_description": "Description"},
        )
    }


class NetworkConfig(BaseModel):
    """The LAN view: OPNsense's API and an nmap scan, reconciled against the inventories. Web app only."""

    model_config = ConfigDict(extra="forbid")

    opnsense_url: str = Field(min_length=1)  # e.g. https://10.0.0.1, without /api
    api_key: str = Field(min_length=1)
    api_secret: str = Field(min_length=1)
    verify_tls: bool = True
    subnet: str = Field(min_length=1)  # What nmap scans, and what counts as "the LAN" in OPNsense's data
    wan_interface: str = "wan"  # OPNsense's interface keys, as firewall rules name them
    lan_interface: str = "lan"  # A rule naming this as a network ("LAN net") matches every host on the subnet
    # How nmap is run. MACs, the join key, need root: ["sudo", "-n", "nmap"] if the app doesn't run as root.
    nmap_command: list[str] = Field(default_factory=lambda: ["nmap"], min_length=1)
    nmap_args: list[str] = Field(default_factory=lambda: ["-T4", "--top-ports", "1000", "-sV"])
    # Checked on every scanned host after the main scan, on top of every exposed port: "25565/tcp", "6000-6009/udp".
    extra_ports: list[Annotated[str, StringConstraints(pattern=r"^\d+(-\d+)?/(tcp|udp)$")]] = Field(
        default_factory=list
    )
    # The LAN interface (eth0) to also scan each host over IPv6 on: found by multicast ping, scanned on its link-local
    # address for the ports open over IPv4 plus extra_ports, matched up by MAC. Empty means IPv4 only.
    ipv6_interface: str = ""
    interval_seconds: int = Field(default=3600, gt=0)
    unseen_after_days: float = Field(default=3, ge=0)  # How long a reservation goes unanswered before it's flagged
    ip_var: str = "target_host_ip_address"  # The inventory vars the hosts are matched on
    mac_var: str = "target_host_mac_address"


class Config(BaseModel):
    """Whole application config, the shape of config.yml."""

    model_config = ConfigDict(extra="forbid")

    cmdb: dict[str, Inventory] = Field(default_factory=_default_cmdb)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    network: NetworkConfig | None = None


def get_instance_path() -> str:
    """Directory config.yml is looked for in first."""
    return os.environ.get("AIC_INSTANCE_PATH", os.path.join(os.getcwd(), "instance"))


def get_config_paths(instance_path: str) -> list[str]:
    """Config file locations, in order of precedence."""
    return [
        os.path.join(instance_path, "config.yml"),
        os.path.expanduser("~/.config/ansibleinventorycmdb/config.yml"),
        "/etc/ansibleinventorycmdb/config.yml",
    ]


def load_config(instance_path: str) -> Config:
    """Load config from the first config.yml found, creating one with defaults if none exists."""
    paths = get_config_paths(instance_path)

    for path in paths:
        if os.path.isfile(path):
            logger.info("Loading config from: %s", path)
            with open(path, encoding="utf8") as yaml_file:
                return Config(**(yaml.safe_load(yaml_file) or {}))
        logger.info("No config file found at: %s", path)

    config = Config()
    logger.warning("No configuration file found, creating at default location: %s", paths[0])
    _write_config(config, paths[0])
    return config


def _write_config(config: Config, path: str) -> None:
    """Write a config out as yaml. Only ever used to materialise the defaults."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf8") as yaml_file:
            yaml.safe_dump(config.model_dump(), yaml_file)
    except PermissionError as exc:
        import pwd  # noqa: PLC0415 Not importable under Pyodide, and only needed for this error message

        user_account = pwd.getpwuid(os.getuid())[0]
        err = f"Fix permissions: chown {user_account} {path}"
        raise PermissionError(err) from exc
