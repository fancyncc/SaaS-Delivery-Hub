<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../api'
const route=useRoute(),router=useRouter(),error=ref('')
let revision=0
async function load(){
  const current=++revision;error.value=''
  try{
    const run=await api<{id:string;project_id:string}>(`/api/planning-runs/${route.params.id}`)
    if(current===revision)await router.replace({path:`/app/projects/${run.project_id}`,query:{tab:'planning',planning_run:run.id}})
  }catch(e:any){if(current===revision)error.value=e.message}
}
watch(()=>route.params.id,load,{immediate:true})
</script>
<template><main class="page-wrap"><router-link to="/app">返回项目列表</router-link><p v-if="error" class="alert alert-danger" role="alert">{{error}}</p><p v-else role="status">正在打开计划编制记录…</p></main></template>
