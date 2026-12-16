[English](browser-support.md) · [README](../README.zh-CN.md)

# 浏览器支持：双轨手眼协同

frago 给数字员工两条看屏与动手的路径。两条轨道职责分明，默认走已登录真机浏览器的扩展桥。

| 轨道 | 入口 | 运行载体 | 适用场景 |
|---|---|---|---|
| **轨道 A：已登录真机浏览器** | `frago browser` | 通过扩展桥驱动用户自己的浏览器 Profile | 已登录站点、采集、表单操作、日常页面工作 |
| **轨道 B：虚拟桌面舞台** | `frago desktop` | 带无头 Chrome for Testing 演员与机位的可脚本舞台 | 录制演示、旁白视频、幻灯片、多窗口场景 |

轨道 A 驱动用户正在使用的浏览器。轨道 B 驱动一块只为数字员工存在的舞台。两条轨道共用一条规则：数字员工绝不自行拉起裸浏览器进程。

## 轨道 A：已登录真机浏览器

轨道 A 是所有页面操作的默认路径。扩展与 native messaging 桥把 CLI 连接到运行在浏览器自身 Profile 上的 Chromium 系浏览器。

```bash
# 启动浏览器与扩展桥
frago browser start

# 检查桥健康状态与可用浏览器
frago browser status
frago browser check

# 拆除浏览器、daemon 与 socket
frago browser stop
```

`frago browser start` 一条命令跑完整个流程：本机没有 Chrome for Testing 时先取一份，挑选浏览器，拉起 native messaging daemon，写入扩展 manifest，加载扩展并启动浏览器，等待桥握手。

### 支持的浏览器

| 浏览器 | 支持 | 说明 |
|---|---|---|
| Chrome for Testing | 默认 | frago 按需下载到 `~/.frago/tools/chrome-for-testing/` |
| Edge | 支持 | 顺序为 Stable、Beta、Dev |
| Chromium | 支持 | 开源内核 |
| Chrome（Beta、Dev、Canary） | 支持 | Chrome Stable 被排除；v137 起它忽略 `--load-extension` |
| Brave、Vivaldi | 支持 | 按同一顺序自动探测 |
| Firefox | 不支持 | Firefox 141 移除了 CDP 支持 |
| Safari | 不支持 | 无 CDP 支持 |

挑选器按固定顺序取第一个可用浏览器：Chrome for Testing → Edge Stable → Edge Beta → Edge Dev → Chromium → Chrome Beta → Chrome Dev → Chrome Canary → Brave → Vivaldi。Chrome for Testing 排第一，因为它永远不是用户日常在用的浏览器。

Chrome for Testing 没有厂商 Profile，frago 把它放在 `~/.frago/profiles/cft/extension/`。其余浏览器使用各自的默认 Profile：登录态、Cookie 与已存密码对数字员工可见，数字员工登录的站点对用户同样可见。同一 Profile 同时只能有一个浏览器实例；`start` 撞锁时会提示先执行 `stop`。

### 标签组

一个 group 就是浏览器标签栏上一个带名字的原生标签组。数字员工打开的每个页面都进入自己的组，并发工作的多个数字员工互不触碰对方的标签，用户也能一眼看出这些页面属于谁。

| 规则 | 行为 |
|---|---|
| 每组最多 5 个标签 | 开第六个会失败，并列出组内现有 5 个标签 |
| `navigate` 默认替换 | 替换本组的当前标签，不替换屏幕上正在显示的标签 |
| `--new` 才开页 | 往组里加标签的唯一方式 |
| 用完 `group-close` | 整组 30 分钟没有任何活动会自动关闭 |

```bash
frago browser navigate https://example.com --group research
frago browser navigate https://example.com/b --group research --new
frago browser groups
frago browser group-info research
frago browser group-close research
frago browser group-cleanup
frago browser reset
```

每条标签操作命令都带 `--group <name>`，在配方运行中也可以用 `FRAGO_CURRENT_RUN` 兜底。管理类命令（`groups`、`group-info`、`group-close`、`group-cleanup`、`reset`、`status`、`check`、`detect`）不需要 group。

`reset` 关闭除起始页之外的所有标签。配方运行中设置了 `FRAGO_CURRENT_RUN` 时，它只清当前 group。`group-cleanup` 清理标签已不存在的僵尸 group。

### 后台操作与焦点

轨道 A 在后台工作。开页、导航、点击与提取都不会动用户眼前的标签和窗口焦点。这也是它作为默认路径的主要原因。

有些页面只在标签处于活动状态时才渲染内容。在这类页面上滚动会返回 `scrolled: 0` 并附提示，而不是擅自挪动用户的屏幕。加 `--activate` 可让本组标签成为它所在窗口的当前标签：

```bash
# 默认在后台滚动
frago browser scroll --group research 800

# 把标签切到它所在窗口的前台，再滚动
frago browser scroll --group research 800 --activate
frago browser scroll-to --group research "#footer" --activate
```

`scroll --activate` 与 `scroll-to --activate` 不动窗口或应用焦点。`switch-tab --activate` 不同：它按语义会把标签及其窗口切到最前，只在需要让人看到页面时使用。

最小化的窗口仍会把页面报告为不可见。已经渲染的内容还能滚，新内容停止加载，此时 `--activate` 也不起作用。提示会告诉调用方恢复窗口。

### 扩展侧边面板

桥扩展是 Manifest V3 扩展。它的 manifest 把 `side_panel.default_path` 声明为 `sidepanel/index.html`，浏览器在内置 Side Panel 中展示会话上下文面板。面板贴在页面旁边，显示当前 group 的会话上下文。它不打开独立窗口，也不改变标签焦点。

### 页面操作

```bash
frago browser get-content --group research
frago browser get-content --group research "#main-content"
frago browser get-title --group research
frago browser click --group research "#submit"
frago browser click --group research "button[type=submit]" --wait-timeout 15
frago browser exec-js --group research "document.title" --return-value
frago browser wait --group research 2
frago browser zoom --group research 1.2
frago browser screenshot --group research output.png
```

`get-content` 的选择器是位置参数，它没有 `--selector` 参数。`click` 优先走 JavaScript，失败后回退到坐标点击；`--precise` 强制走坐标路径。

页面操作上的后端差异：

| 选项 | 扩展后端（默认） | CDP 后端 |
|---|---|---|
| `navigate --wait-for` | 被丢弃；用 `exec-js` 轮询 | 支持 |
| `screenshot --full-page` | 被忽略；只截当前视口 | 支持 |
| `screenshot --quality` | 被忽略；输出 PNG | 支持 |
| `underline` | 仅位置参数 `selector` | 位置参数 `selector` 或 `--text` |

扩展后端的 `underline` 只接受位置参数 CSS `selector`。按文字匹配（`--text`）只在 CDP 后端可用。可用 `highlight`、`pointer`、`spotlight`、`annotate` 或 `underline` 验证选择器，再用 `clear-effects` 清除效果。

### 反爬探测

扩展后端运行在已登录的浏览器环境里，Cloudflare、Datadome、Akamai 等检查通常无需额外参数就能放行。遇到被拦页面时，先探测该 group 的当前页：

```bash
frago browser detect --group research
```

探针返回结构化 JSON，包含 `challenge`、`type` 与 `needs_human`。不带 `--group` 时，`detect` 改为列出已安装浏览器。交互式、不可见或静态、已拦截三档处理见 `frago book browser-anti-bot`。

### CDP 后端

CDP 后端用 `-b cdp` 显式开启。轨道 B 在内部使用它。需要真无头实例或一个不碰常驻浏览器的独立 Profile 时，直接使用这一层。

```bash
# 在默认端口 9222 上启动无头 CDP 实例
frago browser -b cdp start --headless

# 最后一条命令结束后保持实例运行
frago browser -b cdp start --headless --keep-alive

# 停止 CDP 实例
frago browser -b cdp stop
```

| 选项 | 说明 |
|---|---|
| `--headless`、`--width`、`--height` | 无头与窗口尺寸；仅 CDP |
| `--window-x`、`--window-y` | 配合 `--app` 使用 |
| `--port` | 只允许 `9222` 与 `9223` |
| `--profile-dir` | 覆盖专用 Profile 目录 |
| `--no-kill` | 不先杀掉端口上已有的进程 |
| `--keep-alive` | 命令结束后保留浏览器进程 |
| `--browser` | 仅 CDP；接受 `chrome`、`edge`、`chromium`、`cft` |
| `--app`、`--app-url` | 两个后端都认；以无边框应用窗口打开页面 |
| `--void` | 已移除；传入会直接报错并说明原因 |
| `--reseed-profile` | 已过时并被忽略 |

`--void` 被移除是因为它只把窗口停到屏幕外，而 macOS 只对进程的第一个窗口生效。请选择普通窗口或 `--headless`。`--reseed-profile` 被忽略，因为默认后端使用浏览器自己的 Profile。

CDP 的 Profile 与用户浏览器分开：位于 `~/.frago/profiles/<browser>/<port>/`，首次启动时从系统 Profile 初始化一次。Chrome for Testing 没有系统 Profile，`~/.frago/profiles/cft/<port>/` 从空目录开始。

端口只有两个合法值。`9222` 是默认值，并与轨道 B 的演员共用。`9223` 属于轨道 B 的机位。CLI 会直接拒绝其他端口。

### Profile 与登录态

扩展后端复用浏览器已有的登录态。要登录某个站点，在数字员工浏览器里打开它并登录一次，Profile 会在重启后保留会话。`frago browser stop` 关闭浏览器与 daemon，不会清空 Profile。

`-b cdp` 的 Profile 位于 `~/.frago/profiles/<browser>/<port>/`。独立的 CDP Profile 有自己的 Cookie 与登录态，与扩展 Profile 分开。虚拟桌面舞台运行时，它的演员使用 `~/.frago/profiles/cft/9222/`。

## 轨道 B：虚拟桌面舞台

轨道 B 是一块随 frago 包分发的可脚本虚拟桌面，不需要另行下载。它在同一块舞台上展示一个实时 tmux 会话、一扇浏览器窗口、一个图片浏览器与一个视频播放器，还能把整块舞台录成一段视频成片。

```bash
# 查看舞台是否在运行
frago desktop status

# 拉起或收起舞台
frago desktop up
frago desktop down

# 在舞台上驱动浏览器窗口
frago desktop browser open https://example.com
```

`down` 会记住「保持停止」的意图。后台服务不会自动把舞台拉回来，直到你再次执行 `up`。`down` 同时关闭 9222 端口上的演员浏览器；Profile 目录及其登录态会保留。

| 资源 | 命令 |
|---|---|
| 终端（tmux） | `term run "<cmd>"`、`term read`、`term scroll` |
| 浏览器窗口 | `browser open`、`browser click`、`browser scroll`、`browser read`、`browser mode` |
| 标签页 | `tab open`、`tab switch`、`tab close` |
| 图片浏览器 | `image open <path>` |
| 视频播放器 | `video open`、`video play`、`video pause`、`video seek` |
| 全屏 HTML 幻灯片 | `slide open <html>`、`slide close` |
| 广播字幕条 | `strap show "<text>"`、`strap hide` |
| 语音旁白 | `say "<text>" --speak`（Edge TTS）、`voice synth`、`voice stop` |
| 镜头 | `camera focus --ref <ref>`、`camera pan`、`camera reset` |
| 导演分镜 | `play '<JSON steps>' [--name <title>]` |
| 录制 | `rec start --name <n>`、`rec stop`、`rec play`、`rec take` |

`slide open` 把整块屏幕交给一个本地 HTML 文件，盖住所有窗口。`strap show` 在画面上挂一条广播式字幕条。`say` 默认只显示字幕，加 `--speak` 才用 Edge 语音合成开口旁白。`play` 把一组步骤按导演分镜一次性连起来演。

### 舞台端口与隔离

舞台运行时占用两个白名单 CDP 端口：

- **9222** 跑舞台演员，一台无头 Chrome for Testing，使用 `~/.frago/profiles/cft/9222/`。
- **9223** 跑机位，另一台无头 Chrome for Testing 实例，随机位架起而创建，停录时收走。

两台实例都只用 Chrome for Testing。本机没有 Chrome for Testing 时，舞台当场去取；取不到时舞台直接起不来，不会去占用户的 Edge 或 Chrome。

舞台运行期间不要执行 `frago browser -b cdp start`。`-b cdp start` 会先杀掉端口上已有进程，除非加 `--no-kill`，这会顶掉演员及其登录态。先看 `frago desktop status`；舞台停止时 9222 才空闲。

### 只读桌面视图

桌面页是只读显示器。画面上的每次变化都来自指令。页面断线后会自行重连并补发最新状态，录制中短暂抖动不会留下黑屏。指向窗口的动作会自动激活目标窗口；另一个数字员工正在操作、你只想旁观读取时，给 `browser read`、`term read` 或 `elements` 加 `--observe`。

完整动词、ref 地址、语音通道与录制规则见 `frago book desktop-usage`。单个动词的参数可用 `frago desktop <subcommand> --help` 查看。

## 平台说明

### Linux

- 以 root 运行时，以及 Ubuntu 23.10+ 上 AppArmor 对没有 AppArmor Profile 的二进制阻止非特权用户命名空间时，frago 会自动关闭浏览器沙箱。设置 `FRAGO_NO_SANDBOX=1` 可强制关闭。
- Chrome for Testing 需要 `libnss3`、`libatk-1.0-0` 等系统库。缺少某个库时，获取流程会报告包名与安装命令；安装需要 sudo，frago 不代为执行。

### Windows

- 浏览器探测包含注册表查询，可找到非标准路径下的安装。
- Edge 随 Windows 10 与 11 预装，获取 Chrome for Testing 失败时它排在第一个回退位置。

### macOS

- 浏览器在 `/Applications/` 下探测。
- Chrome for Testing 位于 `~/.frago/tools/chrome-for-testing/`，不注册为系统浏览器。
- 舞台先起一扇可见的 Chrome for Testing 窗口，再起无头的两台。macOS 把程序坞图标点击交给同一应用里先登记的实例；先起无头实例会让人点了图标却看不到窗口。

## 排错

### 找不到浏览器

```bash
frago browser check
frago browser detect
frago browser install
which microsoft-edge
which google-chrome
```

`frago browser install` 获取 Chrome for Testing；加 `--force` 升级到最新版本。`frago browser check` 显示哪些浏览器可用，以及 `start` 会挑中哪一个。

### 扩展桥未连接

桥错误在 stderr 返回结构化 JSON，并带非零退出码：

| 错误码 | 含义 | 提示 |
|---|---|---|
| `socket-not-found` | 桥 socket 不存在 | 运行 `frago browser start` |
| `bridge-unreachable` | 桥 socket 拒绝连接 | 运行 `frago browser start` |
| `-32003 EXTENSION_NOT_READY` | 扩展已加载但尚未就绪 | 运行 `frago browser start` |
| `-32004 COMMAND_FAILED` | 某条页面命令失败 | 无重启提示；修正命令或选择器 |
| `-32005 TIMEOUT` | 某条页面命令超时 | 无重启提示；检查页面状态 |

只有桥未连接或 `-32003 EXTENSION_NOT_READY` 会附加 `run: frago browser start` 提示。`-32004` 与 `-32005` 说明扩展已在运行；重启浏览器会关掉其他 group 的标签，却修不好当前问题。

### CDP 连接失败

```bash
# 检查两个白名单端口
lsof -i :9222 -i :9223

# 舞台在运行时，9222 归它的演员所有
frago desktop status

# 否则停止 CDP 实例后重新启动
frago browser -b cdp stop
frago browser -b cdp start
```

### Linux 权限不足

```bash
export FRAGO_NO_SANDBOX=1
frago browser -b cdp start
```

## 相关文档

- [执行内核](agent-cores.zh-CN.md) — 执行内核与 Profile 激活
- [配方系统](recipes.zh-CN.md) — 零 Token 的确定性执行
- [使用指南](user-guide.zh-CN.md) — 日常命令与驾驶舱导览
- [核心概念](concepts.zh-CN.md) — 共享上下文与两块工作空间
