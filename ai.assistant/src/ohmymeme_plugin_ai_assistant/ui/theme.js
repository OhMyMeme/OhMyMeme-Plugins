const el = id => document.getElementById(id)
const pending = new Map()
let sequence = 0

// 只向父窗口发出 SDK3 请求。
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

// 仅接受宿主主题中的合法色阶。
function applyTheme(theme) {
  for (const [name, value] of Object.entries(theme?.colors || {})) {
    if (/^--(gray|blue|red|green)-([1-9]|1[0-2])$/.test(name) && /^#[\da-f]{6}$/i.test(value)) {
      document.documentElement.style.setProperty(name, value)
    }
  }
}

// 宿主 result/error 以 request_id 匹配，初始化和广播要求 SDK 版本。
function connect(init, update) {
  let initialized = false
  window.addEventListener('message', event => {
    const data = event.data
    if (event.source !== parent || !data || typeof data !== 'object') return
    if (data.sdk === 3 && data.type === 'init' && !initialized) {
      initialized = true
      applyTheme(data.theme)
      let lastHeight = 0
      new ResizeObserver(() => {
        const height = Math.ceil(document.body.getBoundingClientRect().height)
        if (height > 0 && height !== lastHeight) {
          parent.postMessage({type: 'ui.resize', sdk: 3, height}, '*')
          lastHeight = height
        }
      }).observe(document.body)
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

// 将常见错误转成可操作的提示。
function explain(code) {
  return ({
    host_upgrade_required: '请升级宿主以使用图库识图功能。',
    privacy_confirmation_required: '请先在插件设置中确认将预览图发送到远端。',
    text_confirmation_required: '请先在插件设置中确认向远端服务或代理发送搜索文字。',
    invalid_base_url: '请填写不含凭据、查询参数或片段的 HTTP(S) 地址。',
    invalid_proxy_url: '仅支持 http:// 代理，标准库无法与代理建立 TLS 加密连接。请改用可信 HTTP 代理或清除代理。',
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
