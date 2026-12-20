# OhMyMeme 官方插件

[下载插件](https://github.com/OhMyMeme/OhMyMeme-Plugins/releases) · [宿主项目](https://github.com/OhMyMeme/OhMyMeme)

这里维护 SDK3 插件源码和发行包。安装时请在 OhMyMeme 的「更多 → 插件」中选择官方仓库，或下载 Release 附件中的平台 ZIP。GitHub 自动生成的源码归档不能直接安装。

| 用途 | 源码、配置说明与测试 |
| --- | --- |
| 导入与提取 | [QQNT](source.qqnt/) · [手机版 QQ](source.qq-mobile/) · [Telegram](source.telegram/) · [抖音](source.douyin/) · [微信](source.wechat/) |
| 远程同步 | [FTP](sync.ftp/) · [WebDAV](sync.webdav/) · [S3](sync.s3/) · [R2](sync.r2/) |
| 局域网 | [设备互联](transport.lan/) |

## 开发与提交

主仓通过 `plugins/` 子模块固定这里的提交。构建工具从上级宿主工作区读取 SDK 和工具链。按[主仓源码运行说明](https://github.com/OhMyMeme/OhMyMeme/tree/architecture-optimization#从源码运行)完成递归克隆和环境准备后，以下命令均在宿主根目录执行。

```bash
git -C plugins switch -c my-plugin-change
mise exec -- python plugins/tools/build.py inventory
mise exec -- python plugins/tools/build.py checks qa --plugin source.qqnt --execute
```

修改插件时先在本仓库提交并推送，再在主仓更新 `plugins` 引用。插件版本由包内 `plugin.json` 和 `pyproject.toml` 共同声明。[index.json](index.json) 仅记录可供客户端安装的版本，源码可以领先于它。发布时先核对 Release 附件及 `SHA256SUMS.txt`，再更新索引。参见[公开索引契约](https://github.com/OhMyMeme/OhMyMeme/blob/architecture-optimization/docs/plugin-repositories.md)。

## 统一插件任务日志 `v0.2.4-rc.1`

本次预览版统一接入 SDK3 任务生命周期日志。全部插件 action 都记录开始、完成、取消和失败状态，长任务额外记录关键阶段与数量。日志按任务关联，避免记录凭据、图片内容和原始远端响应。插件包和 SHA256SUMS.txt 位于 [Release v0.2.4-rc.1](https://github.com/OhMyMeme/OhMyMeme-Plugins/releases/tag/v0.2.4-rc.1)。

AI 识图助手 `v0.2.5` 增加统计、搜索和批量识别的阶段与数量日志，安装后可在扩展任务面板查看。

## AI 识图助手 `v0.2.0-rc.2` 预览版

在主窗口打开「更多 → 插件」，刷新官方仓库后安装。支持批量识图、OCR、描述和标签写回，提供自然语言搜索与以图搜图。远端文本与图片外发授权分开管理，默认关闭远端文本授权。需要宿主 API 3.2 或更新版本，当前仅提供 `py3-none-any` 预览包。真实模型服务、WebView2 界面、安装生命周期和发布制品运行验收尚未完成。

## Telegram Desktop Windows x64 预览版 [v0.2.0-rc.1](https://github.com/OhMyMeme/OhMyMeme-Plugins/releases/tag/v0.2.0-rc.1)

在「更多 → 插件」刷新官方仓库，单独升级 Telegram Desktop 至 0.2.0。支持账号、Bot 和本地缓存分组导入，详见[使用说明](source.telegram/README.md)。建议搭配支持分组导入的 OhMyMeme prerelease-0.8.3 或更新的兼容版本。WebM 转换需要手动选择 ffmpeg。

## QQNT Windows x64 预览版 [v0.1.3-rc.1](https://github.com/OhMyMeme/OhMyMeme-Plugins/releases/tag/v0.1.3-rc.1)

本次仅更新 [QQNT 插件](https://github.com/OhMyMeme/OhMyMeme/tree/742a4741/plugins/source.qqnt)。在「更多 → 插件」中刷新官方仓库，选择 QQNT 升级至 `0.1.3`。打开面板后自动检测默认目录和账号，自定义目录可手动选择。已通过模拟测试，尚未验收真实账号。

## 同步插件 Windows x64 预览版 [v0.1.2-rc.1](https://github.com/OhMyMeme/OhMyMeme-Plugins/releases/tag/v0.1.2-rc.1)

FTP / 显式 FTPS、WebDAV、S3 / OSS 和 Cloudflare R2 的包内版本为 `0.1.2`。在「更多 → 插件」刷新官方仓库后可从 `0.1.1` 升级，也可下载完整离线 ZIP 手动安装。FTP 和 WebDAV 为 `py3-none-any` 通用包，S3 和 R2 为 `cp312-cp312-win_amd64` 包。

四包均已通过 Windows x64 隔离安装、worker 握手和退出验证。真实远端同步与桌面交互尚待验收。旧版远端 `meme-index.json` 由支持迁移的宿主在手动上传预览确认后升级。

## Windows x64 预览版 [v0.1.1-rc.1](https://github.com/OhMyMeme/OhMyMeme-Plugins/releases/tag/v0.1.1-rc.1)

十个插件的包内版本为 `0.1.1`，可从 `0.1.0` 升级。需要携带独立 CPython 3.12 x64 和原生启动器的 SDK3 宿主。已在 Windows x64 隔离环境验证启动和握手，尚未验收真实账号、设备或远端同步。

在主窗口打开「更多 → 插件」，选择官方仓库，预览安装或升级。请核对来源和权限，按提示重启。[公开仓库索引](index.json)列出各插件当前可安装版本。单独的「查找官方插件」只查询稳定 Release。本次预览版源码见[宿主仓库](https://github.com/OhMyMeme/OhMyMeme/tree/16dc01b/plugins)。

### 手动安装

1. 按需下载一个插件 ZIP，保留文件名。`cp312-cp312-win_amd64` 为 Windows x64 包，`py3-none-any` 为通用包。
2. 用 PowerShell 的 `Get-FileHash -Algorithm SHA256 文件名.zip` 与同一版本的 `SHA256SUMS.txt` 对照。
3. 在「更多 → 插件 → 安装本地 ZIP」选择该文件。核对权限提示后自行决定是否允许，按界面提示重启。

插件进程以当前用户权限运行。项目许可见 [LICENSE](LICENSE)，附带依赖遵循各自的许可证。
