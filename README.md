# OhMyMeme 插件发行仓库

[下载插件](https://github.com/OhMyMeme/OhMyMeme-Plugins/releases) · [宿主项目](https://github.com/OhMyMeme/OhMyMeme)

这里按独立版本发布 SDK3 插件。每个 Release 的附件是一组完整插件 ZIP 和 `SHA256SUMS.txt`。请下载附件，不要使用 GitHub 自动生成的源码归档。

## QQNT Windows x64 预览版 [v0.1.3-rc.1](https://github.com/OhMyMeme/OhMyMeme-Plugins/releases/tag/v0.1.3-rc.1)

本次仅更新 [QQNT 插件](https://github.com/OhMyMeme/OhMyMeme/tree/742a4741/plugins/source.qqnt)。在「更多 → 插件」中刷新官方仓库，选择 QQNT 升级至 `0.1.3`。打开面板后自动检测默认目录和账号，自定义目录可手动选择。已通过模拟测试，尚未验收真实账号。

## Windows x64 预览版 [v0.1.1-rc.1](https://github.com/OhMyMeme/OhMyMeme-Plugins/releases/tag/v0.1.1-rc.1)

十个插件的包内版本为 `0.1.1`，可从 `0.1.0` 升级。需要携带独立 CPython 3.12 x64 和原生启动器的 SDK3 宿主。已在 Windows x64 隔离环境验证启动和握手，尚未验收真实账号、设备或远端同步。

在主窗口打开「更多 → 插件」，选择官方仓库，预览安装或升级。请核对来源和权限，按提示重启。公开[仓库索引](index.json)包含本次预览版，单独的「查找官方插件」只查询稳定 Release。插件源码见[宿主仓库](https://github.com/OhMyMeme/OhMyMeme/tree/16dc01b/plugins)。

### 手动安装

1. 按需下载一个插件 ZIP，保留文件名。`cp312-cp312-win_amd64` 为 Windows x64 包，`py3-none-any` 为通用包。
2. 用 PowerShell 的 `Get-FileHash -Algorithm SHA256 文件名.zip` 与同一版本的 `SHA256SUMS.txt` 对照。
3. 在「更多 → 插件 → 安装本地 ZIP」选择该文件。核对权限提示后自行决定是否允许，按界面提示重启。

插件进程以当前用户权限运行。项目许可见 [LICENSE](LICENSE)，附带依赖遵循各自的许可证。
