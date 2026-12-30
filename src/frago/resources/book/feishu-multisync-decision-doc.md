# feishu-multisync-decision-doc

分类: 替代（MUST）

当飞书私聊或群聊进入**多事务信息同步与批量决策确认**场景时，使用随包内置的 `frago channel doc`（底层官方配方 `feishu_decision_doc`）创建并持续维护**三栏自动流转决策云文档**，替代长消息刷屏与多轮单卡打断。

## 一、四档飞书交付路由矩阵

| 档位 | 形态 | 触发条件 | 边界 |
|---|---|---|---|
| **档位 0** | 轻量纯文本 | ≤120 字、≤2 行简短确认或轻聊 | 不建文档、不弹卡片 |
| **档位 1** | Card 2.0 + `frago app ask` | 单事务 ≤1,800 字汇报、单道拍板题、倒计时自动选、群聊 `--assignee` 指定人强授权或 `--require-all` 全员会签 | 承担全部单点强身份审批；超过 1 道独立复杂题不再轮番连发决策卡 |
| **档位 2** | `feishu_group_doc` 或 PDF | >1,800 字纯阅读归档长报告（无批量拍板/互动批注） | 单群倒序追加归档 |
| **档位 3** | **`frago channel doc`（`feishu_decision_doc`）** | 满足任一条件即切换：① 同批次 **≥3 项并发待同步事务**；② **≥2 项独立待拍板决策**；③ 信息量大（>1,800 字、宽表、流程图）且需人类勾批改口径并持续反写进展；④ 人类明确要求建文档同步与决策 | 群聊不可逆高危动作仍须聊天文字确认或 `--assignee` 强授权决策卡 |

## 二、标准工作流（账号自动继承，零手拆参数）

在飞书渠道会话中，以下薄命令自动从当前会话权威上下文（`FRAGO_CONV_KEY` + 渠道路由 + `ChannelTenantTrustTier`）继承机器人账号槽位（`secret_profile`）、`chat_id`、`chat_type` 与私聊人类 `open_id`；外部客户与未分类租户通道**物理禁止**跨槽位覆写其他机器人凭证。

### 1. 创建三栏倒金字塔决策云文档

```bash
frago channel doc create \
  --title "2026-12-30 多事务同步与待拍板看板" \
  --spec-json /abs/path/to/board-spec.json \
  --json
```

`board-spec.json` 结构示例：

```json
{
  "summary_window": "2026-12-30 全日汇总",
  "overview_columns": ["编号", "事项", "当前状态", "待决点"],
  "items": [
    {
      "item_key": "D1",
      "title": "JP 容器备份与存储方案",
      "priority": "high",
      "state": "pending_human",
      "summary": "百 G 视频冷备落盘方案需二选一",
      "irreversible": false,
      "options": [
        {"key": "A", "label": "推荐：冷热分层归档", "effect": "保留近 7 天热盘，历史迁外置盘", "recommended": true},
        {"key": "B", "label": "维持现状仅告警", "effect": "不迁移文件，超阈值推送告警"}
      ],
      "detail_markdown": "### 锚定值与背景\n详细数据与依据...",
      "mermaid": "flowchart LR\n  A[热盘] --> B[归档检查] --> C[冷存]"
    }
  ]
}
```

- 群聊默认全群可编辑勾选（`openchat: edit`）；若需收窄为「全群只读 + 指定人可编辑」，追加 `--editors ou_xxx,ou_yyy`。
- 1v1 私聊自动向当前对话人类 `open_id` 授予完整编辑与勾选权限（`full_access`，受限时自动回落 `edit`）。
- 单个事项 `detail_markdown` 超过 1,500 字时，自动在同受管目录拆出子文档并回插链接。

### 2. 发一屏极简入口消息到飞书聊天

建档成功后，在飞书对话中只发一屏极简入口，绝不刷长屏：
- 首行附云文档标题链接，并明示权限状态（已开通编辑勾选 / 若降级 L2 只读则提示直接聊天回编号）；
- 仅摘录 **Top 3 高优待决项及推荐项**，其余只报总数与编号区间；
- 告知双路径回传：「点开文档顶部直接勾选或高亮写批注（写完回一句『看文档』），或直接在这里回编号（如 `D1-A, D2-B`）」。

### 3. 等待人类显式提交信号后回读四模态决策

**严禁后台盲轮询抢跑执行**（人类常在 5–10 分钟内边看边改口）。待人类发来「看文档 / 已勾完 / 按文档执行」后执行：

```bash
frago channel doc read-decisions --json
```

自动全量分页拉取（支持 >500 块）并对比建档基线，提取四类信号：
1. 原生勾选框（`todo`）状态变更；
2. 任意带底色高亮（如黄底批注）的自定义指令；
3. 事务块簇内人类新增或手改的段落；
4. 主文档与所有已挂子文档的侧边栏评论（缺评论读权时优雅跳过不阻塞）。

### 4. 事实前验、无损回写与三栏自动流转

- **执行前必做事实前验**：若人类勾选前提与最新系统实态矛盾，必须立即停手回聊天说明矛盾请二次确认，绝不私改文档里的勾选。
- **原地无损更新回执并跨栏流转**（受跨平台文件锁与 `document_revision_id` 乐观锁保护，绝不清空重写）：

```bash
frago channel doc update-item \
  --item-key D1 \
  --state in_progress \
  --receipt "已启动外置归档校验，预计 10 分钟内回传结果。" \
  --json
```

状态与三栏映射：
- `pending_human` → **一、待你拍板**
- `in_progress` / `blocked` → **二、进行中**
- `completed` / `superseded` → **三、已完成**

若人类在事务块簇中手工粘入了图片/表格等复合块，系统自动安全降级为原地更新回执并刷新计数，保证人类内容 100% 零丢失。

### 5. 外挂超长专项子文档与状态查询

```bash
frago channel doc attach-subdoc --item-key D2 --title "D2 详细核查清单" --content-file /abs/path/detail.md --json
frago channel doc status --json
```

## 三、五条不可逾越的安全与体验护栏

1. **永不覆写人类批注**：建档后严禁清空重写；搬移一律先深拷贝（保留勾选态与底色高亮）→ 回读验真 → 再删旧块。
2. **读勾选后必做事实前验**：前提与实态不符立刻急停并回聊天确认。
3. **群聊不可逆高危强身份闸门**：飞书 Docx 块接口**不返回单个复选框的最后修改人 `open_id`**。1v1 私聊中本人勾选+私聊提交即可按授权执行；**多人工作群 / 外部客户群**中，凡涉及不可逆高危动作（删除、线上发版、对外发送、花钱等），文档勾选仅作意向汇总，最终放行**必须**回落聊天文字确认或发起 `--assignee` 强授权决策卡。
4. **零先验权限三级优雅降级（L1 / L2 / L3）**：建档前先做轻量只读权限探针，绝不造无权编辑的空文档垃圾：
   - **L1（完整态）**：云文档与编辑授权均可用 → 完整可勾选批注三栏流转；
   - **L2（只读降级态）**：可建档但编辑授权受阻 → 生成只读云文档，入口消息明确引导聊天回编号并附缺失权限名；
   - **L3（无云文档权降级态）**：应用未开通云文档权限 → 零建空档，降级 PDF/`.md` 附件 + 编号摘要/首张决策卡，并透出精确 `missing_scopes`。
5. **静默克制汇报**：仅在状态实质变化、遇阻需拍板或全部终态时向聊天发精炼短简报，严禁无变更重复刷屏。

## 四、飞书开放平台权限 Scope 速查

- **L1 核心必需**：`docx:document`（或 `docx:document:create` + `docx:document:readonly`）、`drive:drive`、`drive:drive.metadata:readonly`
- **新版细粒度权限按需开通**：`docs:permission.member:create`、`docs:permission.setting:write_only`
- **可选增强（缺权优雅跳过）**：`drive:file.comment:readonly` / `docs:document.comment:read`

## 下次召回入口

```bash
frago book feishu-multisync-decision-doc
```
