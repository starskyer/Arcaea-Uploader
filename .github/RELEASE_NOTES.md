本版完善 **01 准备与审核 → 02 打包与部署 → 03 服务端操作与提交**，重点改善不同部署场景、长期审核工作区与低带宽上传体验。

## 本版主要变化

- **三种部署方式**：仅本机、仅远端 SSH、本地加远端。远端可以是局域网主机或 VPS；仅本机无需配置 SSH，仅远端无需维护本地 server/database 备份。
- **工作区更新基线**：审核期间原 active 又有变化时，可从“工作区管理 → 更新基线…”合并两边的修改。按歌曲、难度和字段处理冲突，删除也参与比较；完成后创建新工作区，原批次保留。
- **上传核验提速**：优先在服务器计算 SHA-256，只传回摘要；保留冲突检查、临时文件核验和断点继续。纯 SFTP 环境保留兼容回读方式，并明确提示带宽消耗。
- **更清楚的日志与帮助**：显示当前阶段、传输进度、速度、耗时和预计剩余时间；新增“使用指引…”和对应说明，README 增加日常操作速查。
- **允许顺带审核旧曲**：可在工作区总 songlist 修正本批之外已上线曲目的元数据，02 记录字段差异并随 bundle 发布；追加 01 和更新基线继续保留人工值及删除字段。ID / idx 仍受保护，03 定数、购买项仍只处理本批导入曲目。
- **资源整理修复**：按实际 `dl_<id>` 目录修正 `remote_dl=true`；统一主曲绘及独立难度曲绘的 `1080_` 命名和 JPEG 尺寸，补齐缺少的缩略图；清理工作区中的 `desktop.ini`、`Thumbs.db`。
- **高 DPI 启动修复**：解决步骤卡片反复调整宽度导致窗口抖动、恢复提示无法显示及界面无法操作的问题。

## 下载与升级

Windows 用户下载 **`Arcaea-Uploader-0.3.0-Windows-x64.zip`**，完整解压后运行 `Arcaea-Uploader.exe`，无需安装 Python。请保留 `_internal` 目录；FFmpeg 仍需另行安装或在配置页指定。

升级时先保存审核文件并关闭旧程序，再使用新版本。既有配置和工作区可继续使用；便携版默认配置位于 `%LOCALAPPDATA%\Arcaea-Uploader\config.json`。本版不包含游戏资源、数据库、SSH 凭据或个人配置。

packlist / unlocks 仍需人工更新；远端部署使用 SSH 私钥，API 的系统代理开关不影响 SSH。部署方式与目录职责见 [部署说明](https://github.com/starskyer/Arcaea-Uploader/blob/v0.3.0/docs/deployment.md)，完整流程见 [更新流程](https://github.com/starskyer/Arcaea-Uploader/blob/v0.3.0/docs/update-workflow.md)。

Python 用户可下载 wheel 或源码分发包。完整变化见 [CHANGELOG](https://github.com/starskyer/Arcaea-Uploader/blob/v0.3.0/CHANGELOG.md)，校验和见 `SHA256SUMS.txt`。本版仍为预览版，Windows 程序尚未进行代码签名；第三方许可证和 Paramiko 对应源码随包提供。
