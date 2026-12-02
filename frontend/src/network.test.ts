import { describe, expect, it } from 'vitest'
import {
  ago,
  type Device,
  deviceTags,
  exposureOf,
  portFor,
  type Rule,
  rulesFor,
  severity,
  unmatchedExposures,
} from './network.ts'

const device = (overrides: Partial<Device>): Device => ({
  ip: '10.0.0.10',
  mac: 'aa:aa:aa:aa:aa:10',
  vendor: '',
  inventory: [],
  reservation: null,
  lease: null,
  arp_ip: null,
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

describe('exposures', () => {
  const ssh = { port: 22, proto: 'tcp', service: 'ssh' }
  const exposed = [
    { port: '22', proto: 'any', via: 'forward', descr: '', wan_port: '2222', source: 'any' },
    { port: '8080', proto: 'tcp', via: 'forward', descr: '', wan_port: '8080', source: 'any' },
  ]

  it("matches an 'any' forward to an open tcp port", () => {
    expect(exposureOf(ssh, exposed)).toBe(exposed[0])
    expect(exposureOf({ port: 80, proto: 'tcp', service: '' }, exposed)).toBeUndefined()
  })

  it('lists the exposures with no open port behind them', () => {
    const d = device({ scan: { ip: '10.0.0.10', ports: [ssh] }, exposed })
    expect(unmatchedExposures(d)).toEqual([exposed[1]])
    expect(portFor(exposed[0], d)).toBe(ssh)
    expect(portFor(exposed[1], d)).toBeUndefined()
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
    source: 'any',
    source_port: '',
    destination: 'any',
    destination_port: '',
    descr: '',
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
