# feishu_console 规格

> 本规格遵循 `frago-recipe/1` 与 `frago book recipe-spec-writing` 契约编写，落地 Phase 1 审定设计（`20261129-feishu-recipe-upgrade/spec.md`、`card-callback-contract.md`、`gap-analysis.md`）。

## 机器读的部分

```yaml
type: atomic
runtime: python

modes:
  open:
  status: export
  directory: export
  catalog: export
  save_credentials: action
  save_bindings: action
  toggle_channel: action

default_mode: open

imports:
  feishu_stream_messages: [directory]

page: true
```

## 人读的部分

### 它解决什么问题

主理人在桌面 WebUI 中集中配置飞书通道：把飞书私聊/群聊绑定到具体的数字员工（Employee）、命令行代理（CLI Agent）与 Endpoint Profile，管理 1v1 `p2p` 免 `@` 策略与白名单、交互卡片（Card 2.0）开关，并清晰查看底座 G1–G4 缺口的当前联调契约占位与本地配置落盘状态。

### 每个 mode 做什么

| mode | 输入 | 输出 | 开给谁 |
|---|---|---|---|
| `open` | `open`（可选，默认 `true`） | `url`、`published_url`、`snapshot`；内部调 `self.publish` + `self.open_page` | 只有主人（默认 mode） |
| `status` | — | 本地持久化的 `config`、G1–G4 契约状态、`storage_ready` | `export`：页面和总线只读 |
| `directory` | — | 合并 `feishu_stream_messages` 与 `feishu_check_messages` 名录及 `feishu_sync_chat_history` 同步计数，区分 `p2p` / `group` 并关联本地绑定 | `export`：页面和总线只读 |
| `catalog` | — | 数字员工列表（`ask_frago(["employee","list","--json"])`）、CLI Agents、Profiles、task-ingestion 渠道现状（安全降级） | `export`：页面和总线只读 |
| `save_bindings` | `channel_enabled`, `cards_enabled`, `default_binding`, `p2p_policy`, `chat_bindings` 等 | 校验并原子写入 `self.store` 的 `config.json`，刷新 `self.publish`，返回最新 `config` | `action`：控制台保存表单 |
| `toggle_channel` | `channel_enabled` / `cards_enabled` / `p2p_enabled` / `p2p_require_keyword` / `chat_key`+`whitelisted` | 快捷切换开关并持久化 `config.json`，刷新 `self.publish`，返回最新 `config` | `action`：控制台快捷开关 |

### 它不做什么

- 不直接调用飞书开放平台发信/拉群/写消息 API，不持有或读取 `app_secret`。
- 不修改 `~/Repos/frago` 底座源码或绕过未就绪的 G1–G4 底座接口；G1–G4 尚未落地时以清晰的契约占位与非阻塞横幅告知主理人，不白屏、不报错崩溃。
- `@export` mode（`status` / `directory` / `catalog`）严格只读，不写磁盘、不开页面、不外发网络请求。

### 数据

- 本模块全部持久化配置只落在 `self.store`（`config.json`），NEVER 自拼家目录路径。
- `self.publish(...)` 载荷经过路径清洗，绝不夹带 `/`、`~/`、`./` 开头的路径字符串。
- 跨模块名录与同步状态通过 `imports` 声明 + `self.ask(...)` 读取，单方不可达时 `self.warn(...)` 安全降级，页面仍正常渲染。

### 出错怎么办

| 情况 | 怎么报 | 数据 |
|---|---|---|
| 平台未交代落点 | 基类抛 `NoLandingSpot`，不接不兜底 | 不动 |
| `config.json` 损坏 | 致命 `RecipeFailed`，绝不覆盖原文件 | 不动 |
| 非法 `whitelist_mode` 或空 `agent_type` | 致命 `RecipeFailed`，一次写明原因 | 不动 |
| 某上游配方 `directory`/`status` 暂不可达 | `self.warn(...)` 记录并安全降级返回空列表 | 不动 |

### 怎么验

```bash
frago recipe validate feishu_console
frago recipe run feishu_console --params '{"mode":"status"}'
frago recipe run feishu_console --params '{"mode":"catalog"}'
frago recipe run feishu_console --params '{"mode":"open","open":false}'
```
