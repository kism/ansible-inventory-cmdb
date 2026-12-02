---
name: firewalld-ports
description: Collect the ports opened by firewalld service XML files in ../ansible-playbooks and put them in network.extra_ports in instance/config.yml, so the network view's second nmap pass checks them. Use when asked to sync, refresh or update the extra ports, or to find what ports the playbooks open.
---

# Sync extra_ports from the playbooks' firewalld XML

The network view's main nmap scan only covers `--top-ports`, TCP. `network.extra_ports` in `instance/config.yml`
is checked on every scanned host in a second pass, TCP and UDP. The playbooks repo defines what its services
listen on as firewalld service files, so that's the source of truth for this list.

## Steps

1. Extract every `<port>` from the firewalld XML. Parse it as XML — some elements span lines, so grep misses them:

   ```bash
   python3 -I - ../ansible-playbooks <<'EOF'
   import pathlib, sys, xml.etree.ElementTree as ET
   for path in sorted(pathlib.Path(sys.argv[1]).rglob("*.xml")):
       try:
           root = ET.parse(path).getroot()
       except ET.ParseError as exc:
           print(f"SKIP {path}: {exc}", file=sys.stderr)
           continue
       for port in root.iter("port"):
           print(f"{port.get('port')}/{port.get('protocol')}\t{path}")
   EOF
   ```

2. Filter the list:
   - Drop anything that isn't `N/tcp`, `N/udp`, `N-M/tcp` or `N-M/udp` (a templated `{{ }}` value, `sctp`). The
     config rejects other shapes at startup.
   - Drop ranges wider than about 20 ports, like `32768-60999` (an ephemeral range, not a service): nmap would scan
     them on every host. Say which ones you dropped.
   - Drop ports already in nmap's top 1000 TCP only if you're sure; when in doubt keep them, a duplicate is harmless.
   - De-duplicate, and sort by protocol then port number.

3. Show the user the resulting list next to the current `network.extra_ports` (added / removed), with the file each
   new port came from, before writing anything.

4. Once they agree, set `network.extra_ports` in `instance/config.yml` to the list, as a YAML flow or block list of
   quoted strings (`"25565/tcp"`). Edit only that key: the file holds the OPNsense API secret, so don't rewrite it
   through a YAML round trip, and never print the secret. If there's no `network:` section, stop and say so.

5. The running app reads config at startup, so tell the user it takes a restart. The ports are checked on the next
   scan, or straight away if `instance/network.json` is deleted before restarting.
