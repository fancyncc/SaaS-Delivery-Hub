<script setup lang="ts">
import { computed, nextTick, watch } from 'vue'
import { usePlanning } from './usePlanning'
const w=usePlanning()
const editing=computed(()=>w.editingPlan&&w.allowed('edit'))
const lists=[['exclusions','范围边界'],['assumptions','假设与待核实事项'],['risks','风险']] as const
function addTask(){
  if(!w.draft||w.draft.tasks.length>=24)return
  let n=1;while(w.draft.tasks.some(t=>t.id===`T${n}`))n++
  const id=`T${n}`
  w.draft.tasks.push({id,title:'',description:'',owner_role:'',assignee_id:null,depends_on:[],requirement_ids:[],effort_days:1,duration_days:1,estimate_basis:'',deliverable:'',acceptance:['']})
  w.dirty=true;w.focusTask=id
}
function removeTask(id:string){
  if(!w.draft||w.draft.tasks.length<=1||!window.confirm('移除此任务并清理其他任务和里程碑对它的引用？'))return
  w.draft.tasks=w.draft.tasks.filter(t=>t.id!==id)
  for(const t of w.draft.tasks)t.depends_on=t.depends_on.filter(dep=>dep!==id)
  for(const m of w.draft.milestones)m.task_ids=m.task_ids.filter(task=>task!==id)
  w.dirty=true
}
async function save(){
  if(!w.draft)return
  if(w.draft.tasks.some(t=>!t.requirement_ids.length)||w.draft.milestones.some(m=>!m.task_ids.length)){w.error='每个任务至少关联一项需求，每个里程碑至少关联一个任务。';return}
  for(const [key] of lists)w.draft[key]=w.draft[key].map(v=>v.trim()).filter(Boolean)
  for(const t of w.draft.tasks)t.acceptance=t.acceptance.map(v=>v.trim()).filter(Boolean)
  await w.save()
}
watch(()=>w.focusTask,async id=>{await nextTick();if(id)document.getElementById(`planning-task-${id}`)?.scrollIntoView({block:'nearest'})},{immediate:true})
</script>
<template>
  <div class="pw-stack">
    <section v-if="!w.draft" class="pw-card"><h3>实施计划尚未形成</h3><p>专业分析和必要资料补齐后，实施计划 Agent 会编制方案。</p><button class="secondary" @click="w.navigate('overview')">查看当前进度</button></section>
    <template v-else>
      <form class="pw-card" aria-label="实施计划方案" @submit.prevent="save" @input="editing&&(w.dirty=true)" @change="editing&&(w.dirty=true)">
        <div class="pw-row"><h3>{{w.run?.status==='succeeded'?'已确认实施计划':'实施计划草案'}}</h3><span class="pw-tag">方案 v{{w.run?.revision}} · {{w.dirty?'有未保存修改':editing?'编辑模式':'阅读模式'}}</span></div><p class="pw-muted">以下任务均为安排给项目人员的待实施工作，不表示已经完成。</p>
        <div class="pw-actions"><button v-if="w.allowed('edit')&&!editing" type="button" class="secondary" @click="w.editingPlan=true">编辑实施计划</button><button v-if="editing" type="button" class="secondary" @click="w.resetDraft">放弃未保存修改</button><button v-if="editing" class="primary" :disabled="w.busy||!w.dirty">保存修改并重新复核</button><button v-if="w.allowed('submit')" type="button" class="primary" :disabled="w.busy||w.dirty" @click="w.submit">提交计划确认</button><button type="button" class="secondary" @click="w.navigate('review')">查看复核与确认</button></div>
        <p v-if="w.dirty" class="alert">请先保存修改并重新复核，当前未保存的草稿不能提交确认。</p>
        <fieldset :disabled="w.busy" class="pw-fieldset">
          <template v-if="editing"><label class="pw-field">计划名称<input v-model="w.draft.title" required minlength="3" maxlength="160"></label><label class="pw-field">项目目标<textarea v-model="w.draft.goal" required minlength="10" maxlength="10000" rows="3"/></label><label class="pw-field">实施范围<textarea v-model="w.draft.scope" required minlength="10" maxlength="10000" rows="3"/></label></template>
          <template v-else><h4>{{w.draft.title}}</h4><h4>项目目标</h4><p class="pw-prose">{{w.draft.goal}}</p><h4>实施范围</h4><p class="pw-prose">{{w.draft.scope}}</p></template>
          <h4>任务安排与依赖</h4>
          <div v-if="!editing" class="pw-table-wrap"><table><thead><tr><th>任务</th><th>责任角色</th><th>前置任务</th><th>工作量 / 工期</th></tr></thead><tbody><tr v-for="task in w.draft.tasks" :key="task.id"><td><button type="button" class="text-button" @click="w.navigate('plan',task.id)">{{task.id}} · {{task.title}}</button></td><td>{{task.owner_role}}</td><td>{{task.depends_on.join('、')||'无'}}</td><td>{{task.effort_days}} 人日 / {{task.duration_days}} 个工作日</td></tr></tbody></table></div>
          <details v-for="task in w.draft.tasks" :id="`planning-task-${task.id}`" :key="task.id" class="pw-task" :open="w.focusTask===task.id"><summary>{{task.id}} · {{task.title||'新任务'}}<small>{{task.owner_role||'待填写责任角色'}} · {{task.effort_days}} 人日 · {{task.duration_days}} 个工作日</small></summary>
            <template v-if="editing"><label class="pw-field">任务名称<input v-model="task.title" required minlength="3" maxlength="160"></label><label class="pw-field">具体方法<textarea v-model="task.description" required minlength="10" maxlength="2000" rows="3"/></label><div class="pw-grid"><label class="pw-field">责任角色<input v-model="task.owner_role" required minlength="2" maxlength="100"></label><label class="pw-field">指定项目成员<select v-model="task.assignee_id"><option :value="null">待项目确认</option><option v-for="member in w.workspace?.members" :key="member.id" :value="member.id">{{member.name}}</option></select></label></div>
              <fieldset class="pw-choices"><legend>关联需求（至少一项）</legend><label v-for="r in w.workspace?.requirements" :key="r.id"><input v-model="task.requirement_ids" type="checkbox" :value="r.id">{{r.id}} · {{r.text}}</label></fieldset><fieldset class="pw-choices"><legend>前置任务</legend><label v-for="t in w.draft.tasks.filter(t=>t.id!==task.id)" :key="t.id"><input v-model="task.depends_on" type="checkbox" :value="t.id">{{t.id}} · {{t.title}}</label></fieldset>
              <div class="pw-grid"><label class="pw-field">估算工作量（人日）<input v-model.number="task.effort_days" required type="number" min="0.1" max="10000" step="0.1"></label><label class="pw-field">预计工期（工作日）<input v-model.number="task.duration_days" required type="number" min="1" max="10000" step="1"></label></div><label class="pw-field">估算依据<textarea v-model="task.estimate_basis" required minlength="5" maxlength="1000" rows="2"/></label><label class="pw-field">交付物<textarea v-model="task.deliverable" required minlength="3" maxlength="1000" rows="2"/></label><label class="pw-field">验收标准（每行一项）<textarea :value="task.acceptance.join('\n')" required rows="3" @input="task.acceptance=($event.target as HTMLTextAreaElement).value.split('\n')"/></label><button type="button" class="secondary" :disabled="w.draft.tasks.length<=1" @click="removeTask(task.id)">移除此任务</button>
            </template>
            <template v-else><p>关联需求：{{task.requirement_ids.join('、')}}；前置任务：{{task.depends_on.join('、')||'无'}}</p><p class="pw-prose">{{task.description}}</p><p>责任角色：{{task.owner_role}}；指定成员：{{w.workspace?.members.find(m=>m.id===task.assignee_id)?.name||(task.assignee_id?'成员信息需核实':'待项目确认')}}</p><p>估算依据：{{task.estimate_basis}}</p><p>交付物：{{task.deliverable}}</p><h4>验收标准</h4><ul><li v-for="(item,i) in task.acceptance" :key="i">{{item}}</li></ul></template>
          </details>
          <button v-if="editing" type="button" class="secondary" :disabled="w.draft.tasks.length>=24" @click="addTask">添加任务</button>
          <h4>里程碑</h4><article v-for="(m,i) in w.draft.milestones" :key="i" class="pw-item"><template v-if="editing"><label class="pw-field">里程碑名称<input v-model="m.title" required minlength="3" maxlength="160"></label><fieldset class="pw-choices"><legend>里程碑任务</legend><label v-for="t in w.draft.tasks" :key="t.id"><input v-model="m.task_ids" type="checkbox" :value="t.id">{{t.id}} · {{t.title}}</label></fieldset><label class="pw-field">里程碑验收条件<textarea v-model="m.criteria" required minlength="5" maxlength="1000" rows="2"/></label><button type="button" class="secondary" :disabled="w.draft.milestones.length<=1" @click="w.draft.milestones.splice(i,1);w.dirty=true">移除此里程碑</button></template><p v-else>{{m.title}}（{{m.task_ids.join('、')}}）：{{m.criteria}}</p></article><button v-if="editing" type="button" class="secondary" :disabled="w.draft.milestones.length>=12" @click="w.draft.milestones.push({title:'',task_ids:[],criteria:''});w.dirty=true">添加里程碑</button>
          <template v-for="[key,label] in lists" :key="key"><label v-if="editing" class="pw-field">{{label}}（每行一项）<textarea :value="w.draft[key].join('\n')" required rows="3" @input="w.draft[key]=($event.target as HTMLTextAreaElement).value.split('\n')"/></label><template v-else><h4>{{label}}</h4><ul><li v-for="(item,i) in w.draft[key]" :key="i">{{item}}</li></ul></template></template>
        </fieldset>
      </form>
      <section class="pw-card"><h3>需求覆盖与依据</h3><article v-for="r in w.workspace?.requirements" :key="r.id" class="pw-item"><strong>{{r.id}} · {{r.text}}</strong><div class="pw-actions"><button v-for="task in w.draft.tasks.filter(t=>t.requirement_ids.includes(r.id))" :key="task.id" class="secondary" @click="w.navigate('plan',task.id)">{{task.id}} · {{task.title}}</button><span v-if="!w.draft.tasks.some(t=>t.requirement_ids.includes(r.id))" class="pw-warning">当前草稿未覆盖</span></div></article><h4>方案引用</h4><div class="pw-actions"><button v-for="id in w.draft.evidence_ids" :key="id" class="text-button" @click="w.inspectEvidence(id)">{{w.evidenceLabel(id)}}</button></div></section>
      <section v-if="w.allowed('feedback')" class="pw-card"><h3>补充事实或修改要求</h3><p>范围或资源条件变化应重新分析；原项目资料保持本轮输入版本。</p><label class="pw-field">计划修改要求<textarea v-model="w.feedback" rows="3" maxlength="4000" :disabled="w.busy"/></label><button class="secondary" :disabled="w.busy||w.feedback.trim().length<5||w.dirty" @click="w.revise">提交补充并修订计划</button></section>
    </template>
  </div>
</template>
