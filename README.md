# Hermes Agent for 飞牛 fnOS

<p align="center">
  <img src="ICON_256.PNG" width="112" height="112" alt="Hermes Agent">
</p>

<p align="center">
  <strong>把开源自主 AI Agent，装进你的飞牛 NAS</strong><br>
  Hermes Agent · 原生 <code>.fpk</code> · 无需 Docker · 配置与会话保存在 NAS
</p>

<p align="center">
  <a href="https://github.com/NousResearch/hermes-agent/releases"><img src="https://img.shields.io/badge/上游-Hermes%20Agent-171717?logo=github" alt="上游 Hermes Agent"></a>
  <a href="https://github.com/huidegit2/Hermes-Agent-fnOS/releases"><img src="https://img.shields.io/github/v/release/huidegit2/Hermes-Agent-fnOS.svg?label=fnOS%20Release&amp;display_name=tag&amp;cacheSeconds=300" alt="fnOS Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-2ea44f.svg" alt="MIT 许可"></a>
  <img src="https://img.shields.io/badge/fnOS-原生应用-1677ff" alt="fnOS 原生应用">
</p>

<p align="center">
  <a href="#选择安装包">选择安装包</a> ·
  <a href="#通过-fndepot-外部应用源安装">FnDepot</a> ·
  <a href="#快速安装">快速安装</a> ·
  <a href="#数据与升级">数据与升级</a> ·
  <a href="#内存与网络优化">内存与网络优化</a> ·
  <a href="#文档与支持">文档与支持</a>
</p>

---

## 在 NAS 上运行自己的 Hermes

本项目把 [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) 封装为飞牛 fnOS 原生应用。通过应用中心管理 Gateway，在浏览器中使用中文工作台。配置、会话、记忆与技能保存在 NAS 上。调用在线模型时，请求会发送到你配置的模型服务。

本分支的飞牛封装 [v1.1.2-1](CHANGELOG.md) 改进了中断恢复、托管 Node 修复和管理员账号同步。当前可下载的正式版本请以 [Releases](https://github.com/huidegit2/Hermes-Agent-fnOS/releases) 为准。

## 核心特点

| 特点 | 说明 |
|---|---|
| 原生 `.fpk` | 通过 fnOS 应用中心安装、启停、升级和卸载 |
| 官方 Hermes | 基于 NousResearch 上游，通过 `hermes gateway run --replace` 提供工作台与 Gateway |
| 数据留在 NAS | 配置、会话、记忆、Skills 与共享工作区持久化 |
| 两种安装形态 | Slim 在线引导版与 x86_64 Full 离线预装版 |
| ARM64 低内存调优 | 轻量 Bash 守护、进程组清理、内存回收与预编译 Web 前端 |
| 中文工作台 | 默认简体中文，刷新页面后保留语言选择 |

## 选择安装包

在飞牛系统信息中查看 CPU 型号，按架构和首次启动时的网络条件选择一个安装包。下表链接始终指向[最新正式版](https://github.com/huidegit2/Hermes-Agent-fnOS/releases/latest)。

| NAS 处理器 | 首次启动 | 下载 FPK |
|---|---|---|
| x86_64（Intel / AMD） | 可联网下载源码和依赖 | [Slim x86_64](https://github.com/huidegit2/Hermes-Agent-fnOS/releases/latest/download/com.hermes.agent-slim-x86_64.fpk) |
| ARM64（如 RK3566、RK3588） | 可联网下载源码和依赖 | [Slim ARM64](https://github.com/huidegit2/Hermes-Agent-fnOS/releases/latest/download/com.hermes.agent-slim-arm64.fpk) |
| x86_64（Intel / AMD） | 离线部署，包内已含运行环境 | [Full x86_64](https://github.com/huidegit2/Hermes-Agent-fnOS/releases/latest/download/com.hermes.agent-full-x86_64.fpk) |

Slim 包内置预编译 Webapp，源码匹配时可直接使用。Full 可离线完成首次部署，使用在线模型或执行上游更新时仍需连通对应的服务。

手动安装前，下载同一版本的 [SHA256SUMS.txt](https://github.com/huidegit2/Hermes-Agent-fnOS/releases/latest/download/SHA256SUMS.txt)，按[校验步骤](docs/TROUBLESHOOTING.md#校验安装包)核对文件。安装指定版本时，请从[对应的发布页](https://github.com/huidegit2/Hermes-Agent-fnOS/releases)同时下载安装包和清单。

## 通过 FnDepot 外部应用源安装

在 [FnDepot](https://github.com/EWEDLCM/FnDepot) 客户端（版本高于 0.0.7）中添加外部源，任选下表中的一个地址。客户端会根据 [V2 索引](fnpack.json) 匹配 NAS 架构并校验 SHA-256。

| 类型 | 地址 |
|---|---|
| GitHub 仓库 | `https://github.com/huidegit2/Hermes-Agent-fnOS` |
| JSON 直链 | `https://raw.githubusercontent.com/huidegit2/Hermes-Agent-fnOS/main/fnpack.json` |

FnDepot 分发 x86_64 和 ARM64 的 Slim 包。需要离线预装时，请在[上表](#选择安装包)下载 Full x86_64 并手动安装。

## 快速安装

1. 从 FnDepot 安装，或打开飞牛「**应用中心 → 设置 → 手动安装应用**」上传 `.fpk`。
2. 在向导中设置工作台端口（默认 `9120`）、管理员账号（默认 `admin`）和登录密码。端口已被占用时，可改用 `1024–65535` 范围内的空闲端口。
3. 默认直连官方源。如需加速 Python 依赖下载，可选择可信的 [PyPI 镜像](#下载源与安全)。访问 GitHub 或模型服务需要代理时，填写 HTTP/HTTPS 代理地址。
4. 启动应用，从飞牛桌面打开工作台，等待中文进度页切换到登录页。也可以在局域网浏览器中打开 `http://<NAS-IP>:9120`，将地址和端口替换为实际值。
5. 使用向导中设置的账号和密码登录，在模型设置中选择服务商并填写 API Key。仅在你信任的实例中添加模型和机器人凭据。

> [!NOTE]
> PyPI 镜像只改变 Python 依赖索引，**Git 源码仍固定从官方 GitHub 获取**。官方 uv 二进制仍进行上游 SHA256 校验，依赖锁文件的哈希校验也保持启用。镜像缺包或不可用时，可切回直连或配置代理。

## 数据与升级

| 内容 | 默认位置 | 升级行为 |
|---|---|---|
| Hermes 程序 | `$TRIM_PKGVAR/hermes-agent` | 由上游 Git 仓库管理，支持原地更新 |
| 配置、密钥和运行状态 | `$TRIM_PKGVAR/home` | 升级保留，包括 `config.yaml`、`.env`、会话、记忆与技能 |
| NAS 共享工作区 | `hermes/workspace` | 挂载到 `$HERMES_HOME/workspace`，飞牛文件管理可访问 |
| 安装设置和日志 | `$TRIM_PKGVAR` | 端口、代理、PyPI 镜像和引导日志 |

### 升级飞牛封装

以 `v1.1.1-2` 为例，后缀 `-2` 表示飞牛封装的第二次修订，上游版本仍为 `v1.1.1`。Slim 用户可在 FnDepot 收录新版后更新。手动升级请下载同一架构和类型的新版 `.fpk`，在应用中心覆盖安装。仅运行 `hermes update` 无法更新飞牛的启动脚本、守护进程和向导。

覆盖安装会保留应用数据目录 `$TRIM_PKGVAR` 和共享工作区。升级前建议分别备份这两处的重要数据。升级后检查能否登录、原有会话是否可见，以及工作区文件是否可访问。

### 更新上游 Hermes Agent

打开「**应用中心 → Hermes Agent → 配置**」，在「上游原地更新动作」中选择「下次启动时执行官方 hermes update 原地更新」，保存并重启。应用会先停止 Gateway，更新完成后重新核对 Webapp，再启动服务。如果上游命令已经成功，前端修复重试会沿用更新后的源码。

若 Full 启动时需要修复运行环境，请在应用数据卷预留一份完整解压环境的空间。旧环境的备份位置和自检失败处理方法见[运行环境修复](docs/TROUBLESHOOTING.md#运行环境修复)。

## 内存与网络优化

- 首次运行会按需禁用占用资源较多的默认插件和后台技能整理，之后可在 Hermes 工作台中重新启用。
- 默认由轻量 Bash 守护进程托管 Gateway。Rust watchdog 可通过 `HERMES_FNOS_NATIVE_WATCHDOG=1` 显式启用。两种模式都使用 Python supervisor 做安装、自检和修复，并为 Gateway 使用独立进程组及退避重启。
- 对 glibc arena、安装并发和 Node.js 构建堆做限制，并在 Gateway 空闲时尝试回收可释放的堆内存。
- 启动时核对上游 Webapp 构建摘要。若更新后没有匹配的预编译前端，会尝试在 NAS 上重新构建，请预留内存和磁盘空间。

> 这些措施降低额外开销，但不会让模型推理在 NAS 上本地运行。实际内存会随启用的插件、连接器、活动会话和模型调用变化。

## 下载源与安全

默认从官方源下载依赖。可在安装或配置向导中选择华为云、阿里云或腾讯云 PyPI 镜像，也可填写自建的 HTTPS `simple` 索引。请选择你信任的镜像服务商。遇到下载错误时，请按[首次启动排障指南](docs/TROUBLESHOOTING.md#首次启动下载缓慢或失败)检查失败步骤。

## 自动构建与上游同步

| GitHub Actions | 工作内容 |
|---|---|
| [CI Checks](.github/workflows/ci.yml) | 检查脚本和 FnDepot 索引，执行原生组件与 Python 测试 |
| [Build and Release FPK](.github/workflows/release.yml) | 验证 Full 离线启动，在两种 CPU 架构上分别测试 Slim，发布安装包和校验清单，更新 FnDepot |
| [Sync Upstream Hermes Agent](.github/workflows/sync-upstream.yml) | 每 6 小时检查上游稳定版，先核对当前发布和索引，再同步新版本 |

发布是否签名以对应 Release 说明为准。构建流水线需要仓库配置可用的 fnOS 签名证书 Secrets 才会输出已签名安装包。

## 文档与支持

- [常见问题与排障指南](docs/TROUBLESHOOTING.md)
- [开发、构建与签名说明](docs/DEVELOPMENT.md)
- [更新日志](CHANGELOG.md)
- [下载 Releases](https://github.com/huidegit2/Hermes-Agent-fnOS/releases)
- [报告问题](https://github.com/huidegit2/Hermes-Agent-fnOS/issues)

## 上游与许可

- 上游项目：[NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)
- 上游许可：[MIT License](UPSTREAM_LICENSE)
- 本 fnOS 封装：[MIT License](LICENSE)

本仓库遵循上游许可要求，不复用或分发 Nous Research 官方 OAuth 客户端凭据。
