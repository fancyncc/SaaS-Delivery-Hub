<script setup lang="ts">
import { computed, ref, toRef } from 'vue'
import { useExecutionTimeline, type ExecutionEvent } from './useExecutionTimeline'
const props = withDefaults(defineProps<{ executionId: string; planning?: boolean; heading?: string }>(), { planning: false, heading: '执行过程' })
const emit = defineEmits<{ inspect: [event: ExecutionEvent] }>()
const t = useExecutionTimeline(toRef(props, 'executionId'), props.planning)
const onlyProblems = ref(false)
const problem = (state: string) => ['failed', 'blocked', 'interrupted', 'waiting_information'].includes(state)
const visible = computed(() => t.steps.value.filter(s => !onlyProblems.value || problem(s.latest.status)))
const labels: Record<string, string> = { pending: '排队中', running: '执行中', validating: '校验中', completed: '已完成',
  failed: '失败', interrupted: '已中断', cancelled: '已取消', blocked: '已阻塞', preparing_materials: '等待补充或审阅',
  waiting_information: '等待补充', waiting_approval: '等待确认', succeeded: '已交付' }
const stamp = (value: string) => new Date(value.endsWith('Z') || /[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`).toLocaleString()
const completed = computed(()=>t.steps.value.filter(s=>s.latest.kind==='step'&&s.latest.status==='completed').length)
const active = computed(() => t.steps.value.filter(s => s.latest.kind==='step'&&['running', 'validating'].includes(s.latest.status)).length)
</script>
<template>
  <section class="execution-timeline" :aria-label="heading">
    <div class="et-heading"><h3>{{ heading }}</h3><div><button class="secondary" :disabled="t.loading.value" @click="t.refresh">刷新记录</button> <button class="secondary" :disabled="!t.events.value.length || t.stale.value" @click="t.download">导出执行记录</button></div></div>
    <p v-if="t.stale.value || t.error.value" role="status" class="et-warning">{{ t.error.value || '连接中断，正在恢复进度；最近记录已保留' }}</p>
    <p v-if="t.legacy.value" class="muted">该历史运行未采集逐步事件，可在原有分析与技术追踪中查看已有记录。</p>
    <p v-else-if="t.loading.value" role="status">正在读取执行记录…</p>
    <p v-else-if="!t.steps.value.length" class="muted">尚无步骤记录。</p>
    <template v-else>
      <p role="status">{{ active ? `正在执行 ${active} 个步骤` : labels[t.state.value] || '已保存执行记录' }} · 已完成 {{completed}} 个步骤 · 已记录 {{ t.steps.value.length }} 项过程</p>
      <label class="et-filter"><input v-model="onlyProblems" type="checkbox">只看需要关注的步骤</label>
      <p v-if="!visible.length" class="muted">暂无需要关注的步骤。</p>
      <ol class="et-list">
        <li v-for="item in visible" :key="item.first.id" :class="{ 'et-problem': problem(item.latest.status), 'et-running': ['running','validating'].includes(item.latest.status) }">
          <div class="et-heading"><strong>{{ item.first.title }}</strong><span class="et-state">{{ item.latest.kind==='step'?(labels[item.latest.status] || item.latest.status):'已记录' }}</span></div>
          <p v-if="item.latest.detail.summary">{{ item.latest.detail.summary }}</p>
          <p v-if="item.latest.detail.next_step" class="et-warning">下一步：{{ item.latest.detail.next_step }}</p>
          <p class="et-meta">{{ stamp(item.first.created_at) }}<template v-if="item.latest.attempt"> · 第 {{ item.latest.attempt }} 次</template><template v-if="item.latest.detail.mode==='demo'"> · 离线演示</template><template v-if="item.latest.detail.duration_ms!=null"> · {{ (item.latest.detail.duration_ms / 1000).toFixed(2) }} 秒</template></p>
          <p v-if="item.latest.detail.retryable" class="et-warning">本次结果未完成核验。请检查依赖、资料或服务后，通过当前页面可用的操作重试。</p>
          <button v-if="planning && item.latest.detail.view" class="text-button" @click="emit('inspect',item.latest)">查看相关结果</button>
          <details :open="item.latest.kind==='step'&&['running','validating'].includes(item.latest.status)"><summary>步骤记录</summary><ol class="et-history"><li v-for="event in item.history" :key="event.id">{{ stamp(event.created_at) }} · {{ event.detail.summary || labels[event.status] || event.status }}<span v-if="event.detail.error_code"> · {{ event.detail.error_code }}</span></li></ol></details>
        </li>
      </ol>
    </template>
  </section>
</template>
<style scoped>
.execution-timeline{min-width:0}.et-heading{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}.et-heading h3{margin:0}.et-list{list-style:none;padding:0;display:grid;gap:12px;max-height:640px;overflow:auto;overscroll-behavior:contain}.et-list>li{border:1px solid #dbe5df;border-left:3px solid #4d8165;border-radius:10px;padding:14px;background:#fff;overflow-wrap:anywhere}.et-list>li.et-problem{border-left-color:#bd7633;background:#fffaf3}.et-list>li.et-running{border-left-color:#3878b3;background:#f6faff}.et-state{font-size:12px;font-weight:600;background:#edf2ef;padding:4px 9px;border-radius:12px}.et-meta,.et-history{font-size:12px;color:#64746b}.et-warning{color:#8b581f}.et-list p{margin:8px 0}.et-filter{display:flex;align-items:center;gap:8px;font-size:13px}.et-filter input{width:auto}.et-list summary{cursor:pointer;font-size:12px;color:#53675b}.et-history{padding-left:20px}.et-list details{margin-top:8px}@media(max-width:600px){.et-heading{align-items:flex-start}.et-list{max-height:560px}.et-list>li{padding:11px}}
</style>
