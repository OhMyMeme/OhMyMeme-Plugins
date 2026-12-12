# OhMyMeme 插件发行仓库

[下载插件](https://github.com/OhMyMeme/OhMyMeme-Plugins/releases) · [宿主项目](https://github.com/OhMyMeme/OhMyMeme)

这里按独立版本发布 SDK3 插件。每个 Release 的附件是一组完整插件 ZIP 和 `SHA256SUMS.txt`。请下载附件，不要使用 GitHub 自动生成的源码归档。

## Windows x64 测试版 v0.1.0-rc.1

需要携带独立 CPython 3.12 x64 运行环境和原生启动器的 SDK3 测试宿主。仅在 Windows x64 验证启动和握手，尚未验收真实账号、设备或远端同步。此预发布不进入稳定版自动发现。

1. 按需下载一个插件 ZIP，保留文件名。`cp312-cp312-win_amd64` 为 Windows x64 包，`py3-none-any` 为通用包。
2. 用 PowerShell 的 `Get-FileHash -Algorithm SHA256 文件名.zip` 与同一版本的 `SHA256SUMS.txt` 对照。
3. 在「设置 → 插件 → 安装本地 ZIP」选择该文件。核对权限提示后自行决定是否允许，按界面提示重启。

插件进程以当前用户权限运行。项目许可见 [LICENSE](LICENSE)，附带依赖遵循各自的许可证。
