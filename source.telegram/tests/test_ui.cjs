const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

// 仅用内存 DOM、消息与时钟桩执行插件脚本，不启动浏览器或子进程。
function harness() {
  const elements = new Map();
  const html = fs.readFileSync(path.join(__dirname, '../src/ohmymeme_plugin_telegram/ui/index.html'), 'utf8');
  function node() {
    return { value: '', textContent: '', checked: false, disabled: false, style: {},
      hidden: true, open: false, listeners: new Map(), children: [], parentElement: {},
      classList: { toggle() {} }, focus() { this.focused = true; },
      click() { return this.listeners.get('click')?.(); },
      replaceWith(other) { elements.set(other.id, other); },
      removeAttribute(name) { delete this[name]; },
      append(...items) { this.children.push(...items); },
      addEventListener(name, callback) { this.listeners.set(name, callback); },
      replaceChildren() { this.children = []; },
      appendChild(item) { this.children.push(item); } };
  }
  for (const [, id] of html.matchAll(/\sid="([^"]+)"/g)) elements.set(id, node());
  for (const [attr] of html.matchAll(/data-(?:secret-op|setting)="[^"]+"/g)) elements.set(`[${attr}]`, node());
  const messages = [];
  const timers = new Map();
  let timerId = 0;
  let receive;
  const parent = { postMessage(value) { messages.push(JSON.parse(JSON.stringify(value))); } };
  const sandbox = {
    parent,
    document: { getElementById: id => elements.get(id), createElement: node,
      querySelector: key => elements.get(key), documentElement: { style: {} } },
    window: { addEventListener(name, callback) { assert.equal(name, 'message'); receive = callback; } },
    setTimeout(callback, delay) { const id = ++timerId; timers.set(id, { callback, delay }); return id; },
    clearTimeout(id) { timers.delete(id); },
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,
    '../src/ohmymeme_plugin_telegram/ui/index.js'), 'utf8'), sandbox);
  const deliver = (data, source = parent) => receive({ data, source });
  const latest = (type, name) => messages.findLast(m => m.type === type && (!name || m.name === name));
  const reply = (request, result, source = parent) => deliver({ type: 'result', request_id: request.request_id, result }, source);
  const reject = (request, error) => deliver({ type: 'error', request_id: request.request_id, error });
  const click = id => elements.get(id).listeners.get('click')();
  const initialize = (settings = {}) => deliver({ type: 'init', sdk: 3, settings });
  const pollTick = () => {
    const entry = [...timers.entries()].find(([, timer]) => timer.delay === 300);
    assert.ok(entry, '应仅为活动任务安排后续轮询');
    timers.delete(entry[0]);
    return entry[1].callback();
  };
  return { elements, messages, timers, parent, deliver, latest, reply, reject,
    click, initialize, pollTick };
}

// 等待跨 vm 的 Promise 微任务，不使用实际延时或网络。
async function settle() { for (let index = 0; index < 8; index++) await Promise.resolve(); }
async function ready(h, settings = {}) {
  h.initialize({ tdata_path: 'saved-grant', ...settings });
  h.reply(h.latest('call', 'inspect'), { path: 'authorized-tdata', valid: true, candidates: [] });
  await settle();
}

// 模拟父 ExtensionSlot 的任务信封，身份和代次由父窗口校验。
function task(task_id, values = {}) {
  return { task_id, plugin_id: 'source.telegram', action_id: 'import', generation: 7,
    state: 'running', result: null, progress: {}, error: '', ...values };
}

async function start(h, id = 'task-one', password = 'once') {
  h.elements.get('passcode').value = password;
  const starting = h.click('start');
  const saved = h.latest('call', 'save-settings');
  assert.ok(saved);
  assert.equal(h.elements.get('passcode').value, '');
  assert.equal(Object.hasOwn(saved.arguments, 'passcode'), false);
  h.reply(saved, {});
  await settle();
  const imported = h.latest('call', 'import');
  assert.equal(imported.arguments.passcode, password);
  h.reply(imported, task(id));
  await starting;
  await settle();
  return h.latest('task.get');
}

test('SDK3 ready/init 仅接受当前父窗口，错误版本不初始化', () => {
  const h = harness();
  assert.deepEqual(h.messages, [{ type: 'ready', sdk: 3 }]);
  h.deliver({ type: 'init', sdk: 3, settings: { tdata_path: 'forged' } }, {});
  h.deliver({ type: 'init', sdk: 1, settings: { tdata_path: 'old' } });
  assert.equal(h.elements.get('tdata').value, '');
  h.initialize({ tdata_path: 'fixture-tdata', convert_webm: false, ffmpeg_path: 'chosen-tool' });
  assert.equal(h.elements.get('tdata').value, '已选择，重新选择可更改');
  assert.equal(h.elements.get('convert').checked, false);
  assert.equal(h.elements.get('ffmpeg').value, '已选择，重新选择可更改');
  assert.equal(h.elements.get('config').disabled, false);
  assert.equal(h.elements.get('tool-settings').hidden, true);
  assert.deepEqual(h.latest('call', 'inspect').arguments, {});
  h.initialize({ tdata_path: 'duplicate' });
  assert.equal(h.elements.get('tdata').value, '已选择，重新选择可更改');
});

test('仅匹配父窗口 request_id，读取 task.progress 的数字和中文 message', async () => {
  const h = harness();
  await ready(h);
  h.elements.get('passcode').value = 'ephemeral';
  const starting = h.click('start');
  const saved = h.latest('call', 'save-settings');
  h.reply(saved, {}, {});
  h.deliver({ type: 'result', request_id: 'unknown', result: {} });
  await settle();
  assert.equal(h.latest('call', 'import'), undefined);
  h.reply(saved, {});
  await settle();
  h.reply(h.latest('call', 'import'), task('owned'));
  await starting;
  const get = h.latest('task.get');
  assert.equal(get.task_id, 'owned');
  h.reply(get, task('owned', { progress: { status: 'decrypting', progress: 42,
    message: '正在解密: 42/100', elapsed_s: 5 } }));
  await settle();
  assert.equal(h.elements.get('progress').value, 42);
  assert.equal(h.elements.get('status').textContent, '正在解密: 42/100');
  assert.match(h.elements.get('elapsed').textContent, /已用 5秒/);
  assert.equal(h.elements.get('config').disabled, true);
  const polling = h.pollTick();
  h.reply(h.latest('task.get'), task('owned', { state: 'failed', error: 'RemoteError',
    progress: { status: 'error', progress: 42, error_code: 'no_ffmpeg', error: '请选择工具文件' } }));
  await polling;
  assert.equal(h.elements.get('error').textContent, '[no_ffmpeg] 请选择工具文件');
  assert.equal(h.elements.get('config').disabled, false);
  assert.equal(h.elements.get('tool-settings').hidden, false);
  assert.equal(h.latest('call', 'pick-tool'), undefined);
  const picking = h.click('tool');
  h.reply(h.latest('call', 'pick-tool'), { grant_id: 'ffmpeg-grant', display_path: 'fixture-tool' });
  await picking;
  const next = await start(h, 'tool-retry', '');
  assert.equal(next.task_id, 'tool-retry');
  assert.deepEqual(h.latest('call', 'save-settings').arguments, { ffmpeg_path: 'ffmpeg-grant', convert_webm: true, output_format: 'webp', quality: 'standard' });
});

test('缺目录时提示候选位置，选择后自动检测且旧结果无法覆盖', async () => {
  const h = harness();
  h.initialize();
  h.elements.get('source').value = 'local';
  h.elements.get('source').listeners.get('change')();
  h.reply(h.latest('call', 'inspect'), { valid: false, error: '请选择 tdata 目录。', candidates: ['<fixture>'] });
  await settle();
  assert.equal(h.elements.get('candidates').children[0].textContent, '<fixture>');
  assert.equal(h.elements.get('suggestions').hidden, false);
  assert.equal(h.elements.get('start').disabled, true);
  assert.equal(h.latest('call', 'pick-path'), undefined);
  const checking = h.click('inspect');
  const old = h.latest('call', 'inspect');
  h.elements.get('passcode').value = 'old-directory-only';
  const picking = h.click('pick');
  h.reply(h.latest('call', 'pick-path'), { grant_id: 'new-grant', display_path: 'new' });
  await picking;
  assert.equal(h.elements.get('passcode').value, '');
  const current = h.latest('call', 'inspect');
  assert.deepEqual(current.arguments, { tdata_path: 'new-grant' });
  h.reply(current, { valid: true, path: 'new', candidates: [] });
  h.reply(old, { valid: true, path: 'old', candidates: [] });
  await checking;
  assert.equal(h.elements.get('tdata').value, 'new');
  assert.equal(h.elements.get('suggestions').hidden, true);
  assert.equal(h.latest('call', 'save-settings'), undefined);
  assert.equal(h.latest('call', 'pick-tool'), undefined);
  await start(h);
  assert.deepEqual(h.latest('call', 'save-settings').arguments, { tdata_path: 'new-grant', convert_webm: true, output_format: 'webp', quality: 'standard' });
});

test('连续保存/开始使用当前选项，任务密码及时清空且不复用于下次', async () => {
  const h = harness();
  await ready(h, { tdata_path: 'first', convert_webm: true });
  const first = await start(h);
  h.reply(first, task('task-one', { state: 'completed', result: {
    status: 'done', progress: 100, message: '导入完成', imported: 1 } }));
  await settle();
  h.elements.get('tdata').value = 'second';
  h.elements.get('convert').checked = false;
  h.elements.get('ffmpeg').value = 'chosen-file';
  const second = await start(h, 'task-two', '');
  const saved = h.latest('call', 'save-settings');
  assert.deepEqual(saved.arguments, { convert_webm: false, output_format: 'webp', quality: 'standard' });
  assert.equal(second.task_id, 'task-two');
  assert.equal(h.elements.get('passcode').value, '');
  const ids = h.messages.filter(m => m.request_id).map(m => m.request_id);
  assert.equal(new Set(ids).size, ids.length);
});

test('保存或启动失败均清空瞬时密码且不提前启动导入', async () => {
  for (const failure of ['save-settings', 'import']) {
    const h = harness();
    await ready(h);
    h.elements.get('passcode').value = 'do-not-retain';
    const starting = h.click('start');
    const saved = h.latest('call', 'save-settings');
    if (failure === 'save-settings') h.reject(saved, '配置保存失败');
    else {
      h.reply(saved, {});
      await settle();
      h.reject(h.latest('call', 'import'), '任务启动失败');
    }
    await starting;
    assert.equal(h.elements.get('passcode').value, '');
    assert.equal(h.elements.get('config').disabled, false);
    assert.match(h.elements.get('error').textContent, /失败/);
    if (failure === 'save-settings') assert.equal(h.latest('call', 'import'), undefined);
  }
});

test('task.cancel 保持当前任务归属，直到 task.get 确认取消后才允许新任务', async () => {
  const h = harness();
  await ready(h);
  const get = await start(h, 'cancel-owned');
  const cancelling = h.click('cancel');
  const cancel = h.latest('task.cancel');
  assert.equal(cancel.task_id, 'cancel-owned');
  h.reply(cancel, task('cancel-owned', { cancel_requested: true }));
  await cancelling;
  assert.equal(h.elements.get('config').disabled, true);
  assert.equal(h.messages.filter(m => m.type === 'task.get').length, 1);
  h.reply(get, task('cancel-owned', { cancel_requested: true,
    progress: { status: 'converting', progress: 10, message: '正在取消' } }));
  await settle();
  const polling = h.pollTick();
  h.reply(h.latest('task.get'), task('cancel-owned', { state: 'cancelled' }));
  await polling;
  assert.equal(h.elements.get('status').textContent, '已取消');
  assert.equal(h.elements.get('config').disabled, false);
  assert.equal(h.elements.get('cancel').disabled, true);
});

async function online(h, button, action_id, result) {
  const operation = h.click(button);
  const saved = h.latest('call', 'save-settings');
  h.reply(saved, {});
  await settle();
  const call = h.latest('call', action_id);
  const id = `online-${call.request_id}`;
  h.reply(call, task(id, { action_id }));
  await operation;
  h.reply(h.latest('task.get'), task(id, { action_id, state: 'completed', result }));
  await settle();
  return call.arguments;
}

test('预览保留行号和多行文本，选择变动计算数量，修改输入清空旧预览', async () => {
  const h = harness();
  h.initialize({ bot_token: { configured: true } });
  const get = id => h.elements.get(id);
  assert.equal(h.latest('call', 'inspect'), undefined);
  get('text').value = 'pack1\nbad!\npack2';
  get('text').listeners.get('input')();
  const args = await online(h, 'preview', 'preview-packs', {
    packs: [{ name: 'pack1', title: '<test>', count: 2, animated: 1, video: 0 },
      { name: 'pack2', title: '第二包', count: 8, animated: 0, video: 3 }],
    invalid_lines: [2], errors: [{ name: 'other', code: 'network_error' }], error_code: '',
  });
  assert.deepEqual(args, { text: 'pack1\nbad!\npack2' });
  assert.match(get('issues').textContent, /第 2 行.*other/);
  assert.match(get('selected').textContent, /10 张/);
  assert.equal(get('tags').checked, false);
  const [box, title] = get('packs').children[0].children[0].children;
  assert.match(title.textContent, /<test>/);
  box.checked = false;
  box.listeners.get('change')();
  assert.equal(get('all').indeterminate, true);
  assert.match(get('selected').textContent, /8 张/);
  get('all').checked = false;
  get('all').listeners.get('change')();
  assert.equal(get('import-packs').disabled, true);
  get('all').checked = true;
  get('all').listeners.get('change')();
  assert.equal(get('import-packs').disabled, false);
  get('text').listeners.get('input')();
  assert.equal(get('packs').children.length, 0);
  assert.equal(get('import-packs').hidden, true);
});

test('保存仅传显式密钥操作，初始化与失败时不回显秘密', async () => {
  const h = harness();
  h.initialize({ bot_token: { configured: true, value: 'must-not-show' }, output_format: 'gif', quality: 'small' });
  const get = id => h.elements.get(id);
  const token = get('[data-setting="bot_token"]');
  const op = get('[data-secret-op="bot_token"]');
  assert.equal(token.value, '');
  assert.equal(token.disabled, true);
  op.value = 'set';
  op.listeners.get('change')();
  token.value = 'test-secret';
  get('[data-secret-op="proxy_url"]').value = 'clear';
  const save = h.click('save');
  const request = h.latest('call', 'save-settings');
  assert.deepEqual(request.arguments, { output_format: 'gif', quality: 'small', convert_webm: true,
    bot_token: { operation: 'set', value: 'test-secret' }, proxy_url: { operation: 'clear' } });
  assert.equal(token.value, '');
  h.reject(request, 'test-secret');
  await save;
  assert.doesNotMatch(get('error').textContent, /test-secret/);
  assert.equal(token.value, '');
});

test('按包汇总后只重试失败序号，沿用原批次和标签意图，新任务默认关闭标签', async () => {
  const h = harness();
  h.initialize({ bot_token: { configured: true } });
  const get = id => h.elements.get(id);
  get('text').value = 'one\ntwo';
  await online(h, 'preview', 'preview-packs', { packs: ['one', 'two'].map(name => ({ name, count: 3, animated: 1, video: 0 })) });
  assert.deepEqual(h.latest('call', 'save-settings').arguments.bot_token, { operation: 'keep' });
  get('tags').checked = true;
  const retry = { two: { digest: 'snapshot', indices: [3] } };
  const batch = { id: 'same-batch', nested: { group: 4 } };
  const args = await online(h, 'import-packs', 'import-packs', {
    retry, batch, totals: { imported: 3, linked: 1, already_member: 1, failed: 1 },
    packs: [{ name: 'two', failed: 1, failures: [{ index: 3, code: 'no_ffmpeg' }] }],
  });
  assert.deepEqual(args, { names: ['one', 'two'], include_tags: true });
  assert.match(get('report').textContent, /第 3 张.*FFmpeg/);
  assert.match(get('status').textContent, /新增 3.*复用 1.*组内已有 1/);
  assert.equal(get('tags').checked, false);
  assert.equal(get('retry').hidden, false);
  const next = await online(h, 'retry', 'import-packs', { packs: [], totals: { linked: 1 }, retry: {} });
  assert.deepEqual(next, { names: ['two'], include_tags: true, retry, batch });
  assert.equal(get('retry').hidden, true);
  const fresh = await online(h, 'import-packs', 'import-packs', { packs: [], totals: {}, retry: {} });
  assert.equal(fresh.include_tags, false);
});

test('仅接管当前父窗口且已声明后台的任务，轮询异常保留任务身份并可重连', async () => {
  const h = harness();
  const row = task('owned', { action_id: 'import-packs' });
  h.deliver({ type: 'init', sdk: 3, plugin: { generation: 7 }, actions: [{ id: 'import-packs', background: true }],
    background_starting: ['import-packs'], background_tasks: [task('private'), { ...row, generation: 6 }] });
  assert.equal(h.elements.get('config').disabled, true);
  const update = { type: 'background.tasks', sdk: 3, background_tasks: [row] };
  h.deliver(update, {});
  assert.equal(h.latest('task.get'), undefined);
  h.deliver(update);
  h.reject(h.latest('task.get'), 'unavailable');
  await settle();
  assert.equal(h.elements.get('reconnect').hidden, false);
  h.click('reconnect');
  assert.equal(h.latest('task.get').task_id, 'owned');
  h.reply(h.latest('task.get'), { ...row, progress: { name: 'test', linked: 2 } });
  await settle();
  assert.match(h.elements.get('status').textContent, /test.*复用 2/);
  const tick = h.pollTick();
  h.reply(h.latest('task.get'), { ...row, state: 'completed', result: { totals: { imported: 2 }, packs: [] } });
  await tick;
  assert.equal(h.elements.get('config').disabled, false);
});

async function runAccountTask(h, trigger, action_id, result, { save = true } = {}) {
  const operation = typeof trigger === 'function' ? trigger() : h.click(trigger);
  if (save) {
    const saved = h.latest('call', 'save-settings');
    h.reply(saved, {});
    await settle();
  }
  const call = h.latest('call', action_id);
  assert.ok(call, `应调用 ${action_id}`);
  const id = `acc-${call.request_id}`;
  h.reply(call, task(id, { action_id }));
  await operation;
  h.reply(h.latest('task.get'), task(id, { action_id, state: 'completed', result }));
  await settle();
  return call.arguments;
}

test('未配置 Bot Token 时 keep 保存保持连接区展开，invalid_retry 清空重试', async () => {
  const h = harness();
  h.initialize({ bot_token: { configured: false } });
  const get = id => h.elements.get(id);
  assert.equal(get('connection').open, true);
  const saving = h.click('save');
  const req = h.latest('call', 'save-settings');
  assert.deepEqual(req.arguments.bot_token, { operation: 'keep' });
  h.reply(req, { bot_token: { configured: false } });
  await saving;
  assert.equal(get('connection').open, true);

  get('text').value = 'one';
  await online(h, 'preview', 'preview-packs', { packs: [{ name: 'one', count: 2, animated: 0, video: 0 }] });
  await online(h, 'import-packs', 'import-packs', {
    retry: { one: { digest: 'd', indices: [1] } },
    batch: { name: 'TG-1', include_tags: false, groups: {} },
    totals: { failed: 1 },
    packs: [{ name: 'one', failed: 1, failures: [{ index: 1, code: 'network_error' }] }],
  });
  assert.equal(get('retry').hidden, false);
  await online(h, 'retry', 'import-packs', { packs: [], totals: {}, retry: {}, batch: {}, error_code: 'invalid_retry' });
  assert.equal(get('retry').hidden, true);
  assert.match(get('error').textContent, /重新预览/);
});

test('账号设置独立于 Bot Token，保存 api_id 与受保护密钥，不读写会话字段', async () => {
  const h = harness();
  h.initialize({
    api_id: '12345',
    api_hash: { configured: true, value: 'must-not-leak-hash' },
    proxy_url: { configured: false, value: 'must-not-leak-proxy' },
    account_session: 'must-not-read-session',
    account_pending_auth: 'must-not-read-pending',
  });
  const get = id => h.elements.get(id);
  assert.equal(get('source').value, 'account');
  assert.equal(h.latest('call', 'inspect'), undefined);
  assert.deepEqual(h.latest('call', 'account-status').arguments, {});
  h.reply(h.latest('call', 'account-status'), { configured: true, authorized: false, pending_stage: '', error_code: '' });
  await settle();
  assert.equal(get('api-id').value, '12345');
  assert.equal(get('[data-setting="api_hash"]').value, '');
  assert.equal(get('[data-setting="api_hash"]').disabled, true);
  assert.equal(get('secret-state-api_hash').textContent, '已配置');
  assert.equal(get('secret-state-proxy_url').textContent, '未配置');
  assert.match(get('account-state').textContent, /已配置/);
  for (const node of h.elements.values()) {
    for (const field of [node.value, node.textContent]) {
      assert.doesNotMatch(String(field || ''), /must-not-leak|must-not-read/);
    }
  }

  get('api-id').value = ' 67890 ';
  get('api-id').listeners.get('input')();
  get('[data-secret-op="api_hash"]').value = 'set';
  get('[data-secret-op="api_hash"]').listeners.get('change')();
  get('[data-setting="api_hash"]').value = 'new-api-hash';
  get('[data-secret-op="proxy_url"]').value = 'set';
  get('[data-secret-op="proxy_url"]').listeners.get('change')();
  get('[data-setting="proxy_url"]').value = 'socks5://127.0.0.1:1080';
  const saving = h.click('account-save');
  const saved = h.latest('call', 'save-settings');
  assert.deepEqual(saved.arguments, {
    convert_webm: true,
    output_format: 'webp',
    quality: 'standard',
    api_id: '67890',
    api_hash: { operation: 'set', value: 'new-api-hash' },
    proxy_url: { operation: 'set', value: 'socks5://127.0.0.1:1080' },
  });
  assert.equal(Object.hasOwn(saved.arguments, 'bot_token'), false);
  assert.equal(Object.hasOwn(saved.arguments, 'account_session'), false);
  assert.equal(Object.hasOwn(saved.arguments, 'account_pending_auth'), false);
  assert.equal(get('[data-setting="api_hash"]').value, '');
  assert.equal(get('[data-setting="proxy_url"]').value, '');
  h.reply(saved, { api_id: '67890', api_hash: { configured: true }, proxy_url: { configured: true } });
  await settle();
  h.reply(h.latest('call', 'account-status'), { configured: true, authorized: false, pending_stage: '', error_code: '' });
  await saving;
  assert.equal(get('secret-state-api_hash').textContent, '已配置');
  assert.equal(get('secret-state-proxy_url').textContent, '已配置');
});

test('账号登录流（验证码与 2FA）瞬时参数立即清空，失败不泄露凭据', async () => {
  const h = harness();
  h.initialize({ api_id: '100', api_hash: { configured: true } });
  const get = id => h.elements.get(id);
  h.reply(h.latest('call', 'account-status'), { configured: true, authorized: false, pending_stage: '', error_code: '' });
  await settle();
  assert.equal(get('account-login-title').parentElement.hidden, false);
  assert.equal(get('account-browse-title').parentElement.hidden, true);

  get('phone').value = '+10005550101';
  const failing = h.click('send-code');
  assert.equal(get('phone').value, '');
  const failSave = h.latest('call', 'save-settings');
  assert.equal(Object.hasOwn(failSave.arguments, 'phone'), false);
  h.reject(failSave, '+10005550101');
  await failing;
  assert.equal(get('phone').value, '');
  assert.doesNotMatch(get('error').textContent, /10005550101/);

  get('phone').value = '+10005550101';
  const sendArgs = await runAccountTask(h, 'send-code', 'account-send-code', { status: 'code_sent', error_code: '' });
  assert.deepEqual(sendArgs, { phone: '+10005550101' });
  assert.equal(get('phone').value, '');
  assert.equal(get('auth-code-field').hidden, false);
  assert.equal(get('auth-password-field').hidden, true);

  assert.equal(get('submit-code').disabled, true);
  get('auth-code').value = ' 12345 ';
  get('auth-code').listeners.get('input')();
  assert.equal(get('submit-code').disabled, false);
  const codeArgs = await runAccountTask(h, () => get('auth-code').listeners.get('keydown')({ key: 'Enter' }),
    'account-sign-in', { status: 'password_required', error_code: 'password_required' });
  assert.deepEqual(codeArgs, { code: '12345' });
  assert.equal(get('auth-code').value, '');
  assert.equal(get('auth-code-field').hidden, true);
  assert.equal(get('auth-password-field').hidden, false);
  assert.match(get('error').textContent, /两步验证/);

  get('auth-password').value = ' my-2fa-pass ';
  const passArgs = await runAccountTask(h, 'submit-password', 'account-sign-in', { status: 'authorized', error_code: '' });
  assert.deepEqual(passArgs, { password: ' my-2fa-pass ' });
  assert.equal(get('auth-password').value, '');
  assert.equal(get('account-login-title').parentElement.hidden, true);
  assert.equal(get('account-browse-title').parentElement.hidden, false);
  assert.equal(get('account-logout').hidden, false);
});

test('账号退出区分本地会话已清除与远程撤销失败', async () => {
  const h = harness();
  h.initialize({ api_id: '100', api_hash: { configured: true } });
  const get = id => h.elements.get(id);
  h.reply(h.latest('call', 'account-status'), { configured: true, authorized: true, pending_stage: '', error_code: '' });
  await settle();
  const saveCountBefore = h.messages.filter(m => m.name === 'save-settings').length;
  const logoutArgs = await runAccountTask(h, 'account-logout', 'account-logout',
    { logged_out: true, remote_revoked: false, error_code: 'network_error' }, { save: false });
  assert.deepEqual(logoutArgs, {});
  assert.equal(h.messages.filter(m => m.name === 'save-settings').length, saveCountBefore);
  assert.equal(get('account-logout').hidden, true);
  assert.equal(get('account-login-title').parentElement.hidden, false);
  assert.match(get('status').textContent, /本地会话已清除.*远端授权撤销失败/);
  assert.match(get('error').textContent, /网络连接失败/);

  await runAccountTask(h, () => {
    get('phone').value = '+10005550102';
    return h.click('send-code');
  }, 'account-send-code', { status: 'code_sent', error_code: '' });
  await runAccountTask(h, () => {
    get('auth-code').value = '99999';
    return h.click('submit-code');
  }, 'account-sign-in', { status: 'authorized', error_code: '' });
  await runAccountTask(h, 'account-logout', 'account-logout',
    { logged_out: true, remote_revoked: true, error_code: '' }, { save: false });
  assert.match(get('status').textContent, /本地会话与远端授权均已清除/);
  assert.equal(get('error').textContent, '');
});

test('账号列表支持已安装/归档/全部/远程搜索与刷新，导入及重试绑定来源与原批次', async () => {
  const h = harness();
  h.initialize({ api_id: '100', api_hash: { configured: true } });
  const get = id => h.elements.get(id);
  h.reply(h.latest('call', 'account-status'), { configured: true, authorized: true, pending_stage: '', error_code: '' });
  await settle();

  const installedArgs = await runAccountTask(h, 'account-load', 'account-list-packs', {
    packs: [{ name: 'cat_pack', title: '猫猫', count: 5, archived: false }], error_code: '',
  });
  assert.deepEqual(installedArgs, { scope: 'installed', query: '' });
  assert.equal(get('account-load').textContent, '刷新列表');
  assert.match(get('packs').children[0].children[0].children[1].textContent, /猫猫.*5 张.*已安装/);

  get('account-scope').value = 'archived';
  get('account-scope').listeners.get('change')();
  assert.equal(get('packs').children.length, 0);
  const archivedArgs = await runAccountTask(h, 'account-load', 'account-list-packs', {
    packs: [{ name: 'old_pack', title: '归档包', count: 3, archived: true }], error_code: '',
  });
  assert.deepEqual(archivedArgs, { scope: 'archived', query: '' });
  assert.match(get('packs').children[0].children[0].children[1].textContent, /归档包.*3 张.*已归档/);

  get('account-scope').value = 'all';
  get('account-scope').listeners.get('change')();
  const allArgs = await runAccountTask(h, 'account-load', 'account-list-packs', {
    packs: [
      { name: 'cat_pack', title: '猫猫', count: 5, archived: false },
      { name: 'old_pack', title: '归档包', count: 3, archived: true },
    ],
    error_code: '',
  });
  assert.deepEqual(allArgs, { scope: 'all', query: '' });
  assert.equal(get('packs').children.length, 2);

  get('account-scope').value = 'search';
  get('account-scope').listeners.get('change')();
  assert.equal(get('account-query-field').hidden, false);
  assert.equal(get('account-load').disabled, true);
  get('account-query').value = '  cat  ';
  get('account-query').listeners.get('input')();
  assert.equal(get('account-load').disabled, false);
  const searchArgs = await runAccountTask(h, 'account-load', 'account-list-packs', {
    packs: [
      { name: 's1', title: '<Cat1>', count: 4, archived: false },
      { name: 's2', title: 'Cat2', count: 6, archived: false },
    ],
    error_code: '',
  });
  assert.deepEqual(searchArgs, { scope: 'search', query: 'cat' });
  assert.equal(get('tags').checked, false);

  const [box1] = get('packs').children[0].children[0].children;
  box1.checked = false;
  box1.listeners.get('change')();
  assert.equal(get('all').indeterminate, true);
  assert.match(get('selected').textContent, /1\/2 个包，共 6 张/);
  get('tags').checked = true;

  const retry = { s2: { digest: 'd2', indices: [2], folder: 'Cat2', allocated: ['Cat2'] } };
  const batch = { name: 'TG-2026-12-17-120000', include_tags: true, groups: { s2: 'tok' }, source: 'account' };
  const importArgs = await runAccountTask(h, 'import-packs', 'account-import-packs', {
    packs: [{ name: 's2', imported: 5, failed: 1, failures: [{ index: 2, code: 'import_failed' }] }],
    totals: { imported: 5, failed: 1 },
    retry,
    batch,
    error_code: '',
  });
  assert.deepEqual(importArgs, { names: ['s2'], include_tags: true });
  assert.equal(get('tags').checked, false);
  assert.match(get('report').textContent, /图库提交失败，请检查原分组是否仍存在并重试/);
  assert.equal(get('retry').hidden, false);

  const retryCallArgs = await runAccountTask(h, 'retry', 'account-import-packs', {
    packs: [{ name: 's2', imported: 1 }],
    totals: { imported: 1 },
    retry: {},
    batch,
    error_code: '',
  });
  assert.deepEqual(retryCallArgs, { names: ['s2'], include_tags: true, retry, batch });
  assert.equal(get('retry').hidden, true);
});

test('切换入口清空其他来源的包与重试数据，并忽略过期异步状态', async () => {
  const h = harness();
  h.initialize({ bot_token: { configured: true } });
  const get = id => h.elements.get(id);
  get('text').value = 'link_pack';
  await online(h, 'preview', 'preview-packs', { packs: [{ name: 'link_pack', count: 2, animated: 0, video: 0 }] });
  await online(h, 'import-packs', 'import-packs', {
    retry: { link_pack: { digest: 'd', indices: [1] } },
    batch: { name: 'TG-1', include_tags: false, groups: {} },
    totals: { failed: 1 },
    packs: [{ name: 'link_pack', failed: 1, failures: [{ index: 1, code: 'network_error' }] }],
  });
  assert.equal(get('retry').hidden, false);

  get('source').value = 'account';
  get('source').listeners.get('change')();
  assert.equal(get('packs').children.length, 0);
  assert.equal(get('retry').hidden, true);
  assert.equal(get('import-packs').hidden, true);
  const staleStatus = h.latest('call', 'account-status');

  get('source').value = 'links';
  get('source').listeners.get('change')();
  h.reply(staleStatus, { configured: true, authorized: true, pending_stage: '', error_code: '' });
  await settle();
  assert.equal(get('source').value, 'links');
  assert.equal(get('account-browse-title').parentElement.hidden, true);
  assert.equal(get('retry').hidden, true);
});

test('所有账号任务均可取消，仅导入类后台任务被接管，非导入任务不接管', async () => {
  const h = harness();
  const nonBg = task('list-task', { action_id: 'account-list-packs' });
  const accBg = task('acc-bg', { action_id: 'account-import-packs' });
  h.deliver({
    type: 'init',
    sdk: 3,
    plugin: { generation: 7 },
    actions: [
      { id: 'account-list-packs', background: true },
      { id: 'account-import-packs', background: true },
    ],
    background_tasks: [nonBg],
  });
  assert.equal(h.latest('task.get'), undefined);
  assert.equal(h.elements.get('source').value, 'links');

  h.deliver({ type: 'background.tasks', sdk: 3, background_tasks: [accBg] });
  assert.equal(h.elements.get('source').value, 'account');
  assert.equal(h.latest('task.get').task_id, 'acc-bg');
  h.reply(h.latest('task.get'), { ...accBg, state: 'completed', result: { totals: { imported: 2 }, packs: [], retry: {}, batch: {}, error_code: '' } });
  await settle();
  assert.match(h.elements.get('status').textContent, /新增 2/);
  h.reply(h.latest('call', 'account-status'), { configured: true, authorized: true, pending_stage: '', error_code: '' });
  await settle();

  const loading = h.click('account-load');
  h.reply(h.latest('call', 'save-settings'), {});
  await settle();
  const listCall = h.latest('call', 'account-list-packs');
  h.reply(listCall, task('cancel-list', { action_id: 'account-list-packs' }));
  await loading;
  assert.equal(h.elements.get('cancel').disabled, false);
  const cancelling = h.click('cancel');
  assert.equal(h.latest('task.cancel').task_id, 'cancel-list');
  h.reply(h.latest('task.cancel'), task('cancel-list', { action_id: 'account-list-packs', cancel_requested: true }));
  await cancelling;
  h.reply(h.latest('task.get'), task('cancel-list', { action_id: 'account-list-packs', state: 'cancelled' }));
  await settle();
  assert.equal(h.elements.get('status').textContent, '已取消');
  assert.equal(h.elements.get('config').disabled, false);
});

test('覆盖全部稳定报错文案与 retry_after，不回显不可信错误原文', async () => {
  const h = harness();
  h.initialize({ api_id: '100', api_hash: { configured: true } });
  const get = id => h.elements.get(id);
  h.reply(h.latest('call', 'account-status'), { configured: true, authorized: true, pending_stage: '', error_code: '' });
  await settle();

  const expected = {
    no_telethon: /Telethon/,
    no_socks_proxy: /SOCKS/,
    invalid_api_credentials: /API ID.*API Hash/,
    invalid_proxy: /代理地址/,
    unsupported_proxy: /代理协议/,
    invalid_phone: /手机号/,
    phone_banned: /封禁/,
    invalid_code: /验证码/,
    code_expired: /验证码已过期/,
    password_required: /两步验证/,
    invalid_password: /两步验证密码/,
    auth_expired: /验证已过期/,
    unauthorized: /重新登录/,
    session_revoked: /注销/,
    invalid_query: /关键词/,
    rate_limited: /频繁.*1分30秒/,
    network_error: /网络/,
    server_error: /服务暂时不可用/,
    request_failed: /请求失败/,
    unsupported_set: /暂不支持/,
    grouped_import_unsupported: /升级宿主/,
    invalid_retry: /重新预览/,
    pack_changed: /已变更/,
    ffmpeg_unsupported: /libvpx-vp9/,
    media_timeout: /超时/,
    invalid_tgs: /TGS/,
    webm_decode_failed: /WebM/,
    invalid_import_result: /有效结果/,
    import_failed: /图库提交失败，请检查原分组是否仍存在并重试/,
  };

  for (const [code, pattern] of Object.entries(expected)) {
    const startReq = h.click('account-load');
    h.reply(h.latest('call', 'save-settings'), {});
    await settle();
    const call = h.latest('call', 'account-list-packs');
    const id = `err-${call.request_id}`;
    h.reply(call, task(id, { action_id: 'account-list-packs' }));
    await startReq;
    const result = code === 'rate_limited'
      ? { packs: [], error_code: code, retry_after: 90 }
      : { packs: [], error_code: code };
    h.reply(h.latest('task.get'), task(id, {
      action_id: 'account-list-packs',
      state: 'completed',
      error: 'RAW_UNTRUSTED_EXCEPTION',
      result,
    }));
    await settle();
    assert.match(get('error').textContent, pattern, `错误码 ${code} 文案不匹配: ${get('error').textContent}`);
    assert.doesNotMatch(get('error').textContent, /RAW_UNTRUSTED_EXCEPTION/);
    if (['unauthorized', 'session_revoked'].includes(code)) {
      assert.equal(get('account-login-title').parentElement.hidden, false);
      await runAccountTask(h, () => {
        get('phone').value = '+10005550109';
        return h.click('send-code');
      }, 'account-send-code', { status: 'code_sent', error_code: '' });
      await runAccountTask(h, () => {
        get('auth-code').value = '55555';
        return h.click('submit-code');
      }, 'account-sign-in', { status: 'authorized', error_code: '' });
    }
  }
});
