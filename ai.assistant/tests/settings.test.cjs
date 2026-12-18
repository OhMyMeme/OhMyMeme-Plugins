const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const vm = require('node:vm')

// 从真实设置页读取表单字段，使用合成宿主初始化和保存在无浏览器环境中验证。
function settingsPage() {
  const ui = join(__dirname, '../src/ohmymeme_plugin_ai_assistant/ui')
  const html = readFileSync(join(ui, 'settings.html'), 'utf8')
  const nodes = new Map()
  function el(id) {
    if (!nodes.has(id)) nodes.set(id, {
      id, value: '', checked: false, hidden: false,
      get valueAsNumber() { return Number(this.value) },
      listeners: {},
      addEventListener(type, callback) { this.listeners[type] = callback },
      dispatchEvent(event) { return this.listeners[event.type]?.({target: this}) },
      replaceChildren() {}, setCustomValidity() {}, reportValidity: () => true,
      focus() {},
    })
    return nodes.get(id)
  }
  const controls = [...html.matchAll(/<(input|select|textarea)\b([^>]*)>/g)].map(([, tag, attrs]) => {
    const id = attrs.match(/\bid="([^"]+)"/)[1]
    const node = el(id)
    node.type = attrs.match(/\btype="([^"]+)"/)?.[1] || tag
    return node
  })
  const schema = JSON.parse(readFileSync(join(ui, '../settings.schema.json'), 'utf8'))
  const defaults = Object.fromEntries(Object.entries(schema.properties).map(([key, spec]) => [key, spec.default]))
  let initialize, submitted
  const context = vm.createContext({
    el, Event, explain: code => code,
    document: {
      querySelectorAll: selector => selector === 'button' ? ['save', 'test', 'fetch'].map(el) : controls,
      addEventListener() {},
    },
    connect: callback => { initialize = callback },
    async call(name, values) {
      assert.equal(name, 'save-settings')
      submitted = values
      return {ok: true, settings: {
        ...values, api_key: {configured: false}, proxy_url: {configured: values.proxy_url.operation === 'set'},
      }}
    },
  })
  vm.runInContext(readFileSync(join(ui, 'settings.js'), 'utf8'), context)
  return {
    el,
    init: values => initialize({settings: {...defaults, api_key: {configured: false}, proxy_url: {configured: false}, ...values}}),
    save: async () => { await el('save').dispatchEvent(new Event('click')); return submitted },
  }
}

test('旧图片同意不会勾选文本同意，保存时两项独立读写', async () => {
  const {el, init, save} = settingsPage()
  init({privacy_acknowledged: true, text_privacy_acknowledged: undefined})
  assert.equal(el('privacy_acknowledged').checked, true)
  assert.equal(el('text_privacy_acknowledged').checked, false)
  el('privacy_acknowledged').checked = false
  el('text_privacy_acknowledged').checked = true
  const patch = await save()
  assert.equal(patch.privacy_acknowledged, false)
  assert.equal(patch.text_privacy_acknowledged, true)
  assert.equal(el('text_privacy_acknowledged').checked, true)
})

test('切换端点清除两项授权，改变代理重新确认文字授权', () => {
  const {el, init} = settingsPage()
  init({privacy_acknowledged: true, text_privacy_acknowledged: true})
  el('base_url').value = 'http://localhost:11434/v1'
  el('base_url').dispatchEvent(new Event('input'))
  assert.equal(el('privacy').hidden, true)
  assert.equal(el('privacy_acknowledged').checked, false)
  assert.equal(el('text_privacy_acknowledged').checked, false)
  el('proxy_url_op').value = 'set'
  el('proxy_url_op').dispatchEvent(new Event('change'))
  assert.equal(el('privacy').hidden, false)
  assert.equal(el('image_privacy').hidden, true)
  el('text_privacy_acknowledged').checked = true
  el('proxy_url').value = 'http://proxy.invalid'
  el('proxy_url').dispatchEvent(new Event('input'))
  assert.equal(el('text_privacy_acknowledged').checked, false)
  init({base_url: 'http://localhost:11434/v1', proxy_url: {configured: true}, text_privacy_acknowledged: true})
  assert.equal(el('privacy').hidden, false)
  assert.equal(el('text_privacy_acknowledged').checked, true)
  el('proxy_url_op').value = 'clear'
  el('proxy_url_op').dispatchEvent(new Event('change'))
  assert.equal(el('text_privacy_acknowledged').checked, false)
  assert.equal(el('privacy').hidden, true)
})
