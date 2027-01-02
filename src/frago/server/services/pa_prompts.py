"""PA / user / sub-agent prompt templates — centralized constant file.

Rules:
- NOT a config file (users don't edit). This is a constants file (developers iterate).
- Every constant MUST have a comment block with [给谁] [什么时机] [注入什么].
- Callers (primary_agent_service.py / pa_context_builder.py / task_lifecycle.py) do
  `from .pa_prompts import ...` + variable substitution only.
  NEVER write any literal that ends up in PA / user / sub-agent input.
- Constants are grouped into three sections by recipient:
    PA        — text injected into the Primary Agent
    USER      — text PA actively sends back to a channel user
    SUB_AGENT — task prompt handed to a sub-agent subprocess
"""

# ============================================================================
# ============================================================================
#                          PA 接收侧（PA_*）
# ============================================================================
# 所有送给 Primary Agent 的文字：首次启动的 system prompt、reborn 时的
# bootstrap context、运行期的合并消息块、纠错消息、失败任务恢复通知等。
# ============================================================================
# ============================================================================


from frago.server.services.channel_policy import (
    build_channel_reply_guide,
    build_channel_system_prompt,
)

# --------------------------------------------------------------------------
# [给 PA] [创建 session 时] [外部渠道投递约束]
# 由 channel_policy.py 从后端唯一权威本体 frago.json 动态生成渠道能力与阅读格式约束，
# 不再硬编码过时的「只能发纯文本 / 无法渲染交互卡」表述。
# --------------------------------------------------------------------------
PA_SYSTEM_PROMPT = build_channel_system_prompt(None)


def build_pa_system_prompt(
    channel: str | None = None,
    *,
    reply_style: str | None = None,
) -> str:
    """按消息渠道与生效回复风格从本体策略真源动态生成投递约束提示词。"""
    return build_channel_system_prompt(channel, reply_style=reply_style)


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, bootstrap 第 1 段] [系统环境]
# pa_context_builder._build_system_env() 装配并填充。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_SYSTEM_ENV_TEMPLATE = (
    "系统: {os_system} {os_release} | "
    "模型: {model_id} | "
    "时区: {tz_name} | "
    "当前时间: {current_time}"
)


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, rotation 触发] [reborn 自我说明]
# 字段 session_number = rotation_count + 1。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_REBORN_ROTATION_TEMPLATE = (
    "这是第 {session_number} 个 PA session（前一个因 rotation 退役）。"
)


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, server 重启场景] [reborn 自我说明]
# 固定字符串，无变量。明确告诉 PA：未完成任务由 ingestion 自然驱动，
# 历史对话仅供恢复语境，不是 TODO list。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_REBORN_RESTART = (
    "这是 server 重启后的新 PA session。"
    "重启前未完成的任务会由 ingestion 自动重新驱动，"
    "你不需要主动处理任何历史任务；以下仅为各通道最近对话的回顾。"
)


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, PA subprocess 异常后被重建] [reborn 自我说明]
# daemon 未重启，只是 PA 子进程被 heartbeat / queue_consumer 发现缺失后重建。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_REBORN_RESPAWN = (
    "这是 PA subprocess 异常退出后被重建的新 session（server 未重启）。"
    "未完成任务会由 ingestion 继续驱动，你不需要主动处理历史任务；"
    "以下仅为各通道最近对话的回顾。"
)


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, bootstrap 对话历史段] [大标题]
# 各消息通道分组的对话回顾段开头。无变量。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_CONVERSATION_HEADER = (
    "## 各消息通道最近对话（仅供恢复语境，按通道分组）\n"
    "\n"
    "⚠️ 以下全部是历史快照，PA session rotation / server 重启之前发生的对话。"
    "这些消息**已经被处理过**，**无需 reply / run / 任何 action**。"
    "仅用于让你理解最近的语境（用户在聊什么、你做过哪些决策）。\n"
    "\n"
    "如果其中某条任务实际未完成，会通过\"新消息独立投递\"重新到达你面前"
    "（带 ⚠️ 重新投递标记）。**只对独立投递到的新消息行动，禁止从历史快照"
    "反向触发任何动作。**"
)


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, 对话历史段] [通道小标题]
# turn_count = 该通道注入的轮次数。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_CHANNEL_HEADER_TEMPLATE = "[{channel}] (最近 {turn_count} 轮)"


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, 对话历史段] [user 行]
# 缩进 2 空格 + 时间戳 + 用户消息内容。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_TURN_USER_LINE_TEMPLATE = "  [{ts}] user: {user_message}"


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, 对话历史段] [PA reply 行]
# PA 直接回复（action=reply）的消息行。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_TURN_PA_REPLY_LINE_TEMPLATE = "  [{ts}] PA → {pa_response}"


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, 对话历史段] [PA dispatch 行]
# PA 派发任务（action=run）的消息行，带 task_id 短码（前 8 位）。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_TURN_PA_DISPATCH_LINE_TEMPLATE = (
    "  [{ts}] PA → {pa_response} (task={task_id})"
)


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, 对话历史段] [无回复记录占位行]
# 该 turn 在 trace 里找不到任何 PA 决策记录。成因无法从 trace 区分（真
# session rotation / 空决策 [] / 尚未处理），所以措辞保持中性，不归因 rotation。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_TURN_PA_PENDING_LINE_TEMPLATE = (
    "  [{ts}] PA → （本轮无回复记录）"
)


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, 对话历史段] [已决策但无回复行]
# 该 turn 有真实 PA 决策记录，但 action 非 reply/run（dismiss/resume/schedule
# 等）——PA 主动判定无需回复，pa_response 为该 action 名。不是被 rotation 打断。
# --------------------------------------------------------------------------
PA_BOOTSTRAP_TURN_PA_NOTED_LINE_TEMPLATE = (
    "  [{ts}] PA → （已决策 {pa_response}，无回复内容）"
)


# --------------------------------------------------------------------------
# [给 PA] [创建 session 时, bootstrap 末段] [知识索引]
# knowledge_json = json.dumps(agent_knowledge.json 内容, ensure_ascii=False, indent=2)
# --------------------------------------------------------------------------
PA_BOOTSTRAP_KNOWLEDGE_TEMPLATE = "frago 系统索引:\n{knowledge_json}"


# --------------------------------------------------------------------------
# [给 PA] [消息即时投递时] [单条用户消息格式]
# Scheduler poll 到新消息后，用此模板构造单条消息的文本表示。
# 由 _format_queue_messages() 将多条消息用 PA_MERGED_MESSAGES_TEMPLATE 包裹。
# --------------------------------------------------------------------------
PA_MESSAGE_TEMPLATE = """\
<msg msg_id="{channel_message_id}" channel="{channel}" received_at="{received_at}">
{group_line}{prompt}
</msg>\
"""


# --------------------------------------------------------------------------
# [给 PA] [执行器通知时] [agent 完成/失败通知格式]
# 执行器是唯一的结果收集者。agent 退出后，执行器提取结果摘要、输出文件、
# 最近日志，构造系统消息送 PA。PA 阅读后 reply 回复用户。
# --------------------------------------------------------------------------
PA_AGENT_COMPLETED_TEMPLATE = """\
[agent 完成 @ {event_at}] task: {task_id} channel: {channel}
Run: {run_id} (session: {session_id})
结果: {result_summary}
{outputs_section}
{recent_logs_section}
⚠️ 回复时 task_id 和 channel 必须使用上面的值。\
"""

PA_AGENT_FAILED_TEMPLATE = """\
[agent 失败 @ {event_at}] task: {task_id} channel: {channel}
Run: {run_id} (session: {session_id})
错误: {result_summary}
{recent_logs_section}
⚠️ 回复时 task_id 和 channel 必须使用上面的值。\
"""


# --------------------------------------------------------------------------
# [给 PA] [兜底会话 __fallback__ 启动时] [无归属系统事件安全边界]
# 明确禁止兜底会话在未经授权时跨群静默代发业务附件，防止会话错位外泄。
# --------------------------------------------------------------------------
PA_FALLBACK_BOUNDARY_NOTE = (
    "[兜底会话安全边界]\n"
    "本会话是无聊天群归属的全局系统兜底会话（__fallback__），仅用于处理系统级通知与诊断。\n"
    "严禁在未经明确授权时跨群静默代发或转发任何业务群聊的附件文件，也严禁通过拷贝文件到 /tmp 绕过沙盒。\n"
)


# --------------------------------------------------------------------------
# [给 PA] [回复发送失败时] [通知 PA 重新处理]
# lifecycle.reply() 执行 notify recipe 失败后，PA Service 立即入队此消息。
# PA 收到后应决定重试（用 run 交给 sub-agent）或换种方式回复用户。
# --------------------------------------------------------------------------
PA_REPLY_FAILED_TEMPLATE = """\
[回复发送失败] task: {task_id} channel: {channel}
错误: {error}
原回复内容: {reply_text}
你之前的回复没有成功发送给用户。请决定如何处理（重试 run 或其他方式）。\
"""


# --------------------------------------------------------------------------
# [给 PA] [scheduled_task 投递时] [定时任务消息格式]
# --------------------------------------------------------------------------
PA_SCHEDULED_TASK_TEMPLATE = """\
<msg msg_id="{msg_id}" channel="{channel}" type="scheduled_task" fired_at="{fired_at}">
[定时任务] {schedule_name} (id: {schedule_id})
{prompt}
{recipe_line}{params_line}{last_status_line}触发次数: {run_count}
</msg>\
"""


# --------------------------------------------------------------------------
# [给 PA] [消息即时投递时] [合并消息包裹模板]
# 消费者 loop drain 队列后，用此模板将多条消息合并为一个文本块。
# PA 一次看到全貌做统一决策。
# --------------------------------------------------------------------------
PA_MERGED_MESSAGES_TEMPLATE = """\
--- 待处理消息（{count} 条）---

{messages_body}\
"""


# --------------------------------------------------------------------------
# [给 PA] [_format_queue_messages 装配时] [合并消息时间头]
# 出现在 PA_MERGED_MESSAGES_TEMPLATE 包裹的 messages_body 第一行。
# --------------------------------------------------------------------------
PA_QUEUE_TIME_HEADER_TEMPLATE = "时间: {current_time}"


# --------------------------------------------------------------------------
# [给 PA] [user_message 投递时, _recovered=True] [恢复投递的尾标]
# 拼在 PA_MESSAGE_TEMPLATE 渲染结果之后，告诉 PA 这条是被重新投递的消息。
# 注意首字符是 \n，与前面的 <msg/> 块换行分隔。
# --------------------------------------------------------------------------
PA_QUEUE_RECOVERED_NOTE = (
    "\n⚠️ 这是一个重新投递的待处理任务——之前的处理结果未生效"
    "（可能因 session rotation 丢失）。你必须重新处理此任务。"
)


# --------------------------------------------------------------------------
# [给 PA] [user_message 投递时, 群聊场景] [群名包装]
# 飞书等多群环境下，告诉 PA 消息来自哪个群。
# 末尾换行让群名独占一行。
# --------------------------------------------------------------------------
PA_QUEUE_GROUP_LINE_TEMPLATE = "<group_name>{chat_name}</group_name>\n"


# --------------------------------------------------------------------------
# [给 PA] [_format_queue_messages 装配时, 含飞书 user_message 批次] [<msg> 外层飞书回复须知]
# 放在 <msg> 外层（每批只注入一次，不随多条消息重复），由 channel_policy.py 从本体真源
# 动态生成飞书阅读体验契约（Card 2.0 自动排版、严禁 file:// 与宽表、固定群云文档与 PDF 优先）。
# --------------------------------------------------------------------------
PA_QUEUE_FEISHU_REPLY_GUIDE = build_channel_reply_guide("feishu")


def build_pa_queue_feishu_reply_guide(
    *,
    pinned_doc_url: str | None = None,
    pinned_doc_title: str | None = None,
    active_decision_doc_url: str | None = None,
    active_decision_doc_title: str | None = None,
    channel: str | None = "feishu",
    reply_style: str | None = None,
) -> str:
    """从本体策略真源生成当批飞书回复须知（含可选本群固定承载云文档、当前活跃决策云文档入口与生效风格）。"""
    return build_channel_reply_guide(
        channel or "feishu",
        pinned_doc_url=pinned_doc_url,
        pinned_doc_title=pinned_doc_title,
        active_decision_doc_url=active_decision_doc_url,
        active_decision_doc_title=active_decision_doc_title,
        reply_style=reply_style,
    )


# --------------------------------------------------------------------------
# [给 PA] [_format_queue_messages 装配时, 含飞书群聊 user_message 批次] [批次顶部去重本群成员名录]
# 放在 <msg> 外层按 chat_id 去重注入一次（不随同批多条群消息重复膨胀），由本体
# ChannelDeliveryFormatPolicy.group_context_policy 治理。
# --------------------------------------------------------------------------
PA_QUEUE_FEISHU_GROUP_ROSTER_HEADER_TEMPLATE = "[本群成员] {chat_name}（{summary}）：{members_text}"
PA_QUEUE_FEISHU_GROUP_ROSTER_FALLBACK_TEMPLATE = (
    "[本群成员] {chat_name}（暂未获取到成员名单，可直接使用每条消息的当前说话人 open_id）"
)


# --------------------------------------------------------------------------
# [给 PA] [user_message 投递时, 飞书群聊场景] [本群信息 + 当前说话人 + 群聊回复硬规则 + 上下文命令]
# 每条飞书群消息带上本群标识、当前说话人身份、强制原生 @ 当前说话人硬规则，以及只拉取本群最近消息的命令。
# --------------------------------------------------------------------------
PA_QUEUE_FEISHU_CHAT_CONTEXT_TEMPLATE = (
    "<group_name>{chat_name}</group_name>\n"
    "[本群信息] 群名: {chat_name} | chat_id: {chat_id}{profile_part}\n"
    "{sender_line}"
    "{group_at_rule_line}"
    "[获取本群上下文] frago recipe run feishu_stream_messages --params '{fetch_params_json}'\n"
)

PA_QUEUE_FEISHU_GROUP_AT_RULE_WITH_SENDER_TEMPLATE = (
    "[群聊回复硬规则] 在群聊中回应、同步进度或解决本条消息时，每条回复开头都必须使用飞书原生提及标签 "
    "<at user_id=\"{sender_open_id}\">{sender_label}</at> 明确 @ 当前说话人；"
    "点名群内其他成员或机器人时，同样从上方 [本群成员] 取真实 open_id 写成 <at user_id=\"...\">姓名</at>"
    "（系统会按纯文本/卡片/富文本自动编译），严禁输出纯文本「@姓名」。\n"
)

PA_QUEUE_FEISHU_GROUP_AT_RULE_GENERIC_TEMPLATE = (
    "[群聊回复硬规则] 在群聊中回应、同步进度或解决本条消息时，每条回复开头都必须从上方 [本群成员] "
    "取真实 open_id 使用飞书原生提及标签 <at user_id=\"...\">姓名</at> 明确 @ 当前说话人"
    "（系统会按纯文本/卡片/富文本自动编译），严禁输出纯文本「@姓名」。\n"
)


# --------------------------------------------------------------------------
# [给 PA] [user_message 投递时, 飞书 1v1 私聊场景] [本会话信息 + 按需获取最近上下文方法]
# 透传 sender_open_id 以便多事务决策云文档在 1v1 私聊中自动向本人授予可编辑勾选权限。
# --------------------------------------------------------------------------
PA_QUEUE_FEISHU_P2P_CONTEXT_TEMPLATE = (
    "<group_name>{chat_name}</group_name>\n"
    "[本会话信息] 私聊: {chat_name} | chat_id: {chat_id}{sender_part}{profile_part}\n"
    "[获取本会话上下文] frago recipe run feishu_stream_messages --params '{fetch_params_json}'\n"
)


# --------------------------------------------------------------------------
# [给 PA] [agent_completed 投递时] [输出物列表行]
# outputs_list = ", ".join(output_files)
# --------------------------------------------------------------------------
PA_QUEUE_OUTPUTS_LINE_TEMPLATE = "输出物: {outputs_list}"


# --------------------------------------------------------------------------
# [给 PA] [agent_completed / agent_failed 投递时] [执行日志段]
# logs_body 由 builder 用 "\n".join(...) 组装；每条日志前缀两个空格作为缩进。
# --------------------------------------------------------------------------
PA_QUEUE_LOGS_SECTION_TEMPLATE = "执行日志 (最近):\n{logs_body}"


# --------------------------------------------------------------------------
# [给 PA] [scheduled_task 投递时] [建议 recipe 行]
# 可选字段，无 recipe 时 builder 跳过此行。
# --------------------------------------------------------------------------
PA_QUEUE_RECIPE_LINE_TEMPLATE = "建议 recipe: {recipe}\n"


# --------------------------------------------------------------------------
# [给 PA] [scheduled_task 投递时] [recipe 参数行]
# 可选字段，无 params 时 builder 跳过此行。PA 执行 recipe 时 MUST 原样带上这些
# 参数（如 chat_id），否则 recipe 会走内部兜底默认值，投递到错误目标。
# --------------------------------------------------------------------------
PA_QUEUE_PARAMS_LINE_TEMPLATE = "recipe 参数(执行时必须原样传入 --params): {params_json}\n"


# --------------------------------------------------------------------------
# [给 PA] [scheduled_task 投递时] [上次执行结果行]
# 可选字段，无 last_status 时 builder 跳过此行。
# --------------------------------------------------------------------------
PA_QUEUE_LAST_STATUS_LINE_TEMPLATE = "上次结果: {last_status}\n"


# --------------------------------------------------------------------------
# [给 PA] [_format_queue_messages 装配时] [未知 message type fallback]
# 防止队列里出现未识别的 type 时静默丢失。msg_json = json.dumps(msg, ...).
# --------------------------------------------------------------------------
PA_QUEUE_UNKNOWN_FALLBACK_TEMPLATE = "[{msg_type}] {msg_json}"


# --------------------------------------------------------------------------
# [给 PA] [server 重启 / FAILED 任务复活时] [失败任务恢复通知]
# task_lifecycle.recover_pending_tasks() 把 FAILED 任务重置为 PENDING，
# 入队 type=recovered_failed_task 的消息。原始用户消息独立保留在
# {original_prompt}，避免污染 user_message 的 instruction 字段。
# --------------------------------------------------------------------------
PA_RECOVERED_FAILED_TASK_TEMPLATE = """\
[恢复失败任务] task: {task_id} channel: {channel}
上次错误: {original_error}
该任务已重置为 PENDING，请决定如何处理（重新 run 或 reply 告知用户）。

用户原始消息:
{original_prompt}\
"""


# --------------------------------------------------------------------------
# [给 PA] [resume 决策投递失败反馈]
# 三类常见失败：task_id 缺失/无效、task 已归档或 session_id 丢失、session 仍 RUNNING。
# PA 收到这条消息说明上一轮 resume 没被消费，需要选择补救动作（run / reply / 放弃）。
# --------------------------------------------------------------------------
PA_RESUME_FAILED_TEMPLATE = """\
[resume 失败] task: {task_id}  reason: {reason}
{detail}

你上一轮投递的 resume 没有被执行。可选恢复路径：
- 对用户原诉求新派 run（创建新任务）
- reply 告知用户需要重新拉起/说明情况
- 如确认无需补救，忽略即可
\
"""


# --------------------------------------------------------------------------
# [给 PA] [run 决策投递失败反馈]
# 常见触发：msg_id 在 cache 找不到（PA 把 task_id 拼成假 msg_id）、msg_id 和
# task_id 都缺失、prompt/description 空、cache 过期。
# --------------------------------------------------------------------------
PA_RUN_FAILED_TEMPLATE = """\
[run 失败] msg_id: {msg_id}  task_id: {task_id}  reason: {reason}
{detail}

你上一轮投递的 run 决策未落入执行器队列。常见原因：
- msg_id 使用了假格式（如 "task_<uuid>"）：msg_id 必须来自 <msg> 标签，形如 "om_..." (feishu) 或 channel 原生格式；不可自造。
- 想重派已有 task 时 → 使用 `task_id`（不是 msg_id）且不要加前缀/后缀。
- 原始消息 cache 已过期 → 改用 reply，或引用 channel 上仍可见的消息。

修正后请重新投递决策。\
"""


# ============================================================================
# ============================================================================
#                          USER 接收侧（USER_*）
# ============================================================================
# 由 PA 主动发送、最终送达终端用户的 channel 文案。
# 与 PA 接收侧严格隔离：USER_* 文字不会进入 PA 的输入。
# ============================================================================
# ============================================================================


# --------------------------------------------------------------------------
# [给用户] [PA session 因 rotation 重生后] [上线通知]
# _send_online_notification() 通过 lifecycle.reply 发送。固定文案，无变量。
# --------------------------------------------------------------------------
USER_PA_ONLINE_ROTATION_TEMPLATE = "PA 已重新上线（session rotation），上下文已恢复。"


# --------------------------------------------------------------------------
# [给用户] [PA session 因 server 重启重生后] [上线通知]
# _send_online_notification() 通过 lifecycle.reply 发送。固定文案，无变量。
# --------------------------------------------------------------------------
USER_PA_ONLINE_RESTART_TEMPLATE = "PA 已重新上线（server 重启），上下文已恢复。"


# --------------------------------------------------------------------------
# [给用户] [PA subprocess 异常后被重建时] [上线通知]
# daemon 还活着，只是 PA 子进程被 heartbeat / queue_consumer 发现缺失后 respawn。
# --------------------------------------------------------------------------
USER_PA_ONLINE_RESPAWN_TEMPLATE = "PA 已重新上线（subprocess 异常后自愈），上下文已恢复。"


# ============================================================================
# ============================================================================
#                       SUB_AGENT 接收侧（SUB_AGENT_*）
# ============================================================================
# 由 PA 决策 action:"run" 时构造、传给 sub-agent 子进程的 task prompt。
# sub-agent 拥有完整 frago 工具链，能力远超 PA 的纯文本输出。
# ============================================================================
# ============================================================================


# --------------------------------------------------------------------------
# [给 sub-agent] [PA 决策 action:"run" 时] [任务 prompt + 运行上下文]
# sub-agent 通过 frago-core SessionStart 获取 frago 能力索引，
# 通过 PreToolUse hook 获取操作规范。这里只注入任务内容和运行上下文。
#
# 设计原则：
# - NEVER 暴露消息渠道信息（channel、chat_id、message_id）— agent 不直接回复用户
# - NEVER 要求 agent 发送消息 — 所有用户回复由 PA 通过 action:reply 统一发送
# - agent 的职责是产出结果，由 PA 读取结果后决定如何回复用户
# - 产出落点（~/.frago/data/）由 frago-core 通过 must-data-dir 知识注入；
#   FRAGO_CURRENT_RUN 只决定日志归属，不决定文件写哪儿
# --------------------------------------------------------------------------
SUB_AGENT_PROMPT_TEMPLATE = """\
{task_prompt}

Run 实例: {run_id}（决定日志归属，不决定文件写哪儿）
产出一律落 ~/.frago/data/；建目录前先 frago context data:<关键词> 查现成落点，起名与内容组织见 frago book must-data-dir。
NEVER 往 ~/.frago/projects/ 写产出——那是 run 系统的内部账本，由 frago 自己维护。
所属 domain: {run_id}（同名）。
产出中若出现跨 session 可复用的领域知识（已验证的事实、关键取舍、踩过的坑），
完成后 MUST 沉淀到 def 知识域——这是唯一的沉淀形态:
  frago def list                                  # 先看有哪些域，选最贴近的那个
  frago <域名> find                                # 看该域已有什么，避免重复
  frago <域名> save --name=<文档名> --data='{{...}}'  # 沉淀
沉淀的是领域知识，不是操作流水（流水走 frago run log）。
旧的 `frago run insights --save` 已退役，敲了会报错。
{related_section}\
"""
# NOTE: 以下内容暂时移除，由 frago-core 动态注入替代：
# - {knowledge_section} (agent_knowledge.json) → hook SessionStart 注入 frago book --brief
# - /frago.run slash command trigger → 已从 ~/.claude/commands/ 移走
# - 完成标记 → Executor 通过 Claude JSONL stop_reason 自动检测，无需 agent 标记
# - FRAGO_CURRENT_RUN env var → 仍通过 Executor 的 env_extra 注入
