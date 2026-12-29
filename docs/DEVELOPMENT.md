# 本地开发、自动同步与签名发布指南

[本地构建](#本地构建) · [自动签名](#在-github-actions-中开启自动签名) · [发布流程](#构建验证与正式发布) · [发布恢复](#版本匹配与发布恢复)

飞牛封装版本取自 [manifest](../manifest)。以 [v1.1.1-1](../CHANGELOG.md) 为例，`1.1.1` 对应上游稳定版，`-1` 是飞牛封装修订号。FPK、缓存归档、Git 标签和 FnDepot 记录使用完整封装版本，构建离线种子时检出上游 `v1.1.1`。

## 目录结构

```text
Hermes-Agent-fnOS/
├── .github/workflows/
│   ├── ci.yml                # Push / PR 静态检查、LF/BOM 校验与单元测试
│   ├── release.yml           # 构建 Full x86_64 + 静态前端 + Slim x86_64/arm64 + 离线 E2E + 发布 Release
│   └── sync-upstream.yml     # 每 6 小时自动检查 NousResearch/hermes-agent 新版并链式触发 release.yml
├── app/
│   ├── scripts/install.sh    # 同步自上游的官方安装脚本（纯 LF，无 BOM）
│   ├── server/supervisor.py  # 系统 Python 3 引导、维护门户和 Gateway 启动准备
│   ├── server/deployment.py  # 原子写入和归档解压
│   ├── server/offline_seed.py # Full 暂存、重定位和运行时切换
│   ├── server/webapp_dist.py  # 上游构建摘要匹配、前端装配和预压缩
│   ├── server/webapp_config.py # 合并端口、语言和首次启动默认值
│   ├── server/gateway_env.py # 生成 Gateway 运行环境和网络设置
│   ├── server/callbacks.py    # 向导配置写入与回滚
│   ├── server/portal_perf*.py # 请求缓存、静态资源、模型探测和 Gateway 扩展
│   └── ui/                   # 飞牛桌面快捷入口配置与官方图标
├── assets/                   # 上游原始矢量与高分辨率 PNG 图标
├── cmd/                      # 飞牛生命周期回调（main、install/config/upgrade/uninstall）
├── config/                   # 飞牛 privilege（run-as: package）与 data-share 资源声明
├── wizard/                   # 飞牛安装/配置/升级/卸载向导 JSON
├── native/                   # Rust 守护进程和 Python 原生扩展
├── scripts/
│   ├── build_native.sh       # 构建指定架构的 Rust 程序与扩展
│   ├── build_seed.sh         # 构建可重定位 Full .tar.xz 离线种子并导出跨平台 webapp-dist.tar.gz
│   ├── e2e_offline_test.sh   # 异路径离线解压、重定位、鉴权与 Gateway HTTP 200 端到端测试
│   ├── test_slim_fpk.sh      # 在对应 CPU 架构上验证已打包的 Slim 文件
│   ├── fix_lf.py             # 统一清理 BOM 与 CRLF 并修正脚本执行权限
│   ├── generate_icons.py     # 由官方源图生成飞牛所需的 64x64 / 256x256 PNG
│   ├── reconcile_release.py  # 在定时同步前检查并补建未完成的发布
│   ├── sync_upstream.py      # 自动对比并同步上游 Release、install.sh、图标与 uv SHA256
│   └── update_fnpack.py      # 校验并按 FnDepot V2 规范自动更新根目录 fnpack.json
├── tests/                    # 单元测试套件（supervisor、mirror、uninstall、fnpack）
├── build.sh                  # 统一构建入口（slim x86 / slim arm / full x86）
├── fnpack.json               # FnDepot 外部应用源 V2 索引文件
└── manifest                  # 飞牛应用元数据
```

## Rust 原生运行时

构建机需要 Rust stable（至少 1.89，含 Cargo）、Linux 链接器。安装端仍需要系统 Python 3 和 Bash，不需要 Rust。`HERMES_BUILD_NATIVE=0` 可以构建不包含原生组件的兼容包；测试兼容包时也设置该变量。默认构建不会在编译失败时悄悄跳过 Rust。

- **启动**：默认使用 Python `supervisor.py` 完成安装、自检、修复和配置同步，再交给轻量 Bash watchdog 常驻守护。它等待更新锁、维护 Gateway 独立进程组，并在异常退出时按 2–60 秒退避重启。`runtime/bin/hermes-fnos` 是可选的 Rust watchdog，设置 `HERMES_FNOS_NATIVE_WATCHDOG=1` 后启用。原生 watchdog 仍调用同一个 `supervisor.py --prepare`，因此两条控制平面共享恢复和配置逻辑。配置失败或退出码 78 不重启，Full 运行时切换自检失败时回滚，上游原地更新仍由上游管理。
- **目录**：`portal_native.py` 通过虚拟环境钩子加载 `runtime/lib/_fnos_catalog.abi3.so`（CPython 3.10+）。只在 Gateway 导入 `agent.models_dev` 时装配，保留上游网络、ETag、别名、配置覆盖及异常处理。磁盘快照只保存原始文本、索引和提供商字段，按需解析单条记录；网络刷新仍会短暂生成完整字典，写入验证通过才压缩。`HERMES_FNOS_NATIVE_CATALOG=0` 禁用。
- **静态文件**：`HERMES_FNOS_NATIVE_WEB=1` 开启实验路径（默认关闭，需要 Web 性能中间件）。仅为已匹配的预压缩资源提供 Rust 文件定位、校验和读取，沿用 ASGI 的响应头、缓存和流控。没有额外 TCP 端口或反向代理，不接管登录、API、WebSocket 或 SSE。以上变量在启动 `cmd/main` 前设置，修改后需重启。

```bash
# 使用本机链接器；x86 主机交叉编译 ARM64 另需 gcc-aarch64-linux-gnu
rustup target add aarch64-unknown-linux-gnu
# 或按 Release 工作流安装 cargo-zigbuild 0.25.1 和 Zig 0.13.0，设置
# export HERMES_USE_ZIG=1  # 两种架构均以 glibc 2.31 为基线
cargo test --locked --manifest-path native/Cargo.toml
export FNOS_TEST_APP="$(mktemp -d)"
bash scripts/build_native.sh x86 "$FNOS_TEST_APP"
python3 -m unittest discover -s tests -v
HERMES_APP_DIR="$FNOS_TEST_APP" python3 scripts/bench_catalog.py
```

基准使用合成数据，分进程比较冷加载、额外常驻内存和精确命中耗时。原生路径会在命中时解析 JSON，单项热查可能更慢。该测试不代表真实模型设置页延迟或整机内存。

Release 工作流会在 x86_64 和 ARM64 Linux 运行器上分别解开对应的 Slim 包，检查前端入口、运行原生组件测试并记录上述基准。复测命令见[本地构建](#本地构建)。

### 模型设置与内存复测（1.0.8-7）

- `/api/model/info` 调用上游的上下文长度解析器，默认最多等 80 ms **用于探测**，不限制整页耗时。`HERMES_FNOS_MODEL_PROBE_BUDGET_S` 可设为 0.01–10 秒。超过预算先按上游约定返回 `auto_context_length=0`（未知），保留 `config_context_length`。页面不会主动推送更新；稍后重新打开即可读取结果。未解析响应的 HTTP 缓存最长 1 秒。
- 同一模型、端点、提供商、Profile、配置文件时间戳和刷新代次共享一次探测；保留请求的上下文。全进程最多两个探测同时运行，满载时先返回未知，不排队。成功缓存 10 分钟，失败冷却 5 秒，合计最多 32 条。`refresh=1` 使旧代结果失效；`HERMES_FNOS_MODEL_CACHE_TTL=0` 禁用此缓存及后台探测，沿用上游限时调用。不会缓存跨会话的 `model.options` WebSocket 响应。
- 原生目录的未命中缓存只保存完整遍历未找到的键，按提供商、模型名、后缀策略及别名范围隔离。每个目录快照最多 512 项，换快照或闲置驱逐后不再复用。静态文件内存缓存自最后一次命中或写入起 300 秒后，在下一次 60 秒清扫时清空。
- 检查本次 Gateway 启动后的 `hermes-fnos.log`，筛选 `fnOS catalog:`。`extension loaded` 只表示动态库已加载，`lookup hook installed` 表示已接管上游查询，`native snapshot ready` 表示快照可用，`native lookup hit` 才表示至少一次模型查询通过原生索引成功取到记录。`disabled` 表示显式关闭，`no disk snapshot` 在首次安装时可能正常，`fallback:` 表示发生过回退。每种事件每进程只记一次，不代表每次请求的状态。

### 模型列表复测（1.0.8-12）

- 分别在已有模型和未配置模型的自定义端点打开列表，再手动刷新。仅普通打开、已有显式模型且需要实时探测时启用上游的快速模式。1.5 秒是单次探测预算，不是整个列表的耗时上限。
- 检查 `fnOS connection: picker_ms=...` 日志。列表生成达到 500 毫秒时，`kind=open`、`kind=refresh`、`kind=usage` 分别标记普通打开、手动刷新和用量查询。对照 HTTP 的 `slow_read_ms` 观察生成列表以外的等待。
- 切换档案、变更供应商配置后复测。供应商映射和不可用检查的复用仅限一次同步列表生成，异常退出时也要恢复之前的上下文。模型信息读取仅在匹配上游只读函数时改用 `_config_profile_scope`。

### Webapp 连接复测（1.0.8-11）

- 浏览器桥接完成后，只有 `data-hermes-desktop-host="browser"` 且远程显示原因恰好为服务器后端占位文本时才返回空值。验证升级已有前端和首次解包两条路径，重复刷新不应出现软件渲染误报。保留原生桌面和其他原因的通知。
- 工具集和技能列表只对已识别的只读扫描回调使用 `_config_profile_scope`。上游更新后确认回调不写入配置；若闭包不匹配，保留原锁。复测时阻塞模拟工具集检查，确认 `/api/fs/default-cwd` 和模型配置可提前返回，并确认写操作仍走原锁。

`GET /api/config` 的只读回调使用上游 `config_scoped_to_thread`，仍绑定档案目录和密钥作用域，但不排队等待工具集等操作持有的 `_SKILLS_PROFILE_LOCK`。仅替换已识别的读取回调，不修改写入或全局锁。上游升级后用隔离环境模拟 `get_toolsets` 内的慢订阅检查，同时读取包含默认值和仅保存值两种配置；两者均应在检查结束前返回，错误档案仍应被拒绝。日志中可对照 `/api/tools/toolsets`、`/api/skills`、`/api/model/options` 和 `/api/model/info` 的耗时；时间重叠本身并不能证明锁竞争。

1. 用同一账号和浏览器分别测登录后第一次打开、连续刷新、闲置后重连。以页面导航开始为起点，在浏览器网络面板区分申请连接票据、WebSocket 打开、收到 `gateway.ready`、收到 `client.hello` 的响应这几个时点。不要把并行请求的耗时相加当作页面等待时间。
2. 在 `hermes-fnos.log` 中筛选 `fnOS connection:`。`slow_read_ms` 和 `slow_ticket_ms` 是后端处理超过或等于 500 毫秒的请求。前者只记录固定路径，按路径每 30 秒最多一次。`accept_ms` 和 `first_frame_ms` 都从 WebSocket 进入中间件时起算，负值表示没观察到相应事件。首帧完成发送的时间不包括浏览器接收和渲染。
3. 按 `ws` 标识匹配同一连接的开始与结束记录。`max_loop_lag_ms` 是每秒定时回调的最大延迟，`max_send_ms` 是后端最长一次发送的等待时间。刷新页面也可能产生 `send_error`，需要结合时间与浏览器端断开情况判断。

每次申请连接票据都调用上游接口。启动阶段的 `POST /api/gateway-connections/last-used` 和 `POST /api/sessions/owner-backfill` 只涉及连接记录和会话归属，两者的内容均不在读取缓存内。`PATCH /api/ui-preferences` 在写入前后分别清除偏好数据及其在途请求。其余写入仍完整失效。升级上游后若这些接口修改了更多数据，需要重新检查失效范围。

## 本地构建

在 x86_64 Linux 或 WSL 的仓库根目录执行。先按[原生运行时说明](#rust-原生运行时)准备编译工具和 ARM64 目标。首次构建需要联网。Full 端到端脚本会临时使用端口 `19120`。

```bash
# 1. 检查索引、Rust 代码和单元测试
python3 scripts/update_fnpack.py --validate
cargo fmt --manifest-path native/Cargo.toml --check
cargo clippy --manifest-path native/Cargo.toml --locked --all-targets -- -D warnings
cargo test --manifest-path native/Cargo.toml --locked
export FNOS_TEST_APP="$(mktemp -d)"
bash scripts/build_native.sh x86 "$FNOS_TEST_APP"
python3 -m unittest discover -s tests -p 'test_*.py' -v

# 2. 构建 Full，并在另一目录解压种子、验证登录页和停止流程
./build.sh full x86
./scripts/e2e_offline_test.sh dist/com.hermes.agent-full-x86_64.fpk

# 3. 复用同一版本的预编译 Webapp 构建两个 Slim 包
./build.sh slim x86
./build.sh slim arm

# 4. 在 x86_64 主机验证 x86_64 包
bash scripts/test_slim_fpk.sh dist/com.hermes.agent-slim-x86_64.fpk
```

要验证 ARM64 包，将它和同一提交的源码放到 ARM64 Linux 主机上，在仓库根目录运行 `bash scripts/test_slim_fpk.sh dist/com.hermes.agent-slim-arm64.fpk`。交叉编译成功后仍需在目标架构加载扩展并运行守护进程。

Full 打包会先流式读取种子归档，并核对封装版本、目标架构、重定位信息、启动器权限及运行时文件。显式传入 `HERMES_SEED_TAR` 时文件必须存在且元数据匹配。x86_64 构建机只自动生成 x86_64 Full 种子，ARM64 可使用对应且已验证的归档。运行 `python3 -m unittest discover -s tests -p 'test_release.py' -v` 可验证这些拒绝条件以及本地 Git 标签恢复流程。

运行 `python3 -m unittest discover -s tests -p test_recovery.py -v` 可在临时目录验证安装中断、Node 修复、账号变更与更新重试。Full 端到端脚本传入 `.fpk` 时会解开最终安装包，使用随包的 `cmd`、原生组件和离线种子启动，停机后还会验证账号改名及 uv 链接。直接传入种子路径或省略参数可测试当前工作区源码。脚本需要 Linux，运行时并未强制隔离外网。

默认缓存位于 `$HOME/.cache/hermes-fnos-build`，可在构建前导出 `HERMES_BUILD_CACHE` 指向其他目录。`build.sh` 会复用已有的 `hermes-seed-<版本>-x86_64.tar.xz`。如果只有种子而缺少 `webapp-dist-<版本>.tar.gz`，请换用空缓存重新构建 Full，或通过 `HERMES_WEBAPP_TAR` 指定同版本的静态前端归档。缺少该归档时，本地 Slim 构建仍可完成，但包内前端检查会失败。

仅在需要修复换行或执行权限时运行 `python3 scripts/fix_lf.py`。此命令会改写工作区文件，运行后请检查差异。

如需在本地签名，构建时指定飞牛开发者证书和私钥路径。

```bash
FNPACK_KEY=/path/to/developer.key \
FNPACK_CERT=/path/to/developer.crt \
./build.sh slim arm
```

## 在 GitHub Actions 中开启自动签名

在仓库 **Settings → Secrets and variables → Actions → New repository secret** 中分别添加两项配置。仅当两项均已配置时，工作流才会使用飞牛开发者证书签名。缺少任意一项时，构建命令会使用 `--nosign`。

| Repository Secret | 内容 |
|---|---|
| `FNPACK_KEY` | `developer.key` 的完整 PEM 文本 |
| `FNPACK_CERT` | `developer.crt` 的完整 PEM 文本 |

> 请切勿将 `developer.key` 提交到 Git 仓库。Workflow 在构建结束后会在 `if: always()` 步骤中立即销毁临时私钥文件。

## 构建验证与正式发布

| 目标 | 入口与参数 |
|---|---|
| 仅验证分支 | 在 [Build and Release FPK](https://github.com/huidegit2/Hermes-Agent-fnOS/actions/workflows/release.yml) 点击「Run workflow」，选择分支并勾选 `dry_run`。工作流保留构建产物，跳过 GitHub Release 和 FnDepot 更新。 |
| 发布飞牛封装修订版 | 更新 `manifest` 和 `CHANGELOG.md`，等待主分支 CI 通过。为已验证的提交创建 `v<封装版本>` 标签，推送标签即自动启动正式构建。 |
| 手动同步上游 | 在 [Sync Upstream Hermes Agent](https://github.com/huidegit2/Hermes-Agent-fnOS/actions/workflows/sync-upstream.yml) 点击「Run workflow」。留空 `tag` 检查最新稳定版，也可指定完整上游标签，如 `v1.1.1`。有更新时会提交、打标签并调用发布工作流。 |

手动构建的 `version` 必须与所选提交的 `manifest` 一致。`overwrite` 会替换同名 Release 的文件并更新索引，`force` 还可能移动已有标签。常规发版请保留两者的默认关闭状态。

正式构建先验证 Full 离线启动，再分别构建并测试两个 Slim 包。发布后核对以下三项。

1. GitHub Release 已公开，未标记为预发布。三个 FPK、`SHA256SUMS.txt` 和签名说明齐全。
2. 每个文件的 SHA-256 与清单一致。可按[安装包校验说明](TROUBLESHOOTING.md#校验安装包)复核。
3. `main` 上的 [fnpack.json](../fnpack.json) 已登记相同版本，两份 Slim 的下载地址、字节数与 SHA-256 均与发布文件一致。拉取索引提交后运行 `python3 scripts/update_fnpack.py --validate`。

可对照 [v1.1.1-1 的六项发布任务](https://github.com/huidegit2/Hermes-Agent-fnOS/actions/runs/51710148076)查看执行顺序。Full 测试模拟 fnOS 回调并检查 Gateway 登录页，真实设备上的安装向导、权限和共享目录挂载仍需单独验证。

## 版本匹配与发布恢复

构建新种子时检查缓存源码与标签是否一致。运行时使用托管 Node 执行上游 `freshness.mjs`，核对 `hermes-build.json` 中的 `inputs.sourceHash`，并检查入口文件及其引用的资源。摘要只在当前准备进程内缓存，更新或切换运行时后重新计算。若无匹配的预编译前端，启动器会尝试调用 `hermes webapp --build-only`。

启动器先按上游清单验证原始 Webapp 产物的完整目录摘要，再用独立副本加入 fnOS 页面改动和 gzip 文件。完成修改后记录发布目录的完整摘要。旧版目录缺少完整校验清单时，启动器会用校验通过的 FPK 归档重新发布，或在没有可用归档时尝试重建。

上游同步用一次原子推送更新 `main` 和版本标签。手动开启强制同步只允许替换标签，`main` 仍须快进。Full、Slim、产物验证和发布均检出同一个构建提交。新建 Release 或覆盖现有资产前，会核对远端标签是否指向该提交。只有直接从分支手动触发的新发布可以为本次构建创建缺失标签。

定时同步会检查当前 manifest 对应的远端标签和 Release。若已有标签但缺少 Release 和索引记录，复用原提交重新构建。若只有索引缺失，先按发布清单验证两个 Slim 包，再写入 FnDepot。历史标签缺失时，工作流会警告并保留现场，请人工核实原始构建提交。已有索引却缺少 Release，或者 Release 处于草稿、预发布状态或资产不全时，也需要人工核查。
