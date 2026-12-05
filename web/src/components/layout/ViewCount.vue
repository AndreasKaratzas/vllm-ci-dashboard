<script setup lang="ts">
import { Eye } from '@lucide/vue'
import { computed, onMounted, ref } from 'vue'
import { fetchLiveVisitors, fetchSnapshotVisitors, VIEW_COUNTER } from '@/data/viewCounter'

const props = defineProps<{ counter?: string | null }>()
const counter = computed(() => (props.counter === undefined ? VIEW_COUNTER : props.counter))
const live = ref<number | null>(null)
const liveState = ref<'pending' | 'live' | 'failed' | 'off'>('off')
const snapshot = ref<number | null>(null)
const count = computed(() => live.value ?? snapshot.value)

const APPROXIMATE = 'One visit is counted per browser, so this is approximate'
const title = computed(() => {
  if (liveState.value === 'live') return `All-time visitors. ${APPROXIMATE}`
  if (liveState.value === 'failed')
    return `All-time visitors as of the last data publication; the live count could not be loaded. ${APPROXIMATE}`
  return `All-time visitors as of the last data publication. ${APPROXIMATE}`
})

onMounted(() => {
  void fetchSnapshotVisitors().then((value) => (snapshot.value = value))
  if (!counter.value) return
  liveState.value = 'pending'
  void fetchLiveVisitors(counter.value).then((value) => {
    live.value = value
    liveState.value = value === null ? 'failed' : 'live'
  })
})
</script>

<template>
  <span
    v-if="count !== null"
    class="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-md border bg-background px-2.5 text-sm text-muted-foreground shadow-xs dark:border-input dark:bg-input/30"
    data-slot="view-count"
    :data-state="live === null ? 'snapshot' : 'live'"
    :title="title"
    :aria-label="`${count.toLocaleString('en-US')} visitors. ${title}`"
  >
    <Eye class="size-3.5 shrink-0" aria-hidden="true" />
    <span>
      <span class="text-foreground tabular-nums">{{ count.toLocaleString('en-US') }}</span>
      <span class="hidden lg:inline"> visitors</span>
    </span>
  </span>
</template>
