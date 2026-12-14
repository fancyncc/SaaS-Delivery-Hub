<script setup lang="ts">
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { api, writeHeaders } from '../api'
import RetrievalTracePanel from './RetrievalTracePanel.vue'

type Action = {proposal:Record<string,any>;token:string;label:string;project_name:string;impact:string}
const props = defineProps<{conversationId:string;message:{action?:Action;retrieval_trace_id?:string;verification?:{status:string};stop_reason?:string}}>()
const router=useRouter(), busy=ref(false), error=ref(''), inspect=ref(false)
async function confirm(){
  if(busy.value||!props.message.action)return
  busy.value=true;error.value=''
  try{
    const result=await api<{run_id:string;url:string}>(`/api/chat/conversations/${props.conversationId}/actions/confirm`,{
      method:'POST',headers:writeHeaders(),body:JSON.stringify({proposal:props.message.action.proposal,token:props.message.action.token})})
    await router.push(result.url)
  }catch(e){error.value=e instanceof Error?e.message:'操作未完成，请刷新后核对'}
  finally{busy.value=false}
}
</script>
<template>
  <section v-if="message.action" class="agent-action" aria-label="规划操作确认">
    <h3>{{message.action.label}}</h3><p>项目：{{message.action.project_name}}</p>
    <p>{{message.action.impact}}</p><p>资料或对话变化后需要重新确认，操作卡有效期为 15 分钟。</p>
    <button :disabled="busy" @click="confirm">{{busy?'正在提交…':'确认启动'}}</button>
    <p v-if="error" role="alert">{{error}}</p>
  </section>
  <p v-if="message.verification?.status==='verified'" class="verified">回答中的结论已核对本轮原文证据。</p>
  <details v-if="message.retrieval_trace_id" @toggle="inspect=($event.target as HTMLDetailsElement).open">
    <summary>查看调用参数、工具返回与停止原因</summary>
    <RetrievalTracePanel v-if="inspect" :trace-id="message.retrieval_trace_id"/>
  </details>
</template>
<style scoped>
.agent-action{border:1px solid #c7d8ca;padding:16px;border-radius:10px;background:#f5faf4;margin:16px 0}.agent-action h3{font-size:15px;margin:0 0 10px}.agent-action p,.verified{font-size:12px;line-height:1.8;color:#486451}.agent-action button{padding:8px 16px}details{margin:16px 0;font-size:12px}summary{cursor:pointer}
</style>
