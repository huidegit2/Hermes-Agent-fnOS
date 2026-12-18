# 常见问题与排障指南 (TROUBLESHOOTING)

## 1. 打开网页出现 `Failed to execute 'insertBefore' on 'Node'`

- **原因**：浏览器自带网页翻译或翻译扩展（如 Edge/Chrome 自动翻译、沉浸式翻译）会往 React 19 的文本节点外包裹 `<font>` 标签，切换界面时触发 DOM 异常。
- **解决**：
  1. 本封装已自动给预编译 Webapp 注入 `notranslate` 保护；如仍遇到，请在浏览器中将 NAS 地址加入翻译插件白名单并 `Ctrl+F5` 刷新。
  2. 新版安装包已开箱默认启用官方 **简体中文**（并内置刷新持久化保护），无需再借助浏览器翻译。

## 2. 网页右上角提示「软件渲染已启用 — 检测到远程显示…GPU 加速已禁用」

- 这是 Hermes Desktop Webapp 运行在无头 NAS 服务器（而非本地桌面 Electron GPU 窗口）时的正常提示，直接点 `×` 关闭即可，不影响功能。

## 3. 首次启动拉取上游源码或依赖慢 / 失败

- 首次引导失败时，进度页会保持打开并显示错误原因与实时日志。
- 直接在页面底部的 **HTTP / HTTPS 代理** 输入框填入局域网代理地址（如 `http://192.168.1.2:7890`），点击 **「保存并重试」** 即可继续，无需 SSH 登录或重装。
- 也可以在飞牛「应用中心 → Hermes Agent → 配置」中预先配置代理地址。

## 4. 4 GB 内存 ARM64 飞牛（如 RK3566）如何安全更新不卡机？

- 推荐通过飞牛「**应用中心 → Hermes Agent → 配置**」将「上游原地更新动作」选为「下次启动时执行官方 `hermes update` 原地更新」并重启：
  - 系统会先停止占用内存的旧版 Gateway，再在轻量进度页（~6 MB）里执行更新；
  - 并且已启用 `HERMES_WEBAPP_DIST` 跳过 2 GB 内存的 Vite 前端现场编译，不会打满 Swap。
- 为照顾 4 GB 内存 ARM64 飞牛，首次安装已默认禁用 4 个未配置的重量级默认插件（`google`、`hermes-mobile-app-connector`、`qqbot`、`weixin`）与后台技能整理（`curator`），如需使用 QQ/微信机器人或 Google 插件，可在 Web 界面 **设置 → 插件** 中随时一键重新启用（后续重启与升级均保留你的选择）。

## 5. 卸载重装后提示 `exit 127` 或环境损坏

- 飞牛卸载应用默认保留 `/vol1/@appdata/com.hermes.agent` 数据目录。如果之前曾强行中断更新，旧启动器可能指向已失效的 Python 路径。
- 本包在启动时会自动运行 `hermes --version` 探测：一旦发现损坏启动器，会自动拉起中文修复引导页重新修复运行时，同时完整保留你的 `.env`、记忆、Skills 与对话记录。
- 如果希望彻底清空重来，请在卸载应用后手动删除残留的 `@appdata/com.hermes.agent` 及空共享目录 `hermes`。

## 6. 查看完整运行日志

- 引导与服务日志路径：`/vol1/@appdata/com.hermes.agent/hermes-fnos.log`（超过 5 MB 自动轮转）。
- 首次初始化与配置触发的更新日志也会实时展示在 Web 进度页中，支持一键复制。
