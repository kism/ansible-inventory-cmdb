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
  type Device,
  deviceTags,
  type Exposure,
  exposureOf,
  FILTERS,
  isSevere,
  type MatchedRule,
  type Network,
  type Port,
  portFor,
  rulesFor,
  severity,
  unmatchedExposures,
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

const homeLink = html`<a href="/">Inventories</a>`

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
  const generated = index.built_at ? html`<br />Generated: ${index.built_at}` : ''
  // Only the web app with a network config has it: a 404 on the Worker, so no link there.
  const network = await get<Network>('network.json').then(
    () => html`<p><a href="/network">Network</a></p>`,
    () => '',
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
        </table>
        ${network}
        <footer><small><a href="${index.repo_url}">${index.version}</a>${generated}</small></footer>`,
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
    body: html`<p>${homeLink} / <b>${name}</b></p>
        <table id="Hosts">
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
    body: html`<p>${homeLink} / <a href="/inventory/${seg(name)}">${name}</a> / ${label}: <b>${thing}</b></p>
        <code>${page.vars_yaml}</code>`,
  }
}

function portChip(port: Port, exposed: Exposure[]): SafeHtml {
  const exposure = exposureOf(port, exposed)
  const name = port.service.split(' ')[0]
  const label = port.proto === 'tcp' ? `${port.port}` : `${port.port}/${port.proto}`
  const title = exposure ? `${port.service} · internet via ${exposure.via} ${exposure.descr}` : port.service
  return html`<span class="chip${exposure ? ' bad' : ''}" title="${title}">${label}${name ? html` <i>${name}</i>` : ''}</span>`
}

function deviceRow(d: Device, i: number): SafeHtml {
  const names = d.inventory.length
    ? join(
        d.inventory.map((h) => html`<a href="/inventory/${seg(h.inventory)}/host/${seg(h.host)}">${h.host}</a>`),
        ', ',
      )
    : html`<span class="dim">${d.reservation?.hostname || d.lease?.hostname || 'unknown'}</span>`
  const dns = d.dns.length ? html`<br /><small class="dim">${d.dns.join(', ')}</small>` : ''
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
  const ports = [
    ...(d.scan?.ports ?? []).map((p) => portChip(p, d.exposed)),
    ...unmatchedExposures(d).map(
      (e) =>
        html`<span class="chip bad closed" title="internet via ${e.via} ${e.descr}, not open">${e.port}/${e.proto}</span>`,
    ),
  ]
  const issues = d.issues.map((issue) => html`<span class="chip ${isSevere(issue) ? 'bad' : 'warn'}">${issue}</span>`)
  const specific = d.rules.filter((m) => !m.broad).length

  return html`
            <tr class="${severity(d)}" data-tags="${deviceTags(d).join(' ')}">
                <td>${d.ip ?? '-'}</td>
                <td>${names}${dns}${away}</td>
                <td>${d.mac ?? '-'}${d.vendor ? html`<br /><small class="dim">${d.vendor}</small>` : ''}</td>
                <td>${lease}</td>
                <td>${ports.length ? ports : d.scan ? html`<span class="dim">none open</span>` : html`<span class="dim">not scanned</span>`}</td>
                <td><button type="button" class="rules-button" data-device="${i}"
                    title="Firewall and NAT rules for this host">${specific} ▸</button></td>
                <td>${issues}</td>
            </tr>`
}

function lan(net: Network): Page {
  shown = net
  const tagged = net.devices.map(deviceTags)
  const filters = FILTERS.map(([tag, label]) => {
    const count = tagged.filter((tags) => tags.includes(tag)).length
    return html`<button type="button" data-filter="${tag}" aria-pressed="${tag === 'all'}">${label} <b>${count}</b></button>`
  })
  const issues = net.issues.map((issue) => html`<li>${issue}</li>`)
  const scanned = new Date(net.scanned_at)

  return {
    title: 'Network',
    body: html`<p>${homeLink} / <b>Network</b> ${net.subnet}</p>
        <p class="dim">Last scanned <time datetime="${net.scanned_at}" title="${scanned.toLocaleString()}">${ago(net.scanned_at)}</time>, ${scanned.toLocaleString()}</p>
        ${issues.length ? html`<div class="callout"><b>Not tied to a device</b><ul>${issues}</ul></div>` : ''}
        <div class="toolbar">
            <span class="filters">${filters}</span>
            <input id="search" type="search" placeholder="Filter by name, IP, MAC, port…" aria-label="Filter devices" />
        </div>
        <table id="Hosts" class="network">
            <tr><th>IP Address</th><th>Device</th><th>MAC</th><th>Lease</th><th>Open Ports</th><th>Rules</th><th>Issues</th></tr>
            ${net.devices.map((d, i) => deviceRow(d, i))}
        </table>
        <p class="dim"><span class="chip bad">port</span> reachable from the internet ·
        <span class="chip bad closed">port</span> forwarded, not open</p>`,
  }
}

// The network last rendered, for the rules dialog to read its devices out of.
let shown: Network | undefined

function actionChip(action: string): SafeHtml {
  const kind = action === 'pass' ? 'ok' : action === 'block' ? 'bad' : 'warn'
  return html`<span class="chip ${kind}">${action}</span>`
}

/** One way in from the internet: who, the WAN port, NAT if it's a forward, and the port on the host. */
function flow(e: Exposure, d: Device): SafeHtml {
  const port = portFor(e, d)
  const hostPort = port
    ? html`<span class="chip bad" title="${port.service}">:${e.port} open${port.service ? html` <i>${port.service.split(' ')[0]}</i>` : ''}</span>`
    : html`<span class="chip bad closed">:${e.port} not open</span>`
  const arrow = html`<span class="arrow" aria-hidden="true">→</span>`
  return html`<div class="flow">
        <span class="node">Internet${e.source === 'any' ? '' : html` <i>${e.source}</i>`}</span>${arrow}
        <span class="node">WAN :${e.wan_port}/${e.proto}</span>${arrow}
        ${e.via === 'forward' ? html`<span class="node nat">NAT</span>${arrow}` : ''}
        <span class="node">${d.ip}</span>${hostPort}
        ${e.descr ? html`<span class="dim">${e.descr}</span>` : ''}
    </div>`
}

function rulesTable(rules: MatchedRule[]): SafeHtml {
  const net = (value: string, port: string, hit: boolean): SafeHtml =>
    html`<td class="${hit ? 'hit' : ''}">${value}${port ? html`<span class="dim">:${port}</span>` : ''}</td>`
  return html`<table class="rules">
        <tr><th>#</th><th>Action</th><th>Interface</th><th>Proto</th><th>Source</th><th>Destination</th><th>Description</th></tr>
        ${rules.map(
          (r) => html`<tr>
            <td class="dim">${r.order}</td>
            <td>${actionChip(r.action)}${r.quick ? '' : html` <small class="dim" title="Not quick: a later match wins">last</small>`}</td>
            <td>${r.interface} <span class="dim">${r.direction}</span></td>
            <td>${r.proto}</td>
            ${net(r.source, r.source_port, r.side === 'source')}
            ${net(r.destination, r.destination_port, r.side === 'destination')}
            <td>${r.descr}</td>
        </tr>`,
        )}
    </table>`
}

/** The rules dialog's contents for one device. */
function rulesDialog(d: Device, net: Network): SafeHtml {
  const name = d.inventory[0]?.host || d.reservation?.hostname || d.lease?.hostname || d.mac || 'unknown'
  const { specific, broad } = rulesFor(d, net.rules)
  return html`<form method="dialog"><button class="close" aria-label="Close">×</button></form>
    <h4>${name} <span class="dim">${d.ip ?? ''}</span></h4>
    <p><b>From the internet</b></p>
    ${d.exposed.length ? d.exposed.map((e) => flow(e, d)) : html`<p class="dim">No forward or WAN rule points here.</p>`}
    <p><b>Rules about this host</b> <span class="dim">in evaluation order; the side naming it is highlighted</span></p>
    ${specific.length ? rulesTable(specific) : html`<p class="dim">None name it, by address or alias.</p>`}
    ${broad.length ? html`<details><summary>${broad.length} broad rule${broad.length === 1 ? '' : 's'} (any, LAN net, wider networks)</summary>${rulesTable(broad)}</details>` : ''}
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

/** Show the network table's rows that carry the pressed filter's tag and contain the search text. */
function applyFilter(): void {
  const table = document.getElementById('Hosts')
  if (!(table instanceof HTMLTableElement)) return
  const pressed = document.querySelector<HTMLElement>('.filters [aria-pressed="true"]')
  const tag = pressed?.dataset.filter ?? 'all'
  const text = (document.getElementById('search') as HTMLInputElement | null)?.value.trim().toLowerCase() ?? ''
  for (const row of [...table.rows].slice(1)) {
    const tags = row.dataset.tags?.split(' ') ?? []
    row.hidden = !tags.includes(tag) || !(row.textContent ?? '').toLowerCase().includes(text)
  }
}

document.addEventListener('click', (event) => {
  const button = (event.target as Element).closest<HTMLButtonElement>('.filters button')
  if (!button) return
  for (const other of document.querySelectorAll('.filters button')) other.setAttribute('aria-pressed', 'false')
  button.setAttribute('aria-pressed', 'true')
  applyFilter()
})
document.addEventListener('input', (event) => {
  if ((event.target as Element).id === 'search') applyFilter()
})

async function route(path: string): Promise<Page> {
  // The old static site linked every page as <path>/index.html, so bookmarks of those still land here.
  const parts = path
    .replace(/\/index\.html$/, '')
    .split('/')
    .filter(Boolean)
    .map(decodeURIComponent)

  if (parts.length === 0) return home()
  if (parts.length === 1 && parts[0] === 'network') return lan(await get<Network>('network.json'))
  if (parts[0] === 'inventory' && parts.length === 2) return inventory(parts[1])
  if (parts[0] === 'inventory' && parts.length === 4 && (parts[2] === 'host' || parts[2] === 'group')) {
    return vars(parts[1], parts[2], parts[3])
  }
  return { title: 'Not found', body: html`<p>${homeLink}</p><p>No such page.</p>` }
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
  try {
    const page = await route(path)
    if (path !== location.pathname) return // navigated again while this one was loading
    document.title = page.title
    app.innerHTML = page.body.toString()
    const hosts = document.getElementById('Hosts')
    if (hosts instanceof HTMLTableElement) sortByHeading(hosts, 'IP Address')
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
