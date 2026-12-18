# Hermes Agent for 飞牛 fnOS

<p align="center">
  <img src="ICON_256.PNG" width="128" height="128" alt="Hermes Agent Logo" />
</p>

<p align="center">
  <b>将开源自主 AI Agent <a href="https://github.com/NousResearch/hermes-agent">NousResearch/hermes-agent</a> 封装为飞牛 fnOS 纯原生 <code>.fpk</code> 应用</b><br/>
  无需 Docker 容器 · 延用官方名称与图标 · 独立 Python 3.14 沙箱 · 支持双轨持续更新与 4 GB 内存 ARM64 飞牛优化
</p>

---

## 核心特性

- **纯原生运行（无 Docker、不污染宿主机）**
  - 以非 root 飞牛 `package` 用户运行，完全基于上游 `pm` + `uv` 托管独立的 **Python 3.14** 运行环境，不改动飞牛 Debian 12 系统 Python 3.11。
- **开箱即用官方统一架构（Webapp 工作台 + Gateway 合一）**
  - 直接运行上游非弃用的官方统一入口 `hermes gateway run --replace`（默认端口 `9120`），单进程提供新版 **Hermes Desktop Webapp**、长期记忆、Skills、定时任务、MCP 以及 Telegram / Discord / 飞书 / 钉钉 / 企业微信等消息通道。
  - 安装向导直接设置端口、管理员账号与登录密码（通过官方 `hermes webapp password --password-stdin` 写入 scrypt 哈希，临时明文即用即删），满足上游局域网强制鉴权要求。
- **专为低内存 ARM64 飞牛深度调优 & 极轻进程守护**
  - Slim 包内置跨平台预编译静态 Webapp 前端，并通过上游原生环境变量 **`HERMES_WEBAPP_DIST`** 接管，**无论首次初始化还是后续 `hermes update`，均彻底跳过 962 包、峰值 2 GB 内存的 NAS 现场 Vite 编译**。
  - **~2 MB 极轻 Shell 守护进程交接**：初始化/配置同步完成后，`supervisor.py` 通过 `os.execv()` 原地替换为轻量 `watchdog.sh`（PID 不变，直接释放约 19 MB Python 常驻内存），并以独立进程组（`setsid` / `killpg`）托管 Gateway，支持崩溃指数退避（2s→60s）、更新锁避让与干净全量停机。
  - **多层内存压榨**：注入 `MALLOC_ARENA_MAX=2`、`MALLOC_MMAP_THRESHOLD_=65536`、`MALLOC_TRIM_THRESHOLD_=65536`、`UV_CONCURRENT_INSTALLS=2`、`NODE_OPTIONS=--max-old-space-size=512` 与无侵入 `sitecustomize` 空闲期 `gc.collect() + malloc_trim(0)` 归还钩子；首次安装默认按需禁用未配置的 4 个重量级默认插件（`google` / `hermes-mobile-app-connector` / `qqbot` / `weixin`）与后台技能整理（随时可在 Web 界面一键开启），显著降低 4 GB ARM64 设备常驻内存。
- **开箱默认简体中文 & 刷新持久化保护**
  - 首次初始化自动写入 `display.language: zh`（不覆盖用户后续手动修改的语言），并向静态前端 `index.html` 自动注入防浏览器自动翻译保护（修复 React 19 `insertBefore` 崩溃）与轻量 i18n 守卫脚本，彻底解决浏览器 Webapp 默认英文及刷新后语言重置的问题。
- **与官方一致的引导体验 & 双轨持续更新**
  - 首次初始化/原地更新期间在应用端口展示与官方 `@nous-research/ui` 风格一致（`#170d02` 深琥珀黑 + `#ffac02` 琥珀金 + 点阵纹理）的 **5 步可视化中文进度页**，支持实时日志查看、复制以及失败后直接在网页内填写代理重试。
  - 支持 **上游原地更新**（应用中心配置勾选或网页内触发，带 Gateway 自动守护重拉与损坏启动器自检修复）与 **飞牛 `.fpk` 无损升级**，数据、记忆、会话、Skills 与共享工作区 `hermes/workspace` 永久保留。
- **全自动上游同步与发布流水线**
  - 仓库内置 GitHub Actions 定时任务（每天北京时间 10:00 检查 [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent/releases) 新版本），发现新稳定版后自动同步官方 `install.sh`、图标与 `uv` 哈希、预编译静态前端与离线种子、跑通真实 E2E 启动测试并自动发布 GitHub Release。

---

## 安装包形态选择

前往 [Releases](https://github.com/huidegit2/Hermes-Agent-fnOS/releases) 下载对应架构的 `.fpk`：

| 安装包 | 架构 | 体积 | 适用场景 |
|---|---|---|---|
| `com.hermes.agent-slim-x86_64.fpk` | `x86_64` | ~35 MB | **推荐常规 x86 飞牛**：包体轻巧，内置 `uv` 与预编译静态 Webapp，首次启动联网拉取上游稳定版 |
| `com.hermes.agent-slim-arm64.fpk` | `arm64` | ~34 MB | **推荐 ARM64 飞牛（RK3566/RK3588 等）**：内置预编译静态 Webapp + 4 GB 低内存优化，免现场前端编译 |
| `com.hermes.agent-full-x86_64.fpk` | `x86_64` | ~548 MB | **离线 / 内网 x86 飞牛**：预置完整 `v1.0.6` 源码、Python 3.14、全部依赖与前端（`.tar.xz` 压缩），安装后约 1 分钟免联网直达登录页，联网后同样支持 `hermes update` |

---

## 快速安装与使用

1. 打开飞牛 fnOS「**应用中心 → 设置 → 手动安装应用**」，上传对应架构的 `.fpk`。
2. 在安装向导中填写：
   - **Web 工作台端口**：默认 `9120`（可自定义 `1024–65535`，自动同步桌面快捷入口）
   - **管理员账号与密码**：密码至少 6 位，用于登录局域网 Web 工作台
   - **HTTP/HTTPS 代理（可选）**：国内网络拉取 GitHub / 调用海外大模型 API 建议填写，如 `http://192.168.1.2:7890`
   - **上游更新通道**：默认 `stable`（官方稳定版）
3. 点击「启动」后，从飞牛桌面打开 **Hermes Agent** 图标：
   - 首次启动会自动展示中文 5 步初始化/离线部署进度页；
   - 完成后自动刷新进入 **Hermes Agent 官方登录页**，输入刚设置的账号密码即可使用；
   - 登录后默认即为官方内置 **简体中文**（可随时在 **设置 → 外观 → 语言** 切换其他语言并跨刷新持久化），并在 **模型/Providers** 中配置 API Key 即可开始使用。

---

## 目录结构与数据持久化

| 目录 | 路径 | 用途 | 升级/卸载保留 |
|---|---|---|---|
| 只读应用包 | `$TRIM_APPDEST` | fnOS 生命周期脚本、守护进程、内置 `uv` 与静态 Webapp 归档 | 随 `.fpk` 升级替换 |
| 可写程序区 | `$TRIM_PKGVAR/hermes-agent` | Hermes Agent 官方 git 仓库与启动器 | 升级保留，支持 `hermes update` |
| 私有数据区 | `$TRIM_PKGVAR/home` (`HERMES_HOME`) | `config.yaml`、`.env`（`600` 权限）、`memories/`、`sessions/`、`skills/`、`cron/`、`tools/` | **升级永久保留** |
| 共享工作区 | 飞牛共享目录 `hermes/workspace` | 挂载到 `$HERMES_HOME/workspace`，可在飞牛文件管理直接存取 | **永久保留** |

---

## 更新方式（双轨可选）

1. **通过飞牛应用配置一键原地更新（4 GB 内存设备最推荐）**
   - 进入「应用中心 → Hermes Agent → 配置」，将「上游原地更新动作」选为「**下次启动时执行官方 `hermes update` 原地更新**」，保存后重启应用。
   - 该方式会先停掉旧版 Gateway 释放内存，再在 6 MB 的进度页内执行官方更新，安全不撑爆 Swap。
2. **跟随本仓库 GitHub Release 覆盖升级 `.fpk`**
   - 当上游更新了前端界面或工具链锁文件时，直接下载本仓库自动发布的最新 `.fpk` 覆盖安装即可，原有数据、配置、密码、记忆与端口全部无损继承。

---

## 更多文档

- 常见问题与排障指南：[docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)
- 本地构建、自动同步与开发者签名配置：[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)
- 版本更新日志：[CHANGELOG.md](CHANGELOG.md)

## 致谢与协议

- 上游项目：[NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)（[MIT License](UPSTREAM_LICENSE)）
- 本飞牛封装仓库同样采用 [MIT License](LICENSE) 开源；遵循上游协议要求，不复用或分发任何 Nous Research 官方 OAuth Client 凭据。
