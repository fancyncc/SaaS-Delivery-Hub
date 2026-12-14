const fieldNames: Record<string, string> = {
  name: '企业名称', slug: '企业标识', admin_email: '管理员邮箱', admin_name: '管理员姓名',
  email: '邮箱', display_name: '姓名', company_role: '公司身份', tenant_id: '所属公司',
  requirements_text: '具体实施需求', departments: '部门清单', contact_email: '联系邮箱',
}

function validationMessage(item: any): string {
  const field = Array.isArray(item?.loc) ? String(item.loc[item.loc.length - 1] || '') : ''
  const label = fieldNames[field] || field || '提交内容'
  if (field === 'slug' && item?.type === 'string_pattern_mismatch') {
    return `${label}只能使用小写字母、数字和连字符（-），例如 company-a`
  }
  const translations: Record<string, string> = {
    missing: '为必填项', string_too_short: '填写内容太短', string_too_long: '填写内容太长',
    value_error: '格式不正确', greater_than_equal: '数值低于允许范围', less_than_equal: '数值超过允许范围',
  }
  return `${label}：${translations[item?.type] || item?.msg || '格式不正确'}`
}

function apiErrorMessage(body: any, status: number): string {
  const detail = body?.detail
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) return detail.map(validationMessage).join('；')
  if (detail && typeof detail === 'object') {
    if (typeof detail.reason === 'string') return detail.reason + (detail.next_step ? ` 下一步：${detail.next_step}` : '')
    if (typeof detail.message === 'string') return detail.message
    const fileErrors: Record<string, string> = {
      FILE_STORAGE_UNAVAILABLE: '文件存储暂不可用，请联系管理员检查数据目录',
      FILE_STORAGE_BUSY: '文件存储正在维护，请稍后重试上传',
      FILE_STORAGE_FULL: '文件存储空间不足，请联系管理员',
      FILE_QUOTA_EXCEEDED: '企业文件存储配额不足，请联系管理员',
      FILE_STORAGE_WRITE_FAILED: '原文件保存失败，请稍后重试',
      FILE_MISSING_OR_CORRUPT: '原文件缺失或校验失败，请联系管理员恢复备份',
      UPLOAD_IDEMPOTENCY_CONFLICT: '该上传请求已处理，重试内容不一致或原附件已移除',
    }
    if (fileErrors[detail.code]) return fileErrors[detail.code]
    return '提交内容格式不正确，请检查各字段后重试'
  }
  if (status === 413) return '文件超过上传限制，请拆分文件后重试'
  if (status === 504) return '处理超时，请检查任务状态后重试'
  if (status === 429) return '请求过于频繁或处理中任务过多，请稍后重试'
  return `请求失败（${status}）`
}

export class ApiError extends Error {
  constructor(message:string, public status:number){super(message);this.name='ApiError'}
}

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers || {})
  const response = await fetch(path, { ...options, headers, credentials: 'same-origin' })
  const body = await response.json().catch(() => ({}))
  if (!response.ok) throw new ApiError(apiErrorMessage(body, response.status), response.status)
  return (body.data ?? body) as T
}

export function writeHeaders(): HeadersInit {
  const csrf = document.cookie.split('; ').find(item => item.startsWith('saas_csrf='))?.split('=')[1] || ''
  return { 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID(), 'X-CSRF-Token': decodeURIComponent(csrf) }
}

export async function streamApi<T>(path: string, options: RequestInit, onEvent: (kind: string, data: any) => void): Promise<T> {
  const response = await fetch(path, { ...options, credentials: 'same-origin' })
  if (!response.ok) throw new Error(apiErrorMessage(await response.json().catch(() => ({})), response.status))
  if (!response.body) throw new Error('浏览器不支持流式响应')
  const reader = response.body.getReader(), decoder = new TextDecoder()
  let buffer = ''
  try {
    while (true) {
      const { value, done } = await reader.read()
      buffer += decoder.decode(value, { stream: !done }).replace(/\r/g, '')
      let boundary: number
      while ((boundary = buffer.indexOf('\n\n')) >= 0) {
        const frame = buffer.slice(0, boundary); buffer = buffer.slice(boundary + 2)
        const kind = frame.split('\n').find(line => line.startsWith('event:'))?.slice(6).trim() || 'message'
        const raw = frame.split('\n').filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
        if (!raw) continue
        const data = JSON.parse(raw)
        if (kind === 'error') throw new Error((data.reason || data.message || '回答未完成') + (data.next_step ? ` 下一步：${data.next_step}` : ''))
        if (kind === 'done') return (data.data ?? data) as T
        onEvent(kind, data)
      }
      if (done) throw new Error('连接中断，请重试；未确认回答已保存')
    }
  } finally { await reader.cancel().catch(() => {}); reader.releaseLock() }
}
