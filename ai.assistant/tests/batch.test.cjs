const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const vm = require('node:vm')

// 用真实批量脚本和可控的宿主回包验证启动及终态的队列变化。
async function queue() {
  const nodes = new Map()
  function el(id) {
    if (!nodes.has(id)) nodes.set(id, {
      addEventListener(type, callback) {
        this[type] = async () => {
          await callback()
          // 点击启动后，首轮 task.get 在独立 Promise 中完成。
          await new Promise(resolve => setImmediate(resolve))
        }
      },
      replaceChildren(...children) { this.rows = children.map(row => row.textContent) },
      reportValidity: () => true,
      removeAttribute() {},
    })
    return nodes.get(id)
  }
  const failed = meme_id => ({ meme_id, name: String(meme_id), error_code: 'failed' })
  const initial = Array.from({length: 202}, (_, index) => failed(index + 1))
  let task = {state: 'completed', result: {processed: 202, failed_items: initial, error_code: ''}}
  let submitted
  const source = readFileSync(join(__dirname, '../src/ohmymeme_plugin_ai_assistant/ui/batch.js'), 'utf8')
  vm.runInNewContext(source, {
    el, document: {createElement: () => ({})}, explain: code => code,
    connect() {},
    async call(name, args) {
      if (name === 'stats') return {total: 0, missing_description: 0, untagged: 0, cached: 0}
      submitted = args
      if (!task) throw new Error('denied')
      return {task_id: 'job', action_id: name}
    },
    request: async () => task,
  })
  const rows = () => el('failures').rows
  await el('start').click()
  const original = rows()
  assert.equal(original.length, 202)
  async function submit(reply, button = 'retry') {
    task = reply
    await el(button).click()
    return Array.from(submitted.retry_ids ?? [])
  }
  return {submit, original, rows, failed}
}

test('启动被拒、任务失败及零处理门禁均保留 202 项队列', async () => {
  const {submit, original, rows} = await queue()
  await submit(null, 'start')
  assert.deepEqual(rows(), original)
  for (const reply of [null, {state: 'failed', result: {processed: 10, failed_items: []}},
    {state: 'completed', result: {processed: 0, error_code: 'privacy_confirmation_required', failed_items: []}}]) {
    assert.equal((await submit(reply)).length, 200)
    assert.deepEqual(rows(), original)
  }
})

test('已删除或排除的前 200 项完成后，下一轮处理第 201 和 202 项', async () => {
  const {submit, rows} = await queue()
  const completed = {state: 'completed', result: {processed: 0, processed_ids: [], failed_items: [], error_code: ''}}
  assert.equal((await submit(completed)).length, 200)
  assert.deepEqual(rows(), ['201 · failed', '202 · failed'])
  assert.deepEqual(await submit(completed), [201, 202])
  assert.deepEqual(rows(), [])
})

test('中途取消按终态或进度轮转，未提交队尾优先于未处理和新失败项', async () => {
  for (const field of ['result', 'progress']) {
    const {submit, rows, failed} = await queue()
    const partial = {processed: 199, processed_ids: Array.from({length: 199}, (_, i) => i + 1), failed_items: [failed(2)], error_code: ''}
    await submit({state: 'cancelled', result: null, [field]: partial})
    assert.deepEqual(rows(), ['201 · failed', '202 · failed', '200 · failed', '2 · failed'])
    assert.deepEqual(await submit({state: 'completed', result: {processed: 4, failed_items: [failed(202)], error_code: ''}}), [201, 202, 200, 2])
    assert.deepEqual(rows(), ['202 · failed'])
  }
})
