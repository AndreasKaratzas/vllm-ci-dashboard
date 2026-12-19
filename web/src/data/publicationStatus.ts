const HEALTHY_MAX_AGE_MS = 3 * 60 * 60 * 1000
const FUTURE_SKEW_MS = 5 * 60 * 1000

export type Tone = 'warning' | 'critical'

export interface StatusView {
  tone: Tone
  title: string
  message: string
}

/** One affected area: how old its data is and since when its collection has been failing. */
export interface SurfaceStatus {
  label?: unknown
  data_as_of?: unknown
  failing_since?: unknown
  last_known_good?: unknown
}

export interface PublicationStatus {
  schema_version?: number
  mode?: string
  status?: string
  generated_at?: string
  degraded_since?: string | null
  publication_blocked?: boolean
  uses_fallback?: boolean
  affected_surfaces?: unknown[]
  affected_surface_count?: number
  fallback_surface_count?: number
  fresh_degraded_surface_count?: number
  /** Oldest core collection time; a queue or DNS refresh restamps generated_at without collecting core data. */
  core_data_as_of?: string | null
  /** When the oldest core source passes its stale limit. */
  core_stale_after?: string | null
  full_collection_failing?: boolean
  surfaces?: Record<string, SurfaceStatus>
  /** Present only while some areas are published as unavailable. */
  unavailable_surfaces?: unknown[]
  unavailable_surface_count?: number
}

const MODE_VIEWS: Record<string, StatusView> = {
  stale: {
    tone: 'critical',
    title: 'Dashboard snapshot is stale',
    message:
      'No successful dashboard refresh has been published in the last three hours. Build and test states may have changed since this snapshot.',
  },
  core_stale: {
    tone: 'critical',
    title: 'Core CI data is out of date',
    message:
      'The full data collection is failing, so build, test and analytics data is older than its freshness limit and may no longer match CI. Areas that refresh on their own, such as the live queue, can be newer.',
  },
  degraded: {
    tone: 'warning',
    title: 'Live data is degraded',
    message:
      'One or more dashboard areas did not pass freshness or consistency checks. Current data remains visible while the issue is investigated.',
  },
  fallback: {
    tone: 'warning',
    title: 'Using last-known-good data',
    message: 'The latest collection of some dashboard areas failed validation, so they show their last validated data until a new collection passes.',
  },
  mixed: {
    tone: 'warning',
    title: 'Some dashboard areas show older or degraded data',
    message:
      'Some areas show their last validated data because their latest collection failed validation; others show current data that did not pass every check.',
  },
  blocked: {
    tone: 'critical',
    title: 'Latest dashboard refresh blocked',
    message:
      'The latest data refresh did not pass publication checks. The dashboard remains on the last published snapshot.',
  },
  areas_unavailable: {
    tone: 'warning',
    title: 'Some dashboard areas are unavailable',
    message:
      'Their latest collection and last-known-good snapshot both failed validation, so they show an unavailable state until a new collection passes. Other areas remain published.',
  },
  unavailable: {
    tone: 'warning',
    title: 'Publication status unavailable',
    message:
      'The dashboard could not verify whether this snapshot is current. Treat displayed data as potentially stale.',
  },
}

function labels(value: unknown): string[] {
  return Array.isArray(value) ? [...new Set(value.filter((v): v is string => typeof v === 'string' && v.length <= 64))].slice(0, 8) : []
}

export function safeTimestamp(value: unknown): string {
  if (typeof value !== 'string' || !value || value.length > 64) return ''
  const zonedIso = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/
  if (!zonedIso.test(value) || Number.isNaN(Date.parse(value))) return ''
  return value
}

function hasHealthyCurrentContract(payload: PublicationStatus) {
  return (
    payload.schema_version === 1 &&
    payload.mode === 'current' &&
    payload.status === 'healthy' &&
    payload.degraded_since === null &&
    payload.publication_blocked === false &&
    payload.uses_fallback === false &&
    Array.isArray(payload.affected_surfaces) &&
    payload.affected_surfaces.length === 0 &&
    payload.affected_surface_count === 0 &&
    payload.fallback_surface_count === 0 &&
    payload.fresh_degraded_surface_count === 0
  )
}

/** Whether core data is past its stale limit, judged on the data's own clock rather than the publication's. */
function coreIsStale(status: PublicationStatus, nowMs: number) {
  const staleAfter = safeTimestamp(status.core_stale_after)
  return status.full_collection_failing === true || (staleAfter !== '' && nowMs > Date.parse(staleAfter))
}

/** Banner for a publication status payload, or null when it is healthy and current. */
export function viewFor(payload: unknown, nowMs: number = Date.now()): StatusView | null {
  if (!payload || typeof payload !== 'object') return MODE_VIEWS.unavailable!
  const status = payload as PublicationStatus
  // Blocked outranks staleness; every other mode must still obey the snapshot
  // freshness SLO, because an old degraded record means reconciliation stopped.
  if (status.mode === 'blocked') return MODE_VIEWS.blocked!
  const generatedAt = safeTimestamp(status.generated_at)
  if (!generatedAt) return MODE_VIEWS.unavailable!
  const generatedMs = Date.parse(generatedAt)
  if (generatedMs - nowMs > FUTURE_SKEW_MS) return MODE_VIEWS.unavailable!
  if (nowMs - generatedMs > HEALTHY_MAX_AGE_MS) return MODE_VIEWS.stale!
  if (coreIsStale(status, nowMs)) return MODE_VIEWS.core_stale!
  if (status.mode === 'current' && status.status === 'healthy') {
    return hasHealthyCurrentContract(status) ? null : MODE_VIEWS.unavailable!
  }
  if (status.mode === 'current' && status.status === 'degraded') return MODE_VIEWS.degraded!
  if ((status.mode === 'fallback' || status.mode === 'mixed') && labels(status.unavailable_surfaces).length) {
    return MODE_VIEWS.areas_unavailable!
  }
  return MODE_VIEWS[status.mode ?? ''] ?? MODE_VIEWS.unavailable!
}

/** Areas on last-known-good data, each with its data time and when its collection began failing. */
function olderAreas(status: PublicationStatus): string[] {
  const surfaces = status.surfaces && typeof status.surfaces === 'object' ? Object.values(status.surfaces) : []
  return surfaces
    .filter((row) => row && row.last_known_good === true && labels([row.label]).length)
    .slice(0, 14)
    .map((row) => {
      const asOf = safeTimestamp(row.data_as_of)
      const since = safeTimestamp(row.failing_since)
      const facts = [asOf && `data as of ${asOf}`, since && `failing since ${since}`].filter(Boolean)
      return facts.length ? `${row.label} (${facts.join(', ')})` : `${row.label}`
    })
}

export function statusDetails(payload: unknown): string[] {
  const status = (payload && typeof payload === 'object' ? payload : {}) as PublicationStatus
  const details: string[] = []
  const areas = labels(status.affected_surfaces)
  const unavailable = labels(status.unavailable_surfaces)
  if (unavailable.length) details.push(`Unavailable areas: ${unavailable.join(', ')}.`)
  const coreAsOf = safeTimestamp(status.core_data_as_of)
  if (coreAsOf) details.push(`Core CI data as of: ${coreAsOf}.`)
  const older = olderAreas(status)
  if (older.length) details.push(`Older data: ${older.join('; ')}.`)
  if (areas.length) {
    details.push(`Affected areas: ${areas.join(', ')}.`)
  } else if (Number.isInteger(status.affected_surface_count) && status.affected_surface_count! > 0) {
    const count = Math.min(status.affected_surface_count!, 99)
    details.push(`${count} dashboard ${count === 1 ? 'area is' : 'areas are'} affected.`)
  }
  const degradedSince = safeTimestamp(status.degraded_since)
  const generatedAt = safeTimestamp(status.generated_at)
  if (degradedSince) details.push(`Degraded since: ${degradedSince}.`)
  if (generatedAt) details.push(`Status recorded: ${generatedAt}.`)
  return details
}
