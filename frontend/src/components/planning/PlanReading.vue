<script setup lang="ts">
import type { Plan } from './types'
defineProps<{plan:Plan;label:string}>()
</script>
<template><article class="pw-card"><h3>{{label}}</h3><h4>{{plan.title}}</h4><p class="pw-prose">{{plan.goal}}</p><h4>范围</h4><p class="pw-prose">{{plan.scope}}</p><h4>任务</h4><details v-for="task in plan.tasks" :key="task.id" class="pw-task"><summary>{{task.title}} · {{task.owner_role}}</summary><p>{{task.description}}</p><p>本版前置任务：{{task.depends_on.join('、')||'无'}}；工作量 {{task.effort_days}} 人日，工期 {{task.duration_days}} 个工作日。</p><p>估算依据：{{task.estimate_basis}}</p><p>交付物：{{task.deliverable}}</p><ul><li v-for="(a,i) in task.acceptance" :key="i">{{a}}</li></ul></details><h4>里程碑</h4><ul><li v-for="(m,i) in plan.milestones" :key="i">{{m.title}}：{{m.criteria}}</li></ul><h4>范围边界</h4><ul><li v-for="(a,i) in plan.exclusions" :key="i">{{a}}</li></ul><h4>假设与风险</h4><ul><li v-for="(a,i) in [...plan.assumptions,...plan.risks]" :key="i">{{a}}</li></ul></article></template>
