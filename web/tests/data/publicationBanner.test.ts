import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { STATUS } from './publication'
import { elapse, installServer } from './server'

let server: ReturnType<typeof installServer>

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
  vi.setSystemTime(new Date('2026-10-19T10:00:00Z'))
  vi.resetModules()
  server = installServer()
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

async function mountBanner() {
  const { default: PublicationBanner } = await import('@/components/layout/PublicationBanner.vue')
  const wrapper = mount(PublicationBanner)
  await elapse(2000, 8)
  return wrapper
}

describe('PublicationBanner', () => {
  it('stays hidden while the publication is current', async () => {
    // The live payload shape (publication_status.json, schema 1).
    server.set(STATUS, {
      affected_surface_count: 0,
      affected_surfaces: [],
      degraded_since: null,
      fallback_surface_count: 0,
      fresh_degraded_surface_count: 0,
      generated_at: '2026-10-19T09:55:00Z',
      mode: 'current',
      publication_blocked: false,
      schema_version: 1,
      status: 'healthy',
      uses_fallback: false,
    })
    const wrapper = await mountBanner()
    expect(wrapper.find('[data-testid="publication-banner"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('names the areas published as unavailable', async () => {
    server.set(STATUS, {
      affected_surface_count: 1,
      affected_surfaces: ['Agent health'],
      degraded_since: '2026-10-19T09:00:00Z',
      fallback_surface_count: 1,
      fresh_degraded_surface_count: 0,
      generated_at: '2026-10-19T09:55:00Z',
      mode: 'fallback',
      publication_blocked: false,
      schema_version: 1,
      status: 'degraded',
      unavailable_surface_count: 1,
      unavailable_surfaces: ['Agent health'],
      uses_fallback: true,
    })
    const wrapper = await mountBanner()
    const text = wrapper.get('[data-testid="publication-banner"]').text()
    expect(text).toContain('Some dashboard areas are unavailable')
    expect(text).toContain('Unavailable areas: Agent health.')
    wrapper.unmount()
  })

  // The published state of 2026-12-05: queue refreshes kept restamping generated_at
  // while every core source was more than a day old.
  const OUTAGE = {
    affected_surface_count: 2,
    affected_surfaces: ['CI core health', 'Docker builds'],
    core_data_as_of: '2026-10-18T05:35:00Z',
    core_stale_after: '2026-10-18T08:35:00Z',
    degraded_since: '2026-10-18T11:00:00Z',
    fallback_surface_count: 1,
    fresh_degraded_surface_count: 1,
    full_collection_failing: true,
    generated_at: '2026-10-19T09:55:00Z',
    mode: 'mixed',
    publication_blocked: false,
    schema_version: 1,
    status: 'degraded',
    surfaces: {
      ci_core: { label: 'CI core health', data_as_of: '2026-10-18T05:41:00Z', failing_since: '2026-10-18T11:58:00Z', last_known_good: true },
      docker_builds: { label: 'Docker builds', data_as_of: null, failing_since: '2026-10-18T11:00:00Z', last_known_good: false },
    },
    uses_fallback: true,
  }

  it('says core data is out of date, and since when, while quick refreshes keep publishing', async () => {
    server.set(STATUS, OUTAGE)
    const wrapper = await mountBanner()
    const banner = wrapper.get('[data-testid="publication-banner"]')
    const text = banner.text()
    expect(text).toContain('Core CI data is out of date')
    expect(text).toContain('Core CI data as of: 2026-10-18T05:35:00Z.')
    expect(text).toContain('Older data: CI core health (data as of 2026-10-18T05:41:00Z, failing since 2026-10-18T11:58:00Z).')
    expect(text).not.toMatch(/recovered/i)
    expect(banner.attributes('role')).toBe('alert')
    expect(banner.attributes('data-tone')).toBe('hard')
    wrapper.unmount()
  })

  it('flags core data that passes its stale limit after a healthy publication', async () => {
    const healthy = {
      affected_surface_count: 0,
      affected_surfaces: [],
      core_data_as_of: '2026-10-19T06:58:00Z',
      core_stale_after: '2026-10-19T09:58:00Z',
      degraded_since: null,
      fallback_surface_count: 0,
      fresh_degraded_surface_count: 0,
      full_collection_failing: false,
      generated_at: '2026-10-19T09:55:00Z',
      mode: 'current',
      publication_blocked: false,
      schema_version: 1,
      status: 'healthy',
      surfaces: {},
      uses_fallback: false,
    }
    const { viewFor } = await import('@/data/publicationStatus')
    expect(viewFor(healthy, Date.parse('2026-10-19T09:57:00Z'))).toBeNull()
    expect(viewFor(healthy, Date.parse('2026-10-19T10:00:00Z'))?.title).toBe('Core CI data is out of date')
  })

  it('does not claim recovery while areas show last-known-good data within the core limit', async () => {
    server.set(STATUS, { ...OUTAGE, full_collection_failing: false, core_stale_after: '2026-10-19T12:00:00Z' })
    const wrapper = await mountBanner()
    const text = wrapper.get('[data-testid="publication-banner"]').text()
    expect(text).toContain('Some dashboard areas show older or degraded data')
    expect(text).not.toMatch(/recovered/i)
    wrapper.unmount()
  })

  it('warns that the status is unavailable when the status file cannot be read', async () => {
    server.set(STATUS, { status: 503 })
    const wrapper = await mountBanner()
    expect(wrapper.get('[data-testid="publication-banner"]').text()).toContain('Publication status unavailable')
    wrapper.unmount()
  })
})
