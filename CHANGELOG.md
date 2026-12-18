# 更新日志 (CHANGELOG)

## [1.0.6] - 2026-12-18

### 新增
- 首发 **Hermes Agent for 飞牛 fnOS** 纯原生 `.fpk` 封装（基于上游 [NousResearch/hermes-agent v1.0.6](https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.6)），延用上游名称与官方图标，无需 Docker 容器。
- 同时提供 **Slim 轻量引导版**（`x86_64` ~35 MB / `arm64` ~34 MB）与 **Full 全量离线预装版**（`x86_64` ~548 MB，`.tar.xz` 高压缩种子 + 异路径自动重定位）。
- 对接上游官方统一入口 `hermes gateway run --replace`（新版 Desktop Webapp + Gateway 合一）与 `hermes webapp password --password-stdin` 安全鉴权。
- 1:1 复刻官方 `@nous-research/ui` 视觉风格（`#170d02` + `#ffac02` 琥珀金 + 点阵背景）的 5 步中文可视化引导/更新页，支持页内改代理重试与日志一键复制。
- 自动挂载飞牛共享工作区 `hermes/workspace` 到 `$HERMES_HOME/workspace`。
- 新增 GitHub Actions 全自动上游同步（`sync-upstream.yml`）、CI 校验（`ci.yml`）与双架构自动构建发布流水线（`release.yml`）。

### 优化与修复
- Slim 与 Full 均通过上游官方 `HERMES_WEBAPP_DIST` 复用跨平台预编译静态 Webapp 前端，彻底消除低功耗 ARM64 飞牛上 962 包、2 GB 内存的 Vite 现场编译卡死。
- 针对 4 GB 内存 ARM64 飞牛（如 RK3566）加入 `MALLOC_ARENA_MAX=2`、`MALLOC_MMAP_THRESHOLD_=131072`、`UV_CONCURRENT_INSTALLS=2` 与 `NODE_OPTIONS=--max-old-space-size=512` 调优。
- 自动向预编译静态 `index.html` 注入 `<meta name="google" content="notranslate">` 与 `translate="no"`，修复浏览器自动翻译引起的 React 19 `insertBefore` 崩溃。
- `supervisor.py` 增加 `hermes --version` 真机自检（修复残留损坏启动器导致的 `exit 127`）、Gateway 异常/更新后自动守护重拉（respawn），以及 `cmd/main stop` 全量清理子进程。
