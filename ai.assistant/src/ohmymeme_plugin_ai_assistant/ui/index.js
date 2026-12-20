const el = id => document.getElementById(id)
const setting = key => document.querySelector(`[data-setting="${key}"]`)
const pending = new Map()
let sequence = 0

// 通过 SDK3 iframe 消息调用宿主动作。
function request(type, fields) {
  return new Promise((resolve, reject) => {
    const request_id = String(++sequence)
    const timeout = setTimeout(() => {
      pending.delete(request_id)
      reject(new Error('宿主响应超时，请刷新面板检查操作结果。'))
    }, ['test-connection', 'list-models'].includes(fields.name) ? 665000 : 60000)
    pending.set(request_id, {resolve, reject, timeout})
    parent.postMessage({type, sdk: 3, request_id, ...fields}, '*')
  })
}
const call = (name, args = {}) => request('call', {name, arguments: args})

// 接收宿主广播的主题色，保持页面在主题切换后同步。
function applyTheme(theme) {
  for (const [name, value] of Object.entries(theme?.colors || {})) {
    if (/^--(gray|blue|red|green)-([1-9]|1[0-2])$/.test(name) && /^#[\da-f]{6}$/i.test(value)) document.documentElement.style.setProperty(name, value)
  }
}

// 将常见错误转成可操作的提示。
function explain(code) {
  return ({
    host_upgrade_required: '请升级宿主以使用图库识图功能。',
    privacy_confirmation_required: '请先在插件设置中确认将预览图发送到远端。',
    text_confirmation_required: '请先在插件设置中确认向远端服务或代理发送搜索文字。',
    invalid_base_url: '请填写不含凭据、查询参数或片段的 HTTP(S) 地址。',
    invalid_proxy_url: '仅支持 http:// 代理，请改用可信 HTTP 代理或清除代理。',
    invalid_model: '请填写视觉模型名称。',
    invalid_api_key: '请填写 API Key，或选择保留、清除。',
    request_failed: '无法连接，请检查服务地址、代理和超时设置。',
    invalid_response: '响应格式不兼容，请检查服务和模型。',
    empty_analysis: '模型没有返回描述或标签，请调整提示词后重试。',
    preview_failed: '请检查原图是否可读后重试。',
    analysis_failed: '请检查视觉模型和提示词后重试。',
    conflict: '图片已变化，请刷新后重试。',
    missing: '找不到图片，请刷新图库。',
    http_429: '请求过于频繁，请降低并发数后重试。',
    auth_failed: '认证失败，请检查 API Key 和代理凭据。',
    cache_write_failed: '图库修改已提交，部分缓存写入失败。',
  })[code] || (code ? `请检查配置和图片后重试（${code}）。` : '')
}

// 只接受当前父窗口的 SDK3 初始化、主题和任务消息。
function connect(init, update) {
  let initialized = false
  window.addEventListener('message', event => {
    const data = event.data
    if (event.source !== parent || !data || typeof data !== 'object') return
    if (data.sdk === 3 && data.type === 'init' && !initialized) {
      initialized = true
      const batchMode = data.contribution?.id === 'batch' && data.contribution?.point === 'menu.item'
      el('config').hidden = batchMode
      el('batch-section').hidden = !batchMode
      document.querySelector('.task').hidden = !batchMode
      el('config').disabled = false
      init(data)
    } else if (initialized && data.sdk === 3 && data.type === 'theme') {
      applyTheme(data.theme)
    } else if (initialized && data.sdk === 3 && data.type === 'background.tasks') {
      update?.(data)
    } else if (initialized && (data.sdk === undefined || data.sdk === 3)) {
      const wait = pending.get(data.request_id)
      if (!wait || !['result', 'error'].includes(data.type)) return
      pending.delete(data.request_id)
      clearTimeout(wait.timeout)
      if (data.type === 'result') wait.resolve(data.result)
      else wait.reject(new Error('操作未完成，请检查插件状态后重试。'))
    }
  })
  parent.postMessage({type: 'ready', sdk: 3}, '*')
}

const presets = {
  openai: ['https://api.openai.com/v1', 'gpt-4o-mini'],
  deepseek: ['https://api.deepseek.com/v1', 'deepseek-chat'],
  qwen: ['https://dashscope.aliyuncs.com/compatible-mode/v1', 'qwen-vl-plus'],
  ollama: ['http://127.0.0.1:11434/v1', 'llava'],
  lmstudio: ['http://127.0.0.1:1234/v1', 'llava'],
}
const secrets = ['api_key', 'proxy_url']
const controls = [...document.querySelectorAll('#config [data-setting]')]
let saved, settingsBusy = false

// 地址变化时分别重新确认图片与文字外发。
function endpoint() {
  const url = setting('base_url').value
  const local = /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(\/|$)/i.test(url)
  const proxyOp = secretOperation('proxy_url')
  const proxy = proxyOp === 'set' || (proxyOp === 'keep' && saved?.proxy_url?.configured)
  el('privacy').hidden = local && !proxy
  el('privacy_acknowledged').hidden = local
  el('changed').hidden = !saved?.api_key?.configured || url === saved.base_url || secretOperation('api_key') !== 'keep'
}
setting('base_url').addEventListener('input', () => {
  el('privacy_acknowledged').checked = false
  el('text_privacy_acknowledged').checked = false
  endpoint()
})
setting('provider_preset').addEventListener('change', event => {
  const preset = presets[event.target.value]
  if (preset) {
    setting('base_url').value = preset[0]
    setting('model').value = preset[1]
    setting('base_url').dispatchEvent(new Event('input'))
    el('models').replaceChildren()
  }
})

// 空输入保持当前值，只有明确点击清除时才生成 clear。
function secretOperation(key) {
  return document.querySelector(`[data-secret-clear="${key}"]`)?.getAttribute('aria-pressed') === 'true'
    ? 'clear'
    : setting(key).value.trim() ? 'set' : 'keep'
}

// 更新密钥状态，保存的密钥始终不回显。
function updateSecretField(key, operation = secretOperation(key)) {
  const input = setting(key)
  const clear = document.querySelector(`[data-secret-clear="${key}"]`)
  if (operation === 'clear') input.value = ''
  clear.setAttribute('aria-pressed', String(operation === 'clear'))
  clear.classList.toggle('primary', operation === 'clear')
  const configured = saved?.[key]?.configured
  el(`secret-state-${key}`).textContent = operation === 'set'
    ? (configured ? '已输入新值，保存后替换当前值' : '保存后设置此值')
    : operation === 'clear'
      ? (configured ? '保存后清除当前值' : '当前没有已保存值')
      : (configured ? '留空则保持当前值' : '当前没有已保存值，可直接输入')
  endpoint()
}
for (const key of secrets) {
  const clear = document.querySelector(`[data-secret-clear="${key}"]`)
  clear.addEventListener('click', () => {
    if (key === 'proxy_url') el('text_privacy_acknowledged').checked = false
    updateSecretField(key, 'clear')
  })
  setting(key).addEventListener('input', () => {
    clear.setAttribute('aria-pressed', 'false')
    clear.classList.remove('primary')
    updateSecretField(key)
  })
}

// 仅展示宿主返回的密钥状态。
function fill(values) {
  saved = values
  for (const input of controls) {
    const value = values[input.dataset.setting]
    if (input.dataset.type === 'secret') input.value = ''
    else if (input.type === 'checkbox') input.checked = value === true
    else input.value = Array.isArray(value) ? value.join(', ') : value ?? ''
  }
  for (const key of secrets) {
    updateSecretField(key, 'keep')
  }
  endpoint()
}

// 显式生成密钥操作和正整数分组列表。
function patchSettings() {
  const groups = setting('excluded_collection_ids')
  const ids = groups.value.trim() ? groups.value.split(/[,，]/).map(value => value.trim()) : []
  groups.setCustomValidity(ids.length <= 200 && ids.every(value => /^[1-9]\d*$/.test(value) && Number.isSafeInteger(+value)) ? '' : '请填写最多 200 个正整数，用逗号分隔。')
  setting('model').setCustomValidity(setting('model').value.trim() ? '' : '请填写模型名称。')
  if (controls.some(node => !node.reportValidity())) return null
  const values = {}
  for (const input of controls) {
    if (input.dataset.type === 'secret') continue
    values[input.dataset.setting] = input.type === 'checkbox' ? input.checked : input.dataset.type === 'integer' ? input.valueAsNumber : input.value.trim()
  }
  values.excluded_collection_ids = [...new Set(ids.map(Number))]
  for (const key of secrets) {
    const operation = secretOperation(key)
    values[key] = operation === 'set' ? {operation, value: setting(key).value.trim()} : {operation}
  }
  return values
}

// 保存成功后再测试，避免测试使用过期凭据。
async function runSettings(action) {
  if (settingsBusy || !saved) return
  const values = action === 'fetch' ? null : patchSettings()
  if (action !== 'fetch' && !values) return
  settingsBusy = true
  const previousFocus = document.activeElement
  el('config').disabled = true
  const status = el('settings-status')
  try {
    if (action === 'fetch') {
      status.textContent = '正在拉取模型…'
      const result = await call('list-models')
      if (result.error_code) throw new Error(explain(result.error_code))
      el('models').replaceChildren(...result.models.map(id => {
        const item = document.createElement('li')
        item.textContent = id
        return item
      }))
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
    settingsBusy = false
    el('config').disabled = false
    if (action === 'fetch') setting('model').focus()
    else previousFocus?.focus()
  }
}
el('save').addEventListener('click', () => runSettings('save'))
el('test').addEventListener('click', () => runSettings('test'))
el('fetch').addEventListener('click', () => runSettings('fetch'))
document.addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.isComposing && event.target.matches('#config input:not([type=checkbox])')) {
    event.preventDefault()
    runSettings('save')
  }
})

const action = 'analyze-batch'
const statusLine = el('batch-status')
let active, starting = false, submitting = false, stopping = false, refreshing = false
let failuresList = []

// 同步批处理状态和 OpenUI Task 组件的统一状态栏。
function setTaskStatus(message) {
  statusLine.textContent = message
  el('status').textContent = message
}

// 等待后台准入时同样禁止重复启动。
function render() {
  const busy = Boolean(active || starting || submitting)
  el('start').disabled = el('retry').disabled = busy
  el('cancel').disabled = !active || stopping
  el('clear').disabled = busy || refreshing
  if (busy || refreshing) el('confirm').hidden = true
  el('refresh').disabled = refreshing
  el('retry').hidden = !failuresList.length || busy
  el('progress').hidden = !busy
}

// 缓存清理不修改图库内容。
async function refresh(clear = false) {
  if (refreshing) return
  refreshing = true
  render()
  el('info').textContent = '读取统计中…'
  try {
    const prefix = clear ? `已清除 ${(await call('clear-cache')).cleared} 条缓存。` : ''
    const result = await call('stats')
    if (result.error_code) throw new Error(explain(result.error_code))
    for (const key of ['total', 'missing_description', 'untagged', 'cached']) el(key).textContent = `${{total: '图片总数', missing_description: '缺描述', untagged: '无标签', cached: '已缓存'}[key]}：${result[key].toLocaleString()}`
    el('info').textContent = prefix + '统计已排除指定分组，缓存按当前配置计算。'
  } catch (error) {
    el('info').textContent = error.message
  } finally {
    refreshing = false
    render()
  }
}

// 超过 200 个失败项时分次重试，保留未提交的失败项。
function showFailures() {
  el('failures').hidden = failuresList.length === 0
  el('failures').replaceChildren(...failuresList.map(item => {
    const li = document.createElement('li')
    li.textContent = `${item.name} · ${explain(item.error_code)}`
    return li
  }))
  el('retry').textContent = failuresList.length > 200 ? '重试前 200 个失败项' : '重试失败项'
}

// 完成时移除整个已提交批次，取消时把未处理项放到未提交队尾之后。
function settleFailures(task) {
  const cancelled = task.state === 'cancelled'
  if (task.state !== 'completed' && !cancelled) return
  const result = task.result ?? (cancelled ? task.progress ?? {} : null)
  if (!result || (result.error_code && !result.processed)) return
  if (!retrying.size) {
    if (!cancelled) failuresList = result.failed_items
    return
  }
  const remaining = failuresList.filter(item => !retrying.has(item.meme_id))
  if (cancelled) {
    const processed = new Set(result.processed_ids)
    remaining.push(...failuresList.filter(item => retrying.has(item.meme_id) && !processed.has(item.meme_id)))
  }
  failuresList = remaining.concat(result.failed_items ?? [])
}

// 后台推送只含活动任务，继续查询已接管任务直到获得终态。
async function poll(id) {
  try {
    const task = await request('task.get', {task_id: id})
    if (active !== id) return
    if (['pending', 'running'].includes(task.state)) {
      const progress = task.progress
      if (progress?.total) {
        el('progress').max = progress.total
        el('progress').value = progress.processed
        if (!stopping) setTaskStatus(`已处理 ${progress.processed}/${progress.total}，更新 ${progress.updated}，跳过 ${progress.skipped}，失败 ${progress.failed}。${progress.current_name}`)
      }
      setTimeout(() => poll(id), 750)
      return
    }
    const result = task.result
    settleFailures(task)
    setTaskStatus(task.state === 'completed' && result ? `更新 ${result.updated}，跳过 ${result.skipped}，失败 ${result.failed}。${explain(result.error_code)}` : task.state === 'cancelled' ? '任务已停止，已提交的修改保留。' : '任务失败，请检查插件和模型设置。')
    showFailures()
    active = null
    refresh()
  } catch (_) {
    if (active !== id) return
    setTaskStatus('无法读取任务状态，请重新打开面板。')
    active = null
  }
  render()
}

let retrying = new Set()
// 初始快照、后台变更和启动回执共用接管逻辑。
function adopt(task) {
  if (active || !task || task.action_id !== action) return
  active = task.task_id
  stopping = Boolean(task.cancel_requested)
  el('progress').removeAttribute('value')
  setTaskStatus(stopping ? '正在停止…' : '正在识图，关闭面板后任务仍会继续。')
  render()
  poll(active)
}
function snapshot(data) {
  starting = data.background_starting.includes(action)
  adopt(data.background_tasks.find(task => task.action_id === action))
  render()
}

// 显式重试只提交失败 ID。
async function start(retry) {
  const limit = setting('batch_limit')
  if (active || starting || submitting || (!retry && !limit.reportValidity())) return
  submitting = true
  retrying = new Set(retry ? failuresList.slice(0, 200).map(item => item.meme_id) : [])
  const args = retry ? {retry_ids: [...retrying], force: true} : {scope: el('scope').value, limit: limit.valueAsNumber, force: el('force').checked}
  render()
  setTaskStatus('正在请求启动…')
  try {
    adopt(await call(action, args))
  } catch (error) {
    setTaskStatus(error.message)
  } finally {
    submitting = false
    render()
  }
}
el('cancel').addEventListener('click', async () => {
  const id = active
  if (!id || stopping) return
  stopping = true
  render()
  setTaskStatus('正在停止，等待当前请求结束…')
  try {
    await request('task.cancel', {task_id: id})
  } catch (error) {
    if (active !== id) return
    stopping = false
    setTaskStatus(error.message)
    render()
  }
})
el('start').addEventListener('click', () => start(false))
el('retry').addEventListener('click', () => start(true))
el('refresh').addEventListener('click', () => refresh())
el('clear').addEventListener('click', () => {
  el('confirm').hidden = false
  el('back').focus()
})
el('back').addEventListener('click', () => {
  el('confirm').hidden = true
  el('clear').focus()
})
el('erase').addEventListener('click', async () => {
  await refresh(true)
  el('clear').focus()
})
connect(data => {
  fill(data.settings)
  setting('batch_limit').value = data.settings.batch_limit
  const mode = {if_empty: '仅补空描述', append: '追加描述', replace: '覆盖原描述'}
  el('policy').textContent = `${data.settings.model} · ${mode[data.settings.write_mode]}，标签合并添加。`
  snapshot(data)
  refresh()
})
