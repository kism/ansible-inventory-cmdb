// The network page's data (network.json, served by the web app only) and the logic its rendering hangs off.

export interface Port {
  port: number
  proto: string
  service: string
}

export interface Exposure {
  port: string // On the host
  proto: string
  via: string // 'forward' or 'WAN rule'
  descr: string
  wan_port: string // On the WAN side, the same as port unless a forward maps it
  source: string // Who may come in: 'any', an alias, a CIDR
}

/** One firewall rule, in OPNsense's evaluation order (order). A leading ! on source/destination is a negation. */
export interface Rule {
  order: number
  action: string // pass, block, reject
  quick: boolean
  interface: string // comma separated, or 'floating'
  direction: string
  proto: string
  source: string
  source_port: string
  destination: string
  destination_port: string
  descr: string
}

/** A rule that matches a device: which side names it, and whether only broadly (any, LAN net, a wider CIDR). */
export interface RuleMatch {
  rule: number // index into Network.rules
  side: 'source' | 'destination'
  broad: boolean
}

export interface Device {
  ip: string | null
  mac: string | null
  vendor: string
  inventory: { inventory: string; host: string; ip: string }[]
  reservation: { ip: string; hostname: string } | null
  lease: { ip: string; hostname: string; type: string } | null
  arp_ip: string | null
  static_ip: boolean // One of the firewall's own addresses: static without a reservation
  last_seen: string | null // ISO time of the last scan that saw it, null if none has since tracking began
  missing_since: string | null // ISO time of the first scan in the current run of not seeing it
  scan: { ip: string; ports: Port[] } | null
  dns: string[]
  exposed: Exposure[]
  rules: RuleMatch[]
  issues: string[]
}

export interface Network {
  subnet: string
  scanned_at: string
  devices: Device[]
  rules: Rule[]
  aliases_resolved?: boolean // false when the alias lookup failed: rules naming aliases didn't match anything
  issues: string[]
}

/** The filter buttons, in order: tag -> label. 'all' matches every row. */
export const FILTERS: [string, string][] = [
  ['all', 'All'],
  ['issues', 'Issues'],
  ['exposed', 'Internet'],
  ['dynamic', 'Dynamic lease'],
  ['unknown', 'Not in inventory'],
  ['unseen', 'Not seen'],
]

/** The filter tags a device's row carries. */
export function deviceTags(d: Device): string[] {
  const tags = ['all']
  if (d.issues.length) tags.push('issues')
  if (d.exposed.length) tags.push('exposed')
  if (d.lease && !d.reservation && !d.static_ip) tags.push('dynamic')
  if (!d.inventory.length) tags.push('unknown')
  if (!d.scan && !d.arp_ip && !d.lease) tags.push('unseen')
  return tags
}

// ponytail: matched on network.py's wording. An issue about internet exposure or a wrong address is the red kind.
const SEVERE = /exposed|belongs to/

export function isSevere(issue: string): boolean {
  return SEVERE.test(issue)
}

/** The row's colour: 'bad' for any severe issue, 'warn' for any other, '' for none. */
export function severity(d: Device): string {
  if (d.issues.some(isSevere)) return 'bad'
  return d.issues.length ? 'warn' : ''
}

/** The exposure that reaches an open port, if any. A forward's protocol can be 'any' or 'tcp/udp'. */
export function exposureOf(port: Port, exposed: Exposure[]): Exposure | undefined {
  return exposed.find(
    (e) => e.port === String(port.port) && (e.proto === port.proto || e.proto === 'any' || e.proto === 'tcp/udp'),
  )
}

/** Exposures that match no open port: forwarded to something closed, a range, or 'any'. */
export function unmatchedExposures(d: Device): Exposure[] {
  const ports = d.scan?.ports ?? []
  return d.exposed.filter((e) => !ports.some((p) => exposureOf(p, [e])))
}

/** How long ago an ISO timestamp was, roughly: '5 minutes ago'. */
export function ago(iso: string, now: number = Date.now()): string {
  const minutes = Math.max(0, Math.round((now - Date.parse(iso)) / 60000))
  if (minutes < 60) return `${minutes} minute${minutes === 1 ? '' : 's'} ago`
  const hours = Math.round(minutes / 60)
  if (hours < 48) return `${hours} hour${hours === 1 ? '' : 's'} ago`
  return `${Math.round(hours / 24)} days ago`
}

export type MatchedRule = Rule & { side: RuleMatch['side'] }

/** A device's rules, split into the ones about it in particular and the broad ones, each in evaluation order. */
export function rulesFor(d: Device, rules: Rule[]): { specific: MatchedRule[]; broad: MatchedRule[] } {
  const matched = (broad: boolean): MatchedRule[] =>
    d.rules
      .filter((m) => m.broad === broad)
      .map((m) => ({ ...rules[m.rule], side: m.side }))
      .sort((a, b) => a.order - b.order)
  return { specific: matched(false), broad: matched(true) }
}

/** The open port an exposure reaches, if nmap found one. */
export function portFor(e: Exposure, d: Device): Port | undefined {
  return d.scan?.ports.find((p) => exposureOf(p, [e]))
}
