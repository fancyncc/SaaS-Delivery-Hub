<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { usePlanning } from './usePlanning'
const w=usePlanning(),gap=ref(''),product=ref(''),topic=ref(''),version=ref('')
const catalog=computed(()=>w.run?.control?.official_catalog||{})
const selected=computed(()=>catalog.value[product.value])
watch(product,()=>{topic.value=selected.value?.topics[0]||'';version.value=''})
</script>
<template>
  <details v-if="w.allowed('lookup_evidence')&&Object.keys(catalog).length" class="pw-card">
    <summary>查询登记的官方资料</summary>
    <p>搜索与读取正文分别占用一次补证额度，搜索结果不作为事实依据。查询只使用登记产品与主题。</p>
    <form @submit.prevent="w.lookupEvidence(gap,'search_official_docs',{product,topic,version})">
      <label class="pw-field">需要补证的问题<select v-model="gap" required><option value="" disabled>请选择问题</option><option v-for="item in w.run?.control?.gaps.filter(g=>!['resolved','superseded'].includes(g.status))" :key="item.id" :value="item.id">{{item.question}}</option></select></label>
      <label class="pw-field">登记产品<select v-model="product" required><option value="" disabled>请选择产品</option><option v-for="(item,id) in catalog" :key="id" :value="id">{{item.name}}</option></select></label>
      <label class="pw-field">登记主题<select v-model="topic" required><option v-for="item in selected?.topics" :key="item" :value="item">{{item}}</option></select></label>
      <label v-if="selected?.versions.length" class="pw-field">查询版本<select v-model="version"><option value="">未限定</option><option v-for="item in selected.versions" :key="item" :value="item">{{item}}</option></select></label>
      <button class="secondary" :disabled="w.busy||w.dirty||w.supplementsDirty||!gap||!product||!topic">搜索官方目录</button>
    </form>
    <template v-if="w.run?.control?.last_evidence"><p>{{w.run.control.last_evidence.reason||'查询已记录，正文及产品版本仍需核验。'}}</p><article v-for="item in w.run.control.last_evidence.results" :key="item.reference" class="pw-item"><strong>{{item.title}}</strong><p class="pw-muted">{{item.url}}</p><button class="secondary" :disabled="w.busy||w.dirty||w.supplementsDirty" @click="w.lookupEvidence(w.run!.control!.last_evidence!.gap_id,'read_official_page',{reference:item.reference})">读取官方正文</button></article></template>
  </details>
</template>
