<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api, writeHeaders } from '../api'

const props = defineProps<{ project: { id: string; lifecycle_status: string } }>()
type Entry = { id: string; key: string; kind: string; title: string; content: string; audience: string;
  applicability: Record<string, string>; version: number; status: string; effective: boolean;
  sources_current: boolean; review_at: number | null; valid_until: number | null;
  source_refs: { kind: string; quote: string; title?: string }[] }
type Candidate = { id: string; version: number; status: string; expired: boolean; can_approve: boolean;
  expected_item_version: number; proposal: { title: string; content: string; kind: string; audience: string };
  source_refs: { quote: string; title?: string }[]; decision_comment: string }
type Revision = { id: string; version: number; operation: string; reason: string; payload: Entry }
type Usage = { id: string; purpose: string; selected: { id: string; version: number; source?: string }[]; created_at: number }
const items = ref<Entry[]>([]), candidates = ref<Candidate[]>([]), permissions = ref<string[]>([])
const revisions = ref<Revision[]>([]), usage = ref<Usage[]>([]), historyTitle = ref('')
const busy = ref(false), error = ref(''), notice = ref(''), editing = ref<Entry | null>(null)
const comments = ref<Record<string, string>>({}), revokeTarget = ref<Entry | null>(null), reason = ref('')
const form = ref({ title: '', content: '', kind: 'constraint', audience: 'project', product: '', productVersion: '', stage: '', valid_until: '', review_at: '' })
const closed = computed(() => ['completed', 'archived', 'cancelled'].includes(props.project.lifecycle_status))
const canPropose = computed(() => permissions.value.includes('memory.propose') && !closed.value)
const canRevoke = computed(() => permissions.value.includes('memory.revoke') && !closed.value)
const labels: Record<string, string> = { constraint: '实施约束', decision: '项目决策', fact: '确认事项', method: '实施方法' }
const statusLabels: Record<string, string> = { draft: '仅我可见的草稿', pending: '待确认', accepted: '已通过', rejected: '已拒绝', active: '有效', revoked: '已撤销' }
const date = (value: number | null) => value ? new Date(value * 1000).toLocaleString('zh-CN') : '未设置'
const timestamp = (value: string) => value ? new Date(value).getTime() / 1000 : null
const inputDate = (value: number | null) => value ? new Date(value * 1000 - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 16) : ''
const write = (method: string, body: unknown) => ({ method, headers: { ...writeHeaders(), 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify(body) })
async function load() {
  const id = props.project.id
  const [data, proposals, receipts] = await Promise.all([
    api<{ items: Entry[]; permissions: string[] }>(`/api/projects/${id}/memory-items`),
    api<Candidate[]>(`/api/projects/${id}/memory-candidates`),
    api<Usage[]>(`/api/projects/${id}/memory-usage`),
  ])
  if (id !== props.project.id) return
  items.value = data.items; permissions.value = data.permissions; candidates.value = proposals; usage.value = receipts
}
async function act(fn: () => Promise<unknown>) {
  if (busy.value) return
  busy.value = true; error.value = ''; notice.value = ''
  try { await fn(); await load() } catch (e) { error.value = e instanceof Error ? e.message : '操作失败' }
  finally { busy.value = false }
}
function reset() {
  editing.value = null
  form.value = { title: '', content: '', kind: 'constraint', audience: 'project', product: '', productVersion: '', stage: '', valid_until: '', review_at: '' }
}
function edit(item: Entry) {
  editing.value = item
  form.value = { title: item.title, content: item.content, kind: item.kind, audience: item.audience,
    product: item.applicability.product || '', productVersion: item.applicability.product_version || '', stage: item.applicability.stage || '',
    valid_until: inputDate(item.valid_until), review_at: inputDate(item.review_at) }
}
async function propose() {
  await act(async () => {
    const item = editing.value
    const body = { key: item?.key || 'knowledge.' + crypto.randomUUID(), title: form.value.title, content: form.value.content,
      kind: form.value.kind, audience: form.value.audience, valid_until: timestamp(form.value.valid_until), review_at: timestamp(form.value.review_at),
      applicability: { product: form.value.product, product_version: form.value.productVersion, stage: form.value.stage },
      ...(item ? { expected_version: item.version } : {}) }
    await api(`/api/projects/${props.project.id}/${item ? `memory-items/${item.id}` : 'memory-candidates'}`, write(item ? 'PATCH' : 'POST', body))
    reset(); notice.value = '已提交待确认内容。通过确认后才用于项目问答和后续计划。'
  })
}
function decide(candidate: Candidate, approve: boolean) {
  void act(async () => {
    await api(`/api/projects/${props.project.id}/memory-candidates/${candidate.id}/${approve ? 'approve' : 'reject'}`,
      write('POST', { expected_version: candidate.version, expected_item_version: candidate.expected_item_version, comment: comments.value[candidate.id] || '' }))
    notice.value = approve ? '知识已确认并生效。正在编制的计划需要核对知识变更。' : '候选已拒绝。'
  })
}
function shareDraft(candidate: Candidate) {
  void act(async () => {
    await api(`/api/projects/${props.project.id}/memory-drafts/${candidate.id}/submit`, write('POST', { expected_version: candidate.version }))
    notice.value = '草稿已按项目范围提交分享，等待独立确认。'
  })
}
function revoke() {
  void act(async () => {
    const item = revokeTarget.value!
    await api(`/api/projects/${props.project.id}/memory-items/${item.id}/revoke`, write('POST', { expected_version: item.version, reason: reason.value }))
    revokeTarget.value = null; reason.value = ''; notice.value = '已撤销，后续问答和计划不再使用此条知识。'
  })
}
function history(item: Entry) {
  void act(async () => {
    revisions.value = await api<Revision[]>(`/api/projects/${props.project.id}/memory-items/${item.id}/revisions`)
    historyTitle.value = item.title
  })
}
watch(() => props.project.id, () => {
  items.value = []; candidates.value = []; usage.value = []; permissions.value = []; revisions.value = []; historyTitle.value = ''; reset()
  void act(load)
}, { immediate: true })
</script>

<template>
  <section class="panel project-memory" aria-labelledby="project-memory-title">
    <header><h2 id="project-memory-title">项目知识</h2><button type="button" class="secondary" :disabled="busy" @click="act(load)">刷新</button></header>
    <p>已确认的项目约束、决策和实施方法可供团队问答与计划编制使用。个人聊天记忆不会自动分享。</p>
    <p v-if="error" class="alert alert-danger" role="alert">{{ error }}</p>
    <p v-if="notice" class="alert alert-success" role="status">{{ notice }}</p>
    <p v-if="closed" class="muted">项目已结束，知识以只读方式保留。</p>
    <p v-if="!items.length" class="muted">还没有已确认的项目知识。</p>
    <article v-for="item in items" :key="item.id" class="memory-card">
      <h3>{{ item.title }} <small>版本 {{ item.version }} · {{ labels[item.kind] }}</small></h3>
      <p class="memory-state">{{ item.status === 'revoked' ? '已撤销' : item.effective ? '当前有效' : !item.sources_current ? '来源已变化，等待重新核实' : '已到期或等待复核' }} · {{ item.audience === 'project' ? '项目授权成员可见，可用于计划' : '仅提交方公司可见，不用于共享计划' }}</p>
      <p class="memory-content">{{ item.content }}</p>
      <p v-if="Object.values(item.applicability).some(Boolean)" class="muted">适用条件：{{ Object.values(item.applicability).filter(Boolean).join(' · ') }}</p>
      <details><summary>来源与有效期</summary><blockquote v-for="(source, index) in item.source_refs" :key="index">{{ source.title || '授权人员提交并确认的内容' }}<br>{{ source.quote }}</blockquote><p>有效截止：{{ date(item.valid_until) }}<br>下次复核：{{ date(item.review_at) }}</p></details>
      <div class="memory-actions"><button type="button" class="secondary" :disabled="busy" @click="history(item)">版本记录</button><button v-if="canPropose" type="button" class="secondary" :disabled="busy" @click="edit(item)">提出修订</button><button v-if="canRevoke && item.status === 'active'" type="button" class="secondary" :disabled="busy" @click="revokeTarget = item; reason = ''">撤销</button></div>
    </article>
    <form v-if="revokeTarget" class="memory-card" @submit.prevent="revoke">
      <h3>撤销 {{ revokeTarget.title }}</h3><label>撤销原因<textarea v-model="reason" required maxlength="2000" :disabled="busy" /></label>
      <button class="primary" :disabled="busy || !reason.trim()">确认撤销</button><button type="button" class="secondary" :disabled="busy" @click="revokeTarget = null">取消</button>
    </form>
    <section v-if="candidates.length" aria-label="知识候选"><h3>待确认与处理记录</h3>
      <article v-for="candidate in candidates" :key="candidate.id" class="memory-card">
        <h4>{{ candidate.proposal.title }} · {{ candidate.expired && candidate.status === 'pending' ? '已过期' : statusLabels[candidate.status] }}</h4>
        <p class="memory-content">{{ candidate.proposal.content }}</p>
        <p>{{ candidate.proposal.audience === 'project' ? '发布给项目授权成员' : '仅提交方公司可见' }}<span v-if="candidate.expected_item_version"> · 修订版本 {{ candidate.expected_item_version }}</span></p>
        <div v-if="candidate.status === 'draft' && !candidate.expired && !closed"><p>当前仅你可见，尚未分享，也不参与项目检索或计划编制。</p><button type="button" class="primary" :disabled="busy" @click="shareDraft(candidate)">提交摘录给项目成员确认</button><button type="button" class="secondary" :disabled="busy" @click="decide(candidate, false)">拒绝草稿</button></div>
        <details><summary>核对来源</summary><blockquote v-for="(source, index) in candidate.source_refs" :key="index">{{ source.title }} {{ source.quote }}</blockquote></details>
        <template v-if="candidate.status === 'pending' && !candidate.expired && !closed">
          <label>处理说明<textarea v-model="comments[candidate.id]" maxlength="2000" :disabled="busy" /></label>
          <button v-if="candidate.can_approve" type="button" class="primary" :disabled="busy" @click="decide(candidate, true)">确认发布</button>
          <p v-else class="muted">公司项目需由另一位有确认权限的成员审阅。</p>
          <button type="button" class="secondary" :disabled="busy" @click="decide(candidate, false)">拒绝候选</button>
        </template><p v-if="candidate.decision_comment">处理说明：{{ candidate.decision_comment }}</p>
      </article>
    </section>
    <form v-if="canPropose" class="memory-form" @submit.prevent="propose">
      <h3>{{ editing ? '提出知识修订' : '提交项目知识' }}</h3>
      <label>主题<input v-model="form.title" required maxlength="160" :disabled="busy" /></label>
      <div class="memory-fields"><label>类别<select v-model="form.kind" :disabled="busy"><option v-for="(label, key) in labels" :key="key" :value="key">{{ label }}</option></select></label>
      <label>可见范围<select v-model="form.audience" :disabled="busy || !!editing"><option value="project">项目授权成员</option><option value="company">仅本公司成员</option></select></label></div>
      <label>内容<textarea v-model="form.content" required rows="5" maxlength="12000" :disabled="busy" /></label>
      <div class="memory-fields"><label>适用产品<input v-model="form.product" maxlength="200" :disabled="busy" /></label><label>产品版本<input v-model="form.productVersion" maxlength="200" :disabled="busy" /></label><label>适用阶段<input v-model="form.stage" maxlength="200" :disabled="busy" /></label></div>
      <div class="memory-fields"><label>有效截止<input v-model="form.valid_until" type="datetime-local" :disabled="busy" /></label><label>复核时间<input v-model="form.review_at" type="datetime-local" :disabled="busy" /></label></div>
      <p class="muted">提交表示你愿意按所选范围分享这些内容。确认事项表示授权人员的确认，不等于系统已核实所有业务事实。</p>
      <button class="primary" :disabled="busy">提交待确认</button><button v-if="editing" type="button" class="secondary" :disabled="busy" @click="reset">取消修订</button>
    </form>
    <section v-if="historyTitle" class="memory-card" aria-label="版本历史"><h3>{{ historyTitle }}的版本记录</h3><article v-for="entry in revisions" :key="entry.id"><h4>版本 {{ entry.version }} · {{ entry.operation === 'revoke' ? '撤销' : '确认发布' }}</h4><p class="memory-content">{{ entry.payload.content }}</p><p>{{ entry.reason }}</p></article><button type="button" class="secondary" @click="historyTitle = ''">收起</button></section>
    <details><summary>我最近使用的项目知识</summary><p v-if="!usage.length">暂无使用记录。</p><article v-for="entry in usage" :key="entry.id"><p>{{ date(entry.created_at) }} · {{ entry.purpose === 'planning' ? '计划编制' : '项目问答' }} · {{ entry.selected.length }} 条</p><ul><li v-for="selected in entry.selected" :key="selected.id">{{ items.find(i => i.id === selected.id)?.title || '历史知识' }} · 版本 {{ selected.version }}</li></ul></article></details>
  </section>
</template>

<style scoped>
.project-memory{display:grid;gap:16px}.project-memory>header{display:flex;align-items:center;justify-content:space-between}.project-memory h2,.project-memory h3,.project-memory h4{margin:0 0 10px}.memory-card,.memory-form{border:1px solid var(--line,#dce3d6);border-radius:10px;padding:18px}.memory-card small,.memory-state{font-size:12px;color:var(--muted,#5d6d62)}.memory-content,.project-memory blockquote{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.8}.project-memory blockquote{margin:10px 0;padding-left:12px;border-left:3px solid #dce3d6}.memory-form label,.memory-card label{display:grid;gap:6px;margin:12px 0}.memory-fields{display:flex;gap:16px;flex-wrap:wrap}.memory-fields label{flex:1;min-width:160px}.project-memory input,.project-memory textarea,.project-memory select{width:100%;box-sizing:border-box}.memory-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.project-memory button{margin-right:8px}.project-memory summary{cursor:pointer}.project-memory article+article{margin-top:12px}
</style>
