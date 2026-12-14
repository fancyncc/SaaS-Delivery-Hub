<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { usePlanning } from './usePlanning'
import PlanningGuard from './PlanningGuard.vue'
import PlanningEvidence from './PlanningEvidence.vue'
import { roleNames, roleStates, basisNames } from './types'
const w=usePlanning(),route=useRoute()
const selected=computed(()=>['business','product','data','resources'].includes(String(route.query.role))?String(route.query.role):'business')
const current=computed(()=>w.run?.roles.find(r=>r.id===selected.value))
</script>
<template>
  <div class="pw-stack">
    <PlanningGuard v-if="w.run" :run="w.run"/>
    <PlanningEvidence/>
    <form v-if="w.questions.length" class="pw-card pw-supplements" aria-label="项目资料补充" @submit.prevent="w.answer"><h3>资料补充说明</h3><p>提交只保存资料，全部补齐后点击“继续执行 Agent”。已完成的有效分析会保留。</p><p>仍待补充 {{w.run?.questions.length}} 项 / 本轮 {{w.questions.length}} 项</p>
      <div v-for="q in w.questions" :key="q.id" class="pw-field"><div class="pw-row"><label :for="`supplement-${q.id}`">{{roleNames[q.role]}}：{{q.text}}</label><span class="pw-tag">{{w.run?.questions.some(item=>item.id===q.id)?'待补充':'已提交'}}</span></div><small class="pw-muted">影响说明：{{q.impact}}</small><textarea :id="`supplement-${q.id}`" v-model="w.answers[q.id]" :aria-label="q.text" rows="3" maxlength="4000" :disabled="w.busy||!w.allowed('answer')"/><label v-if="w.allowed('answer')" class="pw-field">从文本资料填入说明<input type="file" accept=".txt,.md,.csv,.json" :aria-label="`${q.text}的补充资料`" :disabled="w.busy" @change="w.importSupplement($event,q.id)"><small class="pw-muted">UTF-8 TXT、MD、CSV、JSON，最大 16 KB，正文不超过 4000 字；填入后仍需提交。</small></label></div>
      <div class="pw-actions"><button v-if="w.allowed('answer')" class="secondary" :disabled="w.busy||w.dirty">提交补充信息</button><button v-if="w.allowed('continue')" type="button" class="primary" :disabled="w.busy||w.supplementsDirty||w.dirty" @click="w.continueAgent">继续执行 Agent</button></div><p v-if="w.run?.awaiting_resume&&w.supplementsDirty" class="pw-muted">有未提交的说明，请先提交修改。</p><p v-if="w.run?.awaiting_resume&&!w.allowed('continue')" class="pw-muted">请有计划编制权限的项目成员继续执行。</p>
    </form>
    <section v-if="w.workspace?.saved_answers.length&&!w.questions.length" class="pw-card"><h3>已提交的补充信息（{{w.workspace.saved_answers.length}} 项）</h3><article v-for="item in w.workspace.saved_answers" :key="item.id" class="pw-item"><strong>{{item.question}}</strong><p class="pw-prose">{{item.text}}</p></article></section>
    <section class="pw-card"><h3>本轮需求与参考资料</h3><div class="pw-actions"><button v-for="item in w.workspace?.evidence.filter(e=>['input','document','answer'].includes(e.kind))" :key="item.id" class="secondary" @click="w.inspectEvidence(item.id)">{{item.title}}<template v-if="item.version"> · v{{item.version}}</template></button></div><ul class="pw-requirements"><li v-for="item in w.workspace?.requirements" :key="item.id"><strong>{{item.id}}</strong> {{item.text}}</li></ul><p v-if="!w.workspace" class="pw-muted">本轮材料正在读取，请稍候或重试。</p></section>
    <section class="pw-card"><h3>专业分析结果</h3><nav class="pw-tabs" aria-label="专业分析分类"><button v-for="id in ['business','product','data','resources']" :key="id" type="button" :class="{selected:selected===id}" :aria-pressed="selected===id" @click="w.navigateAnalysis(id)">{{roleNames[id]}}</button></nav><template v-if="current"><p><span class="pw-tag">{{roleStates[current.status]}}</span> {{current.reason}}</p><template v-if="current.analysis"><p class="pw-prose">{{current.analysis.summary}}</p><article v-for="(finding,i) in current.analysis.findings" :key="i" class="pw-item"><span class="pw-tag">{{basisNames[finding.basis]}}</span><p>{{finding.text}}</p><div class="pw-actions"><button v-for="id in finding.evidence_ids" :key="id" class="text-button" @click="w.inspectEvidence(id)">{{w.evidenceLabel(id)}}</button></div></article><h4>分析建议</h4><ul><li v-for="item in current.analysis.recommendations" :key="item">{{item}}</li></ul></template><p v-else class="pw-muted">{{current.status==='skipped'?'本轮未选用此专业角色。':current.status==='waiting_resume'?'补充资料已保存，继续执行后重新分析。':'尚未形成当前有效的分析结论。'}}</p></template></section>
  </div>
</template>
