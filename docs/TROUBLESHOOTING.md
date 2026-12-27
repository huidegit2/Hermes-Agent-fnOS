# 常见问题与排障指南

[选择安装包](../README.md#选择安装包) · [安装与升级](../README.md#数据与升级) · [查看运行日志](#查看运行日志)

## 校验安装包

从[同一个发布页](https://github.com/huidegit2/Hermes-Agent-fnOS/releases)下载所需的 `.fpk` 和 `SHA256SUMS.txt`，保留原始文件名，放在同一目录。不同版本的文件名相同，校验时请确认版本也一致。

**Windows PowerShell** 在下载目录执行以下命令。以 Slim x86_64 为例，其他安装包请替换第一行的文件名。

```powershell
$file = 'com.hermes.agent-slim-x86_64.fpk'
Get-FileHash -Algorithm SHA256 -LiteralPath $file | Select-Object -ExpandProperty Hash
Select-String -Path 'SHA256SUMS.txt' -SimpleMatch $file
```

将 `Get-FileHash` 输出的哈希与清单中对应文件名前的 64 位十六进制值比较，大小写可忽略。

**Linux / WSL** 在下载目录使用 GNU Coreutils。只下载一个安装包时，可以跳过清单中未下载的文件。

```bash
sha256sum --check --ignore-missing SHA256SUMS.txt
```

确认所选文件显示 `OK`。如果校验失败或没有找到对应文件，请先核对版本、文件名和下载是否完整，重新下载后再安装。签名状态见对应的发布说明，`v1.1.1-1` 未使用飞牛开发者证书签名。

## 首次启动下载缓慢或失败

Slim 首次启动需要联网下载源码和依赖。自 `v1.1.1-2` 起，若引导安装中断，重启应用会重新运行未完成的安装步骤。进度页报错后，先看最后一条失败记录，再选择相应操作。

| 失败位置 | 处理方法 |
|---|---|
| GitHub 源码下载 | 检查 NAS 能否连接 GitHub，必要时在失败页填写局域网 HTTP/HTTPS 代理，点击「保存并重试」。PyPI 镜像只影响 Python 依赖。 |
| Python 依赖下载 | 选择可信的华为云、阿里云、腾讯云 PyPI 镜像或自定义 HTTPS `simple` 索引。镜像缺包时切回「直连官方源」。 |
| 宿主机缺少 `git` 或 `curl` | 补齐日志提示的命令后重试。无法联网的 x86_64 设备可以改用 Full 离线包。 |

## 更新后提示 Webapp 构建失败

升级到 `v1.1.1-2` 后，应用还会校验完整的 Webapp 目录。旧版前端副本缺少完整校验记录时，首次启动会重新生成副本。看到「核心环境已就绪，仅修复 Webapp 前端」时，等待前端恢复即可。

若没有匹配的前端，应用会调用上游构建。请检查网络、内存与应用数据卷可用空间，或安装与当前上游版本匹配的 FPK。看到「无法使用托管 Node 核对 Webapp 版本」时，请先查看[运行日志](#查看运行日志)中的工具链错误。

如果上游更新失败，且当前运行环境和 Webapp 仍通过自检，进度页会提供「跳过更新，启动旧版」。该操作会尝试启动现有环境，不会撤销上游已写入的文件。

## 运行环境修复

应用通过 `hermes --print-runtime-command` 在本地自检。下文的 `$TRIM_PKGVAR` 表示飞牛分配的应用数据目录，具体位置取决于安装卷。

| 日志或现象 | 处理方法 |
|---|---|
| 本地运行时自检超时或暂不可用 | 应用会保留现有环境并停止自动修复。检查系统负载和存储状态，稍后从应用中心重启。 |
| 启动器缺失、不可执行或自检返回 `126` / `127` | Full 会从离线包暂存运行环境，Slim 会尝试在线修复。先检查磁盘空间，使用 Slim 时还需检查网络。 |
| Full 切换运行环境时中断 | 从 `v1.1.1-2` 起，重启或重试会先恢复上次未完成的切换。若恢复失败，请保留应用数据目录中的 `.seed-promotion.json`、`.seed-stage-*` 和 `hermes-runtime.backup-*`，检查剩余空间和日志。 |
| Slim 提示「已将旧的非 Git 安装目录保存」 | 缺少 Git 元数据的旧目录会改名为 `$TRIM_PKGVAR/hermes-agent.broken-时间戳-PID`。确认新环境和数据正常后再处理旧目录。 |

Full 修复时需要在同一数据卷额外容纳一份解压后的运行环境，不能只按 FPK 的压缩大小估算。修复会保留已有配置、记忆、技能、插件和 `SOUL.md`。运行环境备份仅包含切换涉及的文件，请另行备份个人数据和共享工作区。

## 配置保存失败或工作区未挂载

- 保存配置后，在应用中心重启 Hermes Agent。若向导报告写入失败，请检查应用目录的写权限、剩余空间，并确认 `home/config.yaml` 的 YAML 语法正确。遇到「缺少托管 Python」时，先修复运行环境，保留原配置文件。
- 若日志提示 `home/workspace` 被占用，先停止应用并确认路径类型。若是本地文件或目录，请备份后将该文件或整个目录移到其他位置，留出 `home/workspace` 路径。重启后检查它是否已指向飞牛共享目录 `hermes/workspace`，再按需合并文件。若该路径已经是共享目录的链接，请勿移动或删除链接内的文件。
- 卸载向导可分别选择保留或删除应用私有数据与共享工作区，默认均为保留。删除前先确认有可用备份。

## 4 GB 内存的 ARM64 设备如何更新

在「应用中心 → Hermes Agent → 配置」中，将「上游原地更新动作」设为「下次启动时执行官方 hermes update 原地更新」，保存并重启。应用会先停止 Gateway 以释放内存。若需要在 NAS 上重新构建 Webapp，可先暂停其他高负载应用。

首次启动时，若用户尚未设置相关选项，应用会默认禁用 `google`、`hermes-mobile-app-connector`、`qqbot`、`weixin` 和后台技能整理 `curator`。需要 QQ、微信或 Google 等插件时，可在工作台「设置 → 插件」中启用。

## 浏览器显示异常

### 页面提示 `Failed to execute 'insertBefore' on 'Node'`

浏览器自动翻译或翻译扩展可能改写页面文本节点，导致 React 更新失败。请关闭该 NAS 地址的网页翻译，按 `Ctrl+F5` 强制刷新。工作台默认使用简体中文，切换语言后会记住选择。

### 反复出现软件渲染或远程显示提醒

网页版已过滤上游浏览器桥接产生的固定占位提示。若升级后仍反复弹出，请先强制刷新，并检查是否加载了与当前源码匹配的 Webapp。真实的远程显示提醒会保留，封装不会更改 GPU 设置。

## 查看运行日志

首次初始化和更新期间可在进度页点击「复制日志」。完整日志位于 `$TRIM_PKGVAR/hermes-fnos.log`，例如 `/vol1/@appdata/com.hermes.agent/hermes-fnos.log`。启动时如果日志超过 5 MiB，上一份会轮转为 `hermes-fnos.log.1`。

[提交问题](https://github.com/huidegit2/Hermes-Agent-fnOS/issues)时，请附上 fnOS 版本、CPU 架构、FPK 版本、Slim 或 Full、出错步骤和相关日志。发出前请移除账号、密码、API Key、令牌和代理凭据。
