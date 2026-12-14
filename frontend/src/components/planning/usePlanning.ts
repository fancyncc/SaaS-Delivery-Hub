import { computed, inject, nextTick, onBeforeUnmount, provide, reactive, ref, watch, type InjectionKey } from 'vue'
import { onBeforeRouteLeave, onBeforeRouteUpdate, useRoute, useRouter } from 'vue-router'
import { api, ApiError, writeHeaders } from '../../api'
import type { Project } from '../../types'
import { panes, type Pane, type Plan, type PlanningRun, type VersionPage, type Workspace, type Evidence } from './types'

export function createPlanning(props:{project:Project}, changed:()=>void){
  const route=useRoute(), router=useRouter()
  const run=ref<PlanningRun|null>(null),draft=ref<Plan|null>(null),workspace=ref<Workspace|null>(null)
  const versions=ref<VersionPage>({items:[],latest_run_id:null,next_before:null})
  const busy=ref(false),loading=ref(false),dirty=ref(false),editingPlan=ref(false),stale=ref(false),error=ref(''),notice=ref(''),demo=ref(false)
  const docs=ref<{id:string;title:string;project_id?:string;active?:boolean;version:number;ready:boolean;characters:number;status:string}[]>([])
  const answers=ref<Record<string,string>>({}),comment=ref(''),feedback=ref(''),editVersion=ref(0)
  const evidence=ref<(Evidence&{body:string})|null>(null),evidenceLoading=ref(false),evidenceError=ref('')
  const detailsOpen=ref(false),focusTask=ref(''),workspaceError=ref('')
  const comparison=ref<Pick<PlanningRun,'plan'|'revision'>|null>(null),comparisonError=ref(''),comparisonLoading=ref(false)
  const pane=computed<Pane>(()=>panes.some(p=>p.id===route.query.view)?route.query.view as Pane:'overview')
  const historical=computed(()=>!!run.value&&!!versions.value.latest_run_id&&versions.value.latest_run_id!==run.value.id)
  const questions=computed(()=>run.value?.clarification_questions?.length?run.value.clarification_questions:run.value?.questions||[])
  const supplementsDirty=computed(()=>questions.value.some(q=>(answers.value[q.id]||'').trim()!==(run.value?.answers[q.id]||'')))
  const unsaved=computed(()=>dirty.value||supplementsDirty.value||!!comment.value.trim()||!!feedback.value.trim())
  const terminal=computed(()=>!!run.value&&['succeeded','failed','cancelled'].includes(run.value.status))
  const allowed=(action:string)=>!!versions.value.latest_run_id&&!historical.value&&!stale.value&&!!run.value?.allowed_actions.includes(action)
  const status=computed(()=>{
    const r=run.value
    if(!r)return {label:'准备开始计划编制',detail:'选择本轮参考资料，手动启动七 Agent 计划编制。',action:'',view:'overview' as Pane}
    if(historical.value)return {label:'正在查看历史编制记录',detail:'当前记录只读；最新一轮的实时更新不会替换此版本。',action:'查看最新编制',view:'versions' as Pane}
    if(r.status==='preparing_materials'&&questions.value.length)return {label:r.awaiting_resume?'资料已补齐，等待手动继续':`待补充 ${r.questions.length} 项资料`,detail:r.awaiting_resume?'补充内容已保存，尚未恢复模型调用。':'Agent 已暂停，请在资料与分析页补充信息。',action:r.awaiting_resume&&allowed('continue')?'继续执行 Agent':'去补充资料',view:'analysis' as Pane}
    if(r.status==='waiting_approval')return {label:'等待人工确认计划',detail:allowed('confirm')?'请核对方案和假设，再确认或填写意见退回。':'等待有确认权限的成员审阅；公司项目发起人不能确认自己的计划。',action:'审阅当前方案',view:'review' as Pane}
    if(r.status==='succeeded')return {label:'实施计划已确认并交付',detail:'具体实施及实际成果验收由项目人员负责。',action:'查看交付版本',view:'versions' as Pane}
    if(r.status==='blocked'||r.status==='failed'||r.status==='cancelled')return {label:({blocked:'计划编制已阻塞',failed:'本轮编制失败',cancelled:'本轮编制已取消'} as Record<string,string>)[r.status],detail:r.blocking_reason||'本轮已停止，历史记录保留。',action:'查看处理建议',view:'overview' as Pane}
    if(r.status==='preparing_materials'&&r.phase==='confirm')return {label:'复核通过，等待审阅并提交确认',detail:'可以查看或编辑计划；修改后需重新复核。',action:'审阅实施计划',view:'plan' as Pane}
    if(r.status==='running'&&r.phase==='draft'&&r.revision_request&&!r.revision_request.interpretation)return {label:'正在理解人工修改意见',detail:'实施计划 Agent 将基于当前方案理解建议，再修订计划或补充对应专业分析。',action:'查看修改建议',view:'review' as Pane}
    return {label:({route:'正在确定分析分工',analyze:'正在开展专业分析',draft:'正在编制或修订计划',review:'正在独立复核计划'} as Record<string,string>)[r.phase]||'等待开始编制',detail:'Agent 正在编制或复核计划，进度会自动更新。',action:'查看分析进度',view:'overview' as Pane}
  })
  let disposed=false,contextRevision=0,events:EventSource|null=null,eventsId='',refreshing:Promise<void>|null=null,queued=false
  let command:{signature:string;key:string}|null=null,workspaceSequence=0,evidenceSequence=0,comparisonSequence=0
  function clearProtected(){++contextRevision;++workspaceSequence;++evidenceSequence;++comparisonSequence;run.value=null;draft.value=null;workspace.value=null;versions.value={items:[],latest_run_id:null,next_before:null};evidence.value=null;evidenceLoading.value=false;evidenceError.value='';comparison.value=null;comparisonLoading.value=false;docs.value=[];answers.value={};comment.value='';feedback.value='';dirty.value=false;editingPlan.value=false;busy.value=false;loading.value=false;events?.close();events=null}
  function failure(e:unknown){
    error.value=e instanceof Error?e.message:'暂时无法读取进度'
    if(e instanceof ApiError&&[401,403,404,409].includes(e.status)){clearProtected();stale.value=false}
    else stale.value=true
  }
  function setRun(value:PlanningRun){
    if(value.project_id!==props.project.id)throw new Error('计划不属于当前项目')
    if(run.value?.id===value.id&&run.value.version>value.version)return
    const previousAnswers=run.value?.answers||{}
    if(run.value&&(run.value.status!==value.status||run.value.phase!==value.phase))notice.value=''
    run.value=value;stale.value=false
    if(!dirty.value){draft.value=value.plan?structuredClone(value.plan):null;editVersion.value=value.version}
    for(const q of value.clarification_questions?.length?value.clarification_questions:value.questions)if(!(q.id in answers.value)||(answers.value[q.id]||'').trim()===(previousAnswers[q.id]||''))answers.value[q.id]=value.answers[q.id]||''
    if(terminal.value){events?.close();events=null}
  }
  async function loadWorkspace(){
    if(!run.value)return
    const id=run.value.id,revision=contextRevision,sequence=++workspaceSequence
    try{
      const result=await api<Workspace>(`/api/planning-runs/${id}/workspace`)
      if(!disposed&&revision===contextRevision&&sequence===workspaceSequence&&run.value?.id===id){workspace.value=result;workspaceError.value=''}
    }catch(e){if(!disposed&&revision===contextRevision&&sequence===workspaceSequence){workspaceError.value=e instanceof Error?e.message:'展示资料读取失败';if(e instanceof ApiError&&[401,403,404,409].includes(e.status))failure(e)}}
  }
  async function loadVersions(more=false){
    const revision=contextRevision
    try{
      const cursor=more&&versions.value.next_before?`?before_run_number=${versions.value.next_before}`:''
      const result=await api<VersionPage>(`/api/projects/${props.project.id}/planning-runs${cursor}`)
      if(disposed||revision!==contextRevision)return
      versions.value={...result,items:more?[...versions.value.items,...result.items]:result.items}
    }catch(e){if(revision===contextRevision){if(e instanceof ApiError&&[401,403,404,409].includes(e.status))failure(e);else workspaceError.value='历史记录暂时无法读取，请重试。'}}
  }
  function refresh():Promise<void>{
    if(!run.value||disposed)return Promise.resolve()
    if(refreshing){queued=true;return refreshing}
    const id=run.value.id,revision=contextRevision
    refreshing=(async()=>{
      try{
        const value=await api<PlanningRun>(`/api/planning-runs/${id}`)
        if(disposed||revision!==contextRevision||run.value?.id!==id)return
        const updated=value.version!==run.value.version
        setRun(value);error.value=''
        if(updated||!workspace.value){await Promise.all([loadWorkspace(),loadVersions()]);if(updated)changed()}
      }catch(e){if(!disposed&&revision===contextRevision)failure(e)}
      finally{refreshing=null;const again=queued;queued=false;if(again&&!disposed&&run.value&&!terminal.value)void refresh()}
    })()
    return refreshing
  }
  function connect(){
    if(!run.value||terminal.value){events?.close();events=null;return}
    if(events&&eventsId===run.value.id&&events.readyState!==EventSource.CLOSED)return
    events?.close();const source=new EventSource(`/api/runs/${run.value.id}/events`);events=source;eventsId=run.value.id
    source.addEventListener('run',event=>{if(events===source&&Number(JSON.parse((event as MessageEvent).data).version)>(run.value?.version||0))void refresh()})
    source.addEventListener('error',()=>{if(events!==source)return;source.close();events=null;void refresh()})
  }
  async function load(){
    if(run.value?.id===route.query.planning_run&&run.value?.project_id===props.project.id)return
    const revision=++contextRevision;++workspaceSequence;++evidenceSequence;++comparisonSequence;events?.close();events=null
    run.value=null;draft.value=null;workspace.value=null;versions.value={items:[],latest_run_id:null,next_before:null};evidence.value=null;comparison.value=null;comparisonError.value='';comparisonLoading.value=false
    dirty.value=false;editingPlan.value=false;answers.value={};comment.value='';feedback.value='';notice.value='';error.value='';workspaceError.value='';stale.value=false;loading.value=true
    try{
      const selected=typeof route.query.planning_run==='string'?route.query.planning_run:props.project.latest_run?.workflow_kind==='planning_v1'?props.project.latest_run.id:null
      if(selected){const value=await api<PlanningRun>(`/api/planning-runs/${selected}`);if(disposed||revision!==contextRevision)return;setRun(value);connect();await Promise.all([loadWorkspace(),loadVersions()])}
      else{
        const catalog=await api<{documents:typeof docs.value}>(`/api/projects/${props.project.id}/planning-sources`)
        if(!disposed&&revision===contextRevision)docs.value=catalog.documents
      }
    }catch(e){if(revision===contextRevision)failure(e)}finally{if(revision===contextRevision)loading.value=false}
  }
  async function navigate(view:Pane,task=''){
    focusTask.value=task
    await router.replace({query:{...route.query,tab:'planning',view,task:task||undefined}})
  }
  async function navigateAnalysis(role:string){await router.replace({query:{...route.query,tab:'planning',view:'analysis',role}})}
  async function openRun(id:string,view:Pane='overview'){
    await router.push({path:`/app/projects/${props.project.id}`,query:{tab:'planning',planning_run:id,view}})
  }
  async function mutate(path:string,payload:unknown,method='POST'){
    if(busy.value||stale.value)return false
    busy.value=true;error.value=''
    const revision=contextRevision,signature=JSON.stringify([path,payload,method])
    if(command?.signature!==signature)command={signature,key:crypto.randomUUID()}
    const headers=new Headers(writeHeaders());headers.set('Idempotency-Key',command.key)
    try{
      const value=await api<PlanningRun>(path,{method,headers,body:JSON.stringify(payload)})
      if(disposed||revision!==contextRevision)return false
      dirty.value=false;setRun(value);command=null;connect();changed();await Promise.all([loadWorkspace(),loadVersions()]);return true
    }catch(e){if(revision===contextRevision){error.value=e instanceof Error?e.message:'操作失败';if(e instanceof ApiError&&[401,403,404].includes(e.status))failure(e);if(e instanceof ApiError&&e.status===409)await refresh()}return false}
    finally{if(revision===contextRevision)busy.value=false}
  }
  async function start(previous=false){
    if(previous&&!feedback.value.trim()){error.value='请填写事实变化或计划修改要求。';return}
    if(await mutate(`/api/projects/${props.project.id}/planning-runs`,{expected_project_version:props.project.version,mode:demo.value?'demo':'configured',previous_run_id:previous?run.value?.id:null,feedback:previous?feedback.value.trim():''})){
      feedback.value='';await router.replace({path:`/app/projects/${props.project.id}`,query:{tab:'planning',planning_run:run.value?.id,view:'overview'}})
    }
  }
  async function answer(){
    if(!run.value)return
    const values=Object.fromEntries(questions.value.map(q=>[q.id,answers.value[q.id]?.trim()||'']).filter(([,v])=>v))
    if(!Object.keys(values).length){error.value='请至少回答一个问题。';return}
    if(await mutate(`/api/planning-runs/${run.value.id}/answers`,{expected_version:run.value.version,answers:values}))notice.value=run.value.awaiting_resume?'补充信息已提交，Agent 仍暂停。请点击“继续执行 Agent”。':'已保存本次补充，请继续补齐待补充项。'
  }
  async function continueAgent(){
    if(!run.value||supplementsDirty.value||dirty.value)return
    notice.value=''
    if(await mutate(`/api/planning-runs/${run.value.id}/continue`,{expected_version:run.value.version})){answers.value={};await navigate('overview')}
  }
  async function importSupplement(event:Event,id:string){
    const input=event.target as HTMLInputElement,file=input.files?.[0];if(!file)return
    error.value=''
    try{
      if(!/\.(txt|md|csv|json)$/i.test(file.name)||file.size>16000)throw new Error('请选择不超过 16 KB 的 UTF-8 文本资料（TXT、MD、CSV、JSON）。')
      const text=new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer()).trim()
      if(!text||text.length>4000)throw new Error('资料正文须为 1～4000 字，请整理与当前问题相关的说明。')
      answers.value[id]=text;notice.value='资料已填入补充说明，请检查后提交。'
    }catch(e){error.value=e instanceof Error?e.message:'资料读取失败'}finally{input.value=''}
  }
  function resetDraft(){draft.value=run.value?.plan?JSON.parse(JSON.stringify(run.value.plan)):null;dirty.value=false;editingPlan.value=false;editVersion.value=run.value?.version||0}
  async function save(){if(run.value&&draft.value&&await mutate(`/api/planning-runs/${run.value.id}/plan`,{expected_version:editVersion.value,plan:draft.value},'PUT')){editingPlan.value=false;notice.value='修改已保存，请查看当前方案的复核结论。'}}
  async function submit(){if(run.value&&!dirty.value&&await mutate(`/api/planning-runs/${run.value.id}/submit`,{expected_version:run.value.version}))await navigate('review')}
  async function decide(decision:string){
    if(!run.value?.approval)return
    if(decision==='rejected'&&!comment.value.trim()){error.value='请填写具体计划修改意见。';return}
    if(await mutate(`/api/planning-runs/${run.value.id}/confirm`,{expected_version:run.value.version,approval_version:run.value.approval.version,decision,comment:comment.value.trim()})){comment.value='';notice.value=decision==='approved'?'计划已确认并交付。':'修改建议已提交，实施计划 Agent 将理解意见并修订；修订后需重新复核和确认。';await navigate(decision==='approved'?'versions':'review')}
  }
  async function revise(){if(run.value&&await mutate(`/api/planning-runs/${run.value.id}/feedback`,{expected_version:run.value.version,content:feedback.value.trim()})){feedback.value='';await navigate('overview')}}
  async function retry(){if(run.value)await mutate(`/api/planning-runs/${run.value.id}/retry`,{expected_version:run.value.version})}
  async function adjustBudget(reason:string,model_calls:number,tokens:number,active_seconds:number){if(run.value)return await mutate(`/api/planning-runs/${run.value.id}/budget-adjustments`,{expected_version:run.value.version,reason,model_calls,tokens,active_seconds})}
  async function resolveIssue(issue_id:string,reason:string,evidence_id:string){if(run.value)return await mutate(`/api/planning-runs/${run.value.id}/issue-resolutions`,{expected_version:run.value.version,resolution:{issue_id,reason,evidence_ids:[evidence_id]}})}
  async function lookupEvidence(gap_id:string,tool='search_selected_materials',args:Record<string,string>={}){if(run.value)return await mutate(`/api/planning-runs/${run.value.id}/evidence-lookups`,{expected_version:run.value.version,gap_id,tool,arguments:args})}
  async function reconcileUsage(scope:string,model_calls:number,tokens:number,reason:string,source_reference:string){if(run.value)return await mutate(`/api/planning-runs/${run.value.id}/usage-reconciliations`,{expected_version:run.value.version,scope,model_calls,tokens,reason,source_reference})}
  async function cancel(){
    if(!run.value||busy.value||!window.confirm('取消本轮计划编制？已保存的分析和历史版本会保留。'))return
    busy.value=true;error.value=''
    try{await api(`/api/runs/${run.value.id}/cancel`,{method:'POST',headers:writeHeaders()});await refresh();changed()}catch(e){error.value=e instanceof Error?e.message:'取消失败'}finally{busy.value=false}
  }
  async function inspectEvidence(id:string){
    if(!run.value)return
    const runId=run.value.id,revision=contextRevision,sequence=++evidenceSequence
    evidence.value=null;evidenceLoading.value=true;evidenceError.value=''
    await nextTick();document.querySelector('[aria-label="计划证据详情"]')?.scrollIntoView({block:'nearest'})
    try{const value=await api<Evidence&{body:string}>(`/api/planning-runs/${runId}/evidence/${id}`);if(!disposed&&revision===contextRevision&&sequence===evidenceSequence)evidence.value=value}
    catch(e){if(revision===contextRevision&&sequence===evidenceSequence){evidenceError.value=e instanceof Error?e.message:'证据读取失败';if(e instanceof ApiError&&[401,403,409].includes(e.status))failure(e)}}
    finally{if(revision===contextRevision&&sequence===evidenceSequence)evidenceLoading.value=false}
  }
  function closeEvidence(){++evidenceSequence;evidence.value=null;evidenceLoading.value=false;evidenceError.value=''}
  async function compareVersion(id:string,snapshot=false){
    const revision=contextRevision,sequence=++comparisonSequence
    comparison.value=null;comparisonError.value='';comparisonLoading.value=true
    await nextTick();document.querySelector('[aria-label="方案并排阅读"]')?.scrollIntoView({block:'start'})
    try{
      const value=snapshot?await api<Pick<PlanningRun,'plan'|'revision'>>(`/api/planning-runs/${run.value?.id}/plans/${id}`):await api<PlanningRun>(`/api/planning-runs/${id}`)
      if(disposed||revision!==contextRevision||sequence!==comparisonSequence)return
      if('project_id' in value&&value.project_id!==props.project.id)throw new Error('不能比较其他项目的方案')
      comparison.value=value
    }catch(e){if(revision===contextRevision&&sequence===comparisonSequence){comparisonError.value=e instanceof Error?e.message:'比较资料读取失败';if(e instanceof ApiError&&[401,403].includes(e.status))failure(e)}}
    finally{if(revision===contextRevision&&sequence===comparisonSequence)comparisonLoading.value=false}
  }
  function closeComparison(){++comparisonSequence;comparison.value=null;comparisonError.value='';comparisonLoading.value=false}
  function leave(){return !unsaved.value||window.confirm('当前有未提交的修改，离开将丢失这些输入。已提交资料会保留。是否离开？')}
  onBeforeRouteLeave(leave)
  onBeforeRouteUpdate(to=>{if(to.params.id!==route.params.id||(to.query.planning_run!==route.query.planning_run&&to.query.planning_run!==run.value?.id)||to.query.tab!=='planning')return leave()})
  const beforeUnload=(event:BeforeUnloadEvent)=>{if(unsaved.value){event.preventDefault();event.returnValue=''}}
  window.addEventListener('beforeunload',beforeUnload)
  const poll=window.setInterval(()=>{if(!disposed&&run.value){void refresh();connect()}},5000)
  watch([()=>props.project.id,()=>route.query.planning_run],load,{immediate:true})
  watch(()=>route.query.task,value=>{focusTask.value=typeof value==='string'?value:''},{immediate:true})
  onBeforeUnmount(()=>{disposed=true;++contextRevision;++evidenceSequence;events?.close();window.clearInterval(poll);window.removeEventListener('beforeunload',beforeUnload)})
  const controller=reactive({run,draft,workspace,versions,busy,loading,dirty,editingPlan,stale,error,notice,demo,docs,answers,comment,feedback,evidence,evidenceLoading,evidenceError,detailsOpen,focusTask,workspaceError,comparison,comparisonError,comparisonLoading,compareVersion,closeComparison,pane,historical,questions,supplementsDirty,status,allowed,load,refresh,loadWorkspace,loadVersions,navigate,navigateAnalysis,openRun,start,answer,continueAgent,importSupplement,resetDraft,save,submit,decide,revise,retry,adjustBudget,resolveIssue,lookupEvidence,reconcileUsage,cancel,inspectEvidence,closeEvidence,
    async primary(){if(historical.value&&versions.value.latest_run_id)await openRun(versions.value.latest_run_id);else if(status.value.action==='继续执行 Agent')await continueAgent();else await navigate(status.value.view)},
    evidenceLabel(id:string){return workspace.value?.evidence.find(e=>e.id===id)?.title||'查看本轮引用依据'}})
  provide(key,controller)
  return controller
}
export type PlanningController=ReturnType<typeof createPlanning>
const key:InjectionKey<PlanningController>=Symbol('planning-workspace')
export function usePlanning(){const value=inject(key);if(!value)throw new Error('Planning workspace is required');return value}
