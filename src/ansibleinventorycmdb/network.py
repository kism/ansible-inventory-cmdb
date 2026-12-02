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
import socket
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    import httpx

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

# Bump when network.json's shape changes, so load_cache drops a scan cached by an older version rather than handing
# the frontend fields it no longer expects (1: per-device rules, 2: static_ip, last_seen, missing_since).
SCAN_FORMAT = 2


ALIAS_LOOKUP_CONCURRENCY = 4  # Each lookup runs pfctl once per table on the firewall
MAX_ALIAS_DEPTH = 8  # Port aliases can nest; OPNsense refuses a loop, this is in case one slips through


def _client(config: NetworkConfig) -> httpx.AsyncClient:
    """An httpx client for OPNsense's API, authenticated with the API key."""
    import httpx  # noqa: PLC0415 Same as cmdb.httpx_fetcher: keep it off the package's import path

    base_url = f"{config.opnsense_url.rstrip('/')}/api/"
    auth = (config.api_key, config.api_secret)
    return httpx.AsyncClient(base_url=base_url, auth=auth, verify=config.verify_tls, timeout=60)


async def fetch_opnsense(config: NetworkConfig) -> dict[str, Any]:
    """Every OPNsense table the reconcile needs, as the API returns its rows. Raises on any failed call."""
    async with _client(config) as client:

        async def get(path: str) -> list[dict]:
            response = await client.get(path)
            response.raise_for_status()  # Unlike an inventory's vars files, a missing table here is a real failure
            body = response.json()
            return body["rows"] if isinstance(body, dict) else body

        rows = await asyncio.gather(*(get(path) for path in OPNSENSE_ENDPOINTS.values()))
    return dict(zip(OPNSENSE_ENDPOINTS, rows, strict=True))


async def fetch_port_aliases(config: NetworkConfig) -> dict[str, list[str]]:
    """Port alias name -> its entries (ports, ranges, or other aliases), so a rule's `svc_minecraft` is a number."""
    async with _client(config) as client:
        response = await client.get("firewall/alias/search_item", params={"rowCount": -1})
    response.raise_for_status()
    return {
        row["name"]: [p for p in re.split(r"[,\n\s]+", str(row.get("content") or "")) if p]
        for row in response.json()["rows"]
        if row.get("type") == "port"
    }


def resolve_ports(value: object, port_aliases: dict[str, list[str]], depth: int = 0) -> list[str]:
    """A rule's port field as port numbers: aliases expanded (nested ones too), service names like `ssh` looked up.

    Ranges, and anything unknown, are kept as written. Empty means any.
    """
    ports: list[str] = []
    for token in (t for t in str(value or "").split(",") if t):
        if token in port_aliases and depth < MAX_ALIAS_DEPTH:
            ports += [p for entry in port_aliases[token] for p in resolve_ports(entry, port_aliases, depth + 1)]
            continue
        try:
            ports.append(str(socket.getservbyname(token)))
        except OSError:
            ports.append(token)  # A number, a range, or a name nobody knows
    return ports


async def fetch_alias_matches(config: NetworkConfig, ips: set[str]) -> dict[str, list[str]]:
    """IP -> the aliases (pf tables) holding it, as pf itself resolves them: nested aliases, hostnames, URL tables.

    One call per IP, so a rule written against an alias can be matched to the hosts in it.
    """
    semaphore = asyncio.Semaphore(ALIAS_LOOKUP_CONCURRENCY)
    async with _client(config) as client:

        async def lookup(ip: str) -> list[str]:
            async with semaphore:
                response = await client.post("firewall/alias_util/find_references", json={"ip": ip})
            response.raise_for_status()
            return response.json().get("matches") or []

        ordered = sorted(ips)
        found = await asyncio.gather(*(lookup(ip) for ip in ordered))
    return dict(zip(ordered, found, strict=True))


def candidate_ips(opnsense: dict[str, list[dict]], scan: list[dict], inventory: list[dict], subnet: str) -> set[str]:
    """Every LAN IP any source mentions: the ones a device row can end up with, so the ones to look up aliases for."""
    lan = ipaddress.ip_network(subnet, strict=False)
    found = [
        *(row.get("ip_address") for row in opnsense["reservations"]),
        *(row.get("address") for row in opnsense["leases"]),
        *(row.get("ip") for row in opnsense["arp"]),
        *(host["ip"] for host in scan),
        *(host["ip"] for host in inventory),
    ]
    return {str(address) for address in map(_ip, found) if address is not None and address in lan}


def _interfaces(row: dict) -> list[str]:
    """A rule's interfaces, lower case. Automatic and legacy rules name them as displayed ('WAN'), MVC ones by key."""
    return [name.strip().lower() for name in str(row.get("interface", "")).split(",") if name.strip()]


def match_net(value: object, negate: object, address: str, tables: list[str], lan_interface: str) -> str | None:
    """Whether a rule's source or destination field covers address: 'specific', 'broad' or None.

    Specific is about this host in particular: its own IP (or /32), or an alias holding it. Broad covers it along
    with everything else: any, the LAN net, a wider CIDR, or a negation ('not X' says nothing about this host).
    Anything unrecognised (another interface's net, '(self)', an alias not holding it) is no match.
    """
    host = ipaddress.ip_address(address)
    best = None
    for raw in str(value or "any").split(","):
        name = raw.strip()
        if name in tables:
            found = "specific"
        elif name == "any" or name in (lan_interface, f"__{lan_interface}_network"):
            found = "broad"
        else:
            try:
                network = ipaddress.ip_network(name, strict=False)
            except ValueError:
                continue
            if host not in network:
                continue
            found = "specific" if network.num_addresses == 1 else "broad"
        best = "specific" if "specific" in (best, found) else found
    if str(negate) == "1":
        return None if best else "broad"
    return best


async def run_nmap(config: NetworkConfig, args: list[str] | None = None, targets: list[str] | None = None) -> str:
    """Scan the subnet, returning nmap's XML. Needs root (or cap_net_raw) for nmap to report MAC addresses.

    args and targets replace config.nmap_args and the subnet, for the second pass over the exposed ports.
    """
    process = await asyncio.create_subprocess_exec(
        *config.nmap_command,
        "-oX",
        "-",
        *(config.nmap_args if args is None else args),
        *(targets or [config.subnet]),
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


def reconcile(  # noqa: C901, PLR0912, PLR0913, PLR0915, PLR0917 One pass over each source, then the checks, top to bottom
    opnsense: dict[str, Any],
    scan: list[dict],
    inventory: list[dict],
    config: NetworkConfig,
    tables: dict[str, list[str]] | None = None,
    previous: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """Merge every source into one row per device, keyed by MAC, and list what disagrees.

    Args:
        opnsense: fetch_opnsense()'s tables.
        scan: parse_nmap()'s hosts.
        inventory: inventory_hosts()'s hosts.
        config: for the subnet and the interface names.
        tables: fetch_alias_matches()'s IP -> aliases, so rules naming an alias match the hosts in it.
        previous: the last scan's body, for when each device was last seen. One scan missing a laptop that's asleep
            isn't news; a reservation nothing has answered on for days is.
        now: this scan's time, for last_seen and missing_since.
    """
    tables = tables or {}
    now = now or datetime.now(UTC)
    stamp = now.isoformat()
    wan = config.wan_interface.lower()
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
                "static_ip": False,  # One of the firewall's own addresses: static, without being a reservation
                "scan": None,
                "dns": [],
                "exposed": [],
                "rules": [],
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
        d["static_ip"] = d["static_ip"] or bool(row.get("permanent"))  # pf's own interfaces are the permanent entries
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
        if not mac and "{{" in str(host["mac"]):  # A vaulted secret, not a mistake: the IP stands in for it
            d["issues"].append(f"{host['host']}'s MAC is a secret in the inventory, matched on IP")
        elif not mac:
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

    def add_exposure(d: dict, entry: dict) -> None:
        if not any(e["port"] == entry["port"] and e["proto"] == entry["proto"] for e in d["exposed"]):
            d["exposed"].append(entry)  # Else it's a forward's associated rule, already there

    def ip_of(d: dict) -> str | None:
        found = (d["scan"] and d["scan"]["ip"]) or d["arp_ip"] or (d["lease"] and d["lease"]["ip"])
        return found or (d["reservation"] and d["reservation"]["ip"]) or next((h["ip"] for h in d["inventory"]), None)

    port_aliases = opnsense.get("port_aliases", {})
    # shortcut: a forward counts as exposed even if a later WAN block rule shadows it; evaluating rule order is pf's job
    on_wan_forwards = 0
    for row in opnsense["forwards"]:
        if row.get("disabled") == "1" or row.get("nordr") == "1" or wan not in _interfaces(row):
            continue
        on_wan_forwards += 1
        if not on_lan(row.get("target")):
            continue
        target, wan_port = str(row["target"]), str(row.get("destination.port") or "any")
        proto = str(row.get("protocol") or "any").lower()
        # The WAN side keeps its name (svc_minecraft); the host side is the port nmap would find open.
        for port in resolve_ports(row.get("local-port") or wan_port, port_aliases) or ["any"]:
            entry = {
                "port": port,
                "proto": proto,
                "via": "forward",
                "descr": row.get("descr", ""),
                "wan_port": wan_port,
                "source": str(row.get("source.network") or "any"),
            }
            if target in by_ip:
                add_exposure(devices[by_ip[target]], entry)
            else:
                issues.append(f"forward {entry['port']}/{entry['proto']} → {target}, nothing there")

    # Every enabled IPv4 rule, matched against every device, in OPNsense's evaluation order. Each matched rule is
    # written once into `rules`, and a device lists the ones that match it, so "LAN net → any" isn't copied per row.
    # shortcut: lists rules in order, doesn't evaluate them to a verdict (quick, first match) the way pf does.
    logger.info("%s port forwards, %s enabled on %s", len(opnsense["forwards"]), on_wan_forwards, wan)

    rules: list[dict] = []
    rule_index: dict[int, int] = {}
    addresses = {key: ip_of(d) for key, d in devices.items()}
    for order, row in enumerate(opnsense["rules"]):
        if row.get("enabled", "1") != "1" or row.get("ipprotocol") == "inet6":
            continue
        interfaces = [i for i in str(row.get("interface", "")).split(",") if i]
        on_wan = wan in _interfaces(row) and row.get("interfacenot") != "1"
        for key, d in devices.items():
            address = addresses[key]
            if not address:
                continue
            host_tables = tables.get(address, [])
            src = match_net(row.get("source_net"), row.get("source_not"), address, host_tables, config.lan_interface)
            dst = match_net(
                row.get("destination_net"), row.get("destination_not"), address, host_tables, config.lan_interface
            )
            # About this host if a side names it, or both sides are broad ("LAN net → any"). One broad side and one
            # naming something else ("any → webservers" for a host not in it) is about that something else.
            if not ("specific" in (src, dst) or (src and dst)):
                continue
            # The specific side if there is one, else the source: "LAN net → any" is about traffic from the host.
            side = "destination" if dst == "specific" or (dst and not src) else "source"
            if order not in rule_index:
                rule_index[order] = len(rules)
                rules.append(
                    {
                        "order": order + 1,
                        "action": row.get("action", ""),
                        "quick": row.get("quick", "1") == "1",
                        "interface": ",".join(interfaces) or "floating",
                        "direction": row.get("direction") or "in",
                        "proto": str(row.get("protocol") or "any").lower(),
                        "source": ("!" if row.get("source_not") == "1" else "") + str(row.get("source_net") or "any"),
                        "source_port": str(row.get("source_port") or ""),
                        "destination": ("!" if row.get("destination_not") == "1" else "")
                        + str(row.get("destination_net") or "any"),
                        "destination_port": str(row.get("destination_port") or ""),
                        "descr": row.get("description", ""),
                    }
                )
            matched = dst if side == "destination" else src
            d["rules"].append({"rule": rule_index[order], "side": side, "broad": matched != "specific"})
            inbound = row.get("direction", "in") in ("in", "any", "")
            if on_wan and row.get("action") == "pass" and inbound and dst == "specific":
                wan_port = str(row.get("destination_port") or "any")
                for port in resolve_ports(row.get("destination_port"), port_aliases) or ["any"]:
                    add_exposure(
                        d,
                        {
                            "port": port,
                            "proto": str(row.get("protocol") or "any").lower(),
                            "via": "WAN rule",
                            "descr": row.get("description", ""),
                            "wan_port": wan_port,
                            "source": str(row.get("source_net") or "any"),
                        },
                    )

    before = {(p.get("mac") or p.get("ip")): p for p in (previous or {}).get("devices", [])}
    for d in devices.values():
        reservation, lease, scanned = d["reservation"], d["lease"], d["scan"]
        fixed = reservation or d["static_ip"]
        seen = bool(scanned or d["arp_ip"] or lease)
        last = before.get(d["mac"] or ip_of(d), {})
        d["last_seen"] = stamp if seen else last.get("last_seen")
        d["missing_since"] = None if seen else last.get("missing_since") or stamp
        if lease and not fixed:
            d["issues"].append("dynamic lease")
        elif d["inventory"] and not fixed:
            d["issues"].append("in inventory, no reservation")
        if reservation and lease and reservation["ip"] != lease["ip"]:
            d["issues"].append(f"leased {lease['ip']}, reserved {reservation['ip']}")
        for host in d["inventory"]:
            if reservation and host["ip"] and host["ip"] != reservation["ip"]:
                d["issues"].append(f"inventory says {host['ip']}, reserved {reservation['ip']}")
        if seen and not d["inventory"]:
            d["issues"].append("not in inventory")
        missing_days = 0 if seen else (now - datetime.fromisoformat(str(d["missing_since"]))).total_seconds() / 86400
        if reservation and not seen and missing_days >= config.unseen_after_days:
            since = f"last seen {d['last_seen'][:10]}" if d["last_seen"] else f"not seen in {missing_days:.0f} days"
            d["issues"].append(f"reserved, {since}")
        if d["dns"] and not fixed:
            d["issues"].append("DNS override on a dynamic address")
        if d["exposed"] and not fixed:
            d["issues"].append("exposed on a dynamic address")
        if scanned:
            open_ports = {(str(p["port"]), p["proto"]) for p in scanned["ports"]}
            for e in d["exposed"]:
                protos = ("tcp", "udp") if e["proto"] in ("any", "tcp/udp") else (e["proto"],)
                if e["port"].isdigit() and not any((e["port"], proto) in open_ports for proto in protos):
                    d["issues"].append(f"exposed {e['port']}/{e['proto']} isn't open")

    rows = [{"ip": ip_of(d), **d} for d in devices.values()]
    rows.sort(key=lambda d: _ip(d["ip"]) or ipaddress.ip_address("255.255.255.255"))
    return {"subnet": str(lan), "devices": rows, "rules": rules, "issues": issues}


def second_pass_args(body: dict, extra_ports: Sequence[str] = ()) -> tuple[list[str], list[str]]:
    """Nmap args and targets for the second pass, or ([], []) if there's nothing for it to do.

    The main scan's --top-ports misses most of what's forwarded (25565, a torrent port) and never does UDP. So every
    exposed port is checked on its scanned host, and config.extra_ports ("25565/tcp") on every scanned host.
    """
    ports: dict[str, set[str]] = {"tcp": set(), "udp": set()}
    targets = set()
    for entry in extra_ports:
        port, proto = entry.split("/")
        ports[proto].add(port)
        targets |= {d["scan"]["ip"] for d in body["devices"] if d["scan"]}
    for d in body["devices"]:
        for e in d["exposed"] if d["scan"] else []:
            port = e["port"].replace(":", "-")
            if not port.replace("-", "").isdigit():
                continue  # 'any', or a name nothing resolved
            targets.add(d["scan"]["ip"])
            for proto in ("tcp", "udp") if e["proto"] in ("any", "tcp/udp") else (e["proto"],):
                if proto in ports:
                    ports[proto].add(port)
    if not targets:
        return [], []
    if not any(ports.values()):
        return [], []
    args = ["-Pn", "-T4", "-sV"]  # -Pn: they answered the main scan, no need to ping them again
    args += ["-sS"] if ports["tcp"] else []
    args += ["-sU"] if ports["udp"] else []
    spec = [f"{'T' if proto == 'tcp' else 'U'}:{','.join(sorted(found))}" for proto, found in ports.items() if found]
    return [*args, "-p", ",".join(spec)], sorted(targets)


def merge_scans(scan: list[dict], extra: list[dict]) -> None:
    """Add the second pass's open ports to the hosts the main scan found. Hosts it didn't find stay unseen."""
    by_ip = {host["ip"]: host for host in scan}
    for host in extra:
        if main := by_ip.get(host["ip"]):
            known = {(p["port"], p["proto"]) for p in main["ports"]}
            main["ports"] += [p for p in host["ports"] if (p["port"], p["proto"]) not in known]


async def build_network(config: NetworkConfig, api: dict[str, bytes], previous: bytes | None = None) -> bytes:
    """Run one scan and render network.json. OPNsense and nmap run concurrently, nmap takes the minutes.

    previous is the last scan's body, which carries each device's last_seen forward.
    """
    opnsense, xml_text = await asyncio.gather(fetch_opnsense(config), run_nmap(config))
    scan, hosts = parse_nmap(xml_text), list(inventory_hosts(api, config.ip_var, config.mac_var))
    try:
        tables = await fetch_alias_matches(config, candidate_ips(opnsense, scan, hosts, config.subnet))
    except Exception as exc:  # noqa: BLE001 An extra, not worth the scan: rules by IP still match without it
        logger.warning("Alias lookup failed, rules naming aliases won't match hosts: %s", exc)
        tables = None
    try:
        opnsense["port_aliases"] = await fetch_port_aliases(config)
    except Exception as exc:  # noqa: BLE001 Same: named ports still resolve, alias names stay as written
        logger.warning("Port alias lookup failed, rules naming port aliases won't match open ports: %s", exc)
    now = datetime.now(UTC)
    last = json.loads(previous) if previous else None
    body = reconcile(opnsense, scan, hosts, config, tables, last, now)
    args, targets = second_pass_args(body, config.extra_ports)
    if targets:  # Again, with whatever the second pass turned up. reconcile() is cheap, nmap is the slow part
        logger.info("Second pass: %s hosts on %s", len(targets), args[-1])
        merge_scans(scan, parse_nmap(await run_nmap(config, args, targets)))
        body = reconcile(opnsense, scan, hosts, config, tables, last, now)
    body["aliases_resolved"] = tables is not None
    body["scanned_at"] = now.isoformat()
    body["format"] = SCAN_FORMAT
    logger.info("Network scan: %s devices, %s issues", len(body["devices"]), len(body["issues"]))
    return json.dumps(body).encode()


def load_cache(path: Path) -> tuple[bytes, float] | None:
    """The last scan saved at path and its age in seconds, or None if there's no usable one.

    Unlike the inventory, which is quick to rebuild and shouldn't serve yesterday's data, a scan takes minutes and
    the page says when it was taken, so a restart serves the last one until the next lands.
    """
    try:
        body = path.read_bytes()
        parsed = json.loads(body)
        scanned_at = datetime.fromisoformat(parsed["scanned_at"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("Ignoring unreadable network scan cache at %s", path)
        return None
    if parsed.get("format") != SCAN_FORMAT:
        logger.info("Ignoring the network scan cache at %s, it's from an older version", path)
        return None
    return body, (datetime.now(UTC) - scanned_at).total_seconds()


def save_cache(path: Path, body: bytes) -> None:
    """Save a scan for load_cache, via a rename so a crash mid-write can't leave half a file."""
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(body)
    tmp.replace(path)
