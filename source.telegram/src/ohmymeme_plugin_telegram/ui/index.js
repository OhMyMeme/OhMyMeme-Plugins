'use strict';
const el = id => document.getElementById(id);
const pending = new Map();
let sequence = 0;
let initialized = false;
let taskId = null;
let pollTimer = null;
let polling = false;
let busy = false;
let detecting = false;
let checkingAccount = false;
let revision = 0;
let validDirectory = false;
let action = '';
let cancelling = false;
let retryArgs = null;
let includeTags = false;
let packs = [];
let packsSource = '';
let accountPacksLoaded = false;
let apiIdDirty = false;
let starting = false;
let background = new Set();
let activeBackground = [];
let generation;
const BACKGROUND_ACTIONS = new Set(['import', 'import-packs', 'account-import-packs']);
const secretConfigured = { bot_token: false, api_hash: false, proxy_url: false };
let accountState = { loaded: false, configured: false, authorized: false, pending_stage: '', error_code: '' };

const currentSource = () => el('source').value || 'links';
const local = () => currentSource() === 'local';
const account = () => currentSource() === 'account';
const links = () => currentSource() === 'links';
const accountScope = () => el('account-scope').value || 'installed';
const secrets = ['bot_token', 'api_hash', 'proxy_url'].map(key => ({
  key,
  input: document.querySelector(`[data-setting="${key}"]`),
  op: document.querySelector(`[data-secret-op="${key}"]`),
}));

// OpenUI 的单行输入会丢失粘贴的换行，沿用标签与控件 ID。
const text = document.createElement('textarea');
text.id = 'text';
text.rows = 4;
text.placeholder = el('text').placeholder;
text.autocomplete = 'off';
text.spellcheck = false;
Object.assign(text.style, {
  font: 'inherit', color: 'inherit', background: 'var(--gray-1)',
  border: '1px solid var(--gray-7)', borderRadius: 'var(--radius-sm)', padding: '6px 10px',
  width: '100%', minWidth: '0', resize: 'vertical',
});
el('text').replaceWith(text);
el('account-state').style.flex = '1 1 160px';
for (const id of ['selected', 'status', 'elapsed', 'report']) el(id).style.fontVariantNumeric = 'tabular-nums';
const changes = {};
const terminal = new Set(['completed', 'failed', 'cancelled', 'succeeded', 'done', 'error']);

const pendingLabels = {
  'preview-packs': '正在预览贴纸包…',
  'import-packs': '正在导入贴纸包…',
  'account-send-code': '正在发送验证码…',
  'account-sign-in': '正在验证 Telegram 账号…',
  'account-logout': '正在退出 Telegram 账号…',
  'account-list-packs': '正在获取贴纸包列表…',
  'account-import-packs': '正在导入账号贴纸包…',
  import: '准备导入',
};

const errors = new Map(Object.entries({
  invalid_token: '请设置有效的 Bot Token',
  no_telethon: '插件缺少 Telethon 依赖，请安装完整插件包',
  no_socks_proxy: '插件缺少 SOCKS 代理依赖，请安装完整插件包或改用 HTTP 代理',
  no_httpx_socks: '插件缺少代理依赖，请安装完整插件包或停用代理',
  invalid_api_credentials: 'API ID 或 API Hash 无效，请检查后重新设置',
  invalid_proxy: '代理地址无效，请检查格式后重新设置',
  unsupported_proxy: '不支持当前代理协议，请改用 HTTP、HTTPS 或 SOCKS5 代理',
  invalid_phone: '手机号格式无效，请包含国家区号后重试',
  phone_banned: '该手机号已被 Telegram 封禁，请更换账号后重试',
  invalid_code: '验证码不正确，请核对后重新输入',
  code_expired: '验证码已过期，请重新发送验证码',
  password_required: '账号已开启两步验证，请输入两步验证密码',
  invalid_password: '两步验证密码不正确，请重新输入',
  auth_expired: '本次登录验证已过期，请重新发送验证码',
  session_revoked: '账号会话已在其他设备注销，请重新登录',
  invalid_query: '搜索关键词无效，请修改关键词后重试',
  rate_limited: '请求过于频繁，请稍后再试',
  network_error: '网络连接失败，请检查网络或代理后重试',
  server_error: 'Telegram 服务暂时不可用，请稍后再试',
  request_failed: '请求失败，请检查输入与设置后重试',
  invalid_name: '贴纸包短名无效',
  invalid_selection: '请重新选择贴纸包',
  unsupported_set: '暂不支持这类贴纸包，请选择普通贴纸包',
  grouped_import_unsupported: '当前宿主不支持分组导入，请升级宿主后重试',
  invalid_retry: '重试信息已失效，请重新预览贴纸包',
  pack_changed: '贴纸包内容已变更，请重新预览',
  no_ffmpeg: '请先选择 FFmpeg',
  ffmpeg_unsupported: '所选 FFmpeg 缺少 libvpx-vp9 解码器，请重新选择 FFmpeg',
  no_rlottie: '插件缺少 TGS 渲染组件，请安装完整插件包',
  no_pillow: '插件缺少 Pillow 图片处理组件，请安装完整插件包',
  invalid_tgs: 'TGS 文件损坏或包含不支持的资源，请跳过或重试',
  invalid_image: '图片文件损坏，请检查源文件后重试',
  unsupported_media: '无法识别媒体格式，请跳过该贴纸',
  media_limit: '贴纸超过处理上限，请尝试降低转换质量',
  media_timeout: '媒体处理超时，可降低转换质量或稍后重试',
  invalid_media_options: '动图格式或质量设置无效，请重新选择',
  webm_decode_failed: 'WebM 解码失败，请检查 FFmpeg 或跳过视频贴纸',
  tgs_render_failed: 'TGS 渲染失败，请稍后重试',
  media_encode_failed: '动图编码失败，请尝试切换动图格式或质量',
  media_io_error: '无法读取或写入临时图片，请稍后重试',
  workspace_error: '无法写入临时工作区文件，请稍后重试',
  rejected: '图库未接收该图片，请检查格式或大小限制',
  invalid_import_result: '图库未返回有效结果，请稍后重试',
  import_failed: '图库提交失败，请检查原分组是否仍存在并重试',
}));

// 每个请求只匹配自己的返回值，不调用旧的专属 Bridge。
function request(type, values = {}) {
  const request_id = String(++sequence);
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => { pending.delete(request_id); reject(new Error('宿主响应超时，请重试')); }, 60000);
    pending.set(request_id, { resolve, reject, timeout });
    parent.postMessage({ type, request_id, ...values }, '*');
  });
}
const call = (name, args = {}) => request('call', { name, arguments: args });

// 仅返回可信的错误文案，不回显后端异常原文或凭据。
function reason(code) {
  if (code === 'unauthorized') {
    const isAccountContext = action.startsWith('account-') || (action === '' && account());
    return isAccountContext ? 'Telegram 账号未登录或授权已失效，请重新登录' : 'Bot Token 验证失败，请重新设置';
  }
  return errors.get(code) || '处理失败，请检查设置后重试';
}
function formatError(code, retryAfter) {
  const base = reason(code);
  const wait = Number(retryAfter);
  if (Number.isFinite(wait) && wait > 0) return `${base}（请等待 ${duration(wait)} 后重试）`;
  return base;
}
const counts = row => `新增 ${row.imported || 0} · 复用 ${row.linked || 0} · 组内已有 ${row.already_member || 0} · 拒绝 ${row.rejected || 0} · 失败 ${row.failed || 0}`;

// 瞬时验证参数提交、失败或切换来源时立即清空。
function clearTransientInputs() {
  el('passcode').value = '';
  el('phone').value = '';
  el('auth-code').value = '';
  el('auth-password').value = '';
}
function clearPacks() {
  packs = [];
  packsSource = '';
  accountPacksLoaded = false;
  el('packs').replaceChildren();
  el('issues').textContent = '';
  el('tags').checked = false;
}

function accountStateLabel() {
  if (checkingAccount) return '正在读取账号状态…';
  if (!accountState.loaded) return '等待读取账号状态';
  if (!accountState.configured) return 'API 凭据未配置';
  if (accountState.authorized) return 'API 凭据已配置 · 账号已登录';
  if (accountState.pending_stage === 'code') return 'API 凭据已配置 · 等待输入验证码';
  if (accountState.pending_stage === 'password') return 'API 凭据已配置 · 等待输入两步验证密码';
  return 'API 凭据已配置 · 尚未登录';
}

// 任务未确认结束前不允许再次启动，轮询失败保留任务身份。
function updateControls() {
  const mode = currentSource();
  const isLocal = mode === 'local';
  const isLinks = mode === 'links';
  const isAccount = mode === 'account';
  const scope = accountScope();
  const isSearch = scope === 'search';
  const activePacks = packsSource === mode ? packs : [];
  const selected = activePacks.filter(pack => pack.box.checked);
  const hasRetry = Boolean(retryArgs && retryArgs.source === mode && (!isAccount || !accountState.loaded || accountState.authorized));

  el('config').disabled = !initialized || busy || starting || taskId !== null;
  el('cancel').disabled = taskId === null || cancelling;
  el('inspect').disabled = detecting;

  el('connection').hidden = !isLinks;
  el('connection').parentElement.hidden = !isLinks;
  el('account-connection').hidden = !isAccount;
  el('account-connection').parentElement.hidden = !isAccount;
  el('proxy-settings').hidden = isLocal;
  el('suggestions').parentElement.hidden = !isLocal;
  el('tags-note').parentElement.hidden = isLocal || !activePacks.length;

  el('account-state').textContent = accountStateLabel();
  el('account-retry').hidden = !isAccount || checkingAccount || accountState.loaded;
  el('account-logout').hidden = !isAccount || !accountState.authorized;
  el('account-login-title').parentElement.hidden = !isAccount || accountState.authorized;
  el('account-browse-title').parentElement.hidden = !isAccount || !accountState.authorized;
  el('auth-code-field').hidden = !isAccount || accountState.authorized || accountState.pending_stage !== 'code';
  el('auth-password-field').hidden = !isAccount || accountState.authorized || accountState.pending_stage !== 'password';
  el('send-code').disabled = checkingAccount || !el('phone').value.trim();
  el('send-code').classList.toggle('primary', !accountState.pending_stage);
  el('submit-code').disabled = accountState.pending_stage !== 'code' || !el('auth-code').value.trim();
  el('submit-password').disabled = accountState.pending_stage !== 'password' || !el('auth-password').value;

  el('account-query-field').hidden = !isSearch;
  el('account-load').disabled = !accountState.authorized || checkingAccount || (isSearch && !el('account-query').value.trim());
  el('account-load').textContent = accountPacksLoaded ? '刷新列表' : (isSearch ? '搜索贴纸包' : '获取贴纸包');
  el('account-load').classList.toggle('primary', !activePacks.length);

  el('start').hidden = !isLocal;
  el('start').disabled = detecting || !validDirectory;
  el('tool-settings').hidden = isLocal && !el('convert').checked;
  el('preview').disabled = !text.value.trim();
  el('preview').classList.toggle('primary', !activePacks.length);

  el('all').checked = !!activePacks.length && selected.length === activePacks.length;
  el('all').indeterminate = !!selected.length && selected.length < activePacks.length;
  el('selected').textContent = `已选 ${selected.length}/${activePacks.length} 个包，共 ${selected.reduce((n, p) => n + p.count, 0)} 张`;
  el('import-packs').hidden = isLocal || !activePacks.length || (isAccount && !accountState.authorized);
  el('import-packs').disabled = !selected.length || (isAccount && !accountState.authorized);
  el('tags').disabled = isLocal || !selected.length || (isAccount && !accountState.authorized);
  el('retry').hidden = isLocal || !hasRetry;
  if (!taskId) {
    el('destination').textContent = isLocal
      ? '导入到本次 TG 时间分组下的「本地缓存」。'
      : '按导入时间创建 TG 分组，每个贴纸包单独建组。';
  }
}

// 只以 DOM 文本呈现来源数据，不插入外部 HTML 或图片。
function renderPacks(list, source) {
  el('packs').replaceChildren();
  el('tags').checked = false;
  packsSource = list.length ? source : '';
  packs = list.map(pack => {
    const item = document.createElement('li');
    const label = document.createElement('label');
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = true;
    box.addEventListener('change', updateControls);
    label.className = 'check';
    label.style.minHeight = '28px';
    const title = document.createElement('span');
    const count = Number(pack.count) || 0;
    if (source === 'account') {
      const badge = pack.archived ? ' · 已归档' : (accountScope() !== 'search' ? ' · 已安装' : '');
      title.textContent = `${pack.title || pack.name}（${pack.name}） · ${count} 张${badge}`;
    } else {
      title.textContent = `${pack.title || pack.name}（${pack.name}） · ${count} 张，动画 ${pack.animated || 0}，视频 ${pack.video || 0}`;
    }
    label.append(box, title);
    item.appendChild(label);
    el('packs').appendChild(item);
    return { ...pack, count, box };
  });
}

function preview(result) {
  renderPacks(result.packs || [], 'links');
  const issues = (result.errors || []).map(row => `${row.name}：${reason(row.code)}`);
  if (result.invalid_lines?.length) issues.unshift(`第 ${result.invalid_lines.join('、')} 行无法识别，请改用贴纸包链接或短名`);
  el('issues').textContent = issues.join('。');
  updateControls();
}

function applyAccountErrorEffects(code) {
  if (code === 'invalid_api_credentials') el('account-connection').open = true;
  if (['invalid_proxy', 'unsupported_proxy'].includes(code)) el('proxy-settings').open = true;
  if (['code_expired', 'auth_expired'].includes(code)) accountState = { ...accountState, pending_stage: '' };
  if (['unauthorized', 'session_revoked'].includes(code)) {
    accountState = { ...accountState, loaded: true, authorized: false, pending_stage: '', error_code: code };
    if (packsSource === 'account') clearPacks();
    if (retryArgs?.source === 'account') retryArgs = null;
  }
}

function finishOnline(result) {
  if (action === 'account-send-code') {
    clearTransientInputs();
    if (result.status === 'code_sent' && !result.error_code) {
      el('progress').value = 100;
      accountState = { ...accountState, loaded: true, configured: true, authorized: false, pending_stage: 'code', error_code: '' };
      el('account-connection').open = false;
      el('status').textContent = '验证码已发送，请输入收到的验证码。';
      el('error').textContent = '';
      el('auth-code').focus();
      return;
    }
    el('status').textContent = '发送验证码失败';
    failure(formatError(result.error_code, result.retry_after));
    applyAccountErrorEffects(result.error_code);
    return;
  }

  if (action === 'account-sign-in') {
    clearTransientInputs();
    if (result.status === 'authorized' && !result.error_code) {
      el('progress').value = 100;
      accountState = { loaded: true, configured: true, authorized: true, pending_stage: '', error_code: '' };
      el('account-connection').open = false;
      el('status').textContent = 'Telegram 账号已登录，可获取贴纸包列表。';
      el('error').textContent = '';
      return;
    }
    if (result.status === 'password_required') {
      el('progress').value = 100;
      accountState = { ...accountState, loaded: true, configured: true, authorized: false, pending_stage: 'password', error_code: result.error_code || '' };
      el('status').textContent = '账号已开启两步验证，请输入两步验证密码。';
      if (result.error_code) failure(formatError(result.error_code, result.retry_after));
      else el('error').textContent = '';
      el('auth-password').focus();
      return;
    }
    if (result.status === 'code_required') {
      accountState = { ...accountState, loaded: true, configured: true, authorized: false, pending_stage: 'code', error_code: result.error_code || '' };
      el('status').textContent = '请重新输入登录验证码。';
      if (result.error_code) failure(formatError(result.error_code, result.retry_after));
      else el('error').textContent = '';
      el('auth-code').focus();
      return;
    }
    el('status').textContent = '账号登录未完成';
    failure(formatError(result.error_code, result.retry_after));
    applyAccountErrorEffects(result.error_code);
    return;
  }

  if (action === 'account-logout') {
    clearTransientInputs();
    if (result.logged_out) {
      el('progress').value = 100;
      accountState = { ...accountState, loaded: true, authorized: false, pending_stage: '', error_code: result.error_code || '' };
      if (packsSource === 'account') clearPacks();
      if (retryArgs?.source === 'account') retryArgs = null;
      if (result.remote_revoked) {
        el('status').textContent = '已退出 Telegram 账号，本地会话与远端授权均已清除。';
        el('error').textContent = '';
      } else {
        el('status').textContent = '本地会话已清除，但远端授权撤销失败，请在 Telegram 设备管理中手动注销。';
        failure(result.error_code ? formatError(result.error_code, result.retry_after) : '远端授权撤销失败，本地会话已清除。');
      }
      return;
    }
    el('status').textContent = '退出账号失败';
    failure(formatError(result.error_code, result.retry_after));
    return;
  }

  if (action === 'account-list-packs') {
    if (result.error_code) {
      el('status').textContent = '获取贴纸包失败';
      failure(formatError(result.error_code, result.retry_after));
      applyAccountErrorEffects(result.error_code);
      return;
    }
    el('progress').value = 100;
    renderPacks(result.packs || [], 'account');
    accountPacksLoaded = true;
    el('error').textContent = '';
    el('status').textContent = packs.length
      ? `已加载 ${packs.length} 个贴纸包`
      : (accountScope() === 'search' ? '未找到匹配的贴纸包。' : '当前分类下没有贴纸包。');
    return;
  }

  if (result.error_code) {
    el('status').textContent = '任务未完成';
    failure(formatError(result.error_code, result.retry_after));
    if (['invalid_retry', 'pack_changed'].includes(result.error_code)) retryArgs = null;
    if (action === 'account-import-packs') applyAccountErrorEffects(result.error_code);
    else if (['invalid_proxy', 'unsupported_proxy'].includes(result.error_code)) el('proxy-settings').open = true;
    return;
  }
  el('progress').value = 100;
  if (action === 'preview-packs') {
    preview(result);
    el('status').textContent = packs.length ? `已找到 ${packs.length} 个贴纸包` : '没有可导入的贴纸包，请检查输入。';
    return;
  }
  el('status').textContent = `本次处理完成 · ${counts(result.totals || {})}`;
  el('report').textContent = (result.packs || []).map(pack => {
    const failed = (pack.failures || []).map(f => `${f.index ? `第 ${f.index} 张` : '整包'} ${reason(f.code)}`);
    return [`${pack.title || pack.name} · ${counts(pack)}`, ...failed].join('\n');
  }).join('\n\n');
  const names = Object.keys(result.retry || {});
  const tags = typeof result.batch?.include_tags === 'boolean' ? result.batch.include_tags : includeTags;
  const origin = action === 'account-import-packs' ? 'account' : 'links';
  retryArgs = names.length && result.batch
    ? { source: origin, action, names, retry: result.retry, batch: result.batch, include_tags: tags }
    : null;
  if (retryArgs) el('retry').textContent = `重试失败项（${names.length} 个包${tags ? '，含标签' : ''}）`;
  el('tags').checked = false;
}

// 只将可信文本写入 textContent，密码与凭据不会放入配置或进度。
function failure(error) { el('error').textContent = error.message || String(error); }
function duration(seconds) {
  const value = Math.max(0, Math.round(seconds || 0));
  return value >= 60 ? Math.floor(value / 60) + '分' + value % 60 + '秒' : value + '秒';
}
function showProgress(progress) {
  const pct = Math.max(0, Math.min(100, Number(progress.progress) || 0));
  if (progress.progress == null && action !== 'import') el('progress').removeAttribute('value');
  else el('progress').value = pct;
  const fallback = pendingLabels[action] || '正在处理…';
  const status = progress.message || (progress.name ? `${progress.name} · ${counts(progress)}` : (action === 'import' && progress.status ? progress.status : fallback));
  if (el('status').textContent !== status) el('status').textContent = status;
  el('error').textContent = action === 'import' && progress.error ? (progress.error_code ? '[' + progress.error_code + '] ' : '') + progress.error : '';
  const elapsed = Number(progress.elapsed_s) || 0;
  el('elapsed').textContent = elapsed ? '已用 ' + duration(elapsed) + (pct > 0 && pct < 100 && !['done', 'error', 'cancelled'].includes(progress.status) ? ' · 预计剩余 ' + duration((100 - pct) / pct * elapsed) : '') : '';
}

// 仅当前活动任务串行轮询；终态再释放启动按钮。
async function poll() {
  if (!taskId || polling) return;
  const current = taskId;
  polling = true;
  el('reconnect').hidden = true;
  try {
    const task = await request('task.get', { task_id: current });
    if (current !== taskId) return;
    if (task.task_id !== current || task.action_id !== action || task.plugin_id !== 'source.telegram' ||
        (generation !== undefined && task.generation !== generation)) throw new Error('任务身份不匹配，请重新获取状态');
    const progress = task.result || task.progress || {};
    cancelling = task.cancel_requested === true || task.cancellable === false;
    showProgress(progress);
    if (terminal.has(task.state)) {
      const finishedAction = action;
      if (['no_tdata', 'invalid_tdata'].includes(progress.error_code)) validDirectory = false;
      if (task.state === 'cancelled') {
        el('status').textContent = progress.name ? `已取消 · ${progress.name} · ${counts(progress)}` : '已取消';
      } else if (['failed', 'error'].includes(task.state) || task.error) {
        el('status').textContent = '任务失败';
        if (finishedAction !== 'import' && progress.error_code) {
          failure(formatError(progress.error_code, progress.retry_after));
          if (['invalid_retry', 'pack_changed'].includes(progress.error_code)) retryArgs = null;
          if (finishedAction.startsWith('account-')) applyAccountErrorEffects(progress.error_code);
        } else if (!el('error').textContent) {
          failure('任务失败，请检查设置后重试。');
        }
      } else if (finishedAction !== 'import' && task.result) {
        finishOnline(task.result);
      }
      if (el('progress').value !== 100 && finishedAction !== 'import') el('progress').value = 0;
      activeBackground = activeBackground.filter(row => row.task_id !== current);
      taskId = null;
      clearTransientInputs();
      if (finishedAction === 'account-import-packs' && account() && !accountState.loaded) {
        void refreshAccountStatus({ keepStatus: true, keepError: true });
      }
    } else {
      pollTimer = setTimeout(poll, 300);
    }
  } catch (error) {
    failure(error);
    el('reconnect').hidden = false;
  } finally {
    polling = false;
    adoptBackground();
    updateControls();
  }
}

// 配置操作保持顺序，防止选择、保存与启动互相覆盖。
async function configured(operation) {
  if (!initialized || busy || starting || taskId) return;
  busy = true;
  el('error').textContent = '';
  updateControls();
  try { await operation(); } catch (error) { failure(error); }
  finally { busy = false; adoptBackground(); updateControls(); }
}

async function pickPath() {
  const result = await call('pick-path');
  if (result.cancelled) return;
  if (!result.grant_id) throw new Error(result.error || '请选择有效目录。');
  changes.tdata_path = result.grant_id;
  el('tdata').value = result.display_path || '已授权';
  el('passcode').value = '';
  void inspect();
}

async function inspect() {
  const current = ++revision;
  detecting = true;
  validDirectory = false;
  el('suggestions').hidden = true;
  el('status').textContent = '正在检测 tdata 目录…';
  el('error').textContent = '';
  updateControls();
  try {
    const result = await call('inspect', changes.tdata_path ? { tdata_path: changes.tdata_path } : {});
    if (current !== revision) return;
    validDirectory = result.valid;
    if (validDirectory) el('tdata').value = result.path;
    el('status').textContent = validDirectory ? 'tdata 目录已就绪。' : result.error;
    el('candidates').replaceChildren();
    for (const path of result.candidates || []) {
      const item = document.createElement('li');
      item.textContent = path;
      el('candidates').appendChild(item);
    }
    el('suggestions').hidden = !result.candidates?.length;
  } catch {
    if (current !== revision) return;
    el('status').textContent = '无法检测当前目录。';
    failure('请重新选择 tdata 目录。');
  } finally {
    if (current === revision) { detecting = false; updateControls(); }
  }
}

function applyAccountStatus(result, { keepStatus = false, keepError = false } = {}) {
  const configuredState = result?.configured === true;
  const authorized = result?.authorized === true;
  const stage = ['code', 'password'].includes(result?.pending_stage) ? result.pending_stage : '';
  const errorCode = typeof result?.error_code === 'string' ? result.error_code : '';
  accountState = { loaded: true, configured: configuredState, authorized, pending_stage: authorized ? '' : stage, error_code: errorCode };
  el('account-connection').open = !configuredState || errorCode === 'invalid_api_credentials';
  if (errorCode) {
    if (!keepError) failure(formatError(errorCode));
    if (['invalid_proxy', 'unsupported_proxy'].includes(errorCode)) el('proxy-settings').open = true;
  }
  if (!keepStatus && !taskId) {
    if (!configuredState) el('status').textContent = '请先填写并保存 Telegram API ID 与 API Hash。';
    else if (authorized) el('status').textContent = 'Telegram 账号已登录，可获取贴纸包列表。';
    else if (stage === 'code') el('status').textContent = '请输入 Telegram 收到的登录验证码。';
    else if (stage === 'password') el('status').textContent = '请输入 Telegram 两步验证密码。';
    else el('status').textContent = '请输入手机号发送验证码登录 Telegram 账号。';
  }
}

// 仅查询本地账号配置与会话状态，不发起网络请求。
async function refreshAccountStatus({ keepStatus = false, keepError = false } = {}) {
  const current = ++revision;
  checkingAccount = true;
  if (!keepError) el('error').textContent = '';
  updateControls();
  try {
    const result = await call('account-status', {});
    if (current !== revision || !account()) return;
    applyAccountStatus(result, { keepStatus, keepError });
  } catch {
    if (current !== revision || !account()) return;
    accountState = { loaded: false, configured: false, authorized: false, pending_stage: '', error_code: '' };
    if (!keepError) failure('无法读取账号状态，请点击“重试读取状态”重试。');
  } finally {
    if (current === revision) { checkingAccount = false; updateControls(); }
  }
}

el('pick').addEventListener('click', () => configured(pickPath));
el('inspect').addEventListener('click', () => {
  if (initialized && !busy && !taskId) return inspect();
});
el('convert').addEventListener('change', updateControls);
el('tool').addEventListener('click', () => configured(async () => {
  if (local() && !el('convert').checked) return;
  const result = await call('pick-tool');
  if (result.grant_id) {
    changes.ffmpeg_path = result.grant_id;
    el('ffmpeg').value = result.display_path || '已授权';
    el('status').textContent = '已选择 FFmpeg，可继续导入。';
  }
  if (result.error) failure(new Error(result.error));
}));

// 密钥只使用配置状态。更改操作和提交时立即清空输入框。
function resetSecret({ key, input, op }, configuredState) {
  op.value = 'keep';
  input.value = '';
  input.disabled = true;
  if (configuredState !== undefined) {
    secretConfigured[key] = configuredState === true;
    el('secret-state-' + key).textContent = secretConfigured[key] ? '已配置' : '未配置';
  }
}
for (const { op, input } of secrets) {
  op.addEventListener('change', () => {
    input.value = '';
    input.disabled = op.value !== 'set';
    if (!input.disabled) input.focus();
    if (op.value === 'clear') el('status').textContent = '下次保存、预览、登录或导入时会清除所选凭据。选择「保持不变」可撤销。';
  });
}

function activeSecretsForMode() {
  if (links()) return secrets.filter(s => s.key === 'bot_token' || s.key === 'proxy_url');
  if (account()) return secrets.filter(s => s.key === 'api_hash' || s.key === 'proxy_url');
  return [];
}

async function saveSettings() {
  const values = {
    ...changes,
    convert_webm: el('convert').checked,
    output_format: el('format').value,
    quality: el('quality').value,
  };
  const activeSecrets = activeSecretsForMode();
  if (account()) {
    const apiId = el('api-id').value.trim();
    if (apiIdDirty || apiId) values.api_id = apiId;
  }
  for (const { key, input, op } of activeSecrets) {
    const operation = op.value;
    if (operation === 'set' && !input.value.trim()) {
      if (key === 'bot_token') el('connection').open = true;
      else if (key === 'api_hash') el('account-connection').open = true;
      else el('proxy-settings').open = true;
      const prompts = { bot_token: '请输入新 Bot Token。', api_hash: '请输入新 API Hash。', proxy_url: '请输入新代理地址。' };
      throw new Error(prompts[key]);
    }
    values[key] = operation === 'set' ? { operation, value: input.value.trim() } : { operation };
  }
  for (const { input } of activeSecrets) input.value = '';
  const settings = await call('save-settings', values);
  for (const key of Object.keys(changes)) delete changes[key];
  if (account()) {
    apiIdDirty = false;
    if (typeof settings?.api_id === 'string') el('api-id').value = settings.api_id;
  }
  for (const secret of activeSecrets) {
    const op = values[secret.key].operation;
    const nextConfigured = settings?.[secret.key]?.configured ?? (op === 'keep' ? secretConfigured[secret.key] : op === 'set');
    resetSecret(secret, nextConfigured);
  }
  if (links()) el('connection').open = values.bot_token.operation === 'clear' || !secretConfigured.bot_token;
  if (account()) el('account-connection').open = values.api_hash.operation === 'clear' || !secretConfigured.api_hash || (Object.hasOwn(values, 'api_id') && !values.api_id);
}

function follow(task) {
  taskId = task.task_id;
  action = task.action_id;
  cancelling = task.cancel_requested === true || task.cancellable === false;
  el('status').textContent = pendingLabels[action] || '正在处理…';
  el('destination').textContent = background.has(action) ? '任务由宿主接管，关闭面板后可继续。' : '请保持面板打开，关闭会请求取消任务。';
  el('progress').value = 0;
  el('elapsed').textContent = '';
  el('report').textContent = '';
  updateControls();
  void poll();
}

async function launch(name, args, { save = true } = {}) {
  if (save) await saveSettings();
  const task = await call(name, args);
  if (!task?.task_id || task.action_id !== name || task.plugin_id !== 'source.telegram' ||
      (generation !== undefined && task.generation !== generation)) throw new Error('任务身份无效，请重新打开面板。');
  if (name === 'import-packs' || name === 'account-import-packs') {
    includeTags = args.include_tags;
    el('tags').checked = false;
  }
  follow(task);
}

el('save').addEventListener('click', () => configured(async () => {
  await saveSettings();
  el('status').textContent = '设置已保存';
}));
el('account-retry').addEventListener('click', () => {
  if (initialized && !busy && !starting && !taskId && account()) void refreshAccountStatus();
});
el('account-save').addEventListener('click', () => configured(async () => {
  if (!account()) return;
  await saveSettings();
  el('status').textContent = '设置已保存';
  const current = ++revision;
  try {
    const status = await call('account-status', {});
    if (current === revision && account()) applyAccountStatus(status, { keepStatus: true, keepError: false });
  } catch {
    if (current === revision && account()) failure('设置已保存，但未能刷新账号状态，请重试。');
  }
}));
el('account-logout').addEventListener('click', () => configured(async () => {
  if (!account() || !accountState.authorized) return;
  clearTransientInputs();
  await launch('account-logout', {}, { save: false });
}));

el('api-id').addEventListener('input', () => { apiIdDirty = true; updateControls(); });
el('phone').addEventListener('input', updateControls);
el('auth-code').addEventListener('input', updateControls);
el('auth-password').addEventListener('input', updateControls);
for (const [inputId, buttonId] of [['phone', 'send-code'], ['auth-code', 'submit-code'], ['auth-password', 'submit-password'], ['account-query', 'account-load']]) {
  el(inputId).addEventListener('keydown', event => {
    if (event.key === 'Enter' && !el('config').disabled && !el(buttonId).disabled) el(buttonId).click();
  });
}

el('send-code').addEventListener('click', () => configured(async () => {
  let phone = el('phone').value.trim();
  el('phone').value = '';
  if (!account() || accountState.authorized || !phone) return;
  try {
    await launch('account-send-code', { phone });
  } finally {
    phone = '';
    el('phone').value = '';
  }
}));
el('submit-code').addEventListener('click', () => configured(async () => {
  let code = el('auth-code').value.trim();
  el('auth-code').value = '';
  if (!account() || accountState.authorized || !code) return;
  try {
    await launch('account-sign-in', { code });
  } finally {
    code = '';
    el('auth-code').value = '';
  }
}));
el('submit-password').addEventListener('click', () => configured(async () => {
  let password = el('auth-password').value;
  el('auth-password').value = '';
  if (!account() || accountState.authorized || !password) return;
  try {
    await launch('account-sign-in', { password });
  } finally {
    password = '';
    el('auth-password').value = '';
  }
}));

el('account-scope').addEventListener('change', () => {
  if (packsSource === 'account') clearPacks();
  el('error').textContent = '';
  updateControls();
});
el('account-query').addEventListener('input', () => {
  if (packsSource === 'account') clearPacks();
  updateControls();
});
el('account-load').addEventListener('click', () => configured(async () => {
  if (!account() || !accountState.authorized) return;
  const scope = accountScope();
  const query = scope === 'search' ? el('account-query').value.trim() : '';
  if (scope === 'search' && !query) return;
  clearPacks();
  await launch('account-list-packs', { scope, query });
  retryArgs = null;
}));

el('source').addEventListener('change', () => {
  ++revision;
  detecting = false;
  checkingAccount = false;
  clearTransientInputs();
  for (const secret of secrets) resetSecret(secret);
  clearPacks();
  retryArgs = null;
  includeTags = false;
  el('error').textContent = '';
  el('report').textContent = '';
  el('progress').value = 0;
  el('elapsed').textContent = '';
  if (local()) void inspect();
  else if (account()) void refreshAccountStatus();
  else el('status').textContent = '输入链接或短名后预览贴纸包。';
  updateControls();
});
text.addEventListener('input', () => preview({}));
el('all').addEventListener('change', () => {
  if (packsSource !== currentSource()) return;
  for (const pack of packs) pack.box.checked = el('all').checked;
  updateControls();
});
el('preview').addEventListener('click', () => configured(async () => {
  if (!links() || !text.value.trim()) return;
  preview({});
  await launch('preview-packs', { text: text.value });
  retryArgs = null;
}));
el('import-packs').addEventListener('click', () => configured(async () => {
  const mode = currentSource();
  if (mode === 'local' || packsSource !== mode) return;
  if (mode === 'account' && !accountState.authorized) return;
  const names = packs.filter(pack => pack.box.checked).map(pack => pack.name);
  if (!names.length) return;
  const target = mode === 'account' ? 'account-import-packs' : 'import-packs';
  await launch(target, { names, include_tags: el('tags').checked });
  retryArgs = null;
}));
el('retry').addEventListener('click', () => configured(async () => {
  const mode = currentSource();
  if (mode === 'local' || !retryArgs || retryArgs.source !== mode) return;
  if (mode === 'account' && accountState.loaded && !accountState.authorized) return;
  const { action: retryAction, names, include_tags, retry, batch } = retryArgs;
  await launch(retryAction, { names, include_tags, retry, batch });
}));
el('start').addEventListener('click', () => configured(async () => {
  if (!local() || !validDirectory || detecting) return;
  let passcode = el('passcode').value;
  el('passcode').value = '';
  try {
    await launch('import', { passcode });
  } finally { passcode = ''; el('passcode').value = ''; }
}));
el('cancel').addEventListener('click', async () => {
  if (!taskId || cancelling) return;
  const current = taskId;
  cancelling = true;
  el('cancel').disabled = true;
  try {
    await request('task.cancel', { task_id: current });
    if (current === taskId) el('status').textContent = '正在取消，等待任务退出…';
  } catch (error) {
    if (current === taskId) { cancelling = false; failure(error); }
  } finally {
    if (current === taskId) { updateControls(); clearTimeout(pollTimer); void poll(); }
  }
});
el('reconnect').addEventListener('click', () => { clearTimeout(pollTimer); void poll(); });

// 仅恢复宿主在当前贡献中声明并已接管的后台导入任务，不自行记录任务编号。
function adoptBackground() {
  if (busy || taskId || !activeBackground.length) return;
  const task = activeBackground[0];
  ++revision;
  detecting = false;
  checkingAccount = false;
  includeTags = false;
  retryArgs = null;
  clearPacks();
  clearTransientInputs();
  for (const secret of secrets) resetSecret(secret);
  el('source').value = task.action_id === 'import'
    ? 'local'
    : (task.action_id === 'account-import-packs' ? 'account' : 'links');
  follow(task);
}
function snapshot(data) {
  const wasStarting = starting;
  starting = (data.background_starting || []).some(id => background.has(id));
  activeBackground = (data.background_tasks || []).filter(task =>
    task.plugin_id === 'source.telegram' && background.has(task.action_id) && task.task_id &&
    (generation === undefined || task.generation === generation) && !terminal.has(task.state));
  if (starting && !taskId) el('status').textContent = '等待宿主确认任务启动…';
  else if (wasStarting && !taskId && !busy && !activeBackground.length) {
    el('status').textContent = '没有正在运行的任务，可重新开始。';
  }
  adoptBackground();
  updateControls();
}

// sandbox 使用 null origin，以父窗口身份和协议版本绑定初始化。
window.addEventListener('message', event => {
  if (event.source !== parent || !event.data || typeof event.data !== 'object') return;
  const data = event.data;
  if (data.type === 'init' && data.sdk === 3 && !initialized) {
    initialized = true;
    generation = data.plugin?.generation;
    const settings = data.settings || {};
    background = new Set((data.actions || [])
      .filter(a => a.background === true && BACKGROUND_ACTIONS.has(a.id))
      .map(a => a.id));
    const hasAccountCreds = Boolean(settings.api_id || settings.api_hash?.configured);
    el('source').value = settings.bot_token?.configured
      ? 'links'
      : (hasAccountCreds ? 'account' : (settings.tdata_path ? 'local' : 'links'));
    el('connection').hidden = false;
    el('connection').open = !settings.bot_token?.configured;
    el('account-connection').hidden = false;
    el('account-connection').open = !hasAccountCreds;
    el('proxy-settings').hidden = local();
    el('api-id').value = settings.api_id != null ? String(settings.api_id) : '';
    apiIdDirty = false;
    el('account-scope').value = 'installed';
    for (const secret of secrets) resetSecret(secret, settings[secret.key]?.configured === true);
    el('format').value = settings.output_format || 'webp';
    el('quality').value = settings.quality || 'standard';
    el('tags').checked = false;
    el('tdata').value = settings.tdata_path ? '已选择，重新选择可更改' : '';
    el('convert').checked = settings.convert_webm !== false;
    el('ffmpeg').value = settings.ffmpeg_path ? '已选择，重新选择可更改' : '';
    document.documentElement.style.colorScheme = data.theme?.colorScheme === 'light' ? 'light' : 'dark';
    el('status').textContent = '输入链接或短名后预览贴纸包。';
    snapshot(data);
    if (local() && !taskId && !starting) void inspect();
    else if (account() && !taskId && !starting) void refreshAccountStatus();
    return;
  }
  if (initialized && data.type === 'background.tasks' && data.sdk === 3) {
    snapshot(data);
    return;
  }
  const entry = pending.get(data.request_id);
  if (!entry || !['result', 'error'].includes(data.type)) return;
  pending.delete(data.request_id);
  clearTimeout(entry.timeout);
  if (data.type === 'result') entry.resolve(data.result);
  else entry.reject(new Error('操作失败，请检查设置后重试。'));
});
parent.postMessage({ type: 'ready', sdk: 3 }, '*');
