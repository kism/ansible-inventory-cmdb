"""Tests the LAN view: nmap's XML, the reconcile's checks, and the network.json route."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import TYPE_CHECKING

from ansibleinventorycmdb.config import NetworkConfig
from ansibleinventorycmdb.network import inventory_hosts, load_cache, parse_nmap, reconcile, save_cache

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

    assert devices["10.0.0.30"]["issues"] == ["reserved, not seen"]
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

    body = json.dumps({"scanned_at": "2026-01-01T00:00:00+00:00", "devices": []}).encode()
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
    assert "phone has no MAC in the inventory" in devices["10.0.0.20"]["issues"]
