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
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree as ET

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
    from pathlib import Path

    import httpx

    from .config import NetworkConfig

logger = logging.getLogger(__name__)
# Children, so a line says which source it's about: .network.opnsense, .network.nmap, the reconcile on .network
opnsense_logger = logging.getLogger(f"{__name__}.opnsense")
nmap_logger = logging.getLogger(f"{__name__}.nmap")
NMAP_STATS_EVERY = "30s"  # How often nmap reports its progress, logged as it comes
# Linux sends ICMP errors (firewalld's REJECT, port unreachable) about once a second per destination after a short
# burst, and drops the rest. A UDP probe with no reply reads as open|filtered, so at -T4 a third of a firewalld
# host's closed UDP ports came back as maybe-open. One probe per host just slower than that gets every reply.
UDP_SCAN_DELAY = "1100ms"
NEIGHBOUR = re.compile(r"IP: (fe80::\S+)\s+MAC: (\S+)")  # A line of targets-ipv6-multicast-echo's output
TASKPROGRESS = re.compile(rb'<taskprogress task="([^"]*)" time="\d+" percent="([\d.]+)" remaining="(\d+)"')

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
# the frontend fields it no longer expects (1: per-device rules, 2: static_ip, last_seen, missing_since,
# 3: a port's state, 4: a rule's and an exposure's ip family, 5: a port's families, 6: passes, a scan's ipv6,
# 7: ip family as v4/v6, the ports' spelling, 8: every rule in rules, forwards, aliases, 9: categories, 10: names,
# 11: each device's aliases, 12: automatic, 13: names.ranges, 14: disabled rules, log, issues, unused_aliases,
# 15: each device's ipv6 addresses, from OPNsense's NDP table).
SCAN_FORMAT = 16
# A rule's or forward's ipprotocol. Automatic and legacy rules leave it empty: the API doesn't say, so neither do we.
IP_FAMILIES = {"inet": "v4", "inet46": "v4/v6", "inet6": "v6"}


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
    opnsense_logger.info(
        "Fetched %s", ", ".join(f"{len(r)} {name}" for name, r in zip(OPNSENSE_ENDPOINTS, rows, strict=True))
    )
    return dict(zip(OPNSENSE_ENDPOINTS, rows, strict=True))


async def fetch_aliases(config: NetworkConfig) -> dict[str, dict]:
    """Alias name -> {type, content, description}, content being hosts, networks, ports, ranges or other aliases.

    What the firewall page's tooltips say, and the port aliases resolve_ports expands, so `svc_minecraft` is a number.
    """
    async with _client(config) as client:
        response = await client.get("firewall/alias/search_item", params={"rowCount": -1})
    response.raise_for_status()
    return {
        row["name"]: {
            "type": str(row.get("type") or ""),
            "content": [p for p in re.split(r"[,\n\s]+", str(row.get("content") or "")) if p],
            "description": str(row.get("description") or ""),
            "categories": _uuids(row.get("categories")),  # Named by reconcile, once the categories are known
        }
        for row in response.json()["rows"]
    }


async def fetch_categories(config: NetworkConfig) -> dict[str, dict]:
    """Category uuid -> {name, color}: the labels OPNsense puts on rules, forwards and aliases."""
    async with _client(config) as client:
        response = await client.get("firewall/category/search_item", params={"rowCount": -1})
    response.raise_for_status()
    return {
        row["uuid"]: {"name": str(row.get("name") or ""), "color": str(row.get("color") or "")}
        for row in response.json()["rows"]
    }


async def fetch_names(config: NetworkConfig) -> dict[str, dict]:
    """OPNsense's names for interfaces and rule networks, and what each interface's network holds.

    opt4 -> Tailscale, opt4ip -> Tailscale address, lan -> 10.42.0.0/24 and its IPv6 prefix. Names from the firewall
    rule editor's dropdowns, ranges from pf's __<if>_network tables: both under the firewall API privilege, where
    the interfaces and diagnostics endpoints need others.
    """
    async with _client(config) as client:
        interfaces, networks = await asyncio.gather(
            client.get("firewall/filter/get_interface_list"),
            client.get("firewall/filter/list_network_select_options"),
        )
        interfaces.raise_for_status()
        networks.raise_for_status()
        listed = {
            item["value"]: item["label"]
            for group in interfaces.json().values()
            for item in group.get("items", [])
            if isinstance(item, dict)
        }
        ifaces = [name for name in listed if not name.startswith("__")]  # __floating, __any: not interfaces

        async def ranges(name: str) -> list[str]:
            response = await client.get(f"firewall/alias_util/list/__{name}_network")
            response.raise_for_status()  # A group (openvpn) or a down interface may have no table: skipped below
            return [str(row["ip"]) for row in response.json().get("rows", [])]

        found = await asyncio.gather(*(ranges(name) for name in ifaces), return_exceptions=True)
    return {
        "interfaces": listed,
        "networks": dict(networks.json().get("networks", {}).get("items", {})),
        "ranges": {name: r for name, r in zip(ifaces, found, strict=True) if isinstance(r, list) and r},
    }


async def fetch_ndp(config: NetworkConfig) -> dict[str, list[str]]:
    """OPNsense's IPv6 neighbour table, as parse_ndp gives it. Needs the "Diagnostics: NDP Table" privilege."""
    async with _client(config) as client:
        response = await client.get("diagnostics/interface/get_ndp")
    response.raise_for_status()
    return parse_ndp(response.json())


def parse_ndp(rows: list[dict]) -> dict[str, list[str]]:
    """MAC -> the routable IPv6 addresses OPNsense's neighbour table has for it: global first, then ULA.

    Link-local ones are left out: the scan finds those itself, and they say nothing beyond the link. A host with
    privacy addresses has several, the temporary ones coming and going.
    """
    found: dict[str, list[str]] = {}
    for row in rows:
        mac, ip = _mac(row.get("mac")), str(row.get("ip") or "").split("%")[0]
        try:
            address = ipaddress.IPv6Address(ip)
        except ValueError:
            continue
        if mac and not address.is_link_local and not address.is_multicast and str(address) not in found.get(mac, []):
            found.setdefault(mac, []).append(str(address))
    for addresses in found.values():
        addresses.sort(key=lambda a: (not ipaddress.IPv6Address(a).is_global, a))
    return found


def _uuids(value: object) -> list[str]:
    """Category uuids out of a comma-separated string, as OPNsense gives them, or fetch_aliases's list."""
    return list(value) if isinstance(value, list) else [u for u in str(value or "").split(",") if u]


async def optional(fetch: Callable[[NetworkConfig], Awaitable[dict]], config: NetworkConfig, warning: str) -> dict:
    """fetch(config), or {} if it failed: an extra, not worth the scan. warning says what's missing without it."""
    try:
        return await fetch(config)
    except Exception as exc:  # noqa: BLE001
        opnsense_logger.warning("%s: %s", warning, exc)
        return {}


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


def match_net(  # noqa: PLR0913 The field, then the host it's checked against
    value: object, negate: object, address: str, tables: list[str], lan_interface: str, *, own: Collection[str] = ()
) -> str | None:
    """Whether a rule's source or destination field covers address: 'specific', 'broad' or None.

    Specific is about this host in particular: its own IP (or /32), an alias holding it, or one of `own`, the names
    OPNsense gives the firewall's addresses ('(self)', 'wanip'), passed when the host is the firewall. Broad covers
    it along with everything else: any, the LAN net, a wider CIDR, or a negation ('not X' says nothing about this
    host). Anything unrecognised (another interface's net, an alias not holding it) is no match.
    """
    host = ipaddress.ip_address(address)
    best = None
    for raw in str(value or "any").split(","):
        name = raw.strip()
        if name in tables or name in own:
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
    what = config.subnet if targets is None else f"{len(targets)} hosts" if targets else "the link"
    nmap_logger.info("Scanning %s, this takes minutes", what)
    started = time.monotonic()
    process = await asyncio.create_subprocess_exec(
        *config.nmap_command,
        "-oX",
        "-",
        "--stats-every",
        NMAP_STATS_EVERY,
        *(config.nmap_args if args is None else args),
        *([config.subnet] if targets is None else targets),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def read_stdout(stream: asyncio.StreamReader) -> bytes:
        """Nmap's XML, logging each <taskprogress> --stats-every puts in it as it arrives."""
        lines = []
        async for line in stream:
            lines.append(line)
            if match := TASKPROGRESS.search(line):
                task, percent, remaining = (g.decode() for g in match.groups())
                nmap_logger.info("%s: %.0f%% done, about %s seconds left", task, float(percent), remaining)
        return b"".join(lines)

    # Both pipes at once, or a full stderr pipe would stall nmap while we wait on stdout. Both are PIPE, never None
    out, err = process.stdout, process.stderr
    if out is None or err is None:
        msg = "nmap's pipes weren't opened"
        raise RuntimeError(msg)
    stdout, stderr = await asyncio.gather(read_stdout(out), err.read())
    await process.wait()
    if process.returncode:
        msg = f"nmap exited {process.returncode}: {stderr.decode().strip()}"
        raise RuntimeError(msg)
    nmap_logger.info("Scanned %s in %.0f seconds", what, time.monotonic() - started)
    return stdout.decode()


def parse_nmap(xml_text: str) -> list[dict]:
    """The up hosts in nmap's XML: {ip, mac, vendor, ports: [{port, proto, service, state, families}]}, open only.

    families is ["v4"] or ["v6"], by the address scanned; merge_ipv6 makes it both.

    A UDP port that says nothing back is open|filtered: nmap can't tell a silent service (Tailscale, WireGuard)
    from a firewall dropping the probe, so it's kept, with that state. firewalld rejects rather than drops, so
    behind it a closed port comes back closed and open|filtered means it's listening.
    """
    hosts = []
    # nmap's own output, from a binary we just ran, so the stdlib parser is fine here.
    for host in ET.fromstring(xml_text).iter("host"):  # noqa: S314
        status = host.find("status")
        if status is None or status.get("state") != "up":
            continue
        addresses = {address.get("addrtype"): address for address in host.findall("address")}
        family = "v4" if "ipv4" in addresses else "v6"
        # Not `or`: an Element with no children is falsy, and an <address> never has any
        address = addresses.get("ipv4" if family == "v4" else "ipv6")
        if address is None:
            continue
        mac = addresses.get("mac")
        ports = []
        for port in host.iter("port"):
            state = port.find("state")
            state = "" if state is None else state.get("state", "")
            if state != "open" and not (state == "open|filtered" and port.get("protocol") == "udp"):
                continue
            service = port.find("service")
            words = [] if service is None else [service.get(k) for k in ("name", "product", "version")]
            ports.append(
                {
                    "port": int(port.get("portid", "0")),
                    "proto": port.get("protocol", ""),
                    "service": " ".join(w for w in words if w),
                    "state": state,
                    "families": [family],
                }
            )
        hosts.append(
            {
                "ip": address.get("addr"),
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
    *,
    v4_done: bool = True,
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
        v4_done: False before nmap's second pass, so a forwarded port it hasn't checked yet isn't flagged as closed.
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
                "ipv6": [],  # Routable addresses from OPNsense's NDP table, global first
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

    for mac, addresses in opnsense.get("ndp", {}).items():
        if mac in devices:  # Only devices already known: an IPv6-only neighbour has no IPv4 row to go on
            devices[mac]["ipv6"] = addresses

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
        d["scan"] = {"ip": host["ip"], "ports": host["ports"], "ipv6": host.get("ipv6")}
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
        same = next((e for e in d["exposed"] if e["port"] == entry["port"] and e["proto"] == entry["proto"]), None)
        if same is None:
            d["exposed"].append(entry)
        elif len(entry["ip"]) > len(same["ip"]):
            same["ip"] = entry["ip"]  # A forward's associated rule: a v4 forward plus a v4/v6 pass rule

    def name_of(d: dict) -> str:
        names = [h["host"] for h in d["inventory"]] or [(d["reservation"] or d["lease"] or {}).get("hostname")]
        return next((n for n in names if n), None) or ip_of(d) or d["mac"] or "?"

    def ip_of(d: dict) -> str | None:
        found = (d["scan"] and d["scan"]["ip"]) or d["arp_ip"] or (d["lease"] and d["lease"]["ip"])
        return found or (d["reservation"] and d["reservation"]["ip"]) or next((h["ip"] for h in d["inventory"]), None)

    categories = opnsense.get("categories", {})

    def named(row: dict) -> list[str]:  # A row's category uuids as names; an unknown uuid is dropped
        found = _uuids(row.get("categories") or row.get("category"))
        return [categories[u]["name"] for u in found if u in categories]

    aliases = {name: {**a, "categories": named(a)} for name, a in opnsense.get("aliases", {}).items()}
    port_aliases = {name: a["content"] for name, a in aliases.items() if a["type"] == "port"}
    forwards = []
    # shortcut: a forward counts as exposed even if a later WAN block rule shadows it; evaluating rule order is pf's job
    on_wan_forwards = 0
    forward_targets: list[tuple[dict, list[str]]] = []  # Each WAN forward and the devices it lands on, checked below
    for order, row in enumerate(opnsense["forwards"]):
        if row.get("nordr") == "1":
            continue  # "No RDR": an exception to the other forwards, not a way in
        target, wan_port = str(row.get("target") or ""), str(row.get("destination.port") or "any")
        local_port = str(row.get("local-port") or "")
        enabled = row.get("disabled") != "1"
        forwards.append(  # Every one, for the firewall page; only enabled ones on WAN expose anything
            {
                "order": order + 1,
                "enabled": enabled,
                "interface": ",".join(_interfaces(row)),
                "proto": str(row.get("protocol") or "any").lower(),
                "ip": IP_FAMILIES.get(str(row.get("ipprotocol") or ""), ""),
                "source": ("!" if row.get("source.not") == "1" else "") + str(row.get("source.network") or "any"),
                "destination": str(row.get("destination.network") or "any"),
                "wan_port": wan_port,
                "target": target,
                "local_port": local_port,
                "local_ports": resolve_ports(local_port or wan_port, port_aliases),
                "descr": row.get("descr", ""),
                "categories": named(row),
                "automatic": bool(row.get("is_automatic")),
                "issues": [],
            }
        )
        if not enabled or wan not in _interfaces(row):
            continue
        on_wan_forwards += 1
        # An alias target (host_ent_v4) is whichever LAN IPs pf says it holds; without the lookup it can't be placed
        targets = [target] if on_lan(target) else [ip for ip, names in tables.items() if target in names]
        if not targets:
            continue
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
                "ip": IP_FAMILIES.get(str(row.get("ipprotocol") or ""), ""),
            }
            for ip in targets:
                if ip in by_ip:
                    add_exposure(devices[by_ip[ip]], dict(entry))
                else:
                    issues.append(f"forward {entry['port']}/{entry['proto']} → {ip}, nothing there")
        forward_targets.append((forwards[-1], [by_ip[ip] for ip in targets if ip in by_ip]))

    # Every enabled rule goes into `rules`, in OPNsense's evaluation order, for the firewall page. The IPv4 ones are
    # matched against every device, which lists the ones that match it by index, so "LAN net → any" isn't copied
    # per row. shortcut: lists rules in order, doesn't evaluate them to a verdict (quick, first match) the way pf does.
    opnsense_logger.info("%s port forwards, %s enabled on %s", len(opnsense["forwards"]), on_wan_forwards, wan)

    rules: list[dict] = []
    lan_ip = f"{config.lan_interface}ip"
    firewall_names = {"(self)", f"{wan}ip", lan_ip}  # "This firewall", "WAN address" in the UI
    addresses = {key: ip_of(d) for key, d in devices.items()}
    for key, d in devices.items():  # The aliases pf says hold it, so the page can show their categories
        d["aliases"] = tables.get(addresses[key] or "", [])
    wan_allowed: dict[str, set[str]] = {}  # Device -> ports a WAN pass rule lets in to it, for the forward check
    for order, row in enumerate(opnsense["rules"]):
        enabled = row.get("enabled", "1") == "1"
        interfaces = [i for i in str(row.get("interface", "")).split(",") if i]
        rules.append(
            {
                "order": order + 1,
                "enabled": enabled,
                "log": str(row.get("log")).lower() in ("1", "true"),
                # Some automatic rules (DHCP, a forward's linked rule) come without one: a rule's default is pass
                "action": row.get("action") or "pass",
                "quick": row.get("quick", "1") == "1",
                "interface": ",".join(interfaces) or "floating",
                "direction": row.get("direction") or "in",
                "proto": str(row.get("protocol") or "any").lower(),
                "ip": IP_FAMILIES.get(str(row.get("ipprotocol") or ""), ""),
                "source": ("!" if row.get("source_not") == "1" else "") + str(row.get("source_net") or "any"),
                "source_port": str(row.get("source_port") or ""),
                "destination": ("!" if row.get("destination_not") == "1" else "")
                + str(row.get("destination_net") or "any"),
                "destination_port": str(row.get("destination_port") or ""),
                "destination_ports": resolve_ports(row.get("destination_port"), port_aliases),
                "descr": row.get("description", ""),
                "categories": named(row),
                # Generated by OPNsense: its defaults, anti-lockout, bogons, and a forward's linked rule
                "automatic": bool(row.get("is_automatic")),
                "issues": [],
            }
        )
        if not enabled or row.get("ipprotocol") == "inet6":
            continue  # Listed, but disabled ones match nothing, and devices are matched by their IPv4 address
        on_wan = wan in _interfaces(row) and row.get("interfacenot") != "1"
        for key, d in devices.items():
            address = addresses[key]
            if not address:
                continue
            host_tables = tables.get(address, [])
            own = firewall_names if d["static_ip"] else ()  # pf's own addresses: OPNsense's permanent ARP entries
            src = match_net(
                row.get("source_net"), row.get("source_not"), address, host_tables, config.lan_interface, own=own
            )
            dst = match_net(
                row.get("destination_net"),
                row.get("destination_not"),
                address,
                host_tables,
                config.lan_interface,
                own=own,
            )
            # About this host if a side names it, or both sides are broad ("LAN net → any"). One broad side and one
            # naming something else ("any → webservers" for a host not in it) is about that something else.
            if not ("specific" in (src, dst) or (src and dst)):
                continue
            # The specific side if there is one, else the source: "LAN net → any" is about traffic from the host.
            side = "destination" if dst == "specific" or (dst and not src) else "source"
            matched = dst if side == "destination" else src
            match = {"rule": len(rules) - 1, "side": side, "broad": matched != "specific"}
            # The firewall is one device with all of its addresses: say which one ('wanip', 'lanip', '(self)')
            field = row.get("destination_net" if side == "destination" else "source_net")
            if hits := [n.strip() for n in str(field or "").split(",") if n.strip() in own]:
                match["address"] = ",".join(hits)
            d["rules"].append(match)
            inbound = row.get("direction", "in") in ("in", "any", "")
            ported = "icmp" not in str(row.get("protocol") or "").lower()  # Ping: allowed, but no port to find open
            if on_wan and rules[-1]["action"] == "pass" and inbound and dst == "specific" and ported:
                wan_port = str(row.get("destination_port") or "any")
                wan_allowed.setdefault(key, set()).update(
                    resolve_ports(row.get("destination_port"), port_aliases) or ["any"]
                )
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
                            "ip": IP_FAMILIES.get(str(row.get("ipprotocol") or ""), ""),
                            # Not the LAN address: that's the one nmap scanned, the same as any other device's
                            **({"address": a} if (a := match.get("address", lan_ip)) != lan_ip else {}),
                        },
                    )

    # A forward only rewrites the address: pf still needs a pass rule for the host behind it, unless the forward
    # passes the traffic itself, which the API doesn't say. So this is a hint, worded as one.
    for forward, keys in forward_targets:
        wanted = forward["local_ports"] or ["any"]
        for key in keys:
            allowed = wan_allowed.get(key, set())
            if "any" not in allowed and not set(wanted) & allowed:
                forward["issues"].append(
                    f"no WAN pass rule found for {name_of(devices[key])}, unless the forward passes it"
                )
    unused_aliases = check_rules(rules, forwards, aliases)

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
        missing_since = None if seen else datetime.fromisoformat(str(d["missing_since"])).astimezone(UTC)
        missing_days = 0 if missing_since is None else (now - missing_since).total_seconds() / 86400
        if reservation and not seen and missing_days >= config.unseen_after_days:
            since = f"last seen {d['last_seen'][:10]}" if d["last_seen"] else f"not seen in {missing_days:.0f} days"
            d["issues"].append(f"reserved, {since}")
        if d["dns"] and not fixed:
            d["issues"].append("DNS override on a dynamic address")
        if d["exposed"] and not fixed:
            d["issues"].append("exposed on a dynamic address")
        if scanned and v4_done:  # Before the second pass, a forwarded port off the top ports just isn't checked yet
            open_ports = {(str(p["port"]), p["proto"]) for p in scanned["ports"] if "v4" in p["families"]}
            for e in d["exposed"]:
                if "address" in e:
                    continue  # On the firewall's WAN address (or all of them): nmap only scanned the LAN one
                protos = ("tcp", "udp") if e["proto"] in ("any", "tcp/udp") else (e["proto"],)
                if e["port"].isdigit() and not any((e["port"], proto) in open_ports for proto in protos):
                    d["issues"].append(f"exposed {e['port']}/{e['proto']} isn't open")

    rows = [{"ip": ip_of(d), **d} for d in devices.values()]
    rows.sort(key=lambda d: _ip(d["ip"]) or ipaddress.ip_address("255.255.255.255"))
    return {
        "subnet": str(lan),
        "devices": rows,
        "rules": rules,
        "forwards": forwards,
        "aliases": aliases,
        "unused_aliases": unused_aliases,
        "categories": list(categories.values()),  # In OPNsense's order, for the firewall page's filters
        "names": opnsense.get("names") or {"interfaces": {}, "networks": {}, "ranges": {}},
        "issues": issues,
    }


# Alias types a person fills in. The rest (external tables like sshlockout, URL tables, GeoIP) are filled by
# something else, so empty or unreferenced says nothing about them.
EDITED_ALIAS_TYPES = {"host", "network", "port", "networkgroup"}
RULE_FIELDS = ("source", "source_port", "destination", "destination_port")
FORWARD_FIELDS = ("source", "destination", "wan_port", "target", "local_port")


def _names(value: str) -> list[str]:
    """A rule field's names: '!host_a,host_b' is host_a and host_b."""
    return [n.strip() for n in value.removeprefix("!").split(",") if n.strip()]


def _covers(wide: dict, narrow: dict) -> bool:
    """Whether every packet `narrow` matches, `wide` matches too, judged on the fields as written.

    shortcut: compares names, not what they hold: an alias doesn't cover the hosts in it here, and 'lan' doesn't
    cover 10.42.0.5. It only finds rules a wider one makes unreachable by being any, or the very same, field by field.
    """

    def interfaces(rule: dict) -> set[str]:
        return {i.lower() for i in rule["interface"].split(",")}

    def field(key: str) -> bool:
        return wide[key] in ("any", "") or wide[key] == narrow[key]

    return (
        (wide["interface"] == "floating" or interfaces(narrow) <= interfaces(wide))
        and wide["direction"] in ("any", narrow["direction"])
        and (wide["ip"] == "v4/v6" or wide["ip"] == narrow["ip"])
        and (
            wide["proto"] in ("any", narrow["proto"])
            or (wide["proto"] == "tcp/udp" and narrow["proto"] in ("tcp", "udp"))
        )
        and all(field(key) for key in RULE_FIELDS)
    )


def check_rules(rules: list[dict], forwards: list[dict], aliases: dict[str, dict]) -> list[str]:
    """Add each rule's issues (unreachable, naming an empty alias), and return the aliases nothing uses.

    Unreachable: an earlier quick rule matches everything this one does, so pf never gets to it. shortcut: only
    an earlier quick one, which is safe to say; a later quick one, or a later non-quick one overriding a non-quick
    one, can also take a packet away, but that's evaluation, pf's job.
    """
    for i, rule in enumerate(rules):
        if not rule["enabled"]:
            continue
        wider = next((e for e in rules[:i] if e["enabled"] and e["quick"] and _covers(e, rule)), None)
        if wider:
            rule["issues"].append(f"never reached: #{wider['order']} ({wider['action']}) matches all of it first")
        for name in (n for key in RULE_FIELDS for n in _names(rule[key])):
            alias = aliases.get(name)
            if alias and alias["type"] in EDITED_ALIAS_TYPES and not alias["content"]:
                rule["issues"].append(f"{name} is empty")

    # Used: named by any rule or forward, enabled or not, or inside an alias that is
    used: set[str] = set()
    todo = [n for r in rules for key in RULE_FIELDS for n in _names(r[key])]
    todo += [n for f in forwards for key in FORWARD_FIELDS for n in _names(f[key])]
    while todo:
        name = todo.pop()
        if name in aliases and name not in used:
            used.add(name)
            todo += aliases[name]["content"]
    return sorted(name for name, a in aliases.items() if a["type"] in EDITED_ALIAS_TYPES and name not in used)


def second_pass_args(body: dict, extra_ports: Sequence[str] = ()) -> tuple[list[list[str]], list[str]]:
    """Nmap args for each run of the second pass (one per protocol) and its targets, or ([], []) if nothing to do.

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
    if not targets or not any(ports.values()):
        return [], []
    return _port_runs(ports), sorted(targets)


def _port_runs(ports: dict[str, set[str]]) -> list[list[str]]:
    """Nmap args to check exactly these ports on hosts already known to be up: one run per protocol.

    Separate runs so UDP can be paced to the targets' ICMP rate limit (UDP_SCAN_DELAY) without slowing TCP. Also,
    nmap 7.92 quits with "Unexpected error in NSE_TYPE_READ callback" on a combined -sS -sU -sV over link-local
    IPv6 addresses, while each on its own completes.
    """
    base = ["-Pn", "-T4", "-sV"]  # -Pn: they answered the main scan, no need to ping them again
    runs = []
    if ports["tcp"]:
        runs.append([*base, "-sS", "-p", f"T:{','.join(sorted(ports['tcp']))}"])
    if ports["udp"]:
        runs.append([*base, "-sU", "--scan-delay", UDP_SCAN_DELAY, "-p", f"U:{','.join(sorted(ports['udp']))}"])
    return runs


def parse_ipv6_neighbours(xml_text: str) -> dict[str, str]:
    """MAC -> link-local address, from a targets-ipv6-multicast-echo run: every host that answered the ping."""
    output = "".join(s.get("output", "") for s in ET.fromstring(xml_text).iter("script"))  # noqa: S314
    return {mac: ip for ip, raw in NEIGHBOUR.findall(output) if (mac := _mac(raw))}


def ipv6_pass_args(scan: list[dict], extra_ports: Sequence[str] = ()) -> list[list[str]]:
    """Nmap args for the IPv6 pass: every port open on any host over IPv4, plus extra_ports, one run per protocol.

    One port list for every host, since nmap takes one. ponytail: misses a service listening on IPv6 only, unless
    it's in extra_ports. A top-ports scan over IPv6 as well would catch it, for another few minutes per scan.
    """
    ports: dict[str, set[str]] = {"tcp": set(), "udp": set()}
    for entry in extra_ports:
        port, proto = entry.split("/")
        ports[proto].add(port)
    for host in scan:
        for p in host["ports"]:
            ports[p["proto"]].add(str(p["port"]))
    return _port_runs(ports)


def merge_ipv6(scan: list[dict], extra: list[dict]) -> None:
    """Fold the IPv6 pass's ports into the IPv4 hosts with the same MAC.

    A port open both ways gets v6 added to its families, one open over IPv6 alone is added as v6 only.
    ponytail: a host seen only over IPv6 is dropped, it has no IPv4 row to go on.
    """
    by_mac = {host["mac"]: host for host in scan if host["mac"]}
    for host in extra:
        if not (main := by_mac.get(host["mac"])):
            continue
        known = {(p["port"], p["proto"]): p for p in main["ports"]}
        for p in host["ports"]:
            if same := known.get((p["port"], p["proto"])):
                same["families"] = sorted({*same["families"], "v6"})
            else:
                main["ports"].append(p)


def merge_scans(scan: list[dict], extra: list[dict]) -> None:
    """Add the second pass's open ports to the hosts the main scan found. Hosts it didn't find stay unseen."""
    by_ip = {host["ip"]: host for host in scan}
    for host in extra:
        if main := by_ip.get(host["ip"]):
            known = {(p["port"], p["proto"]) for p in main["ports"]}
            main["ports"] += [p for p in host["ports"] if (p["port"], p["proto"]) not in known]


def log_scan(body: dict) -> None:
    """Log each scanned device that's in an inventory with its open ports, then a count of the ones that aren't."""
    unknown = 0
    for d in body["devices"]:
        if not d["scan"]:
            continue
        if not d["inventory"]:
            unknown += 1
            continue
        hosts = ", ".join(h["host"] for h in d["inventory"])
        ports = ", ".join(
            f"{p['port']}/{p['proto']}{'?' if p['state'] == 'open|filtered' else ''}"
            + (f" {'/'.join(p['families'])}" if "v6" in p["families"] else "")
            for p in d["scan"]["ports"]
        )
        logger.info("Scanned %s %s: %s", d["scan"]["ip"], hosts, ports or "no open ports")
    logger.info("Scanned %s addresses with no inventory host", unknown)


def ipv6_targets(scan: list[dict], ndp: dict[str, list[str]], iface: str) -> list[str]:
    """The address to scan each host at over IPv6: its global one if the NDP table has it, else its link-local one.

    Only hosts that answered discovery (host["ipv6"] set): the others are reported as no reply, not as closed.
    """
    targets = []
    for host in scan:
        if host["ipv6"]:
            routable = [a for a in ndp.get(host["mac"], []) if ipaddress.IPv6Address(a).is_global]
            targets.append(routable[0] if routable else f"{host['ipv6']}%{iface}")
    return sorted(targets)


async def scan_ipv6(config: NetworkConfig, scan: list[dict], ndp: dict[str, list[str]] | None = None) -> None:
    """Find the LAN's IPv6 hosts by multicast ping, scan the IPv4 hosts among them, merge by MAC.

    Each is scanned at its global address when OPNsense's NDP table has one: that's the address reachable beyond the
    link, so what's open there is what a rule could expose. Otherwise at its link-local one.
    """
    iface = config.ipv6_interface
    discovery = ["-6", "-sn", "--script", "targets-ipv6-multicast-echo", "-e", iface]
    neighbours = parse_ipv6_neighbours(await run_nmap(config, discovery, []))
    ndp = ndp or {}
    for host in scan:
        host["ipv6"] = neighbours.get(host["mac"])  # None: didn't answer, so "no reply" rather than "nothing open"
    targets = ipv6_targets(scan, ndp, iface)
    nmap_logger.info("IPv6: %s hosts answered, %s of them seen over IPv4", len(neighbours), len(targets))
    for args in ipv6_pass_args(scan, config.extra_ports) if targets else []:
        merge_ipv6(scan, parse_nmap(await run_nmap(config, ["-6", "-e", iface, *args], targets)))


async def lookup_aliases(
    config: NetworkConfig, opnsense: dict[str, Any], scan: list[dict], hosts: list[dict]
) -> dict[str, list[str]] | None:
    """Which aliases hold each LAN IP (None if that lookup failed), and the port aliases into opnsense, in place.

    Both are extras, not worth failing the scan over: rules by IP and named ports still match without them.
    """
    tables = None
    try:
        tables = await fetch_alias_matches(config, candidate_ips(opnsense, scan, hosts, config.subnet))
    except Exception as exc:  # noqa: BLE001 An extra, not worth the scan: rules by IP still match without it
        opnsense_logger.warning("Alias lookup failed, rules naming aliases won't match hosts: %s", exc)
    return tables


async def build_network(
    config: NetworkConfig,
    api: dict[str, bytes],
    previous: bytes | None = None,
    *,
    verbose: bool = False,
    publish: Callable[[bytes], None] | None = None,
) -> bytes:
    """Run one scan and render network.json. OPNsense and nmap run concurrently, nmap takes the minutes.

    previous is the last complete scan's body, which carries each device's last_seen forward. verbose logs every
    scanned host, which refresh_network asks for until its first scan succeeds. publish gets the body so far after
    each stage, with `passes` saying what's still to come, so a first scan shows on the page as it fills in.
    """
    now = datetime.now(UTC)
    last = json.loads(previous) if previous else None
    hosts = list(inventory_hosts(api, config.ip_var, config.mac_var))
    tables: dict[str, list[str]] | None = None  # Looked up once nmap has said which IPs there are
    passes = {"v4": "pending", "v6": "pending" if config.ipv6_interface else "off"}

    def render(scan: list[dict]) -> dict:
        body = reconcile(opnsense, scan, hosts, config, tables, last, now, v4_done=passes["v4"] == "done")
        body["passes"] = dict(passes)
        body["aliases_resolved"] = None if passes["v4"] == "pending" else tables is not None  # Not looked up yet
        body["scanned_at"] = now.isoformat()
        # refresh_network sleeps interval_seconds after a scan finishes, and the last render is when it finishes
        body["next_scan_at"] = (datetime.now(UTC) + timedelta(seconds=config.interval_seconds)).isoformat()
        body["format"] = SCAN_FORMAT
        return body

    def stage(scan: list[dict], v4: str) -> dict:
        passes["v4"] = v4
        body = render(scan)
        if publish:
            publish(json.dumps(body).encode())
        return body

    main_pass = asyncio.create_task(run_nmap(config))
    try:
        opnsense, aliases, categories, names, ndp = await asyncio.gather(
            fetch_opnsense(config),
            optional(fetch_aliases, config, "Alias lookup failed, rules naming port aliases won't match open ports"),
            optional(fetch_categories, config, "Category lookup failed, the firewall page shows none"),
            optional(fetch_names, config, "Interface name lookup failed, the firewall page shows opt1 and the like"),
            optional(fetch_ndp, config, "NDP table lookup failed, devices show link-local IPv6 addresses only"),
        )
    except BaseException:
        main_pass.cancel()
        raise
    opnsense["aliases"], opnsense["categories"], opnsense["names"], opnsense["ndp"] = aliases, categories, names, ndp
    stage([], "pending")  # OPNsense's view in seconds, nmap's takes minutes
    scan = parse_nmap(await main_pass)
    tables = await lookup_aliases(config, opnsense, scan, hosts)
    body = stage(scan, "partial")
    runs, targets = second_pass_args(body, config.extra_ports)
    for args in runs:  # Then reconcile again with whatever turned up: reconcile() is cheap, nmap is the slow part
        nmap_logger.info("Second pass: %s hosts on %s", len(targets), args[-1])
        merge_scans(scan, parse_nmap(await run_nmap(config, args, targets)))
    if config.ipv6_interface:
        stage(scan, "done")
        try:
            await scan_ipv6(config, scan, opnsense.get("ndp"))
            passes["v6"] = "done"
        except Exception as exc:  # noqa: BLE001 An extra: the IPv4 scan stands without it
            nmap_logger.warning("IPv6 scan failed, ports are IPv4 only: %s", exc)
            passes["v6"] = "failed"
    passes["v4"] = "done"
    body = render(scan)
    if verbose:
        log_scan(body)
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
        scanned_at = datetime.fromisoformat(parsed["scanned_at"]).astimezone(UTC)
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
