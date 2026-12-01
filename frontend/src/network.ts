// The network page's data (network.json, served by the web app only) and the logic its rendering hangs off.

export interface Port {
  port: number
  proto: string
  service: string
}

export interface Exposure {
  port: string
  proto: string
  via: string
  descr: string
}

export interface Device {
  ip: string | null
  mac: string | null
  vendor: string
  inventory: { inventory: string; host: string; ip: string }[]
  reservation: { ip: string; hostname: string } | null
  lease: { ip: string; hostname: string; type: string } | null
  arp_ip: string | null
  scan: { ip: string; ports: Port[] } | null
  dns: string[]
  exposed: Exposure[]
  issues: string[]
}

export interface Network {
  subnet: string
  scanned_at: string
  devices: Device[]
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
  if (d.lease && !d.reservation) tags.push('dynamic')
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
