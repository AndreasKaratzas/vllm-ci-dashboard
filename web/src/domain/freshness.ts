import targets from '@config/data_freshness_targets.json'
import type { Rec } from './format'

export type FreshnessState = 'fresh' | 'warn' | 'stale'

interface GroupTarget {
  sources: string[]
  /** Core clocks of data derived from all main builds; skipped while the manifest does not publish them yet. */
  main_derived_sources?: string[]
  warn_minutes: number
  stale_minutes: number
}

interface SourceTarget {
  label: string
  area: string
  kind: string
  collector_limit_minutes?: number
  path?: string
}

interface FreshnessTargets {
  core: GroupTarget
  queue: GroupTarget
  default_collector_limit_minutes: number
  sources: Record<string, SourceTarget>
}

const TARGETS: FreshnessTargets = targets
const MAIN_DERIVED = TARGETS.core.main_derived_sources ?? []
const CORE_SOURCES = [...TARGETS.core.sources, ...MAIN_DERIVED]
const MINUTE_MS = 60_000
const SEVERITY: Record<FreshnessState, number> = { fresh: 0, warn: 1, stale: 2 }

export interface SourceFreshness {
  key: string
  label: string
  area: string
  /** Upstream activity (e.g. the latest AMD nightly) informs but never counts as collection age. */
  informational: boolean
  timestamp: string | null
  ageMs: number | null
  state: FreshnessState
  warnMinutes: number
  staleMinutes: number
  path: string | null
  timestampSource: string | null
  published: boolean
  /** Why the producer published no timestamp (e.g. the all-main cohort failed validation). */
  unavailableReason: string | null
}

export interface FreshnessSummary {
  /** The oldest timestamp among the sources that have one; null when none has. */
  timestamp: string | null
  ageMs: number | null
  /** The worst state; a source without a timestamp is stale, so its age cannot hide behind the others. */
  state: FreshnessState
  sources: SourceFreshness[]
  /** Sources without a timestamp, named next to the age rather than replacing it. */
  missing: SourceFreshness[]
}

function limits(key: string, target: SourceTarget) {
  if (CORE_SOURCES.includes(key)) return { warnMinutes: TARGETS.core.warn_minutes, staleMinutes: TARGETS.core.stale_minutes }
  if (TARGETS.queue.sources.includes(key)) return { warnMinutes: TARGETS.queue.warn_minutes, staleMinutes: TARGETS.queue.stale_minutes }
  const limit = target.collector_limit_minutes ?? TARGETS.default_collector_limit_minutes
  return { warnMinutes: limit, staleMinutes: limit }
}

function parse(timestamp: unknown): number | null {
  if (typeof timestamp !== 'string' || !timestamp) return null
  const ms = Date.parse(timestamp)
  return Number.isFinite(ms) ? ms : null
}

function stateOf(ageMs: number | null, warnMinutes: number, staleMinutes: number): FreshnessState {
  if (ageMs === null || ageMs > staleMinutes * MINUTE_MS) return 'stale'
  return ageMs > warnMinutes * MINUTE_MS ? 'warn' : 'fresh'
}

/**
 * Every configured source with its collection age and state, from the manifest shell
 * (`ops.sources`) and, for perf_eval when the shell does not list it, perf_eval.json itself.
 * A source without a timestamp is stale: its age cannot be shown to be within target.
 */
export function sourceFreshness(ops: Rec | null | undefined, perf: Rec | null | undefined, nowMs: number): SourceFreshness[] {
  const records: Rec = ops?.sources ?? {}
  // A manifest written before a main-derived clock existed does not list it; Site Health skips it too.
  const listed = Object.entries(TARGETS.sources).filter(([key]) => !MAIN_DERIVED.includes(key) || key in records)
  return listed.map(([key, target]) => {
    const record: Rec = records[key] ?? (key === 'perf_eval' && perf ? { timestamp: perf.generated_at, timestamp_source: 'payload' } : {})
    const timestamp = record.timestamp || record.generated_at || null
    const observedMs = parse(timestamp)
    const ageMs = observedMs === null ? null : Math.max(0, nowMs - observedMs)
    const { warnMinutes, staleMinutes } = limits(key, target)
    return {
      key,
      label: target.label,
      area: target.area,
      informational: target.kind === 'upstream_activity',
      timestamp: observedMs === null ? null : timestamp,
      ageMs,
      state: stateOf(ageMs, warnMinutes, staleMinutes),
      warnMinutes,
      staleMinutes,
      path: record.path ?? target.path ?? null,
      timestampSource: record.timestamp_source ?? null,
      published: record.published !== false,
      unavailableReason: typeof record.unavailable_reason === 'string' && record.unavailable_reason ? record.unavailable_reason : null,
    }
  })
}

function summarize(rows: SourceFreshness[]): FreshnessSummary | null {
  if (!rows.length) return null
  const dated = rows.filter((row) => row.ageMs !== null)
  const oldest = dated.length ? dated.reduce((a, b) => (b.ageMs! > a.ageMs! ? b : a)) : null
  const state = rows.reduce<FreshnessState>((worst, row) => (SEVERITY[row.state] > SEVERITY[worst] ? row.state : worst), 'fresh')
  return { timestamp: oldest?.timestamp ?? null, ageMs: oldest?.ageMs ?? null, state, sources: rows, missing: rows.filter((row) => row.ageMs === null) }
}

const pick = (rows: SourceFreshness[], keys: readonly string[]) => rows.filter((row) => keys.includes(row.key))

/**
 * When the core data a view shows was collected. A queue or DNS refresh rebuilds the
 * snapshot and restamps `generated_at` without collecting core data, so the oldest core
 * collection time is preferred whenever the manifest publishes it.
 */
export function coreObservedAt(ops: Rec | null | undefined): unknown {
  return ops?.core_generated_at || ops?.generated_at
}

/** Core collector data, including the all-main cohort clocks: as old as its oldest core source. */
export function coreFreshness(rows: SourceFreshness[]): FreshnessSummary | null {
  return summarize(pick(rows, CORE_SOURCES))
}

export function queueFreshness(rows: SourceFreshness[]): FreshnessSummary | null {
  return summarize(pick(rows, TARGETS.queue.sources))
}

/** The named sources, e.g. the inputs of one page. */
export function freshnessOf(rows: SourceFreshness[], keys: readonly string[]): FreshnessSummary | null {
  return summarize(pick(rows, keys))
}

/** The collector sources of one page area, for freshnessOf; upstream activity sources are excluded. */
export function areaSources(area: string): string[] {
  return Object.entries(TARGETS.sources)
    .filter(([, target]) => target.area === area && target.kind !== 'upstream_activity')
    .map(([key]) => key)
}

/** Rows of the "Data freshness" sheet: worst state first, then by label. */
export function freshnessRows(ops: Rec | null | undefined, perf: Rec | null | undefined, nowMs: number): SourceFreshness[] {
  return sourceFreshness(ops, perf, nowMs).sort(
    (left, right) => SEVERITY[right.state] - SEVERITY[left.state] || left.label.localeCompare(right.label),
  )
}
