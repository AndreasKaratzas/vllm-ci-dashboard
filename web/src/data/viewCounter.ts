import settings from '@config/view_counter.json'
import { fetchJSON } from './client'
import { DATASETS } from './sources'

export interface ViewCounterSettings {
  api: string
  namespace: string
  key: string
  site_url: string
}

type Page = Pick<Location, 'origin' | 'pathname'>

export const COUNTED_FLAG = 'vllmDashCounted'

const SAFE_NAME = /^[A-Za-z0-9_.-]{3,64}$/

/**
 * Abacus counter URL without the action when this page is the published site,
 * else null so PR previews, local dev, tests and browser automation never
 * count or call the counter.
 */
export function counterBase(page: Page, config: ViewCounterSettings = settings, automated = false): string | null {
  if (automated || !SAFE_NAME.test(config.namespace) || !SAFE_NAME.test(config.key)) return null
  const site = new URL(config.site_url)
  if (page.origin !== site.origin || page.pathname.replace(/index\.html$/, '') !== site.pathname) return null
  return `${new URL(config.api).origin}/{action}/${config.namespace}/${config.key}`
}

export const VIEW_COUNTER = typeof window === 'undefined' ? null : counterBase(window.location, settings, navigator.webdriver)

function visitorCount(body: unknown, field: string): number | null {
  const value = (body as Record<string, unknown> | null)?.[field]
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null
}

/** One-visit-per-browser flag: localStorage, else sessionStorage, else this page load. */
let countedThisLoad = false

function flagStores(): Storage[] {
  const stores: Storage[] = []
  for (const name of ['localStorage', 'sessionStorage'] as const) {
    try {
      const store = window[name]
      if (store) stores.push(store)
    } catch {
      // Storage disabled (private mode or blocked cookies).
    }
  }
  return stores
}

function alreadyCounted(): boolean {
  if (countedThisLoad) return true
  for (const store of flagStores()) {
    try {
      if (store.getItem(COUNTED_FLAG)) return true
    } catch {
      // Unreadable storage; fall through to the next store.
    }
  }
  return false
}

function markCounted() {
  countedThisLoad = true
  for (const store of flagStores()) {
    try {
      store.setItem(COUNTED_FLAG, '1')
      return
    } catch {
      // Quota or private mode; try the next store.
    }
  }
}

/** Test hook: forget the in-memory flag. */
export function resetCountedForTests() {
  countedThisLoad = false
}

/**
 * All-time visitors from Abacus: the first visit from this browser increments
 * the counter (/hit), later visits only read it (/get). Null when blocked or
 * malformed.
 */
export async function fetchLiveVisitors(base: string, fetcher: typeof fetch = fetch): Promise<number | null> {
  const count = !alreadyCounted()
  // Mark before the request so concurrent mounts on this page cannot count twice.
  if (count) countedThisLoad = true
  try {
    const response = await fetcher(base.replace('{action}', count ? 'hit' : 'get'), { credentials: 'omit', cache: 'no-store' })
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    const value = visitorCount(await response.json(), 'value')
    if (value === null) throw new Error('malformed counter response')
    if (count) markCounted()
    return value
  } catch {
    if (count) countedThisLoad = false
    return null
  }
}

/** Total snapshotted by the last collection, shown before or instead of the live count. */
export async function fetchSnapshotVisitors(): Promise<number | null> {
  try {
    return visitorCount(await fetchJSON(DATASETS.view_count.paths[0], { attempts: 1, uncached: true }), 'visitors')
  } catch {
    return null
  }
}
