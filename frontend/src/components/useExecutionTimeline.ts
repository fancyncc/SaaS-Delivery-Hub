import { computed, onBeforeUnmount, ref, watch, type Ref } from 'vue'
import { api, ApiError } from '../api'

export type ExecutionEvent = {
  id: string; execution_id: string; sequence: number; step_id: string; parent_step_id: string | null
  attempt: number; kind: string; status: string; role: string; title: string; created_at: string
  detail: { summary?: string; duration_ms?: number; error_code?: string; retryable?: boolean; next_step?: string
    snapshot_id?: string; view?: string; mode?: string; verdict?: string; source_count?: number }
}
type EventPage = { events: ExecutionEvent[]; cursor: number; status: string; trace_id: string; legacy: boolean; has_more: boolean }

export function useExecutionTimeline(identifier: Ref<string>, planning: boolean) {
  const events = ref<ExecutionEvent[]>([]), error = ref(''), stale = ref(false), legacy = ref(false)
  const state = ref(''), traceId = ref(''), loading = ref(false)
  let generation = 0, cursor = 0, disposed = false, denied = false, settled = false
  let source: EventSource | null = null, timer: ReturnType<typeof setInterval> | undefined
  let pending: Promise<void> | null = null
  function merge(incoming: ExecutionEvent[]) {
    const map = new Map(events.value.map(e => [e.id, e]))
    for (const item of incoming) {
      if (item.execution_id !== identifier.value) continue
      map.set(item.id, item)
    }
    events.value = [...map.values()].sort((a, b) => a.sequence - b.sequence)
    for (const e of incoming) cursor = Math.max(cursor, e.sequence)
  }
  function revoke(message: string) {
    ++generation; denied = true; source?.close(); source = null
    events.value = []; traceId.value = ''; error.value = message; stale.value = false
  }
  function connect() {
    if (source || denied || disposed || !identifier.value || legacy.value || settled) return
    const revision = generation, id = identifier.value
    source = new EventSource(`/api/executions/${id}/stream?after=${cursor}`, { withCredentials: true })
    source.addEventListener('execution', message => {
      if (revision !== generation || id !== identifier.value) return
      const event = JSON.parse((message as MessageEvent).data) as ExecutionEvent
      merge([event]); stale.value = false; error.value = ''
      if (event.kind === 'execution') state.value = event.status
    })
    source.addEventListener('revoked', () => { if (revision === generation) revoke('执行记录访问权限已失效') })
    source.addEventListener('settled', () => {
      if (revision !== generation) return
      settled = true; source?.close(); source = null; void refresh()
    })
    source.onerror = () => { if (revision === generation) stale.value = true }
  }
  async function fetchPages(revision: number, id: string) {
    try {
      let more = true
      while (more && revision === generation && !disposed) {
        const path = planning ? `/api/runs/${id}/execution-events` : `/api/executions/${id}/events`
        const result = await api<EventPage>(`${path}?after=${cursor}&limit=200`)
        if (revision !== generation || id !== identifier.value || disposed) return
        merge(result.events); cursor = Math.max(cursor, result.cursor)
        state.value = result.status; legacy.value = result.legacy; traceId.value = result.trace_id
        more = result.has_more
      }
      stale.value = false; error.value = ''; connect()
    } catch (e) {
      if (revision !== generation || disposed) return
      if (e instanceof ApiError && [401, 403, 404, 409].includes(e.status)) revoke(e.message)
      else { stale.value = true; error.value = '暂时无法读取执行进度，正在重连；最近记录已保留' }
    } finally { if (revision === generation) loading.value = false }
  }
  function refresh() {
    if (disposed || denied || !identifier.value) return Promise.resolve()
    if (pending) return pending
    const operation = fetchPages(generation, identifier.value)
    pending = operation
    void operation.finally(() => { if (pending === operation) pending = null })
    return operation
  }
  watch(identifier, () => {
    ++generation; cursor = 0; denied = false; settled = false; pending = null
    source?.close(); source = null; events.value = []; traceId.value = ''; error.value = ''; legacy.value = false
    loading.value = !!identifier.value; void refresh()
  }, { immediate: true })
  timer = setInterval(() => { if (!settled) void refresh() }, 3000)
  onBeforeUnmount(() => { disposed = true; ++generation; source?.close(); clearInterval(timer) })
  const steps = computed(() => {
    const map = new Map<string, { first: ExecutionEvent; latest: ExecutionEvent; history: ExecutionEvent[] }>()
    for (const e of events.value) {
      if(e.parent_step_id&&map.has(e.parent_step_id)){map.get(e.parent_step_id)!.history.push(e);continue}
      if (e.kind !== 'step') { map.set(e.id, { first: e, latest: e, history: [e] }); continue }
      const group = map.get(e.step_id)
      if (group) { group.latest = e; group.history.push(e) }
      else map.set(e.step_id, { first: e, latest: e, history: [e] })
    }
    return [...map.values()].sort((a, b) => a.first.sequence - b.first.sequence)
  })
  async function download() {
    await refresh()
    if (denied || stale.value) return
    const url = URL.createObjectURL(new Blob([JSON.stringify({ execution_id: identifier.value,
      trace_id: traceId.value, status: state.value, events: events.value }, null, 2)], { type: 'application/json' }))
    const link = document.createElement('a'); link.href = url; link.download = `execution-${identifier.value}.json`
    link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
  return { events, steps, error, stale, legacy, state, traceId, loading, refresh, download }
}
