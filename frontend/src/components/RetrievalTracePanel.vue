<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api, writeHeaders } from '../api'

type Candidate = {
  build_id?: string; version?: number;
  candidate_id: string; chunk_id: string; title: string; terminal_state: string; terminal_reason?: string;
  events: string[]; selected_for_retrieval_context: boolean; included_in_generation_request: boolean | null;
  rerank_score?: number | null; rerank_mode?: string; merged_into?: string;
}
type Stage = {
  stage_id: string; sequence: number; stage: string; status: string; unit: string;
  started_ms: number; duration_ms: number | null; input_refs: string[]; output_refs: string[];
  counts: Record<string, number>; parameters: Record<string, any>;
  decisions: { candidate_id: string; chunk_id: string; action: string; reason?: string; [key: string]: any }[];
  attempt?: { task_id?: string; attempt_id: string; round?: number; branch?: number };
}
type Manifest = { stage_id: string; kind: string; evidence_refs: string[]; submitted: boolean; gate: Record<string, any>; generation_id?: string }
type Trace = {
  trace_id: string; trace_schema_version: number; complete: boolean; status: string; storage: string;
  incomplete_reasons: string[]; stages: Stage[]; candidates: Record<string, Candidate>; manifests: Manifest[];
  snapshots?: Record<string, Record<string, any>>; texts?: Record<string, string>;
  question?: string; scope?: Record<string, any>; metadata?: Record<string, any>;
  tool_calls?: {call_id:string;tool:string;arguments:Record<string,any>;observation:any;status:string;duration_ms:number|null;failure:any}[];
}
const props = defineProps<{ trace?: Trace; traceId?: string }>()
const trace = ref<Trace | null>(null), error = ref(''), busy = ref(false), filter = ref(''), target = ref('')
const replayResult = ref<any>(null), comparison = ref<any>(null), otherId = ref(''), lookupResult = ref<any>(null)
const history = ref<{ trace_id: string; question: string; complete: boolean; created_at: string }[]>([])
const selectedId = ref('')
const candidateLimit = ref(50), stageLimit = ref(100), expandedCandidates = ref(new Set<string>()), expandedStages = ref(new Set<string>())
const labels: Record<string, string> = {
  query_understanding: '查询理解', authorization_and_versions: '范围与版本', bm25_recall: 'BM25 召回',
  vector_recall: 'Dense 召回', fusion: '融合', identity_filter: '身份约束', deduplication: '去重',
  rerank: '重排', rerank_budget: '重排预算', rerank_selection: '重排配额', relevance: '相关性检查',
  mmr: 'MMR 多样性选择', structural_expansion: '父级与结构扩展', supporting_evidence: '结构依赖选择',
  version_revalidation: '发布版本复核', context_preparation: '上下文准备', context_compression: '压缩',
  answer_gate: '检索 Gate', final_answer_gate: '最终 Gate', retrieval_context: '检索上下文',
  generation_context_selection: '生成预算裁剪', generation_context: '生成上下文', answer_result: '回答与引用',
  structured_read: 'SQL / API 读取', authorized_source_pool: '授权证据集合', task_candidate_limit: '任务候选配额',
}
const states: Record<string, string> = { excluded: '已排除', retrieval_context: '进入检索上下文',
  generation_context: '已提交生成', unresolved: '去向记录不完整', in_flight: '处理中' }
const actions: Record<string, string> = { added: '进入', retained: '保留', removed: '淘汰', merged: '合并' }
const units: Record<string, string> = { candidate: '候选', evidence: '证据', document: '文档' }
const candidates = computed(() => Object.values(trace.value?.candidates || {}).filter(c =>
  !filter.value || [c.chunk_id, c.title, c.terminal_reason, c.terminal_state].join(' ').toLowerCase().includes(filter.value.toLowerCase())))
const candidateEvents = computed(() => {
  const map = new Map<string, Stage[]>()
  for (const stage of trace.value?.stages || []) for (const decision of stage.decisions) {
    const stages = map.get(decision.candidate_id) || []; stages.push(stage); map.set(decision.candidate_id, stages)
  }
  return map
})
const methods = computed(() => {
  const stages = trace.value?.stages || []
  const fusion = stages.find(s => s.stage === 'fusion' || s.stage === 'source_fusion')
  const rerank = stages.find(s => s.stage === 'rerank' || s.stage === 'model_rerank_call')
  const scored = rerank ? rows(rerank.output_refs)[0] : undefined
  const gate = [...stages].reverse().find(s => s.stage === 'final_answer_gate' || s.stage === 'answer_gate')
  return { fusion: fusion?.parameters.method, rerank: scored?.rerank_mode, model: scored?.rerank_model,
    gate: gate?.parameters.gate?.decision || gate?.parameters.decision?.decision || gate?.parameters.decision }
})
function rows(refs: string[]) { return refs.map(ref => trace.value?.snapshots?.[ref]).filter((r): r is Record<string, any> => !!r) }
function body(row: Record<string, any>) { return trace.value?.texts?.[row.text_ref] || row.text || '' }
function events(candidate: Candidate) { return candidateEvents.value.get(candidate.candidate_id) || [] }
function detail(stage: Stage, candidate: Candidate) { return stage.decisions.find(d => d.candidate_id === candidate.candidate_id) }
function matches(row: Record<string, any>, candidate: Candidate) {
  return row.id === candidate.chunk_id && (!candidate.build_id || !row.build_id || row.build_id === candidate.build_id)
}
function output(stage: Stage, candidate: Candidate) { return rows(stage.output_refs).find(r => matches(r, candidate)) }
function stageRow(stage: Stage, candidate: Candidate) { return output(stage, candidate) || rows(stage.input_refs).find(r => matches(r, candidate)) }
function score(value: number) { return value.toFixed(4) }
function createdAt(value: string) { return new Date(value).toLocaleString() }
function toggle(set: Set<string>, key: string, event: Event, target: 'candidate' | 'stage') {
  const updated = new Set(set)
  if ((event.target as HTMLDetailsElement).open) updated.add(key); else updated.delete(key)
  if (target === 'candidate') expandedCandidates.value = updated; else expandedStages.value = updated
}
watch(filter, () => { candidateLimit.value = 50 })
async function load(id: string) {
  error.value = ''; busy.value = true; replayResult.value = null; lookupResult.value = null; comparison.value = null
  try { trace.value = await api<Trace>(`/api/knowledge/traces/${encodeURIComponent(id)}`) }
  catch (e: any) { error.value = e.message }
  finally { busy.value = false }
}
watch(() => props.trace, value => {
  trace.value = value || null
  if (value?.storage === 'durable') void load(value.trace_id)
}, { immediate: true })
watch(() => props.traceId, id => { if (id) void load(id) }, { immediate: true })
async function action(kind: 'replay' | 'lookup' | 'compare' | 'rerun') {
  if (!trace.value || busy.value) return
  busy.value = true; error.value = ''
  const base = `/api/knowledge/traces/${encodeURIComponent(trace.value.trace_id)}`
  try {
    if (kind === 'replay') replayResult.value = await api(`${base}/replay`, { method: 'POST', headers: writeHeaders() })
    if (kind === 'lookup') lookupResult.value = await api(`${base}/candidates?chunk_id=${encodeURIComponent(target.value.trim())}`)
    if (kind === 'compare') comparison.value = await api(`${base}/compare/${encodeURIComponent(otherId.value.trim())}`)
    if (kind === 'rerun') {
      const value = await api<{ trace?: Trace }>(`${base}/rerun`, { method: 'POST', headers: writeHeaders() })
      if (value.trace) { trace.value = value.trace; await load(value.trace.trace_id) }
    }
  } catch (e: any) { error.value = e.message }
  finally { busy.value = false }
}
async function loadHistory() {
  try { history.value = await api('/api/knowledge/traces') }
  catch (e: any) { error.value = e.message }
}
async function download() {
  if (!trace.value) return
  // Re-authorize export even when a historical view is already open.
  await load(trace.value.trace_id)
  if (error.value || !trace.value?.snapshots) return
  const url = URL.createObjectURL(new Blob([JSON.stringify(trace.value, null, 2)], { type: 'application/json' }))
  const anchor = document.createElement('a'); anchor.href = url; anchor.download = `retrieval-trace-${trace.value.trace_id}.json`; anchor.click()
  URL.revokeObjectURL(url)
}
</script>

<template>
  <section class="panel trace-panel" aria-label="检索轨迹复盘">
    <div class="trace-heading"><h3>Retrieval Trace · 证据去向</h3><button class="secondary" type="button" @click="loadHistory">查看历史</button></div>
    <div v-if="history.length" class="trace-controls"><select v-model="selectedId" aria-label="选择历史轨迹"><option value="">选择历史查验</option><option v-for="item in history" :key="item.trace_id" :value="item.trace_id">{{ createdAt(item.created_at) }} · {{ item.question }}</option></select><button class="secondary" :disabled="!selectedId || busy" @click="load(selectedId)">打开</button></div>
    <p v-if="error" role="alert" class="trace-warning">{{ error }}</p>
    <template v-if="trace">
      <p class="trace-meta"><code>{{ trace.trace_id }}</code> · {{ trace.status }} · {{ trace.storage }} · Schema {{ trace.trace_schema_version }}</p>
      <p class="trace-meta"><span v-if="methods.fusion">融合 {{ methods.fusion }} · </span><span v-if="methods.rerank">重排 {{ methods.rerank }} {{ methods.model || '' }} · </span><span v-if="methods.gate">Gate {{ methods.gate }}</span></p>
      <p v-if="!trace.complete" class="trace-warning" role="status">记录不完整：{{ trace.incomplete_reasons.join('、') }}。缺失记录不能用于推断证据未被召回。</p>
      <div class="trace-controls"><button class="secondary" :disabled="busy || trace.storage !== 'durable'" @click="download">导出 JSON</button><button class="secondary" :disabled="busy || trace.storage !== 'durable'" @click="action('replay')">校验与规则回放</button><button v-if="trace.scope?.entrypoint === 'knowledge_inspect'" class="secondary" :disabled="busy" @click="action('rerun')">用当前索引对照重跑</button></div>
      <p v-if="busy" role="status">正在读取与校验轨迹…</p>
      <div v-if="replayResult" class="trace-result"><strong>{{ replayResult.valid ? '已通过记录校验' : '校验发现差异' }}</strong><p>规则重算 {{ replayResult.checks.filter((c: any) => c.mode === 'recomputed').length }} 项；模型输出保留为历史事实，未重新调用模型。</p><details><summary>逐阶段回放结果</summary><pre>{{ JSON.stringify(replayResult, null, 2) }}</pre></details></div>
      <details><summary>请求、模型与索引快照</summary><pre>{{ JSON.stringify({ question: trace.question, scope: trace.scope, metadata: trace.metadata }, null, 2) }}</pre></details>
      <p v-if="trace.metadata?.stop_reason">停止原因：{{ trace.metadata.stop_reason }}</p>
      <details v-for="call in trace.tool_calls || []" :key="call.call_id"><summary>{{ call.tool }} · {{ call.status }} · {{ call.duration_ms }} ms</summary><h4>调用参数</h4><pre>{{ JSON.stringify(call.arguments, null, 2) }}</pre><h4>工具返回</h4><pre>{{ JSON.stringify(call.observation, null, 2) }}</pre><p v-if="call.failure">{{ call.failure.reason }} 下一步：{{ call.failure.next_step }}</p></details>
      <h4>流水线</h4>
      <ol class="trace-stages"><li v-for="stage in trace.stages.slice(0, stageLimit)" :key="stage.stage_id"><details @toggle="toggle(expandedStages, stage.stage_id, $event, 'stage')"><summary><strong>{{ stage.sequence }}. {{ labels[stage.stage] || stage.stage }}</strong><span>{{ stage.counts.input }} → {{ stage.counts.output }} {{ units[stage.unit] || stage.unit }}</span><small>{{ stage.parameters.backend || stage.parameters.method || '' }} {{ stage.status }} · {{ stage.duration_ms == null ? '耗时未采集' : `${stage.duration_ms.toFixed(1)} ms` }}</small></summary><template v-if="expandedStages.has(stage.stage_id)"><p>新增 {{ stage.counts.added }} · 移除或合并 {{ stage.counts.removed }}<template v-if="stage.attempt"> · 任务 {{ stage.attempt.task_id || '默认' }} · 补检轮次 {{ stage.attempt.round ?? 0 }}</template></p><pre>{{ JSON.stringify(stage.parameters, null, 2) }}</pre></template></details></li></ol>
      <button v-if="trace.stages.length > stageLimit" class="secondary" @click="stageLimit += 100">继续显示阶段（{{ stageLimit }} / {{ trace.stages.length }}）</button>
      <h4>候选时间线</h4>
      <label class="trace-field">筛选候选<input v-model="filter" placeholder="Chunk ID、标题或原因码"></label>
      <details v-for="candidate in candidates.slice(0, candidateLimit)" :key="candidate.candidate_id" class="trace-candidate" @toggle="toggle(expandedCandidates, candidate.candidate_id, $event, 'candidate')"><summary><strong>{{ candidate.title || candidate.chunk_id }}</strong><span>{{ states[candidate.terminal_state] || candidate.terminal_state }}</span></summary><template v-if="expandedCandidates.has(candidate.candidate_id)"><p><code>{{ candidate.chunk_id }}</code></p><p>{{ candidate.terminal_reason || '查看下方各阶段决策' }}<template v-if="candidate.merged_into"> · 合并至 {{ candidate.merged_into }}</template></p><p>检索上下文：{{ candidate.selected_for_retrieval_context ? '已进入' : '未进入' }} · 生成请求：{{ candidate.included_in_generation_request == null ? '此链路未采集生成' : candidate.included_in_generation_request ? '已提交' : '未提交' }}</p><ol><li v-for="stage in events(candidate)" :key="stage.stage_id"><strong>{{ labels[stage.stage] || stage.stage }}</strong> · {{ actions[detail(stage, candidate)?.action || ''] || detail(stage, candidate)?.action }} · {{ detail(stage, candidate)?.reason || '继续流转' }}<span v-if="output(stage, candidate)?.vector_rank"> · Dense #{{ output(stage, candidate)?.vector_rank }}</span><span v-if="output(stage, candidate)?.bm25_rank"> · BM25 #{{ output(stage, candidate)?.bm25_rank }}</span><span v-if="output(stage, candidate)?.score != null"> · {{ stage.stage.includes('fusion') ? '融合分' : '阶段分值' }} {{ score(output(stage, candidate)!.score) }}</span><span v-if="output(stage, candidate)?.rerank_score != null"> · 重排 {{ score(output(stage, candidate)!.rerank_score) }}（非置信度） · {{ output(stage, candidate)?.rerank_mode || '模式未报告' }}</span><details><summary>决策依据与本阶段原文</summary><pre>{{ JSON.stringify(detail(stage, candidate), null, 2) }}</pre><p class="trace-body" v-if="stageRow(stage, candidate)">{{ body(stageRow(stage, candidate)!) }}</p></details></li></ol></template></details>
      <button v-if="candidates.length > candidateLimit" class="secondary" @click="candidateLimit += 50">继续显示候选（{{ candidateLimit }} / {{ candidates.length }}）</button>
      <p v-if="!candidates.length">当前没有匹配的候选。</p>
      <div class="trace-controls"><label class="trace-field">定位目标证据<input v-model="target" placeholder="完整 Chunk ID"></label><button class="secondary" :disabled="busy || !target.trim()" @click="action('lookup')">查找去向</button></div>
      <p v-if="lookupResult" class="trace-result">{{ lookupResult.matches.length ? `记录中出现 ${lookupResult.matches.length} 条匹配` : '本次已记录的召回结果未出现该 Chunk' }}。{{ lookupResult.note }}</p>
      <h4>最终上下文清单</h4>
      <details v-for="manifest in trace.manifests" :key="manifest.stage_id"><summary>{{ manifest.kind === 'retrieval_context' ? '检索上下文' : '生成上下文' }} · {{ manifest.evidence_refs.length }} 条 · {{ manifest.submitted ? '已提交生成' : '未提交生成' }} · Gate {{ manifest.gate.decision || '未决策' }}</summary><article v-for="(row, index) in rows(manifest.evidence_refs)" :key="`${row.id}-${index}`"><strong>{{ index + 1 }}. {{ row.title || row.id }}</strong><p><code>{{ row.id }}</code> · 版本 {{ row.version ?? '未报告' }} · {{ row.retained_span_ids?.length || 0 }} Span</p><p class="trace-body">{{ body(row) }}</p></article><pre>{{ JSON.stringify(manifest.gate, null, 2) }}</pre></details>
      <div class="trace-controls"><label class="trace-field">与另一条轨迹比较<input v-model="otherId" placeholder="Trace ID"></label><button class="secondary" :disabled="busy || !otherId.trim()" @click="action('compare')">比较</button></div><pre v-if="comparison">{{ JSON.stringify(comparison, null, 2) }}</pre>
    </template>
    <p v-else>完成查验后可查看每条候选的流转记录，也可打开历史轨迹。</p>
  </section>
</template>

<style scoped>
.trace-panel{padding:24px;margin-top:20px;min-width:0}.trace-heading,.trace-controls{display:flex;align-items:center;gap:12px;flex-wrap:wrap}.trace-heading{justify-content:space-between}.trace-meta{font-size:12px;overflow-wrap:anywhere;color:#64748b}.trace-warning{padding:12px;background:#fff7ed;color:#9a3412;border-radius:8px}.trace-controls{margin:16px 0}.trace-field{display:grid;gap:5px;flex:1;min-width:180px;font-size:13px}.trace-field input,select{padding:9px;border:1px solid #cbd5e1;border-radius:6px;max-width:100%;min-width:0}.trace-stages{list-style:none;padding:0}.trace-stages li{border-left:2px solid #cbd5e1;padding:8px 12px;margin:5px 0}.trace-stages summary{display:flex;gap:12px;flex-wrap:wrap;cursor:pointer}.trace-stages small{color:#64748b}.trace-candidate{padding:12px 0;border-bottom:1px solid #e2e8f0}.trace-candidate summary{cursor:pointer}.trace-candidate summary span{margin-left:12px;font-size:12px;color:#475569}.trace-candidate li{margin:12px 0;overflow-wrap:anywhere}.trace-result{background:#f1f5f9;border-radius:8px;padding:12px}.trace-body{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px}pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:360px;overflow:auto;font-size:12px;background:#f8fafc;padding:12px;border-radius:8px}h4{margin-top:24px}article{border-top:1px solid #e2e8f0;padding:12px 0}code{overflow-wrap:anywhere}
</style>
