// The whole frontend: route on the URL path, fetch the one API object that page needs, render it.
//
// The same build runs on both hosts. Locally the web app serves it next to the API, so the API is /api on the same
// origin; the Cloudflare build sets VITE_API_BASE (frontend/.env.cloudflare) to the bucket's domain.
// Links into the app are caught and rendered in place (pushState), so the in-memory API cache below survives
// clicking through. A reload or deep link still works: both hosts answer any non-file path with index.html.

// Bundled by Vite, woff2 files and all. latin only, and only the weights zy.css uses: Noto's 600 is what <b> gets
// instead of a synthesised bold over the 500 body text.
import '@fontsource/fira-code/latin-400.css'
import '@fontsource/fira-code/latin-500.css'
import '@fontsource/fira-code/latin-600.css'
import '@fontsource/fira-code/latin-700.css'
import '@fontsource/noto-sans-display/latin-400.css'
import '@fontsource/noto-sans-display/latin-400-italic.css'
import '@fontsource/noto-sans-display/latin-500.css'
import '@fontsource/noto-sans-display/latin-500-italic.css'
import '@fontsource/noto-sans-display/latin-600.css'
import { html, type SafeHtml } from './html.ts'
import {
  ago,
  categoryColour,
  type Device,
  deviceTags,
  type Exposure,
  explain,
  exposureOf,
  FILTERS,
  type Forward,
  filterTag,
  forwardRules,
  interfaceLabel,
  isSevere,
  type MatchedRule,
  type Network,
  type Port,
  placeholders,
  portFor,
  RULE_FILTERS,
  type Rule,
  type RuleFilter,
  rulesFor,
  ruleTags,
  ruleValues,
  scanning,
  severity,
  unmatchedExposures,
  until,
} from './network.ts'
import { sortByHeading, sortTable } from './sort.ts'

const API: string = import.meta.env.VITE_API_BASE ?? '/api'

type Vars = Record<string, unknown>

interface Index {
  version: string
  repo_url: string
  built_at: string
  inventories: Record<string, { url: string; base_url: string }>
}

interface Inventory {
  schema_mapping: Record<string, string>
  groups: string[]
  hosts: Record<string, { groups: string[]; vars: Vars }>
}

interface VarsPage {
  vars: Vars
  vars_yaml: string
}

type Page = { title: string; body: SafeHtml }

const seg = encodeURIComponent

// ponytail: kept for the life of the tab, so a tab left open past a rebuild shows the old data until reloaded.
const cache = new Map<string, Promise<unknown>>()

function get<T>(key: string, priority: RequestPriority = 'auto'): Promise<T> {
  let body = cache.get(key)
  if (!body) {
    body = fetch(`${API}/${key}`, { priority }).then((response) => {
      if (!response.ok) throw new Error(`${key}: HTTP ${response.status}`)
      return response.json()
    })
    // A failed fetch is forgotten so the next visit retries it. This also handles the rejection for prefetches,
    // which nothing awaits.
    body.catch(() => cache.delete(key))
    cache.set(key, body)
  }
  return body as Promise<T>
}

const homeLink = html`<a href="/">Home</a>`

// Only the web app with a network config has network.json: a 404 on the Worker, so no link there. Asked once per tab.
const hasNetwork = get<Network>('network.json').then(
  () => true,
  () => false,
)

/** The links at the top of every page: the inventories (a home page only if there's more than one), and Network. */
async function nav(path: string): Promise<SafeHtml> {
  const names = Object.keys((await get<Index>('inventories.json')).inventories)
  const links: [string, string][] = names.map((name) => [`/inventory/${seg(name)}`, name])
  if (names.length > 1) links.unshift(['/', 'Inventories'])
  if (await hasNetwork) links.push(['/network', 'Network'], ['/firewall', 'Firewall'])
  // The home page is the inventory when there's only one, so / counts as being on it.
  const current = names.length === 1 && path === '/' ? links[0][0] : path
  return html`<nav>${join(
    links.map(([href, label]) =>
      current === href || current.startsWith(`${href}/`)
        ? html`<a href="${href}" aria-current="page"><b>${label}</b></a>`
        : html`<a href="${href}">${label}</a>`,
    ),
    ' | ',
  )}</nav>`
}

async function footer(): Promise<SafeHtml> {
  const index = await get<Index>('inventories.json')
  const generated = index.built_at ? html`<br />Generated: ${index.built_at}` : ''
  return html`<footer><small><a href="${index.repo_url}">${index.version}</a>${generated}</small></footer>`
}

/** A var as a table cell: '-' when the host doesn't set it, JSON for anything that isn't a scalar. */
function cell(value: unknown): unknown {
  if (value === undefined || value === null) return '-'
  return typeof value === 'object' ? JSON.stringify(value) : value
}

function join(items: SafeHtml[], separator: string | SafeHtml): SafeHtml[] {
  return items.flatMap((item, i) => (i ? [html`${separator}`, item] : [item]))
}

async function home(): Promise<Page> {
  const index = await get<Index>('inventories.json')
  const rows = Object.entries(index.inventories).map(
    ([name, inventory]) =>
      html`<tr><td><a href="/inventory/${seg(name)}">${name}</a></td><td><a href="${inventory.url}">source</a></td><td>${inventory.base_url}</td></tr>`,
  )

  return {
    title: 'Ansible Inventory CMDB',
    body: html`<p><b>Inventories</b></p>
        <table>
            <tr>
                <th>Inventory</th>
                <th>Source URL</th>
                <th>Derived base URL</th>
            </tr>
        ${rows}
        </table>`,
  }
}

async function inventory(name: string): Promise<Page> {
  const inv = await get<Inventory>(`inventory/${seg(name)}.json`)
  const base = `/inventory/${seg(name)}`
  const columns = Object.entries(inv.schema_mapping)

  // Every vars page this one links to, fetched at low priority so clicking through renders from memory.
  for (const host of Object.keys(inv.hosts)) get(`inventory/${seg(name)}/host/${seg(host)}.json`, 'low')
  const linkedGroups = new Set(Object.values(inv.hosts).flatMap((host) => host.groups)) // includes 'all'
  for (const group of linkedGroups) get(`inventory/${seg(name)}/group/${seg(group)}.json`, 'low')

  const header = columns.map(([, heading]) => html`<th>${heading}</th>`)
  const rows = Object.entries(inv.hosts).map(
    ([host, data]) => html`
            <tr>
                ${columns.map(([key]) => html`<td>${cell(data.vars[key])}</td>`)}
                <td><a href="${base}/host/${seg(host)}">${host}</a></td>
                <td>${join(
                  data.groups.map((group) => html`<a href="${base}/group/${seg(group)}">${group}</a>`),
                  ', ',
                )}</td>
            </tr>`,
  )
  const groupJson = join(
    inv.groups.map((group) => html`<a href="${API}${base}/group/${seg(group)}/hosts.json">${group}</a>`),
    ' | ',
  )

  return {
    title: `Inventory: ${name}`,
    body: html`<table id="Hosts">
            <tr>
                ${header}<th>Host Vars</th><th>Group Vars</th>
            </tr>${rows}
        </table>
        ${inv.groups.length ? html`<h4>Group JSON</h4><code style="width: fit-content;">${groupJson}</code>` : ''}`,
  }
}

async function vars(name: string, kind: 'host' | 'group', thing: string): Promise<Page> {
  const page = await get<VarsPage>(`inventory/${seg(name)}/${kind}/${seg(thing)}.json`)
  const label = kind === 'host' ? 'Host vars' : 'Group vars'

  return {
    title: `${label}: ${thing}`,
    body: html`<p><a href="/inventory/${seg(name)}">${name}</a> / ${label}: <b>${thing}</b></p>
        <code>${page.vars_yaml}</code>`,
  }
}

function portChip(port: Port, exposed: Exposure[]): SafeHtml {
  const exposure = exposureOf(port, exposed)
  const name = port.service.split(' ')[0]
  const maybe = port.state === 'open|filtered' ? '?' : ''
  // 'v4/v6 22 ssh': grey when open both ways, yellow when only on one
  const both = port.families.length > 1
  const family =
    shown && shown.passes.v6 !== 'off'
      ? html`<span class="family${both ? ' both' : ''}" title="${both ? 'Open over IPv4 and IPv6' : `Open over ${port.families[0]} only`}">${port.families.join('/')}</span> `
      : ''
  const label = html`${family}${port.proto === 'tcp' ? port.port : `${port.port}/${port.proto}${maybe}`}`
  const service = maybe ? `${port.service} (no reply: open, unless a firewall drops it)`.trim() : port.service
  const title = exposure ? `${service} · internet via ${exposure.via} ${exposure.descr}` : service
  return html`<span class="chip${exposure ? ' bad' : ''}" title="${title}">${label}${name ? html` <i>${name}</i>` : ''}</span>`
}

/**
 * An IPv6 address that wraps onto a second line after its '::', or after the /64 prefix of one written out in full,
 * and only there: copied, it has no space or break.
 */
function ipv6(address: string): SafeHtml {
  const at = address.includes('::') ? address.indexOf('::') + 2 : address.split(':', 4).join(':').length + 1
  return html`${address.slice(0, at)}<wbr />${address.slice(at)}`
}

/** A device's IPv6 address under its IPv4 one: the global one from the NDP table, else the link-local it answered on. */
function ipv6Line(d: Device): SafeHtml | string {
  const shown = d.ipv6[0] ?? d.scan?.ipv6
  if (!shown) return ''
  const all = [...d.ipv6, ...(d.scan?.ipv6 ? [`${d.scan.ipv6} (link-local)`] : [])]
  return html`<br /><small class="dim ipv6" title="${all.join('\n')}">${ipv6(shown)}</small>`
}

function deviceRow(d: Device, i: number): SafeHtml {
  const names = d.inventory.length
    ? join(
        d.inventory.map((h) => html`<a href="/inventory/${seg(h.inventory)}/host/${seg(h.host)}">${h.host}</a>`),
        ', ',
      )
    : html`<span class="dim">${d.reservation?.hostname || d.lease?.hostname || 'unknown'}</span>`
  const dns = d.dns.length ? html`<br /><small class="dim">${d.dns.join(', ')}</small>` : ''
  // The categories of the host aliases holding it, from OPNsense: Ansible, Internal
  const net = shown as Network
  const held = d.aliases.filter((name) => Object.hasOwn(net.aliases, name))
  const categories = [...new Set(held.flatMap((name) => net.aliases[name].categories))]
  const tags = categories.length
    ? html`<span title="${`In ${held.join(', ')}`}">${categoryChips(categories, net.categories)}</span>`
    : ''
  // Not answering this scan: say since when, so an asleep laptop reads differently from a dead reservation.
  const away = d.missing_since
    ? html`<br /><small class="dim">${d.last_seen ? `last seen ${ago(d.last_seen)}` : `not seen since ${new Date(d.missing_since).toLocaleDateString()}`}</small>`
    : ''
  const lease = d.reservation
    ? html`<span class="chip ok">static</span>`
    : d.static_ip
      ? html`<span class="chip ok" title="One of the firewall's own addresses">static IP</span>`
      : d.lease
        ? html`<span class="chip warn">dynamic</span>`
        : html`<span class="dim">-</span>`
  const passes = (shown as Network).passes
  // Before the second pass, a forwarded port off nmap's top ports hasn't been checked, not found closed
  const unmatched = (passes.v4 === 'done' ? unmatchedExposures(d) : []).map((e) => ({
    forward: e.via === 'forward',
    chip: html`<span class="chip bad closed" title="internet via ${e.via} ${e.descr}${e.ip ? ` (${e.ip})` : ''}, not open">${e.port}/${e.proto}</span>`,
  }))
  const scanned = (d.scan?.ports ?? []).map((p) => ({
    forward: d.exposed.some((e) => e.via === 'forward' && exposureOf(p, [e])),
    chip: portChip(p, d.exposed),
  }))
  const kind = (forward: boolean): SafeHtml[] =>
    [...scanned, ...unmatched].filter((c) => c.forward === forward).map((c) => c.chip)
  const local = [
    ...kind(false),
    ...placeholders(d, passes).map((label) => html`<span class="chip dim">${label}</span>`),
  ]
  // The firewall's own, on its WAN address: nmap only scanned this LAN one, so open or not is unknown
  const wan = d.exposed
    .filter((e) => e.address)
    .map(
      (e) =>
        html`<span class="chip bad closed" title="internet via ${e.via} ${e.descr}, not scanned">${named(e.address ?? '', shown as Network)} ${e.port}/${e.proto}</span>`,
    )
  // Reached from the internet through a forward: on the firewall, every forward it takes in; on a host, its ports
  const nat = d.static_ip ? forwardChips(shown as Network) : kind(true)
  const lines = [local, wan, nat].filter((chips) => chips.length)
  const ports = lines.length
    ? html`${lines.map((chips) => html`<div class="port-line">${chips}</div>`)}`
    : d.scan
      ? html`<span class="dim">none open</span>`
      : html`<span class="dim">not scanned</span>`
  const issues = d.issues.map((issue) => html`<span class="chip ${isSevere(issue) ? 'bad' : 'warn'}">${issue}</span>`)
  const specific = d.rules.filter((m) => !m.broad).length

  return html`
            <tr class="${severity(d)}" data-tags="${deviceTags(d).join(' ')}">
                <td data-sort="${d.ip ?? ''}">${d.ip ?? '-'}${ipv6Line(d)}</td>
                <td>${names}${tags}${dns}${away}</td>
                <td>${d.mac ?? '-'}${d.vendor ? html`<br /><small class="dim">${d.vendor}</small>` : ''}</td>
                <td>${lease}</td>
                <td>${ports}</td>
                <td><button type="button" class="rules-button" data-device="${i}"
                    title="Firewall and NAT rules for this host">${specific} ▸</button></td>
                <td>${issues}</td>
            </tr>`
}

const PASS_TEXT: Record<string, string> = {
  pending: 'waiting for nmap',
  partial: 'top ports done, checking forwards and extra ports',
  done: 'done',
  failed: 'failed',
}

// While a first scan is still running, the page refetches network.json until it's complete. One timer at a time.
let rescan: number | undefined

function refreshWhileScanning(): void {
  clearTimeout(rescan)
  rescan = setTimeout(() => {
    if (location.pathname !== '/network') return
    const filtering = document.querySelector('.filters [aria-pressed="true"]')?.getAttribute('data-filter') !== 'all'
    if (filtering || (document.getElementById('search') as HTMLInputElement | null)?.value) {
      refreshWhileScanning() // Mid-filter: a re-render would reset it, so try again later
      return
    }
    cache.delete('network.json')
    render()
  }, 30000)
}

// Ticks the network page's "next scan in" countdown. One timer at a time; it stops once the page is gone.
let countdown: number | undefined

function tickCountdown(): void {
  clearInterval(countdown)
  countdown = setInterval(() => {
    const el = document.getElementById('next-scan')
    if (el) el.textContent = until(el.getAttribute('datetime') ?? '') || 'any moment now'
    else clearInterval(countdown)
  }, 1000)
}

function lan(net: Network): Page {
  shown = net
  const inProgress = scanning(net.passes)
  if (inProgress) refreshWhileScanning()
  const progress = inProgress
    ? html`<p class="callout">Scan in progress: IPv4 ${PASS_TEXT[net.passes.v4]}${net.passes.v6 === 'off' ? '' : html`, IPv6 ${net.passes.v6 === 'pending' ? 'to come' : PASS_TEXT[net.passes.v6]}`}. This page updates itself.</p>`
    : ''
  const tagged = net.devices.map(deviceTags)
  const filters = FILTERS.map(([tag, label]) => {
    const count = tagged.filter((tags) => tags.includes(tag)).length
    return html`<button type="button" data-filter="${tag}" aria-pressed="${tag === 'all'}">${label} <b>${count}</b></button>`
  })
  const issues = net.issues.map((issue) => html`<li>${issue}</li>`)
  return {
    title: 'Network',
    body: html`<p><b>Network</b> ${net.subnet} ${scanTimes(net, !inProgress)}</p>
        ${progress}
        ${issues.length ? html`<div class="callout"><b>Not tied to a device</b><ul>${issues}</ul></div>` : ''}
        <div class="toolbar">
            <span class="filters">${filters}</span>
            <input id="search" type="search" placeholder="Highlight by name, IP, MAC, port…" aria-label="Highlight devices" />
        </div>
        <table id="Hosts" class="network filterable">
            <tr><th>IP Address</th><th>Device</th><th>MAC</th><th>Lease</th><th>Open Ports</th><th>Rules</th><th>Issues</th></tr>
            ${net.devices.map((d, i) => deviceRow(d, i))}
        </table>
        <p class="dim"><span class="chip bad">port</span> reachable from the internet ·
        <span class="chip bad closed">port</span> forwarded, not open</p>`,
  }
}

/** "· Last scanned … ago · Next scan in …", times in the tooltips. The countdown only once no scan is running. */
function scanTimes(net: Network, countdown: boolean): SafeHtml {
  const next = countdown && net.next_scan_at
  if (next) tickCountdown()
  return html`<span class="dim meta">· Last scanned <time datetime="${net.scanned_at}" title="${new Date(net.scanned_at).toLocaleString()}">${ago(net.scanned_at)}</time>
        ${next ? html`· Next scan in <time id="next-scan" datetime="${next}" title="${new Date(next).toLocaleString()}">${until(next) || 'any moment now'}</time>` : ''}</span>`
}

/** Every rule and port forward, OPNsense's way: in order, filterable by source, aliases explained on hover. */
function firewall(net: Network): Page {
  shown = net
  const rows = [...net.forwards, ...net.rules]
  const tagged = rows.map((r) => ruleTags(r, net))
  // Ticking several options in one dropdown shows rows with any of them; several dropdowns, rows matching each
  const dropdown = (kind: RuleFilter, label: string): SafeHtml => {
    const values = [...new Set(rows.flatMap((r) => ruleValues(r, net)[kind]))]
    if (kind === 'category') values.sort((a, b) => indexOf(net, a) - indexOf(net, b))
    else values.sort((a, b) => (a === 'any' ? -1 : b === 'any' ? 1 : a.localeCompare(b)))
    if (!values.length) return html``
    const options = values.map((value) => {
      const tag = filterTag(kind, value)
      const count = tagged.filter((tags) => tags.includes(tag)).length
      const colour = kind === 'category' ? categoryColour(net.categories.find((c) => c.name === value)) : ''
      const swatch = colour ? html`<span class="swatch" style="background: ${colour}"></span>` : ''
      const alias = Object.hasOwn(net.aliases, value.replace(/^!/, ''))
        ? net.aliases[value.replace(/^!/, '')]
        : undefined
      const chips = alias ? categoryChips(alias.categories, net.categories) : []
      return html`<label title="${explain(value, net.aliases, net.names)}"><input type="checkbox" value="${tag}" />${swatch}${value}${chips} <b>${count}</b></label>`
    })
    return html`<details class="dropdown"><summary class="toggle">${label} <b class="picked"></b></summary><div class="menu">${options}</div></details>`
  }
  // ?involves=host_ent_v4&involves=10.42.0.2: the device popup's link, rules naming that host as source or destination
  const involves = new URLSearchParams(location.search).getAll('involves')
  const involving = involves.length
    ? html`<p class="callout" id="involves" data-tags="${involves.flatMap((n) => [filterTag('source', n), filterTag('destination', n)]).join(' ')}">
        Highlighting rules and forwards naming ${involves.join(', ')}. <a href="/firewall">Show all</a></p>`
    : ''
  const unused = net.unused_aliases.length
    ? html`<details><summary>${net.unused_aliases.length} aliases no rule or forward uses</summary>
        <p>${named(net.unused_aliases.join(','), net)}</p></details>`
    : ''
  return {
    title: 'Firewall',
    body: html`<p><b>Firewall</b> ${scanTimes(net, !scanning(net.passes))}</p>
        ${involving}
        <div class="toolbar">
            ${RULE_FILTERS.map(([kind, label]) => dropdown(kind, label))}
            <label class="switch automatic-key"><input id="show-automatic" type="checkbox" checked /> Automatic</label>
            <label class="switch"><input id="show-disabled" type="checkbox" /> Disabled</label>
            <input id="search" type="search" placeholder="Highlight by alias, port, description…" aria-label="Highlight rules" />
        </div>
        <h4>Port forwards</h4>
        ${net.forwards.length ? forwardsTable(net.forwards, net) : html`<p class="dim">None.</p>`}
        <h4>Rules</h4>
        ${rulesTable(net.rules, net)}
        ${unused}
        <p class="dim"><small><span class="automatic-key">Shaded</span> rows are generated by OPNsense; faded ones are disabled.
        Listed in order, not evaluated: pf's first quick match (or last non-quick one) decides. Hover an alias for what's in it.</small></p>`,
  }
}

/** A rule or forward row's classes: shaded if OPNsense generated it, faded if disabled, and whether it's flagged. */
function rowClass(r: Rule | Forward): string {
  return [r.automatic && 'automatic', !r.enabled && 'disabled', r.issues.length && 'flagged'].filter(Boolean).join(' ')
}

function issueChips(issues: string[]): SafeHtml[] {
  return issues.map((issue) => html` <span class="chip warn">${issue}</span>`)
}

/** Where a category sits in OPNsense's list, for ordering the filter the same way. */
function indexOf(net: Network, name: string): number {
  return net.categories.findIndex((c) => c.name === name)
}

/** A rule's categories as small boxes in OPNsense's colours: the first letter, the name on hover. */
function categoryChips(names: string[], categories: Network['categories']): SafeHtml[] {
  const order = (name: string): number => categories.findIndex((c) => c.name === name)
  return [...names]
    .sort((a, b) => order(a) - order(b))
    .map((name) => {
      const colour = categoryColour(categories.find((c) => c.name === name))
      return html` <span class="category" title="${name}" style="${colour ? `--category: ${colour}` : ''}">${name.slice(0, 1).toUpperCase()}</span>`
    })
}

type Labels = Pick<Network, 'aliases' | 'categories' | 'names'>

/** An interface field by OPNsense's names (Tailscale), with what the config calls it (opt4) on hover. */
function iface(value: string, names: Network['names']): SafeHtml {
  const label = interfaceLabel(value, names.interfaces)
  return label === value ? html`${value}` : html`<abbr title="${value}">${label}</abbr>`
}

/** A rule field's names (comma separated, maybe negated), each with a tooltip saying what it is, if anything does. */
function named(value: string, { aliases, categories, names: lookup }: Labels, resolved: string[] = []): SafeHtml {
  const negated = value.startsWith('!')
  const names = value.replace(/^!/, '').split(',')
  const parts = names.map((name) => {
    // A port field's service name (ssh) has no alias, but resolve_ports turned it into a number
    const title =
      explain(name, aliases, lookup) || (names.length === 1 && resolved.join(', ') !== name ? resolved.join(', ') : '')
    const text = title ? html`<abbr title="${title}">${name}</abbr>` : html`${name}`
    // A host or service alias's own categories, after its name
    return Object.hasOwn(aliases, name) ? html`${text}${categoryChips(aliases[name].categories, categories)}` : text
  })
  // Each value in its own box, like the network page's ports, so its category chips stay with it. 'any' stays
  // plain: it's what most cells say, and boxing it would make the specific ones harder to pick out.
  const listed = parts.map((part, i) => (names[i] === 'any' ? part : html`<span class="chip value">${part}</span>`))
  return html`${negated ? html`<span class="not" title="Not: anything except these">!</span>` : ''}${listed}`
}

function forwardsTable(forwards: Forward[], labels: Labels): SafeHtml {
  const { categories, names } = labels
  const arrow = html`<span class="arrow" aria-hidden="true">→</span>`
  return html`<table class="rules filterable">
        <tr><th>#</th><th>Interface</th><th>Proto</th><th>IP</th><th>Source</th><th>Destination</th><th>Port</th><th>Redirect to</th><th>Description</th></tr>
        ${forwards.map(
          (f) => html`<tr class="${rowClass(f)}" data-tags="${ruleTags(f, labels).join(' ')}" data-forward="${f.order}"
              title="Click for the rules that pass it">
            <td class="dim">${f.order}</td>
            <td>${iface(f.interface, names)}</td>
            <td>${f.proto}</td>
            <td>${f.ip || html`<span class="dim">-</span>`}</td>
            <td>${named(f.source, labels)}</td>
            <td>${named(f.destination, labels)}</td>
            <td>${named(f.wan_port, labels)}</td>
            <td>${arrow} ${named(f.target, labels)}<span class="dim">:${named(f.local_port || f.wan_port, labels, f.local_ports)}</span></td>
            <td>${categoryChips(f.categories, categories)} ${f.descr}${issueChips(f.issues)}</td>
        </tr>`,
        )}
    </table>`
}

// The network last rendered, for the rules dialog to read its devices out of and a forward's click its rules.
let shown: Network | undefined

function actionChip(action: string): SafeHtml {
  const kind = action === 'pass' ? 'ok' : action === 'block' ? 'bad' : 'warn'
  return html`<span class="chip ${kind}">${action}</span>`
}

/** The enabled port forwards, as the ports the firewall takes in: 'ssh/tcp → host_ent_v4'. */
function forwardChips(net: Network): SafeHtml[] {
  return net.forwards
    .filter((f) => f.enabled)
    .map(
      (f) =>
        html`<span class="chip bad" title="${f.descr}${f.local_port && f.local_port !== f.wan_port ? ` (to port ${f.local_port})` : ''}">${named(f.wan_port, net)}/${f.proto} → ${named(f.target, net)}</span>`,
    )
}

/** One way in from the internet: who, the WAN port, NAT if it's a forward, and the port on the host. */
function flow(e: Exposure, d: Device, labels: Labels): SafeHtml {
  const port = portFor(e, d)
  const hostPort = e.address
    ? html`<span class="chip dim" title="nmap scanned ${d.ip}, not this address">:${e.port} not scanned</span>`
    : port
      ? html`<span class="chip bad" title="${port.service}">:${e.port} ${port.state}${port.service ? html` <i>${port.service.split(' ')[0]}</i>` : ''}</span>`
      : html`<span class="chip bad closed">:${e.port} not open</span>`
  const arrow = html`<span class="arrow" aria-hidden="true">→</span>`
  return html`<div class="flow">
        <span class="node">Internet${e.source === 'any' ? '' : html` <i>${e.source}</i>`}</span>${arrow}
        <span class="node">WAN :${e.wan_port}/${e.proto}${e.ip ? html` <i>${e.ip}</i>` : ''}</span>${arrow}
        ${e.via === 'forward' ? html`<span class="node nat">NAT</span>${arrow}` : ''}
        <span class="node">${e.address ? named(e.address, labels) : d.ip}</span>${hostPort}
        ${e.descr ? html`<span class="dim">${e.descr}</span>` : ''}
    </div>`
}

/** Rules in order. For a device's dialog, the side that names it (MatchedRule.side) is highlighted. */
function rulesTable(rules: (Rule | MatchedRule)[], labels: Labels): SafeHtml {
  const { categories, names } = labels
  const net = (value: string, port: string, hit: boolean, resolved: string[] = []): SafeHtml =>
    html`<td class="${hit ? 'hit' : ''}">${named(value, labels)}${port ? html`<span class="dim">:${named(port, labels, resolved)}</span>` : ''}</td>`
  const side = (r: Rule | MatchedRule): string => ('side' in r ? r.side : '')
  return html`<table class="rules filterable">
        <tr><th>#</th><th>Action</th><th>Interface</th><th>Proto</th><th>IP</th><th>Source</th><th>Destination</th><th>Port</th><th>Description</th></tr>
        ${rules.map(
          (
            r,
          ) => html`<tr class="${rowClass(r)}" title="${r.automatic ? 'Generated by OPNsense' : ''}" data-tags="${ruleTags(r, labels).join(' ')}" data-rule="${r.order}">
            <td class="dim">${r.order}</td>
            <td>${actionChip(r.action)}${r.quick && !r.log ? '' : html`<br />`}${r.quick ? '' : html`<small class="dim" title="Not quick: a later match wins">last</small> `}${r.log ? html`<small class="dim" title="Matches are logged">log</small>` : ''}</td>
            <td>${iface(r.interface, names)} <span class="dim">${r.direction}</span></td>
            <td>${r.proto}</td>
            <td>${r.ip || html`<span class="dim" title="Automatic rule, OPNsense doesn't say">-</span>`}</td>
            ${net(r.source, r.source_port, side(r) === 'source')}
            ${net(r.destination, '', side(r) === 'destination')}
            <td>${r.destination_port ? named(r.destination_port, labels, r.destination_ports) : html`<span class="dim">-</span>`}</td>
            <td>${categoryChips(r.categories, categories)} ${r.descr}${issueChips(r.issues)}</td>
        </tr>`,
        )}
    </table>`
}

/** The firewall's rules, a table per address they name (wanip, lanip, (self)); any other device's, one table. */
function byAddress(rules: MatchedRule[], d: Device, net: Network): SafeHtml {
  const groups = new Map<string, MatchedRule[]>()
  for (const r of rules) groups.set(r.address ?? '', [...(groups.get(r.address ?? '') ?? []), r])
  if (groups.size === 1 && groups.has('')) return rulesTable(rules, net)
  return html`${[...groups].map(
    ([address, group]) => html`<p>On ${address ? named(address, net) : d.ip}</p>${rulesTable(group, net)}`,
  )}`
}

/** A link to the Firewall tab showing only the rules and forwards naming this device: its address or its aliases. */
function firewallLink(d: Device): SafeHtml {
  const names = [...d.aliases, ...(d.ip ? [d.ip] : [])]
  if (!names.length) return html``
  const query = new URLSearchParams(names.map((n) => ['involves', n]))
  return html`<p><a href="/firewall?${query.toString()}">Rules naming it in the Firewall tab</a></p>`
}

/** The rules dialog's contents for one device. */
function rulesDialog(d: Device, net: Network): SafeHtml {
  const name = d.inventory[0]?.host || d.reservation?.hostname || d.lease?.hostname || d.mac || 'unknown'
  const { specific, broad } = rulesFor(d, net.rules)
  return html`<form method="dialog"><button class="close" aria-label="Close">×</button></form>
    <h4>${name} <span class="dim">${d.ip ?? ''}</span></h4>
    ${firewallLink(d)}
    <p><b>From the internet</b></p>
    ${d.exposed.length ? d.exposed.map((e) => flow(e, d, net)) : html`<p class="dim">No forward or WAN rule points here.</p>`}
    <p><b>Rules about this host</b> <span class="dim">in evaluation order; the side naming it is highlighted</span></p>
    ${specific.length ? byAddress(specific, d, net) : html`<p class="dim">None name it, by address or alias.</p>`}
    ${broad.length ? html`<details><summary>${broad.length} broad rule${broad.length === 1 ? '' : 's'} (any, LAN net, wider networks)</summary>${rulesTable(broad, net)}</details>` : ''}
    ${net.aliases_resolved === false ? html`<p class="callout">Alias lookup failed on this scan, so rules naming an alias aren't matched. See the log.</p>` : ''}
    <p class="dim"><small>Listed in order, not evaluated: pf's first quick match (or last non-quick one) decides.</small></p>`
}

function openRules(index: number): void {
  const d = shown?.devices[index]
  const dialog = document.getElementById('rules')
  if (!shown || !d || !(dialog instanceof HTMLDialogElement)) return
  dialog.innerHTML = rulesDialog(d, shown).toString()
  dialog.showModal()
}

document.addEventListener('click', (event) => {
  const target = event.target as Element
  const button = target.closest<HTMLButtonElement>('.rules-button')
  if (button) openRules(Number(button.dataset.device))
  // A click on the backdrop lands on the dialog itself, as does one on its padding: tell them apart by position.
  if (target instanceof HTMLDialogElement && event instanceof MouseEvent) {
    const box = target.getBoundingClientRect()
    const inside = event.clientX >= box.left && event.clientX <= box.right && event.clientY >= box.top
    if (!inside || event.clientY > box.bottom) target.close()
  }
})

/** Highlight the page's filterable rows that carry the pressed filter's tag and contain the search text. Every row
 * stays listed, except on the firewall page, where its Automatic and Disabled toggles hide those. */
function applyFilter(): void {
  // Each requirement is a set of tags of which a row needs one: the pressed button of each .filters group, and the
  // ticked options of each dropdown that has any ticked.
  const required: string[][] = [
    ...[...document.querySelectorAll<HTMLElement>('.filters [aria-pressed="true"]')].map((b) => [
      b.dataset.filter ?? 'all',
    ]),
    ...[...document.querySelectorAll('#app details.dropdown')]
      .map((dropdown) => [...dropdown.querySelectorAll<HTMLInputElement>('input:checked')].map((box) => box.value))
      .filter((ticked) => ticked.length),
  ]
  for (const dropdown of document.querySelectorAll('#app details.dropdown')) {
    const count = dropdown.querySelectorAll('input:checked').length
    const picked = dropdown.querySelector('.picked')
    if (picked) picked.textContent = count ? String(count) : ''
  }
  const involves = document.getElementById('involves')?.dataset.tags
  if (involves) required.push(involves.split(' '))
  const text = (document.getElementById('search') as HTMLInputElement | null)?.value.trim().toLowerCase() ?? ''
  // Nothing picked: nothing highlighted, rather than everything
  const criteria = Boolean(text) || required.some((any) => !any.includes('all'))
  const showAutomatic = toggle('show-automatic', true)
  const showDisabled = toggle('show-disabled', false)
  for (const table of document.querySelectorAll<HTMLTableElement>('#app table.filterable')) {
    for (const row of [...table.rows].slice(1)) {
      const tags = row.dataset.tags?.split(' ') ?? []
      const matches = required.every((any) => any.some((tag) => tags.includes(tag)))
      const kind = row.classList
      row.hidden = (!showAutomatic && kind.contains('automatic')) || (!showDisabled && kind.contains('disabled'))
      kind.toggle('match', criteria && matches && (row.textContent ?? '').toLowerCase().includes(text))
    }
  }
  if (location.pathname === '/firewall') saveFilters()
}

/** A toolbar checkbox's state, or its default when the page doesn't have it. */
function toggle(id: string, fallback: boolean): boolean {
  return (document.getElementById(id) as HTMLInputElement | null)?.checked ?? fallback
}

// The firewall page's filters live in its URL, so a filtered view survives a reload and can be linked to:
// ?proto=udp&source=lan&automatic=0&disabled=1&q=text, plus involves= from the device popup.
const TOGGLES: [id: string, param: string, fallback: boolean][] = [
  ['show-automatic', 'automatic', true],
  ['show-disabled', 'disabled', false],
]

function saveFilters(): void {
  const params = new URLSearchParams()
  for (const box of document.querySelectorAll<HTMLInputElement>('#app details.dropdown input:checked')) {
    const [kind, value] = box.value.split(':')
    params.append(kind, decodeURIComponent(value))
  }
  for (const [id, param, fallback] of TOGGLES) {
    if (toggle(id, fallback) !== fallback) params.set(param, fallback ? '0' : '1')
  }
  const text = (document.getElementById('search') as HTMLInputElement | null)?.value.trim()
  if (text) params.set('q', text)
  for (const name of new URLSearchParams(location.search).getAll('involves')) params.append('involves', name)
  const query = params.toString()
  history.replaceState(history.state, '', query ? `?${query}` : location.pathname)
}

/** Set the firewall page's filters from its URL, then apply them: disabled rows start hidden either way. */
function restoreFilters(): void {
  const params = new URLSearchParams(location.search)
  for (const [kind] of RULE_FILTERS) {
    for (const value of params.getAll(kind)) {
      const box = document.querySelector<HTMLInputElement>(`#app input[value="${CSS.escape(filterTag(kind, value))}"]`)
      if (box) box.checked = true
    }
  }
  for (const [id, param, fallback] of TOGGLES) {
    const box = document.getElementById(id) as HTMLInputElement | null
    if (box && params.has(param)) box.checked = params.get(param) === '1'
    else if (box) box.checked = fallback
  }
  const search = document.getElementById('search') as HTMLInputElement | null
  if (search) search.value = params.get('q') ?? ''
  applyFilter()
}

// A dropdown closes on a click anywhere outside it, like a <select>
document.addEventListener('click', (event) => {
  for (const open of document.querySelectorAll<HTMLDetailsElement>('details.dropdown[open]')) {
    if (!open.contains(event.target as Node)) open.open = false
  }
})

document.addEventListener('click', (event) => {
  const button = (event.target as Element).closest<HTMLButtonElement>('.filters button')
  if (!button) return
  for (const other of button.closest('.filters')?.querySelectorAll('button') ?? []) {
    other.setAttribute('aria-pressed', 'false')
  }
  button.setAttribute('aria-pressed', 'true')
  applyFilter()
})
// Firewall page: a click on a port forward links it to the rules that pass it; the same click again unlinks
document.addEventListener('click', (event) => {
  const row = (event.target as Element).closest<HTMLElement>('#app tr[data-forward]')
  if (!row || !shown || (event.target as Element).closest('a')) return
  const was = row.classList.contains('linked')
  for (const linked of document.querySelectorAll('#app tr.linked')) linked.classList.remove('linked')
  if (was) return
  const forward = shown.forwards.find((f) => String(f.order) === row.dataset.forward)
  if (!forward) return
  row.classList.add('linked')
  for (const rule of forwardRules(forward, shown.rules)) {
    document.querySelector(`#app tr[data-rule="${rule.order}"]`)?.classList.add('linked')
  }
})
document.addEventListener('input', (event) => {
  if ((event.target as Element).closest('#app .toolbar')) applyFilter()
})

async function route(path: string): Promise<Page> {
  // The old static site linked every page as <path>/index.html, so bookmarks of those still land here.
  const parts = path
    .replace(/\/index\.html$/, '')
    .split('/')
    .filter(Boolean)
    .map(decodeURIComponent)

  if (parts.length === 0) {
    const names = Object.keys((await get<Index>('inventories.json')).inventories)
    return names.length === 1 ? inventory(names[0]) : home()
  }
  if (parts.length === 1 && parts[0] === 'network') return lan(await get<Network>('network.json'))
  if (parts.length === 1 && parts[0] === 'firewall') return firewall(await get<Network>('network.json'))
  if (parts[0] === 'inventory' && parts.length === 2) return inventory(parts[1])
  if (parts[0] === 'inventory' && parts.length === 4 && (parts[2] === 'host' || parts[2] === 'group')) {
    return vars(parts[1], parts[2], parts[3])
  }
  return { title: 'Not found', body: html`<p>No such page.</p>` }
}

// Pages seen in this browser, for the .visited link colour. Browsers don't reliably count pushState navigations
// toward :visited, so the app keeps its own list. ponytail: grows forever, one short path per page ever opened.
const VISITED_KEY = 'visited'
const visited = new Set<string>()
try {
  for (const path of JSON.parse(localStorage.getItem(VISITED_KEY) ?? '[]')) visited.add(path)
} catch {} // storage blocked or junk: start empty

function markVisited(app: HTMLElement, path: string): void {
  visited.add(path)
  try {
    localStorage.setItem(VISITED_KEY, JSON.stringify([...visited]))
  } catch {}
  for (const link of app.querySelectorAll('a')) {
    if (link.origin === location.origin && visited.has(link.pathname)) link.classList.add('visited')
  }
}

async function render(): Promise<void> {
  const app = document.getElementById('app') as HTMLElement
  const path = location.pathname
  ;(document.getElementById('rules') as HTMLDialogElement | null)?.close() // Its firewall link leaves the page
  try {
    const [page, top, bottom] = await Promise.all([route(path), nav(path), footer()])
    if (path !== location.pathname) return // navigated again while this one was loading
    document.title = page.title
    app.innerHTML = html`${top}${page.body}${bottom}`.toString()
    const hosts = document.getElementById('Hosts')
    if (hosts instanceof HTMLTableElement) sortByHeading(hosts, 'IP Address')
    if (path === '/firewall') restoreFilters()
    markVisited(app, path)
    restoreFocus()
  } catch (error) {
    // Before the first build the API has nothing: a 503 from the web app, a 404 from the bucket.
    app.innerHTML = html`<p>${homeLink}</p>
        <p>Couldn't load ${String(error).replace(/^Error: /, '')}. If the CMDB hasn't been built yet, try again in a
        moment.</p>`.toString()
  }
}

const appLinks = (): HTMLAnchorElement[] => [...document.querySelectorAll<HTMLAnchorElement>('#app a')]

/** Back on a page: re-select the link that was followed from it, so the keyboard picks up where it left off. */
function restoreFocus(): void {
  const { focusHref, focusIndex } = history.state ?? {}
  if (!focusHref) return
  const links = appLinks()
  // The index picks the right one of several links to the same page (a group, in every row it's in); the href is
  // the fallback for when it no longer points at it.
  const byIndex = links[focusIndex]
  const link =
    byIndex?.getAttribute('href') === focusHref ? byIndex : links.find((l) => l.getAttribute('href') === focusHref)
  link?.focus()
}

document.addEventListener('click', (event) => {
  const link = (event.target as Element).closest('a')
  if (!link || link.target || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
    return
  }
  const url = new URL(link.href)
  // Off-site links and the raw API JSON (same origin under the web app's /api) are left to the browser.
  if (url.origin !== location.origin || url.pathname.startsWith(`${API}/`)) return
  event.preventDefault()
  // Remember which link this page was left by, for restoreFocus() when coming back to it.
  const focus = { focusHref: link.getAttribute('href'), focusIndex: appLinks().indexOf(link) }
  history.replaceState({ ...history.state, ...focus }, '')
  // The state marks an entry the app pushed, so there's an in-app page behind it for Backspace to go back to.
  history.pushState({ inApp: true }, '', url)
  render().then(() => scrollTo(0, 0))
})
addEventListener('popstate', render)

/**
 * Arrow keys move between links: left/right to the previous/next one, up/down to the closest one in the line of
 * links above/below, which in the hosts table is the same column of the next row. Nothing selected yet, any arrow
 * selects the first link.
 */
function moveFocus(key: string): void {
  const links = appLinks()
  const i = links.indexOf(document.activeElement as HTMLAnchorElement)
  if (i === -1) {
    links[0]?.focus()
    return
  }
  if (key === 'ArrowLeft' || key === 'ArrowRight') {
    links[i + (key === 'ArrowRight' ? 1 : -1)]?.focus()
    return
  }

  const from = links[i].getBoundingClientRect()
  const down = key === 'ArrowDown'
  const beyond = links
    .map((link) => ({ link, rect: link.getBoundingClientRect() }))
    .filter(({ rect }) => (down ? rect.top >= from.bottom - 1 : rect.bottom <= from.top + 1))
  if (!beyond.length) return
  const tops = beyond.map(({ rect }) => rect.top)
  const nearest = down ? Math.min(...tops) : Math.max(...tops)
  const centre = (rect: DOMRect): number => rect.left + rect.width / 2
  const line = beyond.filter(({ rect }) => Math.abs(rect.top - nearest) < from.height / 2)
  line.sort((a, b) => Math.abs(centre(a.rect) - centre(from)) - Math.abs(centre(b.rect) - centre(from)))
  line[0].link.focus()
}

const ARROWS = new Set(['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'])

document.addEventListener('keydown', (event) => {
  if (document.querySelector('dialog[open]')) return // The rules dialog has the keyboard; Esc closes it
  if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return
  const target = event.target as HTMLElement
  if (target.isContentEditable || target.closest('input, textarea, select')) return
  if (ARROWS.has(event.key)) {
    event.preventDefault()
    moveFocus(event.key)
  } else if (event.key === 'Backspace' && history.state?.inApp) {
    // Back, but only to a page of the app: on the page you landed on, Backspace does nothing rather than leave.
    event.preventDefault()
    history.back()
  }
})

document.addEventListener('click', (event) => {
  const heading = (event.target as Element).closest('#Hosts th')
  if (heading instanceof HTMLTableCellElement)
    sortTable(heading.closest('table') as HTMLTableElement, heading.cellIndex)
})

render()
