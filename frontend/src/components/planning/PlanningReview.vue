<script setup lang="ts">
import { ref, watch } from 'vue'
import { usePlanning } from './usePlanning'
import PlanningGuard from './PlanningGuard.vue'
import { displayDate, roleNames, verdictNames } from './types'
const w=usePlanning()
const rejecting=ref(false)
watch(()=>w.run?.approval?.id,()=>{rejecting.value=false})
</script>
<template>
  <div class="pw-stack">
    <PlanningGuard v-if="w.run" :run="w.run"/>
    <details v-if="w.run?.model_review" class="pw-card"><summary>查看模型原始复核意见</summary><p>{{verdictNames[w.run.model_review.verdict]}}：{{w.run.model_review.reason}}</p><p class="pw-muted">实际流程采用原始意见与程序规则合并后的有效结论。</p></details>
    <section class="pw-card"><h3>当前方案的独立复核</h3><template v-if="w.run?.review"><p>{{w.run.review.verdict==='pass'?'当前计划复核通过':'计划需要处理'}}：{{w.run.review.reason}}</p><p class="pw-muted">复核对象：当前已保存方案 v{{w.run.revision}}。未保存的修改不属于此复核结论。</p><article v-for="(issue,i) in w.run.review.issues" :key="i" class="pw-item"><strong>{{roleNames[issue.target]}}：{{issue.detail}}</strong><p v-if="issue.requirement_ids.length" class="pw-muted">关联需求：{{issue.requirement_ids.join('、')}}</p><div class="pw-actions"><button class="secondary" @click="issue.target==='planner'?w.navigate('plan',w.draft?.tasks.find(t=>t.requirement_ids.some(id=>issue.requirement_ids.includes(id)))?.id||''):w.navigateAnalysis(issue.target)">{{issue.target==='planner'?'定位相关计划':'查看对应专业分析'}}</button></div></article><p class="pw-muted">代码同时校验需求覆盖、证据、任务依赖和有效成员；模型通过不能覆盖规则问题。</p></template><p v-else>当前方案尚无有效复核结论；修改或补充资料后需重新复核。</p><p v-if="w.dirty" class="alert">当前有未保存修改，需保存并重新复核。</p><div class="pw-actions"><button class="secondary" @click="w.navigate('plan')">审阅实施计划</button><button v-if="w.allowed('submit')" class="primary" :disabled="w.busy||w.dirty" @click="w.submit">提交计划确认</button></div></section>
    <section v-if="w.run?.status==='waiting_approval'" class="pw-card">
      <h3>确认实施计划</h3>
      <p>确认对象为当前方案 v{{w.run.revision}} 及其绑定材料。确认只认可计划，不表示已完成实际实施。</p>
      <template v-if="w.allowed('confirm')||w.allowed('reject')">
        <div v-if="!rejecting" class="pw-actions">
          <button v-if="w.allowed('confirm')" class="primary" :disabled="w.busy||w.dirty" @click="w.decide('approved')">确认并交付计划</button>
          <button v-if="w.allowed('reject')" class="secondary" :disabled="w.busy||w.dirty" @click="rejecting=true">不通过，提出修改意见</button>
        </div>
        <form v-else @submit.prevent="w.decide('rejected')">
          <label class="pw-field">计划问题与修改建议<textarea v-model="w.comment" rows="5" maxlength="4000" required :disabled="w.busy" placeholder="请描述计划存在的问题和修改建议，例如需要调整的任务、责任人、排期或验收标准。"/></label>
          <p class="pw-muted">实施计划 Agent 将理解你的意图，基于当前方案修订；涉及专业事实时重新分析对应领域。修订后需重新质量复核并提交人工确认。</p>
          <div class="pw-actions"><button class="primary" :disabled="w.busy||w.dirty||!w.comment.trim()">{{w.busy?'正在提交修改建议…':'提交建议并修订计划'}}</button><button type="button" class="secondary" :disabled="w.busy" @click="rejecting=false">返回确认</button></div>
        </form>
      </template>
      <p v-else>等待有确认权限的其他成员审阅；公司项目发起人不能确认自己的计划。</p>
    </section>
    <section v-if="w.run?.revision_request" class="pw-card">
      <h3>本轮人工修改建议</h3><p style="white-space:pre-wrap">{{w.run.revision_request.content}}</p>
      <template v-if="w.run.revision_request.interpretation"><h4>实施计划 Agent 的理解</h4><p>{{w.run.revision_request.interpretation.summary}}</p><ul><li v-for="(change,i) in w.run.revision_request.interpretation.changes" :key="i">{{change}}</li></ul><p class="pw-muted">{{w.run.revision_request.interpretation.roles.length?'需重新分析：'+w.run.revision_request.interpretation.roles.map(role=>roleNames[role]).join('、'):'保留已有专业分析，由实施计划 Agent 修订方案。'}}</p></template>
      <p v-else class="pw-muted">实施计划 Agent 将先理解修改意图；已有方案与专业分析保留。</p>
    </section>
    <section class="pw-card"><h3>Reflection 与修订记录</h3><p class="pw-muted">按实际复核快照排列，历史问题不会仅因后续文本变化就自动标记为已解决。</p><p v-if="!w.workspace?.reviews.length">尚无独立复核记录。</p><article v-for="(round,i) in w.workspace?.reviews" :key="round.id" class="pw-item"><div class="pw-row"><strong>第 {{i+1}} 次复核 · {{round.revision?`方案 v${round.revision}`:'对应历史方案'}} · {{verdictNames[round.result.verdict]}}</strong><time class="pw-muted">{{displayDate(round.created_at)}}</time></div><p>{{round.result.reason}}</p><ul><li v-for="(issue,j) in round.result.issues" :key="j">返回{{roleNames[issue.target]}}：{{issue.detail}}</li></ul></article></section>
    <section v-if="w.workspace?.confirmations.length" class="pw-card"><h3>人工确认记录</h3><article v-for="item in w.workspace.confirmations" :key="item.id" class="pw-item"><strong>{{item.actor_name}} · {{item.decision==='approved'?'已确认':'已退回'}} · 方案 v{{item.revision}}</strong><p>{{item.comment||'未附加意见'}}</p><time class="pw-muted">{{displayDate(item.created_at)}}</time></article></section>
  </div>
</template>
