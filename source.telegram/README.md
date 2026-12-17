# Telegram Desktop 插件（SDK3）

本包使用 SDK3 描述符及 `ohmymeme.plugins.v3` 入口；公共协议与能力协商见 [SDK 文档](https://github.com/OhMyMeme/OhMyMeme/blob/architecture-optimization/packages/plugin-sdk/README.md)。

`create_plugin().register(registrar)` 注册 `inspect`、`pick-path`、`pick-tool`、
`save-settings` 请求与 `preview-packs`、`import-packs`、`import` 可取消任务。独立实例同步执行原有 TDF$/TDEF
本地解密、WebM 转换及静态版本去重，不导入 `ohmymeme` 宿主模块，不另启任务线程。
本地缓存最多并行转换两张，按来源顺序提交，任务退出前排空 ffmpeg 子进程。

## 导入贴纸包

在线导入时先保存 Bot Token，按需填写代理地址。两者按密钥保存。每行粘贴一个贴纸包链接或短名，预览后选择需要的包。「导入标签」默认关闭，勾选后将贴纸 Emoji 合并到图片已有标签。下载最多同时进行四项，按包内顺序每批提交最多 20 张。

每次导入创建 `TG-YYYY-MM-DD-HHmmss` 主分组。同秒重名时由图库追加序号。在线贴纸按包分组，离线导入归入「本地缓存」。同图在多个组中独立展示和排序，只存一份原图。重新导入会建立新批次，重试失败项则沿用原批次和标签选择。宿主重启后原任务令牌失效，需要重新预览。

## 配置与工具

`plugin.json` 声明 `tdata_path`、`convert_webm`、`ffmpeg_path`、`output_format` 和 `quality`。
旧 `tg_tdata_path` 先备份，旧绝对路径不能自动授权，须重新选择；原配置归档由宿主负责。空设置不会自动扫描默认 tdata。
本地密码只允许 `import` 的 `passcode` 参数（`x-secret`），不会写入配置或日志。

ffmpeg 仅使用用户通过插件界面显式选择的 file/execute grant；不查 PATH、不借用
宿主 ffmpeg、不下载或安装工具。WebM 通过 `libvpx-vp9` 和 PAM 帧保留透明通道，TGS 由插件内的 `rlottie-python` 渲染。`convert_webm` 只控制本地 WebM。缺少工具时仍处理其他可用图片，只有 WebM 且缺少工具时报告 `no_ffmpeg`。

`output_format` 可选动态 WebP（`webp`，默认）或透明 GIF（`gif`）。`quality` 支持 `small`、`standard`（默认）、`high`。转换受输入大小、像素总量、帧数和时长限制。合成单测不代表各平台原生库及工具验收通过。

## 公共 API 与 UI

- `library.import@1/import_grouped_batch` 按 `collection_path` 和宿主签发的 `batch_token`、`collection_token` 提交工作区文件，逐项区分新增、复用、组内已有和拒绝。宿主缺少此能力时须升级。
- `dialog@1/pick_path`：tdata 使用持久 directory/read，工具使用持久 file/execute；返回 `grants`，设置只存引用，使用前经 `resource@1.path.resolve` 解析。
- `config@1/patch`：只写本插件命名空间，密码不属于配置 schema。
- `context.workspace/settings/check_cancelled/report`：仅本次临时目录、窄配置、取消和进度。

`src/ohmymeme_plugin_telegram/ui/` 为 imports 槽位贡献，使用
SDK3 `ready/init/call/task.get/task.cancel`。当前活动任务串行轮询，取消不等同完成，
轮询失败保留任务身份供重试。iframe 不访问网络，不依赖宿主专属 DOM 或 Bridge。
WorkerContext 用 `progress` 通知的 `{task_id, value}` 信封报告进度；宿主将 `value`
置于任务快照的 `progress`，iframe 读取其中数字 `progress` 与中文 `message`，
不把消息类型、任务外壳与插件进度对象混用。父窗口验证任务身份/代次，插件界面
仅接收当前 `parent` 的匹配 `request_id`，取消确认前保持原活动任务身份。

grant 不是 OS 沙箱，撤权只影响后续 resolve；详见 [SDK 文档](https://github.com/OhMyMeme/OhMyMeme/blob/architecture-optimization/packages/plugin-sdk/README.md)。

每次动作使用宿主新建的配置快照；`save-settings` 调用 `config@1/patch`，不试图
修改旧的只读 `context.settings`。连续保存后下次 import 使用宿主重新读取的设置。
开始动作立即清空密码输入，保存/启动失败同样清空。算法错误返回稳定的
`error_code`（例如 `no_tgcrypto`、`no_cryptography`、`invalid_import_result`、
`import_failed`），结果由包内 `schemas/import-result.json` 校验。
取消不撤销已完成的图库批次，最终取消进度保留已导入数量；转换进程未排空时
禁止完成或开始下次任务。

## 分发状态与测试

描述符列出 CPython 3.12 的 Windows x64、Linux x64、macOS arm64/x64 payload 根；
源码没有这些物化产物，必须报告 `payload_missing`（独立运行时也缺失时先报告
`runtime_missing`），不能回退宿主 venv。Windows x64 已用 20 个 wheel 组装临时开发 ZIP。
Telethon 的依赖 `pyaes` 只有源码发行包，需在本插件显式声明，供离线构建器生成 wheel。
跨平台正式制品、安装、真实账号和原生媒体转换仍待验收。

直接单元测试：`mise exec -- python -m unittest discover -s plugins/source.telegram/tests -p test_*.py`。
iframe 消息逻辑单元：`mise exec -- node --test plugins/source.telegram/tests/test_ui.cjs`，
使用 vm、内存 DOM/消息/定时器桩，不启动浏览器。
测试进程显式加入本插件与 SDK 的源码路径，仅用于单元验证；不改变生产 runtime
的模块来源边界。使用临时假文件、mock 密钥/加密调用/ffmpeg/context，不读取真实
账号、不联网、不启动真实进程。保留 `tests/runtime_probe.py` 作为显式隔离原型输入，
默认单元命令不运行原生原语探针。没有执行浏览器、冻结、安装或设备验收。

## 账号直连导入

账号模式通过 Telethon 直连 Telegram，无需 Bot Token。先在设置中保存 `api_id` 与加密的 `api_hash`（可选复用的 `proxy_url`，支持 `http://`、`socks5://`、`socks5h://`），随后按需调用 `account-status`、`account-send-code`、`account-sign-in`（含两步验证）与 `account-logout`。

会话（`account_session`）与登录待验状态（`account_pending_auth`）仅通过宿主 `config@1/patch` 写入 `x-secret: true` 加密配置，不暴露给 `save-settings`、UI 返回值、迁移规则或日志；退出登录会尽力执行远端登出并始终清除本地会话与待验状态。

`account-list-packs` 支持按 `installed`、`archived`、`all` 列出并按关键字过滤，或使用 `scope="search"` 执行远端搜索与单包链接解析（跳过自定义 Emoji 包）。`account-import-packs` 复用 `online.import_packs`、分组令牌、后台继续、取消排空与仅重试失败项，不恢复扁平导入。

## 历史回归保留映射

已读取 `git show 12b8595a:tests/test_tg_stickers.py`：旧文件共 13 个测试
（11 个 unittest、2 个 pytest），不是 13 个算法或 13 个验收场景。
当前为 32 个 Python unittest 和 5 个 iframe vm 单元；不计历史原语探针。
没有为了凑数恢复 SDK1 的 `start/stop/import_media` 或旧 Bridge。

旧测试名以下均省略 `test_`，新测试在 `tests/test_telegram.py`：

| 旧回归 | 当前保留或增强的覆盖 |
| --- | --- |
| known_formats | detect_extension_and_content_limits |
| webp_requires_magic | detect_extension_and_content_limits（保留 RIFF+WEBP 与错误签名反例） |
| elapsed_only_advances_while_running | factory_state_and_elapsed_are_independent |
| elapsed_reset | factory_state_and_elapsed_are_independent（含起点清空） |
| success_adds_and_discards | convert_uses_explicit_tool_and_alpha_quality_options；parallel_conversion_main_path_counts_failures_and_drains |
| timeout_kills_and_waits | timeout_and_cancel_reap_process；undrained_process_never_reports_success |
| webm_conversion_preserves_alpha_decoder_and_quality_contract | convert_uses_explicit_tool_and_alpha_quality_options（解码器在输入前、q80、有损参数） |
| cancel_terminates_active_proc | task_cancellation_drains_before_final_progress（取消事件触发 kill/wait，排空后才报告取消） |
| dedup_skips_matching_static | dedup_preserves_animation_and_different_static |
| no_animated_keeps_all | dedup_preserves_animation_and_different_static（两个不同静态均保留） |
| parallel_convert_syncs_done | parallel_conversion_main_path_counts_failures_and_drains（由只断言 RLock 增强为真实生产线程池、5 次 mock 转换与失败计数） |
| telegram_factory_rejects_invalid_tdata_and_isolates_cancel | invalid_path_and_empty_detection；cancelled_task_does_not_poison_next_context；multiple_settings_requests_use_fresh_host_snapshots |
| telegram_passcode_error_emissions_are_redacted | bad_key_does_not_emit_transient_password；unexpected_library_error_is_coded_without_password_echo |

新增主链覆盖通过真实 Registrar、WorkerContext、插件 `import`、本地有效 WebP 与
mock key/decrypt/Popen 进入 `callback.call` 图库请求，不把工厂或加密原语探针当作
生产主链证据。缺 tgcrypto/cryptography、ffmpeg 缺失、批次间取消、进程残留、
结果 schema 与连续任务配置均有独立失败用例。宿主真实 DB/worker sourceproto
与分发 payload 验收仍由主会话单独记录。
