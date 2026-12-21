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
