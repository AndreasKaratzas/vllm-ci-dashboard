import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import ViewCount from '@/components/layout/ViewCount.vue'
import { COUNTED_FLAG, counterBase, fetchLiveVisitors, resetCountedForTests } from '@/data/viewCounter'
import { settle } from './components/support'

const config = {
  api: 'https://abacus.jasoncameron.dev',
  namespace: 'andreaskaratzas-vllm-ci-dashboard',
  key: 'visitors',
  site_url: 'https://andreaskaratzas.github.io/vllm-ci-dashboard/',
}
const live = { origin: 'https://andreaskaratzas.github.io', pathname: '/vllm-ci-dashboard/' }
const BASE = 'https://abacus.test/{action}/ns/visitors'

/** Fake fetch answering the Abacus counter and the published snapshot; records every URL. */
function stubFetch({ counter, snapshot }: { counter?: unknown; snapshot?: unknown }) {
  const asked: string[] = []
  const reply = (body: unknown) => {
    if (body instanceof Error) throw body
    return body === undefined ? new Response('', { status: 404 }) : new Response(JSON.stringify(body))
  }
  const fetcher = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    asked.push(url.replace(/\?_health=.*$/, ''))
    return reply(url.includes('view_count.json') ? snapshot : counter)
  })
  vi.stubGlobal('fetch', fetcher)
  return asked
}

async function chip(counter: string | null = BASE) {
  const wrapper = mount(ViewCount, { props: { counter } })
  await settle()
  return wrapper.find('[data-slot=view-count]')
}

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  resetCountedForTests()
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('view counter', () => {
  it('counts only on the published site, never previews, local dev, automation or an unsafe key', () => {
    const base = 'https://abacus.jasoncameron.dev/{action}/andreaskaratzas-vllm-ci-dashboard/visitors'
    expect(counterBase(live, config)).toBe(base)
    expect(counterBase({ ...live, pathname: '/vllm-ci-dashboard/index.html' }, config)).toBe(base)
    expect(counterBase({ ...live, pathname: '/vllm-ci-dashboard/pr-preview/pr-12/' }, config)).toBeNull()
    expect(counterBase({ origin: 'http://127.0.0.1:4173', pathname: '/' }, config)).toBeNull()
    expect(counterBase(live, config, true)).toBeNull()
    expect(counterBase(live, { ...config, key: '../x' })).toBeNull()
  })

  it('hits the counter once per browser, then only reads it', async () => {
    const asked = stubFetch({ counter: { value: 8 } })
    expect(await fetchLiveVisitors(BASE)).toBe(8)
    expect(localStorage.getItem(COUNTED_FLAG)).toBe('1')
    resetCountedForTests()
    expect(await fetchLiveVisitors(BASE)).toBe(8)
    expect(asked).toEqual(['https://abacus.test/hit/ns/visitors', 'https://abacus.test/get/ns/visitors'])
  })

  it('retries the hit on a later visit when the first one failed', async () => {
    const asked = stubFetch({ counter: new TypeError('blocked') })
    expect(await fetchLiveVisitors(BASE)).toBeNull()
    expect(localStorage.getItem(COUNTED_FLAG)).toBeNull()
    stubFetch({ counter: { value: '9' } })
    expect(await fetchLiveVisitors(BASE)).toBeNull()
    expect(asked).toEqual(['https://abacus.test/hit/ns/visitors'])
  })

  it('counts at most once per page load when storage is unavailable', async () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new DOMException('denied', 'SecurityError')
    })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('denied', 'SecurityError')
    })
    const asked = stubFetch({ counter: { value: 8 } })
    expect(await fetchLiveVisitors(BASE)).toBe(8)
    expect(await fetchLiveVisitors(BASE)).toBe(8)
    expect(asked).toEqual(['https://abacus.test/hit/ns/visitors', 'https://abacus.test/get/ns/visitors'])
  })

  it('shows the live all-time total over the published snapshot', async () => {
    stubFetch({ counter: { value: 1234 }, snapshot: { visitors: 1200 } })
    const shown = await chip()
    expect(shown.text().replace(/\s+/g, ' ')).toBe('1,234 visitors')
    expect(shown.attributes('data-state')).toBe('live')
  })

  it('falls back to the published snapshot when the counter is blocked or malformed', async () => {
    stubFetch({ counter: new TypeError('blocked'), snapshot: { visitors: 1200 } })
    const blocked = await chip()
    expect(blocked.text().replace(/\s+/g, ' ')).toBe('1,200 visitors')
    expect(blocked.attributes('data-state')).toBe('snapshot')
    expect(blocked.attributes('title')).toContain('could not be loaded')

    stubFetch({ counter: { value: -1 }, snapshot: { visitors: 1200 } })
    expect((await chip()).text()).toContain('1,200')
  })

  it('reads only the snapshot off the published site', async () => {
    const asked = stubFetch({ counter: { value: 1234 }, snapshot: { visitors: 1200 } })
    const offSite = await chip(null)
    expect(offSite.text()).toContain('1,200')
    expect(offSite.attributes('title')).toContain('last data publication')
    expect(offSite.attributes('title')).not.toContain('could not be loaded')
    expect(asked).toEqual([expect.stringMatching(/data\/vllm\/ci\/view_count\.json$/)])
  })

  it('hides the chip instead of a placeholder when neither count is available', async () => {
    stubFetch({ counter: new TypeError('blocked') })
    expect((await chip()).exists()).toBe(false)
    stubFetch({ counter: { value: 'x' }, snapshot: { visitors: null } })
    expect((await chip()).exists()).toBe(false)
  })
})
