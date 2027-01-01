# 更新日志 (CHANGELOG)

## [1.1.3] - 2027-01-01

- 自动同步上游 [NousResearch/hermes-agent v1.1.3](https://github.com/NousResearch/hermes-agent/releases/tag/v1.1.3)
- 同步上游官方 `install.sh`、图标资源与 `pm/lock.json` 中的 `uv` 版本校验值
- 自动预编译跨平台静态 Webapp 前端与 `x86_64` 离线种子并发布双架构 `.fpk`

## [1.1.2-2] - 未发布

- 默认启动链收敛为 Python supervisor → Bash watchdog，Rust watchdog 改为通过 `HERMES_FNOS_NATIVE_WATCHDOG=1` 显式启用，减少核心启动路径对原生动态组件的依赖。
- 保留 Rust models.dev 目录索引，继续降低大目录快照的冷加载内存；引导页状态接口改用日志游标增量返回，避免每次轮询重复传输完整日志。
- 增加启动模式和日志增量回归测试，统一开发文档与 E2E 默认模式说明。

## [1.1.2-1] - 未发布

本次飞牛封装修订沿用上游 [Hermes Agent v1.1.2](https://github.com/NousResearch/hermes-agent/releases/tag/v1.1.2)。

- 未完成的 Slim 安装改用 Full 时优先恢复离线环境。解压前记录暂存目录，中断后先回滚未完成的切换，再回收本次解压文件。
- 托管 Node 缺失时进入修复页。Full 可从种子单独恢复相同版本的 Node，Slim 重新运行在线引导。自检超时会保留原环境。
- 配置向导可单独修改管理员账号并保留密码。更新命令成功后即清除一次性标记，前端重试不再重复上游更新。
- 修正新装及旧版 Full 的 uv Python 链接。发布流程直接验证最终 Full FPK，按实际文件大小生成说明。

## [1.1.2] - 2026-12-28

- 自动同步上游 [NousResearch/hermes-agent v1.1.2](https://github.com/NousResearch/hermes-agent/releases/tag/v1.1.2)
- 同步上游官方 `install.sh`、图标资源与 `pm/lock.json` 中的 `uv` 版本校验值
- 自动预编译跨平台静态 Webapp 前端与 `x86_64` 离线种子并发布双架构 `.fpk`

## [1.1.1-2] - 2026-12-27

本次飞牛封装修订沿用上游 [Hermes Agent v1.1.1](https://github.com/NousResearch/hermes-agent/releases/tag/v1.1.1)（[源码提交 4f19896](https://github.com/NousResearch/hermes-agent/commit/4f19896848cf7d09d934ec99c12f1c2e6c7de6ec)）。已核对上游安装脚本、图标、许可证和两种架构的 uv 0.13.5 校验值。

- Rust 和 Bash 守护进程在 Gateway 退出后清理旧进程组，减少重启时因残留子进程占用端口而启动失败的情况。
- Full 切换运行环境时记录恢复进度。若进程中断，下次启动或重试时会先回滚未完成的切换。Slim 引导安装中断后会继续安装，即使已经生成命令行启动器。
- Webapp 新增完整目录校验，覆盖按需加载的模块、修改后的页面和 gzip 文件。升级时会重新生成缺少校验记录的旧版前端副本。
- Full 打包前检查离线种子的版本、架构、重定位信息和必需文件。上游同步同时推送主分支和标签，构建、验证与发布使用同一提交，发布前再次核对远端标签。

## [1.1.1-1] - 2026-12-25

本次为[飞牛封装修订版 v1.1.1-1](https://github.com/huidegit2/Hermes-Agent-fnOS/releases/tag/v1.1.1-1)，沿用上游 [Hermes Agent v1.1.1](https://github.com/NousResearch/hermes-agent/releases/tag/v1.1.1)。已有 v1.1.1 的用户可通过 FnDepot 更新 Slim，或在飞牛应用中心覆盖安装对应的 FPK。

- 启动自检改用本地运行时命令，超时不再触发重装。Full 修复先解压到临时目录，保留原运行环境和用户修改过的技能、插件、记忆及 SOUL.md，自检失败时回滚切换。
- 按上游源码摘要选择 Webapp。缺少前端时单独恢复，更新时不再沿用旧前端路径。安装包中的前端在切换前检查入口和引用的资源。
- 安装、配置和升级向导在写入失败时报告错误并回滚。同步监听端口时保留自定义字段，工作区路径被占用时提示处理。
- 统一 Rust 和 Bash 守护进程的更新锁等待与重启准备流程。拆分离线部署、配置、静态资源、模型探测和 Gateway 调优模块。
- 构建时固定上游源码标签。定时同步可按已推送标签补建未发布版本，或核对已发布安装包的 SHA-256 后补登 FnDepot。

| 正式版安装包 | 文件大小 | FnDepot |
|---|---:|---|
| [Slim x86_64](https://github.com/huidegit2/Hermes-Agent-fnOS/releases/download/v1.1.1-1/com.hermes.agent-slim-x86_64.fpk) | 34.9 MiB | 已收录 |
| [Slim ARM64](https://github.com/huidegit2/Hermes-Agent-fnOS/releases/download/v1.1.1-1/com.hermes.agent-slim-arm64.fpk) | 34.5 MiB | 已收录 |
| [Full x86_64](https://github.com/huidegit2/Hermes-Agent-fnOS/releases/download/v1.1.1-1/com.hermes.agent-full-x86_64.fpk) | 805.5 MiB | 手动安装 |

本版未使用飞牛开发者证书签名（`--nosign`）。三个安装包的 SHA-256 均与[发布清单](https://github.com/huidegit2/Hermes-Agent-fnOS/releases/download/v1.1.1-1/SHA256SUMS.txt)一致。

[发布流水线](https://github.com/huidegit2/Hermes-Agent-fnOS/actions/runs/51710148076)通过了 94 项 Python 测试、1 项 Rust 测试，以及 x86_64 和 ARM64 各 7 项 Slim 包内测试。Full 离线环境在不同路径解压后成功启动，Gateway 登录页返回 HTTP 200。以上验证在 Linux 运行器上完成，未覆盖真实飞牛 NAS 安装。

## [1.1.1] - 2026-12-24

- 自动同步上游 [NousResearch/hermes-agent v1.1.1](https://github.com/NousResearch/hermes-agent/releases/tag/v1.1.1)
- 同步上游官方 `install.sh`、图标资源与 `pm/lock.json` 中的 `uv` 版本校验值
- 自动预编译跨平台静态 Webapp 前端与 `x86_64` 离线种子并发布双架构 `.fpk`

## [1.1.0] - 2026-12-24

- 自动同步上游 [NousResearch/hermes-agent v1.1.0](https://github.com/NousResearch/hermes-agent/releases/tag/v1.1.0)
- 同步上游官方 `install.sh`、图标资源与 `pm/lock.json` 中的 `uv` 版本校验值
- 自动预编译跨平台静态 Webapp 前端与 `x86_64` 离线种子并发布双架构 `.fpk`

## [1.0.8-12] - 2026-12-23

本次正式版沿用上游 Hermes Agent v1.0.8，包含自 1.0.8-5 以来的以下改进。

- x86_64 和 ARM64 安装包内置 Rust 守护进程和模型目录索引，按需解析模型记录。原生组件不可用时保留 Python 回退路径。
- 工作台重连时减少重复读取。配置、模型信息、工具集和技能列表的只读操作减少对全局写入锁的等待，保留档案和密钥隔离。
- 打开模型列表时，在本次加载内复用供应商目录映射和未找到可用凭据的检查结果。已有模型列表的自定义端点自动探测时使用 1.5 秒快速模式，手动刷新仍执行完整探测。
- 上下文长度探测默认等待 80 毫秒，慢探测在后台继续，手动设置的长度优先。新增连接、模型列表和原生目录诊断日志。
- 修复网页版反复显示软件渲染提示的问题，保留真实的远程显示提醒，不改变 GPU 设置。

## [1.0.8-11] - 2026-12-23（Webapp 提示及连接优化测试版）

- 修复每次打开工作台都会出现的英文软件渲染提示。只在网页版过滤上游浏览器桥接返回的固定占位原因，不隐藏真实远程显示原因，也不修改 GPU 设置。
- 工具集和技能列表的只读扫描改用上游独立的档案与密钥作用域，不再占用配置写入所用的全局锁，减少默认目录和模型信息读取的排队等待。未匹配的上游实现仍按原方式执行。

## [1.0.8-10] - 2026-12-23（连接优化测试版）

- 让 `GET /api/config` 使用上游已有的只读档案作用域，避免排在耗时的工具集检查后面。保留原有登录校验、档案与密钥隔离、配置加载和写入锁。上游读取逻辑不匹配时沿用原路径。
- 将工具集、技能、模型列表和模型信息纳入固定路径慢请求日志，方便对照工作台打开时的并行请求。

## [1.0.8-9] - 2026-12-23（连接优化测试版）

- 减少 Webapp 打开和刷新时的重复读取。记录最近使用的网关、补齐旧会话所属档案时，保留正在加载和已缓存的状态、档案与配置。修改界面偏好只刷新偏好缓存。登录、退出、切换档案和修改配置仍会清空缓存。
- 在连接日志中补充耗时达到 500 毫秒的首屏读取。每个固定路径每 30 秒最多记录一次，不记录请求参数、请求头和响应内容。健康检查和会话列表仍然实时读取。

## [1.0.8-8] - 2026-12-23（连接诊断测试版）

- Webapp 每次重连仍独立申请一次性票据，但不再清空状态、配置、模型列表等读取缓存和正在合并的请求。登录、退出及配置写入仍会使缓存失效。
- `hermes-fnos.log` 新增 `fnOS connection:` 诊断：慢票据请求（≥500 ms）、后端接受连接与首帧发送耗时、连接结束时的断开标记、最长发送等待与事件循环延迟。不记录票据、地址、消息或断开原因原文。首帧耗时不含客户端网络往返，不代表浏览器已收到。未改变鉴权、心跳及超时策略。

## [1.0.8-7] - 2026-12-23（测试版）

- 模型设置的上下文长度探测默认只等待 80 毫秒。慢探测继续在后台执行，下一次读取可复用结果；用户手动配置的上下文长度仍然优先。不改变推理请求和上游鉴权。
- 相同配置下的并发探测合并，最多同时运行两个后台探测。Rust 模型目录按快照记住已完整查找但不存在的模型，避免重复扫描；刷新目录后重新查找。
- 在 `hermes-fnos.log` 分开记录原生扩展加载、查询钩子安装、目录就绪、首次查询命中及 Python 回退。不记录模型名、密钥或服务地址。
- 预压缩静态资源内存缓存连续闲置 5 分钟后随下一次清扫释放，磁盘文件不变。

## [1.0.8-6] - 2026-12-23

- Rust 混合运行时测试版，沿用上游 Hermes Agent v1.0.8。x86_64 与 ARM64 安装包内置原生组件，飞牛端无需编译。
- 模型目录保留原始 JSON 和索引，查询时按需解析单条记录。保留上游刷新、别名及 ETag 逻辑，扩展不可用时回退到 Python。
- Rust 守护进程负责更新锁等待、异常重启和进程组停止。安装、配置和修复仍由 Python 引导器完成，原生启动器不可用时沿用 Python 与 Bash。
- 增加可选的 Rust 静态文件读取，默认关闭。继续使用官方 Gateway 的端口、登录鉴权、WebSocket 和流式响应。

## [1.0.8-5] - 2026-12-23

- 修复刷新模型及保存设置时的并发缓存回填；按请求实际使用的 Profile 校验配置变化，无法解析时跳过缓存。
- 本地模型加载、Web 访问、消息平台及桌面控制状态改为实时读取。上下文长度探测仅长期缓存成功结果，未知结果的 HTTP 缓存最长 5 秒，手动刷新模型时同时失效。
- API 响应体缓存上限为 12 MiB，写入时优先清理过期项，有缓存时每 60 秒清扫一次。静态资源仍单独使用默认 6 MiB 的缓存。
- 闲置回收模型目录前按提供商核对磁盘副本，文件缺失、损坏或与内存不一致时保留内存数据；合并并发冷加载，避免重复解析。
- 修复 OpenAPI 文档路由未实际关闭、HEAD 响应长度及缓存开关失效问题，补充并发、过期及异常恢复回归测试。

## [1.0.8-4] - 2026-12-22

- 模型设置与全设置页加载加速 + 4 GB ARM64 内存深度瘦身（零上游源码修改，支持 `hermes update` 持久保留）：
  - **模型设置 8 个真实重接口全面纳入预压 gzip + Single-Flight 内存缓存**：覆盖 `/api/model/options`（60 秒，`?refresh=1` 点“刷新模型”自动穿透刷新）、`/api/model/info`、`/api/providers/oauth`、`/api/model/auxiliary`、`/api/model/moa`、`/api/delegation/routing`、`/api/local-models/status`、`/api/local-models/hardware`，并同步校验 `config.yaml` / `.env` / `auth.json` `mtime` 与写请求实时失效
  - **收紧 `/api/model/info` 实时网络探测阻塞**：将单次探测超时从 5 秒压至 2 秒（可配 `HERMES_FNOS_MODEL_PROBE_BUDGET_S`），并按 `(model, base_url, provider, profile)` 记忆探测结果 10 分钟，避免慢速中转/外网拖死模型设置页
  - **全设置页顺手提速**：新增 `/api/config/defaults`、`/api/config/schema`、`/api/config/issues`、`/api/env`、`/api/profiles`、`/api/tools/terminal/backends`、`/api/tools/toolsets`、`/api/tools/computer-use/status`、`/api/messaging/platforms`、`/api/mcp/servers`、`/api/audio/voice-config` 等只读设置接口的写失效压缩缓存；在 `index.html` 对 `settings-general-*.js` 注入低优先级闲时 `<link rel="prefetch">`
  - **内存瘦身与防 Swap 抖动**：
    - 在 `sitecustomize.py` 中新增 `agent.models_dev._models_dev_cache` 闲置自动驱逐（默认闲置 5 分钟清空 ~50–70 MiB 内存字典，本地磁盘缓存保持完整），配合 `gc.set_threshold(500, 8, 8)` 与 `malloc_trim(0)` 及时归还 Linux 内核内存
    - 读取缓存改为仅存预压 gzip 字节（约省 80% 缓存内存），禁用无用的 FastAPI OpenAPI/Swagger Schema 生成，并在大目录接口响应后触发防抖 `malloc_trim(0)`；静态热缓存默认上限微调至 `6 MiB`

## [1.0.8-3] - 2026-12-22

- 前端首屏加载与前后端建连极限优化（面向低功耗 ARM64 飞牛 NAS，零上游源码修改，支持 `hermes update` 持久保留）：
  - 在 `dist-webapp/index.html` 自动注入核心 JS（`main`、`browser-transport`、`vendor-react`、`sdk`）的 `<link rel="modulepreload">`，打破 `entry.js → /api/ui-preferences → import('./main')` 串行瀑布流，并在更新后自动刷新资源哈希
  - 静态资源预压缩升级为 `gzip level 9` 并覆盖 `/fonts/`、`/fonts-terminal/`、`/ds-assets/` 字体与资产；新增有界内存热缓存（默认上限 8 MiB，按 `mtime_ns + size` 校验防过期）与 512 KiB 大块读取，直连即可做到核心静态包 0 磁盘读、0 线程切换、0 CPU 压缩
  - 无头飞牛默认永久短路 Chromium 浏览器扫描（`real_profile_blocker` 0 ms 直接返回，保留 `HERMES_FNOS_BROWSER_SCAN=1` 开关）
  - 扩展首屏只读接口缓存至 `/api/ui-preferences`、`/api/config`、`/api/models`、`/api/skills`、`/api/dashboard/plugins`、`/api/dashboard/themes` 等，直接缓存预压 gzip 字节，支持 `config.yaml`/`.env` `mtime` 实时校验、禁止缓存含 `Set-Cookie` 响应，并在任意写请求后立即失效
  - 局域网默认关闭 `ws_per_message_deflate`（免除每帧流式 token 的事件循环同步 zlib 开销，保留 `HERMES_FNOS_WS_DEFLATE=1` 给公网弱网场景），拉长 HTTP `timeout_keep_alive` 至 60 秒减少重复 TCP 握手，并在可用时启用 `uvloop` C 事件循环
  - 扩大启动后后台预热范围至 `tui_gateway.ws`、`hermes_cli.mcp_startup` 与 `load_config()`，消除首次 WebSocket 连接的冷模块导入延迟

## [1.0.8-2] - 2026-12-22

- 针对低功耗 ARM64 飞牛（如 RK3566）优化前后端建立连接速度：
  - 为 `GET /api/status` 增加按登录态与 Host 隔离的 4 秒 TTL 缓存及并发单飞合并（Single-Flight），避免前端每秒轮询反复触发 YAML/SQLite/进程扫描把 Python GIL 与单核 CPU 打满（实测单次 `/api/status` 从 2.3–8.4 秒降至毫秒级，同时消除对 WebSocket `/api/ws` 握手的阻塞）；发生配置/认证写操作时立即失效缓存
  - 在无头 NAS 上对 Chromium 浏览器路径扫描（`real_profile_blocker`）增加 5 分钟缓存
  - 在 Web 服务加载后后台预热 `tui_gateway.ws`，消除浏览器首次建立 WebSocket 连接时的冷导入卡顿

## [1.0.8-1] - 2026-12-22

- 基于上游 [NousResearch/hermes-agent v1.0.8](https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.8) 发布 fnOS 性能优化版
- 补全 Gateway 账号密码登录页简体中文化（标题、账号/密码标签、登录按钮及错误提示统一为中文，与引导门户一致）
- 新增 Web 端加载加速优化：装配前端时离线预压缩 `.js` / `.css` / `.svg` / `.ttf` / `.json` 为 `.gz`，通过 venv `.pth` 钩子以零 CPU 开销直出预压缩资源（支持 `ETag`/`304`），动态 JSON 接口流式 GZip（跳过 SSE 流式对话与 WebSocket）
- 为 `/ds-assets/`、`/fonts/`、`/hermes*.png` 等静态大资源补齐 7 天 `Cache-Control` 缓存头，大幅提升低功耗 ARM64 飞牛（如 RK3566）与远程/组网访问的首屏和二次打开速度
- 支持 `x.y.z-r` 飞牛修订版本号（如 `1.0.8-1`）直接覆盖升级，完整保留全部用户数据与配置，同时保持上游新版本自动同步

## [1.0.8] - 2026-12-21

- 自动同步上游 [NousResearch/hermes-agent v1.0.8](https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.8)
- 同步上游官方 `install.sh`、图标资源与 `pm/lock.json` 中的 `uv` 版本校验值
- 修复引导门户预设 PyPI 镜像传播、`skip_update` 重试循环、`fnos.env` 引号解析与原子写入、卸载前孤儿进程清理等问题
- 适配 [FnDepot V2](https://github.com/EWEDLCM/FnDepot) 外部应用源规范（新增根目录 `fnpack.json` 与自动校验/发布联动）
- 修复同步上游与强制覆盖构建流程，定时每 6 小时自动追踪上游稳定版并保持与上游版本号一致
- 自动预编译跨平台静态 Webapp 前端与 `x86_64` 离线种子并发布双架构 `.fpk`

## [1.0.6] - 2026-12-19

### 本次发布
- 与上游 Hermes Agent 稳定版统一使用 `v1.0.6` 版本号。
- 失败重装时若程序目录存在但不是有效 Git checkout，先确认路径位于应用数据目录，再将旧目录改名为 `.broken-时间戳-PID` 备份；不会删除残留内容。符号链接或越界目录保持拒绝，需人工核查。
- 避免在进度日志中回显通过标准输入设置的管理员密码命令。
- 首次安装及配置页新增华为云、阿里云、腾讯云 PyPI HTTPS 镜像选择与自定义 PyPI simple 索引；Git 源码保持官方 GitHub，不开放自定义仓库以避免稳定版本 tag 来源混淆。
- 镜像配置会安全保存在权限 `0600` 的 `fnos.env`，在失败重试、Gateway watchdog 交接与后续配置变更中保持一致；清除镜像后会一并清理继承的 uv/pip 索引环境变量。
- 引导门户增加管理员认证、登录失败限速与同源写请求校验，并从状态响应和日志中移除代理、PyPI 地址中的凭据。
- 安装与更新子进程使用独立进程组，停止时回收其派生进程；看门狗配置同步失败时停止重启，避免继续加载旧配置。
- 发布工作流输入增加校验，阻止旧版本同步、移动既有 tag 和覆盖已有 Release 资产。
- 修复离线 E2E 测试组装，确保认证模块随 supervisor 复制，并检查最终 HTTP 状态码。

### 验证
- 单元测试：6 项通过。
- 脚本语法、向导 JSON、Python 编译与 `git diff --check` 通过。
- Full 离线 E2E：确认 Webapp 正常启动、Bash watchdog 交接、凭据安全写入及进程组干净停止。

## [1.0.6-fnos.2] - 2026-12-18

### 进程守护与生命周期加固
- 新增极轻 Bash 守护进程 `app/scripts/watchdog.sh`：`supervisor.py` 在完成引导/配置同步后通过 `os.execv()` 原地移交控制权（PID 不变），彻底释放约 19 MB 常驻 Python 引导器内存（守护自身降至 ~2 MB RSS）。
- Gateway 子进程改用独立进程组（`setsid`）启动，停止时通过进程组 `kill -TERM -- -PGID` 彻底回收派生子进程；异常退出支持更新锁避让、`--sync-only` 快速复检与 `2s → 60s` 指数退避。
- `cmd/main status` 增加僵尸进程（`Z`）过滤与子进程状态识别，`cmd/main stop` 补全进程组与残留进程清理。

### 极限内存优化（面向 4 GB ARM64 飞牛 NAS）
- 新增无侵入低内存运行时钩子 `app/runtime/lowmem/sitecustomize.py`（通过 `PYTHONPATH` 与 `HERMES_FNOS_LOWMEM=1` 激活，不改上游源码、完美兼容 `hermes update`），在启动峰值后（25s）及空闲期定期执行 `gc.collect() + libc.malloc_trim(0)` 归还堆碎片给系统内核。
- 收紧 glibc `MALLOC_MMAP_THRESHOLD_=65536` 与 `MALLOC_TRIM_THRESHOLD_=65536`（配合 `MALLOC_ARENA_MAX=2`）。
- 首次初始化自动应用 NAS 精简策略（受 `.fnos_defaults_applied` 保护，绝不覆盖用户后续手动调整）：按需禁用 4 个未配置默认插件（`google`、`hermes-mobile-app-connector`、`qqbot`、`weixin`）与后台技能整理 `curator.enabled: false`，用户可随时在 Web 界面重新开启。

### 默认简体中文 & 刷新持久化修复
- 后端初始化时在未显式设置 `display.language` 的情况下默认写入 `display.language: zh`（`preserve_keys` 持久化，不覆盖用户手动切换的其他语言）。
- 向预编译静态前端 `index.html` 注入轻量 `hermes-fnos-i18n-guard` 脚本，将用户在设置页切换的语言与后端 `config.yaml` 及 `localStorage` 双向同步，并在未配置时按浏览器语言自动默认中文，彻底解决默认英文与刷新后变回英文的问题。

## [1.0.6-fnos.3] - 2026-12-19

### 下载加速与来源审计
- 首装/应用配置增加下载源选项：华为云、阿里云、腾讯云 PyPI 镜像仅用于加速 Python 依赖；Git 源码保持官方 GitHub，避免镜像内容/稳定版 tag 与上游不一致。
- 可选择预设 PyPI 源或自定义 PyPI HTTPS simple 索引；配置经 shell-safe quoting 写入权限 `0600` 的 `fnos.env`，失败页重试、应用重启和 `.fpk` 升级均保留。
- 不改变官方 uv/GitHub Release 下载与 SHA256 校验；依赖锁文件的 hash 校验保持上游默认。镜像失败时可回切官方直连或使用 HTTP/HTTPS 代理。

## [1.0.6-fnos.1] - 2026-12-18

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
