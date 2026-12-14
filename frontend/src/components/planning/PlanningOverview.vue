<script setup lang="ts">
import { computed } from 'vue'
import ExecutionTimeline from '../ExecutionTimeline.vue'
import PlanningGuard from './PlanningGuard.vue'
import type { ExecutionEvent } from '../useExecutionTimeline'
import type { Pane } from './types'
import { usePlanning } from './usePlanning'
import { displayDate, roleStates } from './types'
const w=usePlanning()
function inspect(event:ExecutionEvent){
  if(event.detail.snapshot_id&&['business','product','data','resources'].includes(event.role))void w.inspectEvidence(event.detail.snapshot_id)
  else void w.navigate((event.detail.view||'overview') as Pane)
}
const recent=computed(()=>w.workspace?.events.slice(-12).reverse()||[])
</script>
<template>
  <div class="pw-stack">
    <PlanningGuard v-if="w.run" :run="w.run"/>
    <section v-if="w.run" class="pw-card"><ExecutionTimeline :execution-id="w.run.id" planning @inspect="inspect"/></section>
    <section class="pw-card"><h3>七 Agent 协作</h3><p v-if="w.run?.routing" class="pw-muted">分派说明：{{w.run.routing.reason}}</p><div class="pw-roles"><article v-for="role in w.run?.roles" :key="role.id" class="planning-role"><div class="pw-row"><strong>{{role.name}} Agent</strong><span class="pw-tag">{{roleStates[role.status]||role.status}}</span></div><p class="pw-muted">{{role.calls}} 次已记录调用 <template v-if="role.duration_ms!=null"> · {{(role.duration_ms/1000).toFixed(2)}} 秒</template> · {{role.reason||'结果与依据可在对应页面查看'}}</p><button v-if="['business','product','data','resources'].includes(role.id)" class="text-button" @click="w.navigateAnalysis(role.id)">查看专业分析</button><button v-else-if="role.id==='planner'" class="text-button" @click="w.navigate('plan')">查看实施计划</button><button v-else-if="role.id==='reviewer'" class="text-button" @click="w.navigate('review')">查看独立复核</button></article></div></section>
    <details class="pw-card"><summary>业务阶段摘要</summary><h3>最近进展</h3><p class="pw-muted">展示分派、操作和结果摘要，不展示模型内部思维过程。</p><p v-if="!recent.length">已建立本轮记录，正在等待首个节点结果。</p><ol class="pw-timeline"><li v-for="event in recent" :key="event.id"><div class="pw-row"><strong>{{event.title}}</strong><time class="pw-muted">{{displayDate(event.created_at)}}</time></div><p>{{event.detail}}</p><button class="text-button" @click="w.navigate(event.view)">查看相关内容</button></li></ol></details>
    <section v-if="w.run&&['blocked','failed','cancelled'].includes(w.run.status)" class="pw-card"><h3>处理建议</h3><p>{{w.run.blocking_reason||'本轮已停止，已保存内容仍可查阅。'}}</p><p class="pw-muted">达到上限后可继续保存授权材料；恢复和新版本沿用问题历史，并受项目及空间累计额度约束。</p><div class="pw-actions"><button v-if="w.allowed('retry')" class="secondary" :disabled="w.busy||w.dirty" @click="w.retry">恢复计划编制</button><button v-if="w.allowed('edit')" class="secondary" @click="w.navigate('plan')">检查并修改计划</button></div></section>
  </div>
</template>
