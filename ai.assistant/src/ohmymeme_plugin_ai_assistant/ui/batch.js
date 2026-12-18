const action = 'analyze-batch'
const statusLine = el('status')
let active, starting = false, submitting = false, stopping = false, refreshing = false
let failures = []

// 等待后台准入时同样禁止重复启动。
function render() {
  const busy = Boolean(active || starting || submitting)
  el('start').disabled = el('retry').disabled = busy
  el('stop').disabled = !active || stopping
  el('clear').disabled = busy || refreshing
  if (busy || refreshing) el('confirm').hidden = true
  el('refresh').disabled = refreshing
  el('retry').hidden = !failures.length || busy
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
    for (const key of ['total', 'missing_description', 'untagged', 'cached']) el(key).textContent = result[key].toLocaleString()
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
  el('failures').hidden = failures.length === 0
  el('failures').replaceChildren(...failures.map(item => {
    const li = document.createElement('li')
    li.textContent = `${item.name} · ${explain(item.error_code)}`
    return li
  }))
  el('retry').textContent = failures.length > 200 ? '重试前 200 个失败项' : '重试失败项'
}

// 完成时移除整个已提交批次，取消时把未处理项放到未提交队尾之后。
function settleFailures(task) {
  const cancelled = task.state === 'cancelled'
  if (task.state !== 'completed' && !cancelled) return
  const result = task.result ?? (cancelled ? task.progress ?? {} : null)
  if (!result || (result.error_code && !result.processed)) return
  if (!retrying.size) {
    if (!cancelled) failures = result.failed_items
    return
  }
  const remaining = failures.filter(item => !retrying.has(item.meme_id))
  if (cancelled) {
    const processed = new Set(result.processed_ids)
    remaining.push(...failures.filter(item => retrying.has(item.meme_id) && !processed.has(item.meme_id)))
  }
  failures = remaining.concat(result.failed_items ?? [])
}

// 后台推送只含活动任务，继续查询已接管任务直到获得终态。
async function poll(id) {
  try {
    const task = await request('task.get', {task_id: id})
    if (active !== id) return
    if (['pending', 'running'].includes(task.state)) {
      const p = task.progress
      if (p?.total) {
        el('progress').max = p.total
        el('progress').value = p.processed
        if (!stopping) statusLine.textContent = `已处理 ${p.processed}/${p.total}，更新 ${p.updated}，跳过 ${p.skipped}，失败 ${p.failed}。${p.current_name}`
      }
      setTimeout(() => poll(id), 750)
      return
    }
    const result = task.result
    settleFailures(task)
    if (task.state === 'completed' && result) {
      statusLine.textContent = `更新 ${result.updated}，跳过 ${result.skipped}，失败 ${result.failed}。${explain(result.error_code)}`
    } else {
      statusLine.textContent = task.state === 'cancelled' ? '任务已停止，已提交的修改保留。' : '任务失败，请检查插件和模型设置。'
    }
    showFailures()
    active = null
    refresh()
  } catch (error) {
    if (active !== id) return
    statusLine.textContent = '无法读取任务状态，请重新打开面板。'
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
  statusLine.textContent = stopping ? '正在停止…' : '正在识图，关闭面板后任务仍会继续。'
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
  if (active || starting || submitting || (!retry && !el('limit').reportValidity())) return
  submitting = true
  retrying = new Set(retry ? failures.slice(0, 200).map(item => item.meme_id) : [])
  const args = retry ? {retry_ids: [...retrying], force: true} : {
    scope: el('scope').value, limit: el('limit').valueAsNumber, force: el('force').checked,
  }
  render()
  statusLine.textContent = '正在请求启动…'
  try {
    adopt(await call(action, args))
  } catch (error) {
    statusLine.textContent = error.message
  } finally {
    submitting = false
    render()
  }
}
el('stop').addEventListener('click', async () => {
  const id = active
  if (!id || stopping) return
  stopping = true
  render()
  statusLine.textContent = '正在停止，等待当前请求结束…'
  try {
    await request('task.cancel', {task_id: id})
  } catch (error) {
    if (active !== id) return
    stopping = false
    statusLine.textContent = error.message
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
  el('limit').value = data.settings.batch_limit
  const mode = {if_empty: '仅补空描述', append: '追加描述', replace: '覆盖原描述'}
  el('policy').textContent = `${data.settings.model} · ${mode[data.settings.write_mode]}，标签合并添加。`
  snapshot(data)
  refresh()
}, snapshot)
