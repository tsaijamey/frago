# 安装指南

[English](installation.md) · [返回 README](../README.zh-CN.md)

frago 是一款运行在你自己电脑上的本机 Agent OS，常驻着数字员工。一条命令会装好运行时、启动本地服务，并打开主理人驾驶舱，里面已有两位预置员工：`hr` 与 `personal-assistant`。

## 30 秒安装

macOS 与 Linux：

```bash
curl -fsSL https://frago.ai/install.sh | sh
```

Windows（PowerShell）：

```powershell
irm https://frago.ai/install.ps1 | iex
```

`install.sh` 的可选参数：

```bash
curl -fsSL https://frago.ai/install.sh | sh -s -- --cn        # 中国大陆镜像
curl -fsSL https://frago.ai/install.sh | sh -s -- --official  # 全球官方源
curl -fsSL https://frago.ai/install.sh | sh -s -- --no-start  # 只安装并校验，不启动
```

Windows 上可向 `install.ps1` 传入 `-Source cn|official` 或 `-NoStart`。

命令执行后自动发生三件事：

1. 脚本安装 `git`、`tmux`、`ffmpeg`、`uv`、Python 3.13 与 `frago-cli`。内置的 CoreAgent 不需要任何外部 CLI 智能体，脚本也不会检查 Node.js。
2. 启动本地服务，地址为 `http://127.0.0.1:8093`。
3. 打开驾驶舱。首次访问 `http://127.0.0.1:8093` 会进入 `#setup` 向导。

`#setup` 向导负责三件事：界面语言、模型 Provider 与 API Key（含只读连通实测），以及钩子复核。它不负责飞书渠道向导、Chrome for Testing 预下载与开机自启。

- 开机自启：运行 `frago autostart enable`。
- 飞书渠道配置、无头环境初始化或预拉 Chrome for Testing：按需运行 `frago init`。首次执行 `frago browser start` 时也会自动拉取 Chrome for Testing。

## 验证与体检

```bash
frago --version            # 已安装版本
frago doctor               # 只读环境体检
frago doctor --json        # 机器可读报告
frago server status        # 服务状态与绑定地址
```

`frago doctor` 会检查运行时、`frago-core`、模型配置、8093 端口、开机自启、代理设置与浏览器可用性。遇到问题先运行它。

## 日常启动

`frago start` 会启动本地服务，并以 Chrome app 模式打开一个没有浏览器边框的应用窗口。如果 Chrome app 模式不可用，会回退到默认浏览器。`frago server start` 只启动后台守护进程，不打开窗口。

随时可以访问 `http://127.0.0.1:8093`。侧栏有十项：任务、桌面、结对、员工、配方、事务、定时任务、数据、文件、设置。从「员工」页开始。

## 首启向导与 frago init

按下面的边界选择入口：

- `#setup` 负责语言、模型 Provider 与 API Key、只读连通实测与钩子复核。
- `frago autostart enable` 负责开机自启，用 `frago autostart status` 查看状态。
- `frago init` 负责飞书渠道向导、无头环境初始化与 Chrome for Testing 预下载，也会写入预置员工 `hr` 与 `personal-assistant`。

`frago init` 参数：

```bash
frago init                     # 交互式初始化
frago init --non-interactive   # 接受默认值
frago init --skip-deps         # 跳过浏览器预下载
frago init --show-config       # 打印解析后的配置
frago init --reset             # 重置配置并重新运行
```

`frago init` 会确认 `frago-core` 存在，并把 `claude-code`、`node`、`tmux` 作为可选项报告。它不会自动安装 Claude Code 或其他外部 CLI 内核。

## 升级与卸载

```bash
frago update                 # 从 PyPI 升级 frago-cli
frago update --check         # 只检查新版本，不安装
frago update --repo          # 从 GitHub 仓库安装最新代码
uv tool upgrade frago-cli    # 通过 uv 升级
uv tool uninstall frago-cli  # 卸载
```

重新运行一键安装脚本也会升级现有安装。

## 进阶参考

<details>
<summary><b>Claude Code 插件方式或手动安装（2 条路径）</b></summary>

Claude Code 插件方式：

```bash
/plugin marketplace add tsaijamey/how-to-install-frago
```

用 `uv` 手动安装：

```bash
# 1. 安装 uv
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. 安装 frago-cli
uv tool install frago-cli

# 3. 按需初始化
frago init

# 4. 启动服务并打开驾驶舱
frago start
```

依赖表：

| 依赖 | 版本 | 说明 |
|---|---|---|
| Python | 3.13+ | 由 uv 管理；一键脚本会自动安装 |
| Node.js | 20+ | 可选；仅用于外部 Claude Code 内核 |
| Chrome for Testing | 最新版 | 由 frago 拉取到 `~/.frago/tools/chrome-for-testing/`；可回退到已安装的 Edge、Chromium 或 Chrome |
| bubblewrap（`bwrap`） | 系统软件包 | 仅 Linux；配方文件路径隔离需要 |

</details>

<details>
<summary><b>frago init 与服务启动的分工明细（2 个范围）</b></summary>

`frago init` 负责网页向导不覆盖的交互式设置：

1. 检查依赖：`frago-core` 为必需；`claude-code`、`node`、`tmux` 为可选，只报告状态。
2. 运行可选的外部任务来源渠道向导，例如飞书。
3. 写入预置员工 `hr` 与 `personal-assistant`。
4. 初始化浏览器环境并预拉 Chrome for Testing，传入 `--skip-deps` 可跳过。
5. 询问是否开启开机自启；之后可用 `frago autostart enable|disable|status` 调整。

服务启动是另一回事。`frago server start` 或 `frago start` 拉起服务时，启动钩子会：

1. 把随包知识写入 `~/.frago/`：手册主题、章程与智能体纪律、钩子规则与 CoreAgent 指令。
2. 部署 `frago-core`，并为 Claude Code、OpenCode、Codex 与 Antigravity 注册钩子。
3. 若预置员工缺失则补齐。
4. 清理旧版本遗留在 `~/.claude/` 的旧钩子脚本、斜杠命令与技能。

</details>

<details>
<summary><b>源码构建与桌面壳注记</b></summary>

从源码运行请见[开发者文档](developer.zh-CN.md)：

```bash
git clone https://github.com/tsaijamey/frago.git
cd frago
uv sync --all-extras --dev
```

`desktop/src-tauri/` 包含 Tauri v2 桌面壳的源码，目前尚未在 GitHub Releases 正式分发安装包。`frago start` 是各平台的日常入口。

</details>

<details>
<summary><b>常见安装排障（6 种情况）</b></summary>

| 现象 | 先检查 | 处理 |
|---|---|---|
| 安装后提示命令不存在 | 打开新终端，再运行 `frago --version` | 把 uv tool 的 bin 目录加入 `PATH` |
| 8093 端口被占用 | `frago server status` | 停掉旧进程或运行 `frago server restart` |
| 驾驶舱提示配置模型 | `frago doctor` | 完成 `#setup` 或运行 `frago init --reset` |
| Chrome for Testing 下载失败 | `frago browser check` | 安装 Edge、Chromium 或 Chrome 作为回退 |
| Linux 上配方拒绝运行 | `which bwrap` | 用系统包管理器安装 `bubblewrap` |
| 开机自启未生效 | `frago autostart status` | 运行 `frago autostart enable` |

</details>

下一篇：[使用指南](user-guide.zh-CN.md) · [服务端部署](server-deployment.zh-CN.md)
