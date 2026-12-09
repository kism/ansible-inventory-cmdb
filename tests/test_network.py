"""Tests the LAN view: nmap's XML, the reconcile's checks, and the network.json route."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING

from ansibleinventorycmdb.config import NetworkConfig
from ansibleinventorycmdb.network import (
    SCAN_FORMAT,
    build_network,
    check_rules,
    inventory_hosts,
    ipv6_pass_args,
    ipv6_targets,
    load_cache,
    log_scan,
    match_net,
    merge_ipv6,
    merge_scans,
    parse_ipv6_neighbours,
    parse_ndp,
    parse_nmap,
    reconcile,
    resolve_ports,
    run_nmap,
    save_cache,
    second_pass_args,
)

if TYPE_CHECKING:
    import pytest
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

CONFIG = NetworkConfig(opnsense_url="https://fw", api_key="k", api_secret="s", subnet="10.0.0.0/24")  # noqa: S106

NMAP_XML = """<?xml version="1.0"?>
<nmaprun>
  <host><status state="up"/>
    <address addr="10.0.0.10" addrtype="ipv4"/><address addr="AA:AA:AA:AA:AA:10" addrtype="mac" vendor="Acme"/>
    <ports>
      <port protocol="tcp" portid="22"><state state="open"/><service name="ssh" product="OpenSSH" version="9.9"/></port>
      <port protocol="tcp" portid="80"><state state="closed"/><service name="http"/></port>
      <port protocol="tcp" portid="81"><state state="open|filtered"/></port>
      <port protocol="udp" portid="41642"><state state="open|filtered"/></port>
    </ports>
  </host>
  <host><status state="up"/>
    <address addr="10.0.0.20" addrtype="ipv4"/><address addr="AA:AA:AA:AA:AA:20" addrtype="mac"/>
    <ports><port protocol="tcp" portid="443"><state state="open"/><service name="https"/></port></ports>
  </host>
  <host><status state="up"/><address addr="10.0.0.5" addrtype="ipv4"/></host>
  <host><status state="down"/><address addr="10.0.0.99" addrtype="ipv4"/></host>
</nmaprun>"""

# Rows shaped as OPNsense returns them, field names from its MVC models.
OPNSENSE = {
    "reservations": [
        {"hw_address": "aa:aa:aa:aa:aa:10", "ip_address": "10.0.0.10", "hostname": "web"},
        {"hw_address": "aa:aa:aa:aa:aa:30", "ip_address": "10.0.0.30", "hostname": "gone"},
    ],
    "leases": [
        {"hwaddr": "aa:aa:aa:aa:aa:20", "address": "10.0.0.20", "hostname": "laptop", "state": 0},
        {"hwaddr": "aa:aa:aa:aa:aa:40", "address": "10.0.0.40", "hostname": "old", "state": 2},
    ],
    "arp": [
        {"mac": "aa:aa:aa:aa:aa:10", "ip": "10.0.0.10", "manufacturer": "Acme Corp"},
        {"mac": "bb:bb:bb:bb:bb:bb", "ip": "203.0.113.1", "manufacturer": "ISP"},  # WAN side, not the LAN
    ],
    "dns": [
        {"enabled": "1", "hostname": "web", "domain": "lan", "rr": "A", "server": "10.0.0.10"},
        {"enabled": "1", "hostname": "laptop", "domain": "lan", "rr": "A", "server": "10.0.0.20"},
        {"enabled": "1", "hostname": "ghost", "domain": "lan", "rr": "A", "server": "10.0.0.77"},
    ],
    "forwards": [
        {"disabled": "0", "interface": "wan", "protocol": "TCP", "target": "10.0.0.10", "local-port": "22"},
        {"disabled": "0", "interface": "wan", "protocol": "TCP", "target": "10.0.0.10", "local-port": "8080"},
        {"disabled": "0", "interface": "wan", "protocol": "TCP", "target": "10.0.0.20", "local-port": "443"},
        {"disabled": "1", "interface": "wan", "protocol": "TCP", "target": "10.0.0.20", "local-port": "25"},
    ],
    "rules": [
        # The forward's associated rule: the same port, not listed twice.
        {"enabled": "1", "action": "pass", "interface": "wan", "protocol": "TCP", "destination_net": "10.0.0.10",
         "destination_port": "22"},
        {"enabled": "1", "action": "pass", "interface": "lan", "protocol": "any", "destination_net": "10.0.0.20"},
    ],
}  # fmt: skip

INVENTORY = [
    {"inventory": "main", "host": "web", "ip": "10.0.0.11", "mac": "aa:aa:aa:aa:aa:10"},
    {"inventory": "main", "host": "nomac", "ip": "10.0.0.20", "mac": None},
    {"inventory": "main", "host": "vps", "ip": "198.51.100.1", "mac": None},
]


def _devices() -> tuple[dict[str, dict], list[str]]:
    body = reconcile(OPNSENSE, parse_nmap(NMAP_XML), INVENTORY, CONFIG)
    return {d["ip"]: d for d in body["devices"]}, body["issues"]


def test_log_scan(caplog: pytest.LogCaptureFixture):
    """TEST: A line per scanned inventory host with its ports, the scanned addresses with no host only counted."""
    body = reconcile(OPNSENSE, parse_nmap(NMAP_XML), INVENTORY, CONFIG)
    caplog.set_level(logging.INFO)
    log_scan(body)

    assert caplog.messages == [
        "Scanned 10.0.0.10 web: 22/tcp, 41642/udp?",
        "Scanned 10.0.0.20 nomac: 443/tcp",
        "Scanned 1 addresses with no inventory host",
    ]


def test_build_network_publishes_each_stage(monkeypatch: pytest.MonkeyPatch):
    """TEST: Each stage is published with what's still to come, and nothing's called closed before it's checked."""

    async def opnsense(_config: NetworkConfig) -> dict:
        return json.loads(json.dumps(OPNSENSE))  # A copy: the scan adds aliases to it

    async def no_aliases(*_args: object) -> dict:
        return {}

    monkeypatch.setattr("ansibleinventorycmdb.network.fetch_opnsense", opnsense)
    monkeypatch.setattr("ansibleinventorycmdb.network.fetch_alias_matches", no_aliases)
    monkeypatch.setattr("ansibleinventorycmdb.network.fetch_aliases", no_aliases)
    monkeypatch.setattr("ansibleinventorycmdb.network.fetch_categories", no_aliases)
    monkeypatch.setattr("ansibleinventorycmdb.network.fetch_names", no_aliases)
    monkeypatch.setattr("ansibleinventorycmdb.network.fetch_ndp", no_aliases)
    # Answers by what it's asked: IPv6 discovery, an IPv6 scan, or IPv4 (the main and second pass)
    fake_nmap = (
        f"import sys; print({DISCOVERY_XML!r} if '--script' in sys.argv else {IPV6_XML!r} if '-6' in sys.argv"
        f" else {NMAP_XML!r})"
    )
    config = CONFIG.model_copy(update={"nmap_command": [sys.executable, "-c", fake_nmap], "ipv6_interface": "eth0"})
    published: list[dict] = []

    final = json.loads(asyncio.run(build_network(config, {}, publish=lambda b: published.append(json.loads(b)))))

    assert [b["passes"] for b in [*published, final]] == [
        {"v4": "pending", "v6": "pending"},  # OPNsense only
        {"v4": "partial", "v6": "pending"},  # Top ports
        {"v4": "done", "v6": "pending"},  # Second pass
        {"v4": "done", "v6": "done"},
    ]
    assert not any(d["scan"] for d in published[0]["devices"])
    closed = "exposed 8080/tcp isn't open"
    web = [{d["ip"]: d for d in b["devices"]}["10.0.0.10"] for b in [*published, final]]
    assert [closed in d["issues"] for d in web] == [False, False, True, True]  # Only once the second pass has run
    assert web[-1]["scan"]["ipv6"] == "fe80::a8aa:aaff:feaa:aa10"
    assert web[-1]["scan"]["ports"][0]["families"] == ["v4", "v6"]  # 22, open both ways
    laptop = {d["ip"]: d for d in final["devices"]}["10.0.0.20"]
    assert laptop["scan"]["ipv6"] is None  # Didn't answer IPv6 discovery: "no reply" on the page


def test_run_nmap_logs_progress(caplog: pytest.LogCaptureFixture):
    """TEST: nmap's <taskprogress> lines are logged as they arrive, and the XML comes back whole."""
    progress = '<taskprogress task="SYN Stealth Scan" time="1" percent="53.39" remaining="4" etc="5"/>'
    xml_with_progress = NMAP_XML.replace("<nmaprun>", f"<nmaprun>\n{progress}")  # Where nmap puts it
    fake_nmap = f"print({xml_with_progress!r})"  # Ignores the args run_nmap adds
    config = CONFIG.model_copy(update={"nmap_command": [sys.executable, "-c", fake_nmap]})
    caplog.set_level(logging.INFO)

    xml_text = asyncio.run(run_nmap(config))

    assert "SYN Stealth Scan: 53% done, about 4 seconds left" in caplog.messages
    assert len(parse_nmap(xml_text)) == 3  # noqa: PLR2004 The three up hosts in NMAP_XML


# Shaped as nmap 7.92 writes them: the discovery script's output is one attribute, a scanned host has an ipv6 address
DISCOVERY_XML = """<?xml version="1.0"?>
<nmaprun><prescript><script id="targets-ipv6-multicast-echo" output="&#xa;\
  IP: fe80::a8aa:aaff:feaa:aa10  MAC: aa:aa:aa:aa:aa:10  IFACE: eth0&#xa;\
  IP: fe80::1234  MAC: cc:cc:cc:cc:cc:cc  IFACE: eth0&#xa;"/></prescript></nmaprun>"""
IPV6_XML = """<?xml version="1.0"?>
<nmaprun>
  <host><status state="up"/>
    <address addr="fe80::a8aa:aaff:feaa:aa10" addrtype="ipv6"/><address addr="AA:AA:AA:AA:AA:10" addrtype="mac"/>
    <ports>
      <port protocol="tcp" portid="22"><state state="open"/><service name="ssh"/></port>
      <port protocol="tcp" portid="8080"><state state="open"/><service name="http-proxy"/></port>
    </ports>
  </host>
  <host><status state="up"/>
    <address addr="fe80::1234" addrtype="ipv6"/><address addr="CC:CC:CC:CC:CC:CC" addrtype="mac"/>
    <ports><port protocol="tcp" portid="22"><state state="open"/></port></ports>
  </host>
</nmaprun>"""


def test_ipv6_pass():
    """TEST: Discovery gives MAC -> link-local; the IPv6 pass checks the IPv4-open and extra ports, merged by MAC."""
    assert parse_ipv6_neighbours(DISCOVERY_XML) == {
        "aa:aa:aa:aa:aa:10": "fe80::a8aa:aaff:feaa:aa10",
        "cc:cc:cc:cc:cc:cc": "fe80::1234",
    }

    scan = parse_nmap(NMAP_XML)
    assert ipv6_pass_args(scan, ["8080/tcp"]) == [  # One run per protocol
        ["-Pn", "-T4", "-sV", "-sS", "-p", "T:22,443,8080"],
        ["-Pn", "-T4", "-sV", "-sU", "--scan-delay", "1100ms", "-p", "U:41642"],
    ]

    merge_ipv6(scan, parse_nmap(IPV6_XML))
    web = next(h for h in scan if h["ip"] == "10.0.0.10")
    assert [(p["port"], p["proto"], p["families"]) for p in web["ports"]] == [
        (22, "tcp", ["v4", "v6"]),  # Open both ways
        (41642, "udp", ["v4"]),
        (8080, "tcp", ["v6"]),  # Open over IPv6 only
    ]
    assert len(scan) == 3  # noqa: PLR2004 The IPv6-only host isn't added: it has no IPv4 row to go on


def test_ndp():
    """TEST: NDP gives each MAC its routable addresses, global first; scans go to a global one where there is one."""
    ndp = parse_ndp([
        {"mac": "AA:AA:AA:AA:AA:10", "ip": "fe80::a8aa:aaff:feaa:aa10%bridge0"},  # Link-local: the scan's own
        {"mac": "aa:aa:aa:aa:aa:10", "ip": "fd00::10"},  # ULA: kept, after the global one
        {"mac": "aa:aa:aa:aa:aa:10", "ip": "2400:ec40::10"},
        {"mac": "aa:aa:aa:aa:aa:10", "ip": "2400:ec40::10"},  # Listed twice: once
        {"mac": "aa:aa:aa:aa:aa:20", "ip": "fd00::20"},
        {"mac": "aa:aa:aa:aa:aa:30", "ip": "not an address"},
    ])  # fmt: skip
    assert ndp == {"aa:aa:aa:aa:aa:10": ["2400:ec40::10", "fd00::10"], "aa:aa:aa:aa:aa:20": ["fd00::20"]}

    scan = [
        {"mac": "aa:aa:aa:aa:aa:10", "ipv6": "fe80::10"},
        {"mac": "aa:aa:aa:aa:aa:20", "ipv6": "fe80::20"},  # ULA only: scanned at its link-local
        {"mac": "aa:aa:aa:aa:aa:30", "ipv6": None},  # Didn't answer: not scanned
    ]
    assert ipv6_targets(scan, ndp, "eth0") == ["2400:ec40::10", "fe80::20%eth0"]

    devices = {d["mac"]: d for d in reconcile({**OPNSENSE, "ndp": ndp}, [], [], CONFIG)["devices"]}
    assert devices["aa:aa:aa:aa:aa:10"]["ipv6"] == ["2400:ec40::10", "fd00::10"]


def test_parse_nmap():
    """TEST: Up hosts only, open ports (and silent UDP ones), MACs in one spelling, the scanner with no MAC."""
    hosts = {h["ip"]: h for h in parse_nmap(NMAP_XML)}

    assert set(hosts) == {"10.0.0.10", "10.0.0.20", "10.0.0.5"}
    assert hosts["10.0.0.10"]["mac"] == "aa:aa:aa:aa:aa:10"
    assert hosts["10.0.0.10"]["ports"] == [
        {"port": 22, "proto": "tcp", "service": "ssh OpenSSH 9.9", "state": "open", "families": ["v4"]},
        {"port": 41642, "proto": "udp", "service": "", "state": "open|filtered", "families": ["v4"]},
    ]
    assert hosts["10.0.0.5"]["mac"] is None


def test_reconcile_issues():
    """TEST: Each discrepancy lands on the device it's about."""
    devices, issues = _devices()

    assert set(devices) == {"10.0.0.5", "10.0.0.10", "10.0.0.20", "10.0.0.30"}  # No expired lease, WAN ARP, VPS

    web = devices["10.0.0.10"]
    assert web["vendor"] == "Acme Corp"
    assert web["dns"] == ["web.lan"]
    assert [(e["port"], e["via"]) for e in web["exposed"]] == [("22", "forward"), ("8080", "forward")]
    assert web["issues"] == ["inventory says 10.0.0.11, reserved 10.0.0.10", "exposed 8080/tcp isn't open"]

    laptop = devices["10.0.0.20"]
    assert [h["host"] for h in laptop["inventory"]] == ["nomac"]  # Matched by IP
    assert laptop["issues"] == [
        "nomac has no MAC in the inventory",
        "dynamic lease",
        "DNS override on a dynamic address",
        "exposed on a dynamic address",
    ]

    assert devices["10.0.0.30"]["issues"] == []  # Unseen, but only since this scan: see test_reconcile_unseen
    assert devices["10.0.0.5"]["issues"] == ["not in inventory"]
    assert issues == ["DNS override ghost.lan → 10.0.0.77, nothing there"]


def test_inventory_hosts(api):
    """TEST: Hosts come out of the rendered API's inventory objects, not their children."""
    hosts = list(inventory_hosts(api, "ansible_host", "nope"))
    assert hosts
    assert all(h["inventory"] == "test_main" and h["mac"] is None for h in hosts)


def test_network_route(client: TestClient, app: FastAPI):
    """TEST: 404 unconfigured (as on the Worker), 503 before the first scan, then the body."""
    assert client.get("/api/network.json").status_code == HTTPStatus.NOT_FOUND

    app.state.config.network = CONFIG
    assert client.get("/api/network.json").status_code == HTTPStatus.SERVICE_UNAVAILABLE

    app.state.network = json.dumps({"devices": []}).encode()
    response = client.get("/api/network.json")
    assert response.status_code == HTTPStatus.OK
    assert response.json() == {"devices": []}


def test_cache(tmp_path):
    """TEST: A saved scan comes back with its age; a missing or junk cache is None rather than an exception."""
    path = tmp_path / "network.json"
    assert load_cache(path) is None

    old = json.dumps({"scanned_at": "2026-01-01T00:00:00+00:00", "devices": []}).encode()
    save_cache(path, old)
    assert load_cache(path) is None  # No format: cached by a version before this one

    body = json.dumps({"scanned_at": "2026-01-01T00:00:00+00:00", "devices": [], "format": SCAN_FORMAT}).encode()
    save_cache(path, body)
    cached = load_cache(path)
    assert cached is not None
    assert cached[0] == body
    assert cached[1] > 0

    path.write_bytes(b"{not json")
    assert load_cache(path) is None


def test_reconcile_without_nmap_macs():
    """TEST: Unprivileged nmap reports no MACs; hosts are matched by OPNsense's IPs, or the inventory's MAC."""
    scan = [
        {
            "ip": "10.0.0.10",
            "mac": None,
            "vendor": "",
            "ports": [{"port": 22, "proto": "tcp", "service": "ssh", "families": ["v4"]}],
        },
        {
            "ip": "10.0.0.1",
            "mac": None,
            "vendor": "",
            "ports": [{"port": 443, "proto": "tcp", "service": "https", "families": ["v4"]}],
        },
    ]
    inventory = [
        {"inventory": "main", "host": "web", "ip": "10.0.0.10", "mac": "aa:aa:aa:aa:aa:10"},
        {"inventory": "main", "host": "fw", "ip": "10.0.0.1", "mac": "aa:aa:aa:aa:aa:01"},
        {"inventory": "main", "host": "phone", "ip": "10.0.0.20", "mac": "{{ secret_phone_mac }}"},
    ]
    body = reconcile(OPNSENSE, scan, inventory, CONFIG)
    devices = {d["ip"]: d for d in body["devices"]}

    assert devices["10.0.0.10"]["mac"] == "aa:aa:aa:aa:aa:10"
    assert devices["10.0.0.10"]["scan"]["ports"] == scan[0]["ports"]
    assert devices["10.0.0.1"]["mac"] == "aa:aa:aa:aa:aa:01"
    assert devices["10.0.0.1"]["scan"] is not None
    assert not any(d["mac"] is None and d["inventory"] for d in body["devices"])
    assert not any("belongs to" in issue for d in body["devices"] for issue in d["issues"])
    assert "phone's MAC is a secret in the inventory, matched on IP" in devices["10.0.0.20"]["issues"]


def test_match_net():
    """TEST: A host's own IP or an alias holding it is specific; any, LAN net, wider CIDRs and negations are broad."""
    tables = ["webservers"]

    def match(value: str, negate: str = "0") -> str | None:
        return match_net(value, negate, "10.0.0.10", tables, "lan")

    assert match("10.0.0.10") == "specific"
    assert match("10.0.0.10/32") == "specific"
    assert match("webservers") == "specific"
    assert match("other_alias,webservers") == "specific"
    assert match("any") == "broad"
    assert match("") == "broad"  # An empty field is any
    assert match("lan") == "broad"
    assert match("10.0.0.0/24") == "broad"
    assert match("10.0.0.20") is None
    assert match("(self)") is None  # Unless the host is the firewall:
    assert match_net("(self)", "0", "10.0.0.1", [], "lan", own={"(self)", "wanip"}) == "specific"
    assert match_net("wanip", "0", "10.0.0.1", [], "lan", own={"(self)", "wanip"}) == "specific"
    assert match("opt1") is None
    assert match("10.0.0.20", negate="1") == "broad"
    assert match("webservers", negate="1") is None


def test_reconcile_rules():
    """TEST: Every enabled rule is listed once, IPv4 ones matched per device, a WAN pass to an alias is exposure."""
    opnsense = {
        **OPNSENSE,
        "forwards": [
            {"disabled": "0", "interface": "wan", "protocol": "TCP", "target": "10.0.0.10", "local-port": "22",
             "destination.port": "2222", "source.network": "203.0.113.0/24", "ipprotocol": "inet"},
            {"disabled": "1", "interface": "wan", "protocol": "TCP", "target": "10.0.0.10", "local-port": "80"},
            {"disabled": "0", "interface": "opt1", "protocol": "TCP", "target": "10.0.0.10", "local-port": "svc_web",
             "destination.port": "8080"},
        ],
        "aliases": {"svc_web": {"type": "port", "content": ["80", "443"], "description": "web", "categories": ["c1"]}},
        "categories": {"c1": {"name": "Internet", "color": "fefb00"}, "c2": {"name": "Internal", "color": "ff40ff"}},
        "names": {"interfaces": {"opt4": "Tailscale"}, "networks": {"opt4ip": "Tailscale address"}, "ranges": {}},
        "rules": [
            {"enabled": "1", "action": "pass", "interface": "lan", "source_net": "lan", "destination_net": "any",
             "categories": "c2,gone", "is_automatic": True},
            {"enabled": "1", "action": "pass", "interface": "wan", "protocol": "TCP", "destination_net": "webservers",
             "destination_port": "443", "description": "https in", "ipprotocol": "inet"},
            {"enabled": "0", "action": "pass", "interface": "wan", "destination_net": "10.0.0.10"},
            {"enabled": "1", "interface": "lan", "ipprotocol": "inet6", "destination_net": "any"},  # No action
            {"enabled": "1", "action": "block", "interface": "lan", "source_net": "10.0.0.20",
             "destination_net": "any", "description": "laptop no internet"},
            {"enabled": "1", "action": "pass", "interface": "wan", "protocol": "TCP", "ipprotocol": "inet46",
             "destination_net": "10.0.0.10", "destination_port": "22", "description": "the forward's rule"},
        ],
    }  # fmt: skip
    body = reconcile(opnsense, parse_nmap(NMAP_XML), [], CONFIG, {"10.0.0.10": ["webservers"]})
    devices = {d["ip"]: d for d in body["devices"]}
    rules = body["rules"]

    assert [r["order"] for r in rules] == [1, 2, 3, 4, 5, 6]  # Every rule: the disabled one marked, inet6 kept
    assert [r["enabled"] for r in rules] == [True, True, False, True, True, True]
    assert rules[3]["action"] == "pass"  # Missing, as on some automatic rules: pf's default
    assert [r["ip"] for r in rules] == ["", "v4", "", "v6", "", "v4/v6"]  # No ipprotocol: OPNsense doesn't say
    assert rules[1]["descr"] == "https in"
    assert rules[5]["destination_ports"] == ["22"]
    assert all(rules[m["rule"]]["enabled"] for d in devices.values() for m in d["rules"])  # Disabled: matches nothing
    assert not any(rules[m["rule"]]["ip"] == "v6" for d in devices.values() for m in d["rules"])  # Matched by IPv4
    # Every forward is listed, WAN or not, disabled or not, its host port resolved; the WAN one has its pass rule
    assert [(f["order"], f["enabled"], f["interface"], f["local_ports"]) for f in body["forwards"]] == [
        (1, True, "wan", ["22"]),
        (2, False, "wan", ["80"]),
        (3, True, "opt1", ["80", "443"]),
    ]
    assert [f["issues"] for f in body["forwards"]] == [[], [], []]
    assert body["aliases"]["svc_web"]["description"] == "web"
    # Categories by name, an unknown uuid dropped; the list itself in OPNsense's order for the filters
    assert rules[0]["categories"] == ["Internal"]
    assert rules[1]["categories"] == []
    assert [r["automatic"] for r in rules[:2]] == [True, False]
    assert body["aliases"]["svc_web"]["categories"] == ["Internet"]
    assert [c["name"] for c in body["categories"]] == ["Internet", "Internal"]
    assert body["names"]["interfaces"] == {"opt4": "Tailscale"}  # Passed through for the page
    assert devices["10.0.0.10"]["aliases"] == ["webservers"]  # What pf says holds it
    assert devices["10.0.0.20"]["aliases"] == []

    web = devices["10.0.0.10"]
    assert [(rules[m["rule"]]["order"], m["side"], m["broad"]) for m in web["rules"]] == [
        (1, "source", True),  # LAN net → any: from this host, along with everything else
        (2, "destination", False),  # WAN → webservers alias, which holds it
        (6, "destination", False),
    ]
    assert [(e["port"], e["via"], e["wan_port"], e["source"], e["ip"]) for e in web["exposed"]] == [
        ("22", "forward", "2222", "203.0.113.0/24", "v4/v6"),  # A v4 forward, its rule v4/v6
        ("443", "WAN rule", "443", "any", "v4"),
    ]

    laptop = devices["10.0.0.20"]
    assert [(rules[m["rule"]]["order"], m["side"], m["broad"]) for m in laptop["rules"]] == [
        (1, "source", True),
        (5, "source", False),
    ]


def test_reconcile_unseen():
    """TEST: A reservation is flagged once nothing has answered on it for unseen_after_days, across scans."""
    now = datetime(2026, 12, 10, tzinfo=UTC)
    devices = {d["mac"]: d for d in reconcile(OPNSENSE, [], [], CONFIG, now=now)["devices"]}
    gone = devices["aa:aa:aa:aa:aa:30"]
    assert gone["missing_since"] == now.isoformat()
    assert gone["last_seen"] is None
    assert devices["aa:aa:aa:aa:aa:10"]["last_seen"] == now.isoformat()  # In ARP

    gone_since, web_seen = "2026-12-01T00:00:00+00:00", "2026-12-09T00:00:00+00:00"
    previous = {
        "devices": [
            {"mac": "aa:aa:aa:aa:aa:30", "ip": "10.0.0.30", "last_seen": None, "missing_since": gone_since},
            {"mac": "aa:aa:aa:aa:aa:10", "ip": "10.0.0.10", "last_seen": web_seen, "missing_since": None},
        ]
    }
    opnsense = {**OPNSENSE, "arp": []}  # Now nothing answers on 10.0.0.10 either
    devices = {d["mac"]: d for d in reconcile(opnsense, [], [], CONFIG, previous=previous, now=now)["devices"]}
    assert "reserved, not seen in 9 days" in devices["aa:aa:aa:aa:aa:30"]["issues"]
    web = devices["aa:aa:aa:aa:aa:10"]
    assert web["last_seen"] == web_seen  # Carried forward
    assert web["missing_since"] == now.isoformat()
    assert not any("reserved" in issue for issue in web["issues"])  # Only a day: not yet


def test_reconcile_firewall_and_wan_case():
    """TEST: The firewall's own (permanent ARP) address counts as static; a forward on 'WAN' is on wan."""
    opnsense = {
        **OPNSENSE,
        "arp": [{"mac": "aa:aa:aa:aa:aa:01", "ip": "10.0.0.1", "permanent": True}],
        "dns": [{"enabled": "1", "hostname": "fw", "domain": "lan", "rr": "A", "server": "10.0.0.1"}],
        "forwards": [
            {"disabled": "0", "interface": "WAN", "protocol": "TCP", "target": "10.0.0.1", "local-port": "22"}
        ],
    }
    inventory = [{"inventory": "main", "host": "fw", "ip": "10.0.0.1", "mac": "AA:AA:AA:AA:AA:01"}]
    fw = next(d for d in reconcile(opnsense, [], inventory, CONFIG)["devices"] if d["ip"] == "10.0.0.1")

    assert fw["static_ip"] is True
    assert [e["port"] for e in fw["exposed"]] == ["22"]
    assert fw["issues"] == []  # No "no reservation", "DNS override on a dynamic address" or "exposed on a dynamic"


def test_reconcile_wan_to_firewall_and_alias_forwards():
    """TEST: A WAN pass rule to the firewall's own address exposes the firewall; a forward to an alias, its hosts."""
    opnsense = {
        **OPNSENSE,
        "arp": [{"mac": "aa:aa:aa:aa:aa:01", "ip": "10.0.0.1", "permanent": True}, *OPNSENSE["arp"]],
        "forwards": [
            {"disabled": "0", "interface": "wan", "protocol": "TCP", "target": "host_web", "local-port": "22",
             "destination.port": "2222", "descr": "SSH > web"},
            {"disabled": "0", "interface": "wan", "protocol": "TCP", "target": "host_gone", "local-port": "80"},
        ],
        "rules": [
            {"enabled": "1", "action": "pass", "interface": "wan", "protocol": "UDP", "destination_net": "wanip",
             "destination_port": "41641", "description": "Allow Tailscale"},
            {"enabled": "1", "action": "pass", "interface": "wan", "protocol": "ICMP", "destination_net": "wanip",
             "description": "Allow Ping on WAN"},  # Listed among its rules, but not a port
        ],
    }  # fmt: skip
    tables = {"10.0.0.10": ["host_web"]}  # pf's answer: host_web holds 10.0.0.10; nothing holds host_gone
    body = reconcile(opnsense, parse_nmap(NMAP_XML), [], CONFIG, tables)
    devices = {d["ip"]: d for d in body["devices"]}

    assert [(e["port"], e["proto"], e["via"], e["address"]) for e in devices["10.0.0.1"]["exposed"]] == [
        ("41641", "udp", "WAN rule", "wanip")
    ]
    fw_rules = [(body["rules"][m["rule"]]["descr"], m.get("address")) for m in devices["10.0.0.1"]["rules"]]
    assert "isn't open" not in str(devices["10.0.0.1"]["issues"])  # nmap scanned 10.0.0.1, not the WAN address
    assert ("Allow Tailscale", "wanip") in fw_rules  # On its WAN address, not the LAN one it's keyed by
    assert not any(m.get("address") for m in devices["10.0.0.10"]["rules"])  # Only the firewall has more than one
    assert [(e["port"], e["via"], e["wan_port"]) for e in devices["10.0.0.10"]["exposed"]] == [
        ("22", "forward", "2222")
    ]
    assert not any(e for d in devices.values() for e in d["exposed"] if e["port"] == "80")  # Unresolved: skipped
    # No WAN pass rule lets 22 in to the host the forward lands on: flagged, as a hint
    assert body["forwards"][0]["issues"] == ["no WAN pass rule found for web, unless the forward passes it"]
    assert body["forwards"][1]["issues"] == []  # Landed nowhere: nothing to check


def test_check_rules():
    """TEST: An earlier quick rule matching everything a later one does flags it; empty and unused aliases show."""

    def rule(order: int, **fields: object) -> dict:
        base = {"order": order, "enabled": True, "quick": True, "action": "pass", "interface": "lan", "direction": "in",
                "ip": "v4", "proto": "tcp", "source": "any", "source_port": "", "destination": "any",
                "destination_port": "", "issues": []}  # fmt: skip
        return {**base, **fields}

    rules = [
        rule(1, action="block", destination="host_web", destination_port="22"),
        rule(2, destination="host_web", destination_port="22"),  # Same as 1: never reached
        rule(3, destination="host_web", destination_port="443"),  # Another port: fine
        rule(4, interface="floating", action="block", quick=False, source="bad"),  # Not quick: shadows nothing
        rule(5, source="bad"),
        rule(6, interface="floating", ip="v4/v6", proto="any", action="block", source="empty"),  # Names an empty one
        rule(7, source="empty", destination="host_web"),  # Inside 6: every interface, family, protocol and port
        rule(8, enabled=False, source="grp"),  # Disabled: not checked, but still uses its aliases
    ]
    aliases = {
        "host_web": {"type": "host", "content": ["10.0.0.10"]},
        "empty": {"type": "host", "content": []},
        "grp": {"type": "networkgroup", "content": ["nested"]},
        "nested": {"type": "network", "content": ["10.1.0.0/16"]},
        "lonely": {"type": "host", "content": ["10.0.0.99"]},
        "bogons": {"type": "external", "content": []},  # Filled by OPNsense: never empty or unused to us
    }
    forward = {"source": "any", "destination": "wanip", "wan_port": "22", "target": "fwd", "local_port": ""}
    aliases["fwd"] = {"type": "host", "content": ["10.0.0.5"]}
    unused = check_rules(rules, [forward], aliases)

    assert [r["issues"] for r in rules] == [
        [],
        ["never reached: #1 (block) matches all of it first"],
        [],
        [],
        [],
        ["empty is empty"],
        ["never reached: #6 (block) matches all of it first", "empty is empty"],
        [],
    ]
    assert unused == ["lonely"]  # nested counts through grp, fwd through the forward


def test_port_aliases():
    """TEST: Rules naming ports by alias (nested too) or service name expose the port numbers nmap reports."""
    aliases = {"svc_game": ["25565", "svc_more"], "svc_more": ["8000:8010"]}
    assert resolve_ports("svc_game,ssh", aliases) == ["25565", "8000:8010", "22"]
    assert resolve_ports("", aliases) == []

    opnsense = {
        **OPNSENSE,
        "forwards": [],
        "rules": [
            {
                "enabled": "1",
                "interface": "wan",
                "action": "pass",
                "protocol": "TCP",
                "source_net": "any",
                "destination_net": "10.0.0.10",
                "destination_port": "svc_game",
            }
        ],
        "aliases": {name: {"type": "port", "content": content, "description": ""} for name, content in aliases.items()},
    }
    web = next(d for d in reconcile(opnsense, [], [], CONFIG)["devices"] if d["ip"] == "10.0.0.10")
    assert [(e["port"], e["wan_port"]) for e in web["exposed"]] == [("25565", "svc_game"), ("8000:8010", "svc_game")]


def test_exposed_scan():
    """TEST: The second pass covers each exposed port, UDP too, on scanned hosts only, and adds what it finds."""
    scan = [{"ip": "10.0.0.10", "ports": [{"port": 22, "proto": "tcp", "service": "ssh", "families": ["v4"]}]}]
    exposure = {"via": "forward", "descr": "", "wan_port": "", "source": "any"}
    body = {
        "devices": [
            {"scan": scan[0], "exposed": [{**exposure, "port": "25565", "proto": "tcp"}]},
            {"scan": scan[0], "exposed": [{**exposure, "port": "41641", "proto": "any"}]},
            {"scan": None, "exposed": [{**exposure, "port": "80", "proto": "tcp"}]},  # Not seen: not rescanned
        ]
    }
    assert second_pass_args(body) == (  # One run per protocol, UDP paced to the targets' ICMP rate limit
        [
            ["-Pn", "-T4", "-sV", "-sS", "-p", "T:25565,41641"],
            ["-Pn", "-T4", "-sV", "-sU", "--scan-delay", "1100ms", "-p", "U:41641"],
        ],
        ["10.0.0.10"],
    )
    # Extra ports go to every scanned host, even with nothing exposed
    unexposed = {"devices": [{"scan": scan[0], "exposed": []}, {"scan": None, "exposed": []}]}
    assert second_pass_args(unexposed, ["6000-6009/udp"]) == (
        [["-Pn", "-T4", "-sV", "-sU", "--scan-delay", "1100ms", "-p", "U:6000-6009"]],
        ["10.0.0.10"],
    )
    assert second_pass_args({"devices": []}) == ([], [])

    minecraft = {"port": 25565, "proto": "tcp", "service": "minecraft", "families": ["v4"]}
    merge_scans(scan, [{"ip": "10.0.0.10", "ports": [minecraft]}, {"ip": "10.0.0.99", "ports": [minecraft]}])
    assert [p["port"] for p in scan[0]["ports"]] == [22, 25565]
    assert len(scan) == 1
