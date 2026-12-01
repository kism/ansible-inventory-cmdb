"""The LAN view: what's on the network, which leases are static, what's open, and what's reachable from the internet.

Web app only. api.py never imports this, so the Worker never sees it. One scan pulls OPNsense's API (Kea
reservations and leases, Unbound host overrides, the ARP table, the MVC filter and port forward rules) and runs
nmap over the subnet, then reconciles all of it against the inventories, one device per MAC address, and renders
it as `network.json`.

"Exposed" means exposed by config: an enabled port forward or WAN pass rule pointing at the device. Scanning our
own WAN address from inside the LAN would only test NAT reflection.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from .config import NetworkConfig

logger = logging.getLogger(__name__)

# Every search endpoint defaults to rowCount=-1, all rows. get_arp returns a bare list, the rest {"rows": [...]}.
OPNSENSE_ENDPOINTS = {
    "reservations": "kea/dhcpv4/search_reservation",
    "leases": "kea/leases4/search",
    "dns": "unbound/settings/search_host_override",
    "arp": "diagnostics/interface/get_arp",
    "rules": "firewall/filter/search_rule",
    "forwards": "firewall/d_nat/search_rule",
}

KEA_LEASE_ACTIVE = 0


async def fetch_opnsense(config: NetworkConfig) -> dict[str, list[dict]]:
    """Every OPNsense table the reconcile needs, as the API returns its rows. Raises on any failed call."""
    import httpx  # noqa: PLC0415 Same as cmdb.httpx_fetcher: keep it off the package's import path

    base_url = f"{config.opnsense_url.rstrip('/')}/api/"
    auth = (config.api_key, config.api_secret)
    async with httpx.AsyncClient(base_url=base_url, auth=auth, verify=config.verify_tls, timeout=30) as client:

        async def get(path: str) -> list[dict]:
            response = await client.get(path)
            response.raise_for_status()  # Unlike an inventory's vars files, a missing table here is a real failure
            body = response.json()
            return body["rows"] if isinstance(body, dict) else body

        rows = await asyncio.gather(*(get(path) for path in OPNSENSE_ENDPOINTS.values()))
    return dict(zip(OPNSENSE_ENDPOINTS, rows, strict=True))


async def run_nmap(config: NetworkConfig) -> str:
    """Scan the subnet, returning nmap's XML. Needs root (or cap_net_raw) for nmap to report MAC addresses."""
    process = await asyncio.create_subprocess_exec(
        *config.nmap_command,
        "-oX",
        "-",
        *config.nmap_args,
        config.subnet,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    if process.returncode:
        msg = f"nmap exited {process.returncode}: {stderr.decode().strip()}"
        raise RuntimeError(msg)
    return stdout.decode()


def parse_nmap(xml_text: str) -> list[dict]:
    """The up hosts in nmap's XML: {ip, mac, vendor, ports: [{port, proto, service}]}, open ports only."""
    hosts = []
    # nmap's own output, from a binary we just ran, so the stdlib parser is fine here.
    for host in ET.fromstring(xml_text).iter("host"):  # noqa: S314
        status = host.find("status")
        if status is None or status.get("state") != "up":
            continue
        addresses = {address.get("addrtype"): address for address in host.findall("address")}
        if "ipv4" not in addresses:
            continue
        mac = addresses.get("mac")
        ports = []
        for port in host.iter("port"):
            state = port.find("state")
            if state is None or state.get("state") != "open":
                continue
            service = port.find("service")
            words = [] if service is None else [service.get(k) for k in ("name", "product", "version")]
            ports.append(
                {
                    "port": int(port.get("portid", "0")),
                    "proto": port.get("protocol", ""),
                    "service": " ".join(w for w in words if w),
                }
            )
        hosts.append(
            {
                "ip": addresses["ipv4"].get("addr"),
                "mac": _mac(mac.get("addr")) if mac is not None else None,
                "vendor": (mac.get("vendor") or "") if mac is not None else "",
                "ports": ports,
            }
        )
    return hosts


def inventory_hosts(api: dict[str, bytes], ip_var: str, mac_var: str) -> Iterator[dict]:
    """Every host of every inventory in the rendered API: {inventory, host, ip, mac}."""
    for key, body in api.items():
        match = re.fullmatch(r"inventory/([^/]+)\.json", key)
        if not match:
            continue
        for host, data in json.loads(body).get("hosts", {}).items():
            host_vars = data.get("vars", {})
            yield {
                "inventory": match[1],
                "host": host,
                "ip": str(host_vars[ip_var]) if host_vars.get(ip_var) else None,
                "mac": host_vars.get(mac_var),  # As written: reconcile() decides whether it's a MAC
            }


MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")


def _mac(value: object) -> str | None:
    """A MAC address in one spelling (lower case, colons), or None for anything else.

    Anything else includes an inventory var left as an unresolved template, `{{ secret_phone_mac }}` from a vault.
    """
    text = str(value or "").strip().lower().replace("-", ":")
    return text if MAC.fullmatch(text) else None


def _ip(value: object) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Value as a single address (a bare IP or a /32), or None for an alias, a network, 'any' or nothing."""
    text = str(value or "").strip().removesuffix("/32")
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def reconcile(  # noqa: C901, PLR0912, PLR0915 One pass over each source, then the checks, top to bottom
    opnsense: dict[str, list[dict]],
    scan: list[dict],
    inventory: list[dict],
    config: NetworkConfig,
) -> dict:
    """Merge every source into one row per device, keyed by MAC, and list what disagrees.

    Args:
        opnsense: fetch_opnsense()'s tables.
        scan: parse_nmap()'s hosts.
        inventory: inventory_hosts()'s hosts.
        config: for the subnet and the WAN interface's name.
    """
    lan = ipaddress.ip_network(config.subnet, strict=False)

    def on_lan(value: object) -> bool:
        address = _ip(value)
        return address is not None and address in lan

    devices: dict[str, dict] = {}

    def device(key: str) -> dict:
        return devices.setdefault(
            key,
            {
                "mac": None if key.startswith(("ip:", "inventory:")) else key,
                "vendor": "",
                "inventory": [],
                "reservation": None,
                "lease": None,
                "arp_ip": None,
                "scan": None,
                "dns": [],
                "exposed": [],
                "issues": [],
            },
        )

    for row in opnsense["reservations"]:
        if (mac := _mac(row.get("hw_address"))) and on_lan(row.get("ip_address")):
            device(mac)["reservation"] = {"ip": row["ip_address"], "hostname": row.get("hostname", "")}

    for row in opnsense["leases"]:
        mac = _mac(row.get("hwaddr"))
        if not mac or not on_lan(row.get("address")) or int(row.get("state", 0)) != KEA_LEASE_ACTIVE:
            continue
        d = device(mac)
        d["lease"] = {"ip": row["address"], "hostname": row.get("hostname", ""), "type": row.get("lease_type", "")}
        d["vendor"] = d["vendor"] or row.get("mac_info", "")

    for row in opnsense["arp"]:
        mac = _mac(row.get("mac"))
        if not mac or not on_lan(row.get("ip")) or row.get("expired"):
            continue
        d = device(mac)
        d["arp_ip"] = row["ip"]
        d["vendor"] = d["vendor"] or row.get("manufacturer", "")

    # Where each IP is, by MAC, from OPNsense's tables. ARP last: a device answering on an IP is where it really is.
    by_ip: dict[str, str] = {}
    for key, d in devices.items():
        for ip in (d["reservation"] and d["reservation"]["ip"], d["lease"] and d["lease"]["ip"], d["arp_ip"]):
            if ip:
                by_ip[ip] = key

    for host in scan:
        if not on_lan(host["ip"]):
            continue
        # nmap reports MACs only when run as root, and never the scanning machine's own, so a host without one is
        # matched to OPNsense's idea of who has that IP. Keyed by the IP only when OPNsense has never seen it.
        key = host["mac"] or by_ip.get(host["ip"]) or f"ip:{host['ip']}"
        d = device(key)
        d["scan"] = {"ip": host["ip"], "ports": host["ports"]}
        d["vendor"] = d["vendor"] or host["vendor"]
        by_ip[host["ip"]] = key

    for host in inventory:
        if not host["ip"] or not on_lan(host["ip"]):
            continue  # Not a LAN host: a VPS, another VLAN, or something with no address to check
        mac = _mac(host["mac"])
        key = mac or by_ip.get(host["ip"]) or f"inventory:{host['inventory']}/{host['host']}"
        d = device(key)
        owner = by_ip.get(host["ip"])
        if owner and owner != key and owner.startswith("ip:"):
            # Only nmap saw that IP, with no MAC (the firewall itself, say): the inventory's MAC says whose it is.
            d["scan"] = d["scan"] or devices[owner]["scan"]
            del devices[owner]
            by_ip[host["ip"]] = key
        d["inventory"].append({"inventory": host["inventory"], "host": host["host"], "ip": host["ip"]})
        if not mac:
            d["issues"].append(f"{host['host']} has no MAC in the inventory")
        if by_ip.get(host["ip"], key) != key:
            d["issues"].append(f"inventory IP {host['ip']} belongs to {by_ip[host['ip']]}")

    issues: list[str] = []

    for row in opnsense["dns"]:
        if row.get("enabled") != "1" or row.get("rr", "A") != "A":
            continue
        name = ".".join(part for part in (row.get("hostname"), row.get("domain")) if part)
        ip = str(row.get("server", ""))
        if not on_lan(ip):
            continue
        if ip in by_ip:
            devices[by_ip[ip]]["dns"].append(name)
        else:
            issues.append(f"DNS override {name} → {ip}, nothing there")

    def expose(ip: str, port: str, proto: str, via: str, descr: str) -> None:
        if ip not in by_ip:
            issues.append(f"{via} {port}/{proto} → {ip}, nothing there")
            return
        exposed = devices[by_ip[ip]]["exposed"]
        if not any(e["port"] == port and e["proto"] == proto for e in exposed):  # A forward's associated rule
            exposed.append({"port": port, "proto": proto, "via": via, "descr": descr})

    # ponytail: a forward counts as exposed even if a later WAN block rule shadows it; evaluating rule order is pf's job
    for row in opnsense["forwards"]:
        interfaces = str(row.get("interface", "")).split(",")
        if row.get("disabled") == "1" or row.get("nordr") == "1" or config.wan_interface not in interfaces:
            continue
        if on_lan(row.get("target")):
            port = row.get("local-port") or row.get("destination.port") or "any"
            expose(
                str(row["target"]),
                str(port),
                str(row.get("protocol") or "any").lower(),
                "forward",
                row.get("descr", ""),
            )

    for row in opnsense["rules"]:
        interfaces = str(row.get("interface", "")).split(",")
        if row.get("enabled") != "1" or row.get("action") != "pass" or config.wan_interface not in interfaces:
            continue
        if row.get("direction", "in") == "in" and on_lan(row.get("destination_net")):
            ip = str(_ip(row["destination_net"]))
            port = row.get("destination_port") or "any"
            expose(ip, str(port), str(row.get("protocol") or "any").lower(), "WAN rule", row.get("description", ""))

    for d in devices.values():
        reservation, lease, scanned = d["reservation"], d["lease"], d["scan"]
        seen = bool(scanned or d["arp_ip"] or lease)
        if lease and not reservation:
            d["issues"].append("dynamic lease")
        elif d["inventory"] and not reservation:
            d["issues"].append("in inventory, no reservation")
        if reservation and lease and reservation["ip"] != lease["ip"]:
            d["issues"].append(f"leased {lease['ip']}, reserved {reservation['ip']}")
        for host in d["inventory"]:
            if reservation and host["ip"] and host["ip"] != reservation["ip"]:
                d["issues"].append(f"inventory says {host['ip']}, reserved {reservation['ip']}")
        if seen and not d["inventory"]:
            d["issues"].append("not in inventory")
        if reservation and not seen:
            d["issues"].append("reserved, not seen")
        if d["dns"] and not reservation:
            d["issues"].append("DNS override on a dynamic address")
        if d["exposed"] and not reservation:
            d["issues"].append("exposed on a dynamic address")
        if scanned:
            open_ports = {(str(p["port"]), p["proto"]) for p in scanned["ports"]}
            for e in d["exposed"]:
                protos = ("tcp", "udp") if e["proto"] in ("any", "tcp/udp") else (e["proto"],)
                if e["port"].isdigit() and not any((e["port"], proto) in open_ports for proto in protos):
                    d["issues"].append(f"exposed {e['port']}/{e['proto']} isn't open")

    def ip_of(d: dict) -> str | None:
        found = (d["scan"] and d["scan"]["ip"]) or d["arp_ip"] or (d["lease"] and d["lease"]["ip"])
        return found or (d["reservation"] and d["reservation"]["ip"]) or next((h["ip"] for h in d["inventory"]), None)

    rows = [{"ip": ip_of(d), **d} for d in devices.values()]
    rows.sort(key=lambda d: _ip(d["ip"]) or ipaddress.ip_address("255.255.255.255"))
    return {"subnet": str(lan), "devices": rows, "issues": issues}


async def build_network(config: NetworkConfig, api: dict[str, bytes]) -> bytes:
    """Run one scan and render network.json. OPNsense and nmap run concurrently, nmap takes the minutes."""
    opnsense, xml_text = await asyncio.gather(fetch_opnsense(config), run_nmap(config))
    hosts = list(inventory_hosts(api, config.ip_var, config.mac_var))
    body = reconcile(opnsense, parse_nmap(xml_text), hosts, config)
    body["scanned_at"] = datetime.now(UTC).isoformat()
    logger.info("Network scan: %s devices, %s issues", len(body["devices"]), len(body["issues"]))
    return json.dumps(body).encode()


def load_cache(path: Path) -> tuple[bytes, float] | None:
    """The last scan saved at path and its age in seconds, or None if there's no usable one.

    Unlike the inventory, which is quick to rebuild and shouldn't serve yesterday's data, a scan takes minutes and
    the page says when it was taken, so a restart serves the last one until the next lands.
    """
    try:
        body = path.read_bytes()
        scanned_at = datetime.fromisoformat(json.loads(body)["scanned_at"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("Ignoring unreadable network scan cache at %s", path)
        return None
    return body, (datetime.now(UTC) - scanned_at).total_seconds()


def save_cache(path: Path, body: bytes) -> None:
    """Save a scan for load_cache, via a rename so a crash mid-write can't leave half a file."""
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(body)
    tmp.replace(path)
