import { describe, expect, it } from 'vitest'
import {
  ago,
  categoryColour,
  type Device,
  deviceTags,
  explain,
  exposureOf,
  type Forward,
  fieldNames,
  forwardRules,
  interfaceLabel,
  placeholders,
  portFor,
  type Rule,
  rulesFor,
  ruleTags,
  severity,
  unmatchedExposures,
  until,
} from './network.ts'

const device = (overrides: Partial<Device>): Device => ({
  ip: '10.0.0.10',
  mac: 'aa:aa:aa:aa:aa:10',
  aliases: [],
  vendor: '',
  inventory: [],
  reservation: null,
  lease: null,
  arp_ip: null,
  ipv6: [],
  static_ip: false,
  last_seen: null,
  missing_since: null,
  scan: null,
  dns: [],
  exposed: [],
  rules: [],
  issues: [],
  ...overrides,
})

describe('deviceTags', () => {
  it('tags an unknown dynamic device seen only by its lease', () => {
    const d = device({ lease: { ip: '10.0.0.10', hostname: 'x', type: 'dynamic' }, issues: ['dynamic lease'] })
    expect(deviceTags(d)).toEqual(['all', 'issues', 'dynamic', 'unknown'])
  })

  it('tags a reservation nothing answers on as unseen', () => {
    const d = device({ reservation: { ip: '10.0.0.10', hostname: 'x' } })
    expect(deviceTags(d)).toContain('unseen')
  })
})

describe('severity', () => {
  it('is bad for exposure, warn for the rest, nothing for none', () => {
    expect(severity(device({ issues: ['dynamic lease', 'exposed on a dynamic address'] }))).toBe('bad')
    expect(severity(device({ issues: ['dynamic lease'] }))).toBe('warn')
    expect(severity(device({}))).toBe('')
  })
})

describe('forwardRules', () => {
  const forward = { interface: 'wan', proto: 'tcp', target: 'host_ent_v4', local_ports: ['22'] } as Forward
  const rule = (order: number, fields: Partial<Rule>): Rule =>
    ({
      order,
      action: 'pass',
      interface: 'wan',
      proto: 'tcp',
      destination: 'any',
      destination_ports: [],
      ...fields,
    }) as Rule

  it('finds the pass rules on its interface naming its target, on its host-side port and protocol', () => {
    const rules = [
      rule(1, { destination: 'host_ent_v4,host_ent_v6', destination_ports: ['22'] }), // Its rule
      rule(2, { interface: 'WAN', destination: 'host_ent_v4' }), // Automatic: interface as displayed, any port
      rule(3, { destination: 'host_ent_v4', destination_ports: ['80'] }), // Another port
      rule(4, { destination: 'host_ent_v4', proto: 'udp' }), // Another protocol
      rule(5, { destination: 'host_web' }), // Another host
      rule(6, { destination: 'any' }), // Broad: not about this forward
      rule(7, { destination: 'host_ent_v4', action: 'block' }),
      rule(8, { destination: 'host_ent_v4', interface: 'lan' }),
    ]
    expect(forwardRules(forward, rules).map((r) => r.order)).toEqual([1, 2])
  })
})

describe('exposures', () => {
  const ssh = { port: 22, proto: 'tcp', service: 'ssh', state: 'open', families: ['v4'] }
  const exposed = [
    { port: '22', proto: 'any', via: 'forward', descr: '', wan_port: '2222', source: 'any', ip: 'v4' },
    { port: '8080', proto: 'tcp', via: 'forward', descr: '', wan_port: '8080', source: 'any', ip: 'v4' },
  ]

  it("matches an 'any' forward to an open tcp port", () => {
    expect(exposureOf(ssh, exposed)).toBe(exposed[0])
    expect(
      exposureOf({ port: 80, proto: 'tcp', service: '', state: 'open', families: ['v4'] }, exposed),
    ).toBeUndefined()
  })

  it('leaves a port open over IPv6 alone unexposed: exposures are to the IPv4 address', () => {
    expect(exposureOf({ ...ssh, families: ['v6'] }, exposed)).toBeUndefined()
    expect(exposureOf({ ...ssh, families: ['v4', 'v6'] }, exposed)).toBe(exposed[0])
  })

  it("keeps the firewall's exposures on its WAN address apart from its scanned LAN one", () => {
    const wan = { ...exposed[0], address: 'wanip' }
    const d = device({ scan: { ip: '10.0.0.1', ports: [ssh], ipv6: null }, exposed: [wan] })
    expect(exposureOf(ssh, [wan])).toBeUndefined()
    expect(unmatchedExposures(d)).toEqual([])
  })

  it('lists the exposures with no open port behind them', () => {
    const d = device({ scan: { ip: '10.0.0.10', ports: [ssh], ipv6: null }, exposed })
    expect(unmatchedExposures(d)).toEqual([exposed[1]])
    expect(portFor(exposed[0], d)).toBe(ssh)
    expect(portFor(exposed[1], d)).toBeUndefined()
  })
})

describe('placeholders', () => {
  const seen = device({ scan: { ip: '10.0.0.10', ports: [], ipv6: 'fe80::1' } })
  const noV6 = device({ scan: { ip: '10.0.0.11', ports: [], ipv6: null } })
  const unscanned = device({ scan: null })

  it('says what is still to come for each family', () => {
    expect(placeholders(unscanned, { v4: 'pending', v6: 'pending' })).toEqual(['v4 scanning…', 'v6 scanning…'])
    expect(placeholders(unscanned, { v4: 'pending', v6: 'off' })).toEqual(['v4 scanning…'])
    expect(placeholders(seen, { v4: 'partial', v6: 'pending' })).toEqual(['v4 partial', 'v6 scanning…'])
    expect(placeholders(seen, { v4: 'done', v6: 'pending' })).toEqual(['v6 scanning…'])
  })

  it('says why IPv6 has nothing, once it is done, and nothing for a host nmap never found', () => {
    expect(placeholders(seen, { v4: 'done', v6: 'done' })).toEqual([])
    expect(placeholders(noV6, { v4: 'done', v6: 'done' })).toEqual(['v6 no reply'])
    expect(placeholders(seen, { v4: 'done', v6: 'failed' })).toEqual(['v6 failed'])
    expect(placeholders(unscanned, { v4: 'partial', v6: 'pending' })).toEqual([])
  })
})

describe('explain', () => {
  const aliases = {
    host_web: {
      type: 'host',
      content: ['10.0.0.10', '10.0.0.11'],
      description: 'web servers',
      categories: ['Ansible', 'Internal'],
    },
    big: {
      type: 'network',
      content: Array.from({ length: 35 }, (_, i) => `10.${i}.0.0/16`),
      description: '',
      categories: [],
    },
  }
  it("gives an alias's description and entries, capped, not its categories (they're chips)", () => {
    expect(explain('host_web', aliases)).toBe('web servers · host\n10.0.0.10\n10.0.0.11')
    expect(explain('!host_web', aliases)).toContain('10.0.0.10')
    const big = explain('big', aliases).split('\n')
    expect(big).toHaveLength(32)
    expect(big.at(-1)).toBe('…and 5 more')
  })
  it("names OPNsense's own, and nothing else", () => {
    expect(explain('lan', aliases)).toBe('LAN net')
    expect(explain('__opt1_network', aliases)).toBe('OPT1 net')
    expect(explain('wanip', aliases)).toBe('WAN address')
    expect(explain('(self)', aliases)).toContain('firewall')
    expect(explain('any', aliases)).toBe('')
    expect(explain('10.0.0.0/8', aliases)).toBe('')
    expect(explain('toString', aliases)).toBe('') // Not an alias just because objects have it
  })
  it("uses OPNsense's names when it has them", () => {
    const names = {
      networks: { opt4ip: 'Tailscale address', lan: 'LANBridge network', any: 'any' },
      ranges: { lan: ['10.42.0.0/24', '2400:db8::/64'] },
    }
    expect(explain('opt4ip', aliases, names)).toBe('Tailscale address')
    expect(explain('lan', aliases, names)).toBe('LANBridge network\n10.42.0.0/24\n2400:db8::/64')
    expect(explain('any', aliases, names)).toBe('') // Says nothing the name doesn't
    expect(interfaceLabel('opt4,lan,floating', { opt4: 'Tailscale', lan: 'LANBridge' })).toBe(
      'Tailscale, LANBridge, floating',
    )
  })
})

describe('categories', () => {
  it('tags without spaces, and only takes a hex colour', () => {
    expect(categoryColour({ name: 'a', color: '36a893' })).toBe('#36a893')
    expect(categoryColour({ name: 'a', color: 'red;x' })).toBe('')
    expect(categoryColour(undefined)).toBe('')
  })
})

describe('fieldNames', () => {
  it('splits a list, keeping a negation on each', () => {
    expect(fieldNames('host_a,host_b')).toEqual(['host_a', 'host_b'])
    expect(fieldNames('!lan')).toEqual(['!lan'])
    expect(fieldNames('any')).toEqual(['any'])
  })
})

describe('ruleTags', () => {
  it('tags every filterable value, encoded so a tag has no spaces', () => {
    const forward = {
      order: 1,
      interface: 'wan',
      proto: 'tcp',
      ip: '',
      source: 'any',
      destination: 'wanip',
      wan_port: '22',
      target: 'host_ent_v4',
      local_port: '',
      local_ports: ['22'],
      descr: '',
      categories: ['VPN Party'],
      automatic: false,
      enabled: true,
      issues: [],
    }
    const names = { interfaces: { opt4: 'Tailscale' }, networks: {}, ranges: {} }
    expect(ruleTags({ ...forward, interface: 'opt4' }, { names })).toContain('interface:Tailscale')
    // An alias's categories count as the forward's: its target is an Ansible host
    const aliases = {
      host_ent_v4: { type: 'host', content: [], description: '', categories: ['Ansible', 'VPN Party'] },
    }
    expect(ruleTags(forward, { aliases }).filter((t) => t.startsWith('category:'))).toEqual([
      'category:VPN%20Party',
      'category:Ansible',
    ])
    expect(ruleTags(forward)).toEqual([
      'category:VPN%20Party',
      'action:forward',
      'interface:wan',
      'proto:tcp',
      'ip:-',
      'source:any',
      'destination:wanip',
      'destination:host_ent_v4', // Where it lands, for "rules naming this host"
    ])
  })
})

describe('until', () => {
  it('counts down to a time, and is empty once it has passed', () => {
    const now = Date.parse('2026-12-01T12:00:00Z')
    expect(until('2026-12-01T14:05:09Z', now)).toBe('2h 05m 09s')
    expect(until('2026-12-01T12:04:03Z', now)).toBe('4m 03s')
    expect(until('2026-12-01T12:00:00Z', now)).toBe('')
    expect(until('not a date', now)).toBe('')
  })
})

describe('ago', () => {
  const now = Date.parse('2026-12-01T12:00:00Z')
  it('rounds to minutes, hours, then days', () => {
    expect(ago('2026-12-01T11:59:00Z', now)).toBe('1 minute ago')
    expect(ago('2026-12-01T09:00:00Z', now)).toBe('3 hours ago')
    expect(ago('2026-11-25T12:00:00Z', now)).toBe('6 days ago')
  })
})

describe('rulesFor', () => {
  const rule = (order: number): Rule => ({
    order,
    action: 'pass',
    quick: true,
    interface: 'lan',
    direction: 'in',
    proto: 'any',
    ip: 'v4',
    source: 'any',
    source_port: '',
    destination: 'any',
    destination_port: '',
    destination_ports: [],
    descr: '',
    categories: [],
    automatic: false,
    enabled: true,
    log: false,
    issues: [],
  })

  it('splits specific from broad, each in evaluation order', () => {
    const rules = [rule(9), rule(2), rule(5)]
    const d = device({
      rules: [
        { rule: 0, side: 'destination', broad: false },
        { rule: 1, side: 'source', broad: true },
        { rule: 2, side: 'source', broad: false },
      ],
    })
    const { specific, broad } = rulesFor(d, rules)
    expect(specific.map((r) => [r.order, r.side])).toEqual([
      [5, 'source'],
      [9, 'destination'],
    ])
    expect(broad.map((r) => r.order)).toEqual([2])
  })
})
