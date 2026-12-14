<script setup lang="ts">
import { documentAccept } from '../documentOptions'
import { onMounted, ref } from 'vue'
import { api, writeHeaders } from '../api'
import { useAuthStore } from '../auth'
import type { WorkbenchTask } from '../types'
const auth = useAuthStore()
const tasks = ref<WorkbenchTask[]>([]), documents = ref<any[]>([]), error = ref('')
const projects = ref<any[]>([])
const file = ref<File | null>(null), uploading = ref(false), notice = ref('')
function chooseFile(event: Event) { file.value=(event.target as HTMLInputElement).files?.[0] || null }
const form = ref({project_id: null as string | null, title:'', version:1, module:'implementation', source:'', license:'', body:''})
async function load() {
  error.value=''
  try { [tasks.value, documents.value, projects.value] = await Promise.all([api<WorkbenchTask[]>('/api/tasks'), api<any[]>('/api/knowledge'), api<any[]>('/api/projects')]) }
  catch(e:any) { error.value=e.message }
}
async function uploadFile() {
  if (!file.value || uploading.value) return
  uploading.value=true; error.value=''; notice.value=''
  try {
    const body=new FormData()
    body.append('file',file.value)
    for (const key of ['title','version','module','license'] as const) body.append(key,String(form.value[key]))
    if(form.value.project_id) body.append('project_id',form.value.project_id)
    const headers=new Headers(writeHeaders()); headers.delete('Content-Type')
    const response=await api<any>('/api/knowledge/files',{method:'POST',headers,body})
    notice.value=response.indexing_enabled ? '已上传，正在等待解析。请在文档详情查看状态和告警。' : '已上传，索引处理尚未开启；文档处于等待状态。'
    await load()
  } catch(e:any) {error.value=e.message} finally {uploading.value=false}
}
async function upload() {
  try { await api('/api/knowledge', {method:'POST', headers:writeHeaders(), body:JSON.stringify(form.value)}); await load() }
  catch(e:any) { error.value=e.message }
}
async function deactivate(id:string) {
  if (!window.confirm('停用后，该版本不再作为新执行的引用依据。是否继续？')) return
  try { await api(`/api/knowledge/${id}/deactivate`, {method:'POST', headers:writeHeaders()}); await load() }
  catch(e:any) { error.value=e.message }
}
onMounted(load)
const indexLabels: Record<string,string> = {indexed_pending:'等待解析', indexed_parsing:'解析中', indexed_indexing:'索引中', indexed_ready:'可检索', indexed_stale:'索引版本已过期 · 等待重建', indexed_failed:'解析或索引失败', indexed_unsupported:'格式不支持', indexed_missing_original:'需重新上传原文件'}
const taskNames: Record<string,string> = {
  planning_route:'分派计划调研',planning_analyze:'专业分析与补充信息',planning_draft:'编制实施计划',planning_review:'独立复核计划',planning_confirm:'审阅并确认计划',planning_deliver:'计划已交付',

}
const statusNames: Record<string,string> = {blocked:'等待处理', preparing_materials:'等待材料', waiting_approval:'等待审批', failed:'执行失败', cancelled:'已取消'}
async function reindex(id:string) {
  try { await api(`/api/knowledge/${id}/reindex`, {method:'POST', headers:writeHeaders()}); notice.value='已加入索引队列。'; await load() }
  catch(e:any) { error.value=e.message }
}
</script>
<template><main class="page-wrap workspace-workbench">
  <header class="workspace-heading"><div><span class="eyebrow">WORKSPACE HUB</span><h1>待办与知识库</h1><p>处理当前任务，沉淀每一次实施经验。</p></div><router-link class="secondary" to="/app">返回实施项目 →</router-link></header>
  <div v-if="error" class="alert alert-danger" role="alert">{{error === 'Failed to fetch' ? '暂时无法连接服务，请检查连接后重试。' : error}} <button class="secondary" @click="load">重新加载</button></div>
  <section class="panel"><h1>我的待办</h1><p v-if="!tasks.length">暂无需要你处理的任务。</p><article v-for="t in tasks" :key="t.run_id"><router-link :to="{path:`/app/projects/${t.project_id}`,query:{tab:'planning',planning_run:t.run_id,view:t.planning_summary?.view||'overview'}}">{{t.project_name}} · {{t.planning_summary?.label || taskNames[t.current_node] || t.current_node}}</router-link><small>计划编制 #{{t.run_number}} · {{t.planning_summary?.label || statusNames[t.status] || t.status}}</small><p>{{t.reason || '请补充信息、审阅草案或确认计划，具体实施由项目人员完成。'}}</p></article></section>
  <section class="panel"><h2>公司知识库</h2><p>仅使用有授权的资料。相同标题发布新版本时版本号必须递增。</p>
    <form v-if="auth.isCompanyAdmin" @submit.prevent="upload" class="form-grid cols-2">
      <label class="knowledge-wide">适用范围<select v-model="form.project_id"><option :value="null">公司通用（公司成员可检索）</option><option v-for="p in projects" :key="p.id" :value="p.id">{{p.name}}</option></select></label>
      <label>标题<input v-model="form.title" required minlength="2" maxlength="160"></label><label>版本<input v-model.number="form.version" type="number" min="1" required></label>
      <label>模块<input v-model="form.module" required></label><label>来源<input v-model="form.source" required minlength="3" maxlength="500"></label>
      <label class="knowledge-wide">授权说明<input v-model="form.license" required minlength="3" maxlength="500" placeholder="说明资料的使用授权或适用范围"></label><label class="knowledge-wide">资料正文<textarea v-model="form.body" required minlength="20" maxlength="30000" rows="6" placeholder="填写实施方法、操作指引或常见问题…"></textarea></label><div class="knowledge-wide knowledge-submit"><small>同标题的新版本号须递增。</small><button class="primary">发布知识版本</button></div>
    </form>
    <form v-if="auth.isCompanyAdmin" class="panel form-grid knowledge-upload" aria-labelledby="knowledge-upload-title" @submit.prevent="uploadFile">
      <h3 id="knowledge-upload-title">上传知识文件</h3>
      <p id="knowledge-upload-help">使用上方填写的标题、版本、模块、授权说明及范围。PDF 最多 10 MiB，PPTX/XLSX 最多 5 MiB，其余格式最多 2 MiB；OCR 与未解析内容的告警见文档详情。</p>
      <label class="knowledge-file-field"><span>选择知识文件</span><input class="knowledge-file-input" type="file" :accept="documentAccept" aria-describedby="knowledge-upload-help" required @change="chooseFile"></label>
      <div class="knowledge-upload-actions">

        <button class="primary" :disabled="uploading || !file || form.title.length<2 || form.license.length<3">{{uploading ? '上传中…' : '上传文件并排队索引'}}</button>
      </div>
      <p v-if="notice" role="status">{{notice}}</p>
    </form>
    <button class="secondary" @click="load">刷新索引状态</button>
    <table><thead><tr><th>标题</th><th>版本</th><th>来源</th><th>状态</th><th>操作</th></tr></thead><tbody><tr v-for="d in documents" :key="d.id"><td><router-link :to="`/app/knowledge/${d.id}`">{{d.title}}</router-link><small> · {{d.project_id ? projects.find(p => p.id === d.project_id)?.name || '项目资料' : '公司通用'}}</small></td><td>{{d.version}}</td><td>{{d.source}}</td><td>{{d.active ? (indexLabels[d.index_status] || '等待索引') : '停用'}}<small v-if="d.index_error"> {{d.index_error}}</small></td><td><button v-if="auth.isCompanyAdmin && d.active" class="secondary" @click="deactivate(d.id)">停用</button><button v-if="auth.isCompanyAdmin && d.active && !['indexed_unsupported','indexed_missing_original'].includes(d.index_status)" class="secondary" @click="reindex(d.id)">重建索引</button></td></tr></tbody></table>
  </section>
</main></template>

<style scoped>
.knowledge-upload h3{margin:0;font-size:17px}
.knowledge-upload>p{margin:0;color:var(--muted);font-size:13px;line-height:1.8}
.knowledge-upload .knowledge-file-field{min-width:0;gap:10px}
.knowledge-file-field>span{margin:0}
.knowledge-upload .knowledge-file-input{min-width:0;max-width:100%;padding:8px;border-style:dashed;border-color:#b9cdc1;border-radius:10px;font-size:13px;line-height:1.5;cursor:pointer}
.knowledge-file-input::file-selector-button{margin-right:14px;padding:10px 16px;border:1px solid #c5d9cd;border-radius:7px;background:#edf5ef;color:var(--ink);font:inherit;font-weight:600;cursor:pointer;transition:background .2s}
.knowledge-file-input:hover::file-selector-button{background:#dfede3}
.knowledge-upload-actions{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:16px}
.knowledge-upload .knowledge-csv-option{display:inline-flex;align-items:center;gap:8px;width:fit-content;min-height:44px;cursor:pointer}
.knowledge-csv-option input{flex:0 0 16px;width:16px;height:16px;margin:0;padding:0;accent-color:var(--green);cursor:pointer}
.knowledge-csv-option>span{margin:0;white-space:nowrap;font-size:13px;line-height:1.5;font-weight:500}
.knowledge-upload-actions .primary{min-height:44px}
</style>

