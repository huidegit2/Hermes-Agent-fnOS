# 本地开发、自动同步与签名发布指南 (DEVELOPMENT)

## 目录结构

```text
Hermes-Agent-fnOS/
├── .github/workflows/
│   ├── ci.yml                # Push / PR 静态检查、LF/BOM 校验与单元测试
│   ├── release.yml           # 构建 Full x86_64 + 静态前端 + Slim x86_64/arm64 + 离线 E2E + 发布 Release
│   └── sync-upstream.yml     # 每日自动检查 NousResearch/hermes-agent 新版并链式触发 release.yml
├── app/
│   ├── scripts/install.sh    # 同步自上游的官方安装脚本（纯 LF，无 BOM）
│   ├── server/supervisor.py  # 零三方依赖的 Python 3 守护壳、引导/更新门户与低内存调优
│   └── ui/                   # 飞牛桌面快捷入口配置与官方图标
├── assets/                   # 上游原始矢量与高分辨率 PNG 图标
├── cmd/                      # 飞牛生命周期回调（main、install/config/upgrade/uninstall）
├── config/                   # 飞牛 privilege（run-as: package）与 data-share 资源声明
├── wizard/                   # 飞牛安装/配置/升级/卸载向导 JSON
├── scripts/
│   ├── build_seed.sh         # 构建可重定位 Full .tar.xz 离线种子并导出跨平台 webapp-dist.tar.gz
│   ├── e2e_offline_test.sh   # 异路径离线解压、重定位、鉴权与 Gateway HTTP 200 端到端测试
│   ├── fix_lf.py             # 统一清理 BOM 与 CRLF 并修正脚本执行权限
│   ├── generate_icons.py     # 由官方源图生成飞牛所需的 64x64 / 256x256 PNG
│   ├── sync_upstream.py      # 自动对比并同步上游 Release、install.sh、图标与 uv SHA256
│   └── update_fnpack.py      # 校验并按 FnDepot V2 规范自动更新根目录 fnpack.json
├── tests/                    # 单元测试套件（supervisor、mirror、uninstall、fnpack）
├── build.sh                  # 统一构建入口（slim x86 / slim arm / full x86）
├── fnpack.json               # FnDepot 外部应用源 V2 索引文件
└── manifest                  # 飞牛应用元数据
```

## Rust 原生运行时（开发分支）

构建机需要 Rust stable（至少 1.89，含 Cargo）、Linux 链接器。安装端仍需要系统 Python 3 和 Bash，不需要 Rust。`HERMES_BUILD_NATIVE=0` 可以构建不包含原生组件的兼容包；测试兼容包时也设置该变量。默认构建不会在编译失败时悄悄跳过 Rust。

- **启动**：`cmd/main` 检查 `runtime/bin/hermes-fnos --check`，缺失或无法执行时走原有 Python → Bash 路径。原生守护进程持有 supervisor PID，等待更新锁，调用一次性 `supervisor.py --prepare` 做安装、自检、修复和配置同步，再启动独立进程组。配置失败或退出码 78 不重启，其他退出退避 2–60 秒。更新仍由上游执行，没有新增独立的完整安装回滚。`HERMES_FNOS_NATIVE_WATCHDOG=0` 禁用。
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

Release 工作流会在 x86_64 和 ARM64 Linux 运行器上分别解开对应的 Slim 包，检查前端入口、运行原生组件测试并记录上述基准。可在同架构 Linux 主机上执行 `bash scripts/test_slim_fpk.sh dist/com.hermes.agent-slim-arm64.fpk` 复测 ARM64 包。测试版通过开发分支手动触发，勾选 `dry_run` 后仅上传 Actions 构建产物，跳过 Release 和 FnDepot 更新。

## 本地构建（Linux / WSL）

```bash
# 1. 运行静态、FnDepot V2 索引校验与单元测试
python3 scripts/fix_lf.py
python3 scripts/update_fnpack.py --validate
python3 -m unittest discover -s tests -p 'test_*.py' -v

# 2. 构建 Full x86_64（同时自动产出跨平台静态 webapp-dist-<ver>.tar.gz）
./build.sh full x86

# 3. 端到端离线启动实测
./scripts/e2e_offline_test.sh

# 4. 构建双架构 Slim（自动内嵌第 2 步生成的 webapp-dist-<ver>.tar.gz）
./build.sh slim x86
./build.sh slim arm
```

本地带飞牛开发者证书签名构建：

```bash
FNPACK_KEY=/path/to/developer.key \
FNPACK_CERT=/path/to/developer.crt \
./build.sh slim arm
```

## 在 GitHub Actions 中开启自动签名

默认未配置 Secrets 时，流水线会以 `--nosign` 构建并发布测试包；配置好以下两个 Repository Secrets 后，所有自动同步与 Release 产物都会**自动使用飞牛开发者证书签名**：

进入仓库 **Settings → Secrets and variables → Actions → New repository secret**：

1. `FNPACK_KEY`：粘贴 `developer.key` 的完整 PEM 文本内容
2. `FNPACK_CERT`：粘贴 `developer.crt` 的完整 PEM 文本内容

> 请切勿将 `developer.key` 提交到 Git 仓库。Workflow 在构建结束后会在 `if: always()` 步骤中立即销毁临时私钥文件。

## 手动触发上游同步或重打 Release

- **手动检查/同步上游**：在仓库 **Actions → Sync Upstream Hermes Agent → Run workflow**，留空即自动追踪最新稳定版，也可指定 `v1.0.x` 或勾选 `force` 强制重发。
- **手动重新构建当前版本**：在 **Actions → Build and Release FPK → Run workflow**，可勾选 `dry_run` 仅跑构建与 E2E 而不覆盖 Release。
