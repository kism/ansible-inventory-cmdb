"""Tests the LAN view: nmap's XML, the reconcile's checks, and the network.json route."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING

from ansibleinventorycmdb.config import NetworkConfig
from ansibleinventorycmdb.network import (
    SCAN_FORMAT,
    inventory_hosts,
    load_cache,
    match_net,
    merge_scans,
    parse_nmap,
    reconcile,
    resolve_ports,
    save_cache,
    second_pass_args,
)

if TYPE_CHECKING:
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


def test_parse_nmap():
    """TEST: Up hosts only, open ports only, MACs in one spelling, and the scanner itself with no MAC."""
    hosts = {h["ip"]: h for h in parse_nmap(NMAP_XML)}

    assert set(hosts) == {"10.0.0.10", "10.0.0.20", "10.0.0.5"}
    assert hosts["10.0.0.10"]["mac"] == "aa:aa:aa:aa:aa:10"
    assert hosts["10.0.0.10"]["ports"] == [{"port": 22, "proto": "tcp", "service": "ssh OpenSSH 9.9"}]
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
        {"ip": "10.0.0.10", "mac": None, "vendor": "", "ports": [{"port": 22, "proto": "tcp", "service": "ssh"}]},
        {"ip": "10.0.0.1", "mac": None, "vendor": "", "ports": [{"port": 443, "proto": "tcp", "service": "https"}]},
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
    assert match("(self)") is None
    assert match("opt1") is None
    assert match("10.0.0.20", negate="1") == "broad"
    assert match("webservers", negate="1") is None


def test_reconcile_rules():
    """TEST: Rules are matched per device in order, written once, and a WAN pass to an alias counts as exposure."""
    opnsense = {
        **OPNSENSE,
        "forwards": [
            {"disabled": "0", "interface": "wan", "protocol": "TCP", "target": "10.0.0.10", "local-port": "22",
             "destination.port": "2222", "source.network": "203.0.113.0/24"},
        ],
        "rules": [
            {"enabled": "1", "action": "pass", "interface": "lan", "source_net": "lan", "destination_net": "any"},
            {"enabled": "1", "action": "pass", "interface": "wan", "protocol": "TCP", "destination_net": "webservers",
             "destination_port": "443", "description": "https in"},
            {"enabled": "0", "action": "pass", "interface": "wan", "destination_net": "10.0.0.10"},
            {"enabled": "1", "action": "pass", "interface": "lan", "ipprotocol": "inet6", "destination_net": "any"},
            {"enabled": "1", "action": "block", "interface": "lan", "source_net": "10.0.0.20",
             "destination_net": "any", "description": "laptop no internet"},
        ],
    }  # fmt: skip
    body = reconcile(opnsense, parse_nmap(NMAP_XML), [], CONFIG, {"10.0.0.10": ["webservers"]})
    devices = {d["ip"]: d for d in body["devices"]}
    rules = body["rules"]

    assert [r["order"] for r in rules] == [1, 2, 5]  # Disabled and inet6-only rules skipped, the rest once each
    assert rules[1]["descr"] == "https in"

    web = devices["10.0.0.10"]
    assert [(rules[m["rule"]]["order"], m["side"], m["broad"]) for m in web["rules"]] == [
        (1, "source", True),  # LAN net → any: from this host, along with everything else
        (2, "destination", False),  # WAN → webservers alias, which holds it
    ]
    assert [(e["port"], e["via"], e["wan_port"], e["source"]) for e in web["exposed"]] == [
        ("22", "forward", "2222", "203.0.113.0/24"),
        ("443", "WAN rule", "443", "any"),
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
        "port_aliases": aliases,
    }
    web = next(d for d in reconcile(opnsense, [], [], CONFIG)["devices"] if d["ip"] == "10.0.0.10")
    assert [(e["port"], e["wan_port"]) for e in web["exposed"]] == [("25565", "svc_game"), ("8000:8010", "svc_game")]


def test_exposed_scan():
    """TEST: The second pass covers each exposed port, UDP too, on scanned hosts only, and adds what it finds."""
    scan = [{"ip": "10.0.0.10", "ports": [{"port": 22, "proto": "tcp", "service": "ssh"}]}]
    exposure = {"via": "forward", "descr": "", "wan_port": "", "source": "any"}
    body = {
        "devices": [
            {"scan": scan[0], "exposed": [{**exposure, "port": "25565", "proto": "tcp"}]},
            {"scan": scan[0], "exposed": [{**exposure, "port": "41641", "proto": "any"}]},
            {"scan": None, "exposed": [{**exposure, "port": "80", "proto": "tcp"}]},  # Not seen: not rescanned
        ]
    }
    assert second_pass_args(body) == (
        ["-Pn", "-T4", "-sV", "-sS", "-sU", "-p", "T:25565,41641,U:41641"],
        ["10.0.0.10"],
    )
    # Extra ports go to every scanned host, even with nothing exposed
    unexposed = {"devices": [{"scan": scan[0], "exposed": []}, {"scan": None, "exposed": []}]}
    assert second_pass_args(unexposed, ["6000-6009/udp"]) == (
        ["-Pn", "-T4", "-sV", "-sU", "-p", "U:6000-6009"],
        ["10.0.0.10"],
    )
    assert second_pass_args({"devices": []}) == ([], [])

    minecraft = {"port": 25565, "proto": "tcp", "service": "minecraft"}
    merge_scans(scan, [{"ip": "10.0.0.10", "ports": [minecraft]}, {"ip": "10.0.0.99", "ports": [minecraft]}])
    assert [p["port"] for p in scan[0]["ports"]] == [22, 25565]
    assert len(scan) == 1
