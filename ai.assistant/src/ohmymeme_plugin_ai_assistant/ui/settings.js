const presets = {
  openai: ['https://api.openai.com/v1', 'gpt-4o-mini'],
  deepseek: ['https://api.deepseek.com/v1', 'deepseek-chat'],
  qwen: ['https://dashscope.aliyuncs.com/compatible-mode/v1', 'qwen-vl-plus'],
  ollama: ['http://127.0.0.1:11434/v1', 'llava'],
  lmstudio: ['http://127.0.0.1:1234/v1', 'llava'],
}
const secrets = ['api_key', 'proxy_url']
const controls = [...document.querySelectorAll('input, select, textarea')]
const fields = controls.filter(node => !secrets.includes(node.id) && !node.id.endsWith('_op'))
let saved, busy = false

// 地址变化时分别重新确认图片与文字外发。
function endpoint() {
  const url = el('base_url').value
  const local = /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(\/|$)/i.test(url)
  const proxyOp = el('proxy_url_op').value
  const proxy = proxyOp === 'set' || (proxyOp === 'keep' && saved?.proxy_url?.configured)
  el('privacy').hidden = local && !proxy
  el('image_privacy').hidden = local
  el('changed').hidden = !saved?.api_key?.configured || url === saved.base_url || el('api_key_op').value !== 'keep'
}
el('base_url').addEventListener('input', () => {
  el('privacy_acknowledged').checked = false
  el('text_privacy_acknowledged').checked = false
  endpoint()
})
el('proxy_url').addEventListener('input', () => {
  el('text_privacy_acknowledged').checked = false
})
el('provider_preset').addEventListener('change', event => {
  const preset = presets[event.target.value]
  if (preset) {
    el('base_url').value = preset[0]
    el('model').value = preset[1]
    el('base_url').dispatchEvent(new Event('input'))
    el('models').replaceChildren()
  }
})
function updateSecretField(key) {
  const set = el(key + '_op').value === 'set'
  el(key + '_field').hidden = !set
  el(key).required = set
  if (!set) el(key).value = ''
  endpoint()
}
for (const key of secrets) {
  el(key + '_op').addEventListener('change', () => {
    if (key === 'proxy_url') el('text_privacy_acknowledged').checked = false
    updateSecretField(key)
  })
}

// 仅展示宿主返回的密钥状态。
function fill(values) {
  saved = values
  for (const node of fields) {
    const value = values[node.id]
    if (node.type === 'checkbox') node.checked = value === true
    else node.value = Array.isArray(value) ? value.join(', ') : value ?? ''
  }
  for (const key of secrets) {
    el(key + '_state').textContent = values[key]?.configured ? '已配置' : '未配置'
    el(key + '_op').value = 'keep'
    updateSecretField(key)
  }
}

// 显式生成密钥操作和正整数分组列表。
function patch() {
  const groups = el('excluded_collection_ids')
  const ids = groups.value.trim() ? groups.value.split(/[,，]/).map(s => s.trim()) : []
  groups.setCustomValidity(ids.length <= 200 && ids.every(x => /^[1-9]\d*$/.test(x) && Number.isSafeInteger(+x)) ? '' : '请填写最多 200 个正整数，用逗号分隔。')
  el('model').setCustomValidity(el('model').value.trim() ? '' : '请填写模型名称。')
  if (controls.some(node => !node.reportValidity())) return null
  const values = {}
  for (const node of fields) {
    values[node.id] = node.type === 'checkbox' ? node.checked : node.type === 'number' ? node.valueAsNumber : node.value.trim()
  }
  values.excluded_collection_ids = [...new Set(ids.map(Number))]
  for (const key of secrets) {
    const operation = el(key + '_op').value
    values[key] = operation === 'set' ? {operation, value: el(key).value} : {operation}
  }
  return values
}

// 保存成功后再测试，避免测试使用过期凭据。
async function run(action) {
  if (busy || !saved) return
  const values = action === 'fetch' ? null : patch()
  if (action !== 'fetch' && !values) return
  busy = true
  const previousFocus = document.activeElement
  const status = el('status')
  const buttons = document.querySelectorAll('button')
  for (const node of [...buttons, ...controls]) node.disabled = true
  try {
    if (action === 'fetch') {
      status.textContent = '正在拉取模型…'
      const result = await call('list-models')
      if (result.error_code) throw new Error(explain(result.error_code))
      el('models').replaceChildren(...result.models.map(id => new Option(id, id)))
      status.textContent = `已获取 ${result.models.length} 个模型，请在模型名称中选择。`
      return
    }
    status.textContent = '正在保存…'
    const result = await call('save-settings', values)
    if (!result.ok) throw new Error(result.error || explain(result.error_code))
    fill(result.settings)
    status.textContent = '设置已保存。'
    if (action === 'test') {
      status.textContent = '已保存，正在测试连接…'
      const test = await call('test-connection')
      status.textContent = test.ok ? `连接成功，耗时 ${test.latency_ms} 毫秒。${test.model_found === false ? '目录中未找到所填模型。' : ''}` : `已保存，连接失败。${explain(test.error_code)}`
    }
  } catch (error) {
    status.textContent = error.message
  } finally {
    busy = false
    for (const node of [...buttons, ...controls]) node.disabled = false
    if (action === 'fetch') el('model').focus()
    else previousFocus?.focus()
  }
}
for (const action of ['save', 'test', 'fetch']) el(action).addEventListener('click', () => run(action))
document.addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.isComposing && event.target.matches('input:not([type=checkbox])')) {
    event.preventDefault()
    run('save')
  }
})
connect(data => fill(data.settings))
