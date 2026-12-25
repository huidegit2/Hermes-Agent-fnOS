# Hermes Agent for 飞牛 fnOS

<p align="center">
  <img src="ICON_256.PNG" width="112" height="112" alt="Hermes Agent">
</p>

<p align="center">
  <strong>把开源自主 AI Agent，装进你的飞牛 NAS</strong><br>
  官方 Hermes Agent · 原生 `.fpk` · 无需 Docker · 数据留在自己的设备上
</p>

<p align="center">
  <a href="https://github.com/NousResearch/hermes-agent/releases"><img src="https://img.shields.io/badge/上游-Hermes%20Agent-171717?logo=github" alt="上游 Hermes Agent"></a>
  <a href="https://github.com/huidegit2/Hermes-Agent-fnOS/releases"><img src="https://img.shields.io/github/v/release/huidegit2/Hermes-Agent-fnOS.svg?label=fnOS%20Release&amp;display_name=tag&amp;cacheSeconds=300" alt="fnOS Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-2ea44f.svg" alt="MIT 许可"></a>
  <img src="https://img.shields.io/badge/fnOS-原生应用-1677ff" alt="fnOS 原生应用">
</p>

<p align="center">
  <a href="#选择安装包">选择安装包</a> ·
  <a href="#快速安装">快速安装</a> ·
  <a href="#数据与升级">数据与升级</a> ·
  <a href="#内存与网络优化">内存与网络优化</a> ·
  <a href="#文档与支持">文档与支持</a>
</p>

---

## 在 NAS 上运行自己的 Hermes

这是 [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) 的飞牛 fnOS **原生应用封装**：使用上游 Hermes Agent、官方名称与图标，在 NAS 上提供 Gateway 和 Web 工作台。

- **不是 Docker 容器**：通过飞牛应用生命周期启动、停止、升级和卸载。
- **不是另一个分叉版 Agent**：核心程序和更新流程跟随上游项目。
- **不是云端托管服务**：配置、记忆、会话和技能保存在 NAS 的应用数据目录。

> [!IMPORTANT]
> 首次安装请设置管理员密码。模型 API Key 和机器人凭据只添加到你信任的实例中。PyPI 镜像会改变依赖包下载来源；默认使用官方源，选择镜像时请使用可信服务商。

## 核心特点

| 特点 | 说明 |
|---|---|
| 原生 `.fpk` | 不依赖 Docker；由 fnOS 应用中心管理生命周期 |
| 官方 Hermes | 基于 NousResearch 上游，通过 `hermes gateway run --replace` 提供工作台与 Gateway |
| 数据留在 NAS | 配置、会话、记忆、Skills 与共享工作区持久化 |
| 两种安装形态 | Slim 在线引导版与 x86_64 Full 离线预装版 |
| ARM64 低内存调优 | 原生守护进程、进程组清理、内存回收与预编译 Web 前端 |
| 中文开箱即用 | 默认简体中文；语言选择跨刷新保留 |

## 选择安装包

从 [GitHub Releases](https://github.com/huidegit2/Hermes-Agent-fnOS/releases) 下载适合你 NAS 架构的 `.fpk`。

| 文件 | 架构 | 大约体积 | 适用场景 |
|---|---|---:|---|
| `com.hermes.agent-slim-arm64.fpk` | ARM64 | 34 MB | ARM64 飞牛；小包安装，首次启动联网准备上游环境 |
| `com.hermes.agent-slim-x86_64.fpk` | x86_64 | 35 MB | x86 飞牛；小包安装，首次启动联网准备上游环境 |
| `com.hermes.agent-full-x86_64.fpk` | x86_64 | ~790 MB | x86 飞牛离线或内网环境；内置预装运行环境 |

Slim 包内置预编译静态 Web 前端。与安装的上游源码匹配时可直接使用。Full 离线包目前提供 x86_64 架构。

## 通过 FnDepot 外部应用源安装

本仓库已按 [FnDepot 外部应用源 V2 规范](https://github.com/EWEDLCM/FnDepot) 提供根目录 [`fnpack.json`](fnpack.json)，支持在 FnDepot 客户端（`> 0.0.7`）中直接添加本仓库作为外部源，自动按 NAS 架构（`x86` / `arm`）匹配安装包并校验 SHA-256：

- **GitHub 仓库地址**：`https://github.com/huidegit2/Hermes-Agent-fnOS`
- **JSON 直链地址**：`https://raw.githubusercontent.com/huidegit2/Hermes-Agent-fnOS/main/fnpack.json`

> [!NOTE]
> FnDepot 源默认分发轻量引导版（Slim，x86_64 / ARM64）；如需离线内网全量预装版（Full x86_64），请从 [GitHub Releases](https://github.com/huidegit2/Hermes-Agent-fnOS/releases) 手动下载安装。

## 快速安装

1. 打开飞牛「**应用中心 → 设置 → 手动安装应用**」，上传对应架构的 `.fpk`。
2. 安装向导中设置 Web 端口、管理员账号和密码。
3. 按网络情况配置：
   - **HTTP/HTTPS 代理（可选）**：可用于访问 GitHub、上游服务和模型 API。
   - **下载加速源（可选）**：直连（默认），或选择华为云、阿里云、腾讯云 PyPI 镜像来加速 Python 依赖。
   - **自定义 PyPI 地址（可选）**：填写兼容的 HTTPS `simple` 索引。
4. 启动应用，从飞牛桌面入口打开工作台。首次安装会显示中文进度页，完成后进入 Hermes 登录页面。
5. 工作台默认使用简体中文；在模型设置中添加你自己的 Provider/API Key。

> [!NOTE]
> PyPI 镜像只改变 Python 依赖索引，**Git 源码仍固定从官方 GitHub 获取**。官方 uv 二进制仍进行上游 SHA256 校验，依赖锁文件的哈希校验也保持启用。镜像缺包或不可用时，可切回直连或配置代理。

## 数据与升级

| 内容 | 默认位置 | 升级行为 |
|---|---|---|
| Hermes 程序 | `$TRIM_PKGVAR/hermes-agent` | 上游 Git checkout；支持官方原地更新 |
| 配置、密钥和运行状态 | `$TRIM_PKGVAR/home` | 升级保留，包括 `config.yaml`、`.env`、会话、记忆与技能 |
| NAS 共享工作区 | `hermes/workspace` | 挂载到 `$HERMES_HOME/workspace`，飞牛文件管理可访问 |
| 安装设置和日志 | `$TRIM_PKGVAR` | 端口、代理、PyPI 镜像和引导日志 |

### 官方原地更新

在「**应用中心 → Hermes Agent → 配置**」中选择下次启动运行官方 `hermes update`。更新前会停止 Gateway 以释放内存，更新完成后再由守护进程拉起服务。已设置的 PyPI 镜像会用于依赖安装。

### 覆盖升级 `.fpk`

下载新版本并在飞牛应用中心覆盖安装。fnOS 替换只读应用包，`$TRIM_PKGVAR` 中的数据与配置保留。发布说明会标注包的签名状态；Release 同时提供 SHA256 校验文件。

启动时通过本地命令自检。Full 修复会在同一卷暂存运行环境，旧运行环境保存在 `$TRIM_PKGVAR/hermes-runtime.backup-*`。修复前需预留一份完整运行环境的空间。确认服务与数据正常后，可自行清理旧备份。升级前建议单独备份重要数据。

## 内存与网络优化

- 首次运行会按需精简未配置的重量级默认插件和后台技能整理；可以之后在 Hermes Web 设置中重新启用。
- 默认由 Rust 守护进程托管 Gateway，原生组件不可用时回退到 Bash，异常退出使用退避重启，停止时回收 Gateway 子进程组。
- 对 glibc arena、安装并发和 Node.js 构建堆做限制，并在 Gateway 空闲时尝试回收可释放的堆内存。
- 启动时核对上游 Webapp 构建摘要。若更新后没有匹配的预编译前端，会尝试在 NAS 上重新构建，请预留内存和磁盘空间。

> 这些措施降低额外开销，但不会让模型推理在 NAS 上本地运行。实际内存会随启用的插件、连接器、活动会话和模型调用变化。

## 下载源与安全

- **直连官方源**：默认选项。
- **华为云 / 阿里云 / 腾讯云 PyPI**：用于 Python 依赖下载。
- **自定义 PyPI HTTPS simple 索引**：适用于自建或组织内镜像。

镜像仅是下载索引，不代表本项目对镜像运营方背书。失败时可切回官方直连或配置代理。源码始终从官方 GitHub 获取，不支持通过 PyPI 镜像更换源码仓库。

## 自动构建与上游同步

仓库包含以下 GitHub Actions：

- `CI Checks`：脚本语法、配置与单元测试。
- `Build and Release FPK`：构建 Full/Slim 安装包，执行离线 E2E 并发布 Release。
- `Sync Upstream`：每 6 小时自动检查上游 Hermes Agent 新稳定版，保持与上游版本号一致，自动同步封装资源、构建双架构安装包并更新 FnDepot 索引。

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

遵循上游许可要求；本仓库不复用或分发 Nous Research 官方 OAuth 客户端凭据。
