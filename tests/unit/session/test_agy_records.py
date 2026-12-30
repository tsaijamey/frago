"""agy 记录翻译层的单测（``frago.session.adapters.agy_records``）。

重点守五件事：

1. **人那句话要从 ``<USER_REQUEST>`` 里取出来**，外面那几段元数据另立一条「注入内容」。
   整段照收的话，界面上一句提问会被顶上一大段 agy 自己的环境说明。
2. **一行翻出多条时编号必须分开**。模型一拍可以同时带 ``thinking``、``tool_calls`` 与
   ``content``，编号撞了就会被去重吃掉两条。
3. **工具结果靠来源认、不靠工具名白名单**。认白名单的话，agy 每加一个工具，它那一步就
   退化成一条空的「未识别注入」。
4. **工具结果要配回它那次调用**。配不上宁可按行号另编一个，也不能挂到别的调用上去。
5. **只有明写 ``DONE`` 才算跑成**，其余一律按没跑成算。

记录的形状原样抄自 2026-10-13 打在真实 ``transcript.jsonl`` 上的字段（键名、类型、
``created_at`` 的写法都没改），只有正文换成了占位内容。
"""

import json

import pytest

from frago.session import agy_store, record_reader
from frago.session.adapters import agy_records

CONVERSATION_ID = "481b5141-cdf9-4a3a-aeea-535dfa1c0df0"


@pytest.fixture()
def app_dir(tmp_path, monkeypatch):
    """把 agy 的应用数据目录指到临时目录，别碰用户真实的那一份。"""
    root = tmp_path / "antigravity-cli"
    root.mkdir()
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(root))
    return root


def _write(app_dir, records, conversation_id=CONVERSATION_ID):
    path = agy_store.transcript_path(conversation_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    return path


def _user(step, content, source="USER_EXPLICIT", at="2026-10-13T11:42:52Z"):
    return {
        "step_index": step,
        "source": source,
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": at,
        "content": content,
    }


def _planner(
    step,
    *,
    thinking=None,
    tool_calls=None,
    content=None,
    model=None,
    at="2026-10-13T11:42:57Z",
    input_tokens=None,
    cache_read_tokens=None,
    output_tokens=None,
):
    record = {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": at,
    }
    if thinking is not None:
        record["thinking"] = thinking
    if tool_calls is not None:
        record["tool_calls"] = tool_calls
    if content is not None:
        record["content"] = content
    if model is not None:
        record["model"] = model
    # 用量三个数只在真跑过模型的那一条上有；不给就是"这一条没带用量"。
    for key, value in (
        ("input_tokens", input_tokens),
        ("cache_read_tokens", cache_read_tokens),
        ("output_tokens", output_tokens),
    ):
        if value is not None:
            record[key] = value
    return record


def _system_message(step, body, *, source="SYSTEM_SDK", truncated=False):
    """一条系统消息。hook 注入与 agy 自己的通知共用这个类型，靠正文那句话分。"""
    record = {
        "step_index": step,
        "source": source,
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": "2026-10-13T11:42:53Z",
        "content": (
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
            "It is provided by the system as important information to pay attention to."
            f"\n\n<SYSTEM_MESSAGE>\n{body}\n</SYSTEM_MESSAGE>"
        ),
    }
    if truncated:
        record["truncated_fields"] = ["content"]
    return record


def _hook_message(step, event, injected, *, truncated=False):
    """一条 hook 注入。那句 ``injected by a … hook:`` 是 agy 自己打的标签，原样照抄。"""
    return _system_message(
        step,
        f"The following system message was injected by a {event} hook:\n{injected}",
        truncated=truncated,
    )


def _tool_step(step, name, content, *, status="DONE", truncated=False):
    record = {
        "step_index": step,
        "source": "MODEL",
        "type": name,
        "status": status,
        "created_at": "2026-10-13T11:43:00Z",
        "content": content,
    }
    if truncated:
        record["truncated_fields"] = ["content"]
    return record


def _translate(app_dir, records, conversation_id=CONVERSATION_ID):
    _write(app_dir, records, conversation_id)
    return agy_records.translate_session(conversation_id)


# ── 用户输入 ────────────────────────────────────────────────────────
def test_用户那句话从标签里取出来_元数据另立一条注入(app_dir):
    records = _translate(
        app_dir,
        [
            _user(
                0,
                "<USER_REQUEST>帮我把这件事办完</USER_REQUEST>\n"
                "<ADDITIONAL_METADATA>工作目录 /Users/frago</ADDITIONAL_METADATA>\n"
                "<USER_SETTINGS_CHANGE>model=medium</USER_SETTINGS_CHANGE>",
            )
        ],
    )
    assert [r.kind for r in records] == ["user.say", "context.inject"]
    assert records[0].payload["text"] == "帮我把这件事办完"
    assert "<ADDITIONAL_METADATA>" not in records[0].payload["text"]
    assert "工作目录" in records[1].payload["body"]
    assert records[1].payload["unrecognized"] is False


def test_标签拆不出来时整段都算人那句话(app_dir):
    """拆不出标签时按标签切会把正文整段丢掉，界面上这场会话就一句用户发言都没有。"""
    records = _translate(app_dir, [_user(0, "没有标签的一句话")])
    assert [r.kind for r in records] == ["user.say"]
    assert records[0].payload["text"] == "没有标签的一句话"


def test_历史回放那一行跳过(app_dir):
    """``CONVERSATION_HISTORY`` 是 agy 自己的记账，翻进时间线只会把真正的内容挤走。"""
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>hi</USER_REQUEST>"),
            {
                "step_index": 1,
                "source": "SYSTEM",
                "type": "CONVERSATION_HISTORY",
                "status": "DONE",
                "created_at": "2026-10-13T11:42:53Z",
            },
        ],
    )
    assert [r.kind for r in records] == ["user.say"]


# ── 模型一拍 ────────────────────────────────────────────────────────
def test_想与动手与说话各是一条且编号互不相同(app_dir):
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>查一下</USER_REQUEST>"),
            _planner(
                1,
                thinking="先搜一下",
                tool_calls=[{"name": "search_web", "args": {"query": "x"}}],
                content="我这就去看",
            ),
        ],
    )
    assert [r.kind for r in records] == [
        "user.say",
        "agent.think",
        "tool.call",
        "agent.say",
    ]
    ids = [r.id for r in records]
    assert len(set(ids)) == len(ids)


def test_工具调用带上大类与原始参数(app_dir):
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>查一下</USER_REQUEST>"),
            _planner(1, tool_calls=[{"name": "search_web", "args": {"query": "限额"}}]),
        ],
    )
    call = records[-1]
    assert call.kind == "tool.call"
    assert call.payload["tool_name"] == "search_web"
    assert call.payload["tool_family"] == "web"
    assert call.payload["args"] == {"query": "限额"}


def test_认不出的工具名归other(app_dir):
    """工具名不是封闭集合，认不出的一律 other，NEVER 因为没见过的名字炸。"""
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _planner(1, tool_calls=[{"name": "某种新工具", "args": {}}]),
        ],
    )
    assert records[-1].payload["tool_family"] == "other"


# ── 工具跑完那一步 ──────────────────────────────────────────────────
def test_工具结果配上前面那次调用(app_dir):
    """agy 的结果那一步不带调用编号，靠工具名与先来后到配对。"""
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>查一下</USER_REQUEST>"),
            _planner(1, tool_calls=[{"name": "search_web", "args": {}}]),
            _tool_step(2, "SEARCH_WEB", "搜到的东西"),
        ],
    )
    call, result = records[-2], records[-1]
    assert result.kind == "tool.result"
    assert result.payload["call_id"] == call.payload["call_id"]
    assert result.payload["tool_name"] == "search_web"
    assert result.payload["tool_family"] == "web"
    assert result.payload["body"] == "搜到的东西"


def test_配不上调用时按行号另编一个(app_dir):
    """配不上宁可让界面知道"这一步有结果、不知道对应哪次调用"，也不能挂到别的调用上。"""
    records = _translate(app_dir, [_tool_step(0, "SEARCH_WEB", "凭空一个结果")])
    assert records[0].kind == "tool.result"
    assert records[0].payload["call_id"] == f"ag{0}"


def test_两个同名工具按先来后到各配一次(app_dir):
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>查两次</USER_REQUEST>"),
            _planner(1, tool_calls=[{"name": "search_web", "args": {"query": "一"}}]),
            _tool_step(2, "SEARCH_WEB", "结果一"),
            _planner(3, tool_calls=[{"name": "search_web", "args": {"query": "二"}}]),
            _tool_step(4, "SEARCH_WEB", "结果二"),
        ],
    )
    calls = [r for r in records if r.kind == "tool.call"]
    results = [r for r in records if r.kind == "tool.result"]
    assert [r.payload["call_id"] for r in results] == [c.payload["call_id"] for c in calls]
    assert calls[0].payload["call_id"] != calls[1].payload["call_id"]


def test_截断过的正文照实说(app_dir):
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _tool_step(1, "SEARCH_WEB", "被截过的正文", truncated=True),
        ],
    )
    assert records[-1].payload["truncation"] == "clipped"


def test_没被截过时说完整(app_dir):
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _tool_step(1, "SEARCH_WEB", "完整正文"),
        ],
    )
    assert records[-1].payload["truncation"] == "none"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("DONE", "ok"),
        ("ERROR", "error"),
        ("CANCELED", "error"),
        ("INTERRUPTED", "error"),
        ("HALTED", "error"),
    ],
)
def test_只有明写DONE才算跑成(app_dir, status, expected):
    """把一次没跑成摆成成功，比把成功摆成失败坏得多——前者会让人以为那个动作真的发生了。"""
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _tool_step(1, "SEARCH_WEB", "正文", status=status),
        ],
    )
    assert records[-1].payload["status"] == expected


# ── 编号、轮次、原文 ────────────────────────────────────────────────
def test_序号按物理行序(app_dir):
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>一</USER_REQUEST>"),
            _planner(1, content="答一"),
            _user(2, "<USER_REQUEST>二</USER_REQUEST>"),
            _planner(3, content="答二"),
        ],
    )
    assert [r.seq for r in records] == list(range(len(records)))


def test_轮次分组键取用户输入的步号(app_dir):
    """用户输入类不设分组键；它之后的那些都归到它这一轮。"""
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>一</USER_REQUEST>"),
            _planner(1, content="答一"),
            _user(2, "<USER_REQUEST>二</USER_REQUEST>"),
            _planner(3, content="答二"),
        ],
    )
    by_kind = {r.kind: r for r in records}
    assert by_kind["user.say"].group_id is None
    assert [r.group_id for r in records if r.kind != "user.say"] == ["0", "2"]


def test_时刻按转录行上那个(app_dir):
    records = _translate(app_dir, [_user(0, "<USER_REQUEST>x</USER_REQUEST>")])
    assert records[0].ts > 0


def test_取原文按编号回查(app_dir):
    _write(app_dir, [_user(0, "<USER_REQUEST>回查这句</USER_REQUEST>")])
    raw = agy_records.AgyRecordAdapter().read_raw(CONVERSATION_ID, "ag0")
    assert raw is not None
    assert "回查这句" in raw["content"]


def test_取不存在的编号返回None(app_dir):
    _write(app_dir, [_user(0, "<USER_REQUEST>x</USER_REQUEST>")])
    assert agy_records.AgyRecordAdapter().read_raw(CONVERSATION_ID, "ag999") is None


def test_认不出的记录归未识别的注入(app_dir):
    """NEVER 静默丢弃：丢掉的记录在界面上等于没发生过。"""
    records = _translate(
        app_dir,
        [{"step_index": 0, "source": "SYSTEM", "type": "某种新记账", "status": "DONE"}],
    )
    assert [r.kind for r in records] == ["context.inject"]
    assert records[0].payload["unrecognized"] is True
    assert records[0].payload["record_type"] == "某种新记账"


def test_会话文件不在时翻出空表(app_dir):
    assert agy_records.translate_session("00000000-0000-0000-0000-000000000000") == []


# ── 分页 ────────────────────────────────────────────────────────────
def test_分页按闭区间起点取(app_dir):
    _write(
        app_dir,
        [
            _user(0, "<USER_REQUEST>一</USER_REQUEST>"),
            _planner(1, content="答一"),
            _user(2, "<USER_REQUEST>二</USER_REQUEST>"),
            _planner(3, content="答二"),
        ],
    )
    adapter = agy_records.AgyRecordAdapter()
    assert [r.seq for r in adapter.to_unified(CONVERSATION_ID, 0, 2)] == [0, 1]
    assert [r.seq for r in adapter.to_unified(CONVERSATION_ID, 2, 2)] == [2, 3]


def test_尾部取法落在最后几条上(app_dir):
    _write(
        app_dir,
        [
            _user(0, "<USER_REQUEST>一</USER_REQUEST>"),
            _planner(1, content="答一"),
            _user(2, "<USER_REQUEST>二</USER_REQUEST>"),
            _planner(3, content="答二"),
        ],
    )
    adapter = agy_records.AgyRecordAdapter()
    records = adapter.to_unified(CONVERSATION_ID, 0, 2, tail=True)
    assert [r.kind for r in records] == ["user.say", "agent.say"]
    assert records[-1].payload["text"] == "答二"


# ── hook 注入：认得出、也认得对 ─────────────────────────────────────
def test_hook注入单独立一档(app_dir):
    """界面把 Hooks 那一档数出来，唯一的判据就是 ``payload.source == "hook"``。

    2026-10-14 之前这里认不出这条记录，它落进「未识别注入」，于是开场明明注进了宪法，
    工作台上 Hooks 那一档却写着 0——注入是生效的，是记账记错了地方。
    """
    records = _translate(app_dir, [_hook_message(0, "SessionStart", "【必须遵守】…")])
    assert [r.kind for r in records] == ["context.inject"]
    payload = records[0].payload
    assert payload["source"] == "hook"
    assert payload["channel"] == "hook"
    assert payload["hook_event"] == "SessionStart"
    assert payload["unrecognized"] is False
    assert payload["blocks"] == ["【必须遵守】…"]
    assert payload["body"] == "【必须遵守】…"


def test_注入正文不带包裹它的闭合标签(app_dir):
    """``</SYSTEM_MESSAGE>`` 是 agy 包注入内容用的，不是注入的内容。"""
    records = _translate(app_dir, [_hook_message(0, "PreInvocation", "先查手册")])
    assert records[0].payload["body"] == "先查手册"
    assert "</SYSTEM_MESSAGE>" not in records[0].payload["body"]


def test_事件名从标签里读(app_dir):
    """标签里写的是哪个事件就是哪个，不靠类型猜。"""
    records = _translate(app_dir, [_hook_message(0, "SessionStart", "开场那份")])
    assert records[0].payload["hook_event"] == "SessionStart"


def test_事件名翻成界面认得的那一套(app_dir):
    """agy 的 ``PreInvocation`` 摆出去就是一句机器名——它对应的引擎事件叫 UserPromptSubmit。"""
    records = _translate(app_dir, [_hook_message(0, "PreInvocation", "每轮那份")])
    assert records[0].payload["hook_event"] == "UserPromptSubmit"


def test_agy自己的系统通知不算hook(app_dir):
    """同一个记录类型下也躺着 agy 自己的通知（"所有子代理因服务重启已停止"）。

    把它算成 hook 注入，Hooks 那一档就掺进了不是 hook 的东西；照旧摆出来标未识别，
    好过挂错档。
    """
    records = _translate(
        app_dir,
        [
            _system_message(
                0,
                "[Message] timestamp=2026-10-14T05:54:37Z sender=system "
                "priority=MESSAGE_PRIORITY_LOW content=[Notice] All your subagents and "
                "background tasks have been stopped due to server restart.",
                source="SYSTEM",
            )
        ],
    )
    assert [r.kind for r in records] == ["context.inject"]
    assert records[0].payload["unrecognized"] is True
    assert records[0].payload["source"] != "hook"


def test_即弃注入也算hook(app_dir):
    """``ephemeralMessage`` 的落盘形态：正文就是注入原文，外面没有任何包裹。

    2026-10-14 实测确认过这个形状（一条 ``{"ephemeralMessage": "PROBE-EPHEMERAL-99887"}``
    原样落成这个类型）。轻量 ai 每轮那份走的就是它，认不出的话工作台 Hooks 那一档仍然
    数不到每轮的注入。
    """
    records = _translate(
        app_dir,
        [
            {
                "step_index": 3,
                "source": "SYSTEM_SDK",
                "type": "EPHEMERAL_MESSAGE",
                "status": "DONE",
                "created_at": "2026-10-13T11:42:54Z",
                "content": "这一轮先查手册",
            }
        ],
    )
    assert [r.kind for r in records] == ["context.inject"]
    payload = records[0].payload
    assert payload["source"] == "hook"
    assert payload["body"] == "这一轮先查手册"
    assert payload["unrecognized"] is False


def test_即弃注入标的是界面认得的那个事件名(app_dir):
    """agy 叫 PreInvocation，界面上那张对照表按引擎的词表写，只认 UserPromptSubmit。

    原样摆 ``PreInvocation`` 出去，卡片上就是一句机器名。
    """
    records = _translate(
        app_dir,
        [
            {
                "step_index": 3,
                "source": "SYSTEM_SDK",
                "type": "EPHEMERAL_MESSAGE",
                "status": "DONE",
                "created_at": "2026-10-13T11:42:54Z",
                "content": "x",
            }
        ],
    )
    assert records[0].payload["hook_event"] == "UserPromptSubmit"
    assert records[0].payload["label"] == "UserPromptSubmit"


def test_不是sdk来的即弃消息不算hook(app_dir):
    """注入都从 SDK 那一侧进来；别的来源照旧走未识别，别挂错档。"""
    records = _translate(
        app_dir,
        [
            {
                "step_index": 3,
                "source": "SYSTEM",
                "type": "EPHEMERAL_MESSAGE",
                "status": "DONE",
                "created_at": "2026-10-13T11:42:54Z",
                "content": "x",
            }
        ],
    )
    assert records[0].payload["unrecognized"] is True
    assert records[0].payload["source"] != "hook"


# ── 读给人看的是未截的那一份 ────────────────────────────────────────
def _write_both(app_dir, clipped, full, conversation_id=CONVERSATION_ID):
    """主账与未截那份各写一份，行数一样、只有正文长度不同——真实的样子。"""
    plain = agy_store.transcript_path(conversation_id)
    plain.parent.mkdir(parents=True, exist_ok=True)
    plain.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in clipped) + "\n", encoding="utf-8"
    )
    agy_store.full_transcript_path(conversation_id).write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in full) + "\n", encoding="utf-8"
    )


def test_展示读未截的那一份(app_dir):
    """主账把长正文剪短过，照它摆出去，人看到的是"当时注进来的只有这么点"。"""
    clipped = _hook_message(0, "SessionStart", "短的")
    clipped["truncated_fields"] = ["content"]
    full = _hook_message(0, "SessionStart", "完整的那一长段")
    _write_both(app_dir, [clipped], [full])

    records = agy_records.translate_session(CONVERSATION_ID)

    assert records[0].payload["body"] == "完整的那一长段"
    assert "truncation" not in records[0].payload


def test_未截那份不在时退回主账(app_dir):
    """多一份文件不在，不该让整场会话读不出来。"""
    _write(app_dir, [_user(0, "<USER_REQUEST>退回主账也能读</USER_REQUEST>")])

    records = agy_records.translate_session(CONVERSATION_ID)

    assert [r.kind for r in records] == ["user.say"]
    assert records[0].payload["text"] == "退回主账也能读"


def test_完成探针优先读未截完整版(app_dir):
    """完成探针同时抽取终答正文与后台任务标记，主账会截断长正文，必须优先读完整版。"""
    _write_both(
        app_dir,
        [
            _user(0, "<USER_REQUEST>主账这句</USER_REQUEST>"),
            {
                **_planner(1, content="前段\n<truncated 2076 bytes>\n后段"),
                "truncated_fields": ["content"],
            },
        ],
        [
            _user(0, "<USER_REQUEST>未截那句</USER_REQUEST>"),
            _planner(1, content="前段\n中间完整 6 项正文\n后段"),
        ],
    )

    assert agy_store.display_transcript_path(CONVERSATION_ID).name == "transcript_full.jsonl"
    assert agy_store.transcript_path(CONVERSATION_ID).name == "transcript.jsonl"
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is True
    assert "<truncated" not in turn.text
    assert "中间完整 6 项正文" in turn.text


def test_被截过的注入照实说(app_dir):
    """agy 那条 SessionStart 注入在本机就是被截过的，摆成完整的等于骗人。"""
    records = _translate(app_dir, [_hook_message(0, "SessionStart", "半截", truncated=True)])
    assert records[0].payload["truncation"] == "clipped"


def test_没被截过时不提这回事(app_dir):
    records = _translate(app_dir, [_hook_message(0, "SessionStart", "完整")])
    assert "truncation" not in records[0].payload


# ── 用量刻度 ────────────────────────────────────────────────────────
def test_一条模型回复产一道刻度(app_dir):
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _planner(1, content="答", input_tokens=100, cache_read_tokens=900, output_tokens=50),
        ],
    )
    ticks = [r for r in records if r.kind == "usage.tick"]
    assert len(ticks) == 1
    assert ticks[0].payload["context_tokens"] == 1000
    assert ticks[0].payload["total_tokens"] == 1050
    assert ticks[0].payload["breakdown"] == {
        "input": 100,
        "output": 50,
        "cache_creation": 0,
        "cache_read": 900,
    }


def test_上下文水位把缓存读的也算进去(app_dir):
    """那些 token 确实被模型读了一遍，也确实计费——扣掉得到的是另一个数，不是这个数。"""
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _planner(1, content="答", input_tokens=10, cache_read_tokens=990, output_tokens=0),
        ],
    )
    tick = next(r for r in records if r.kind == "usage.tick")
    assert tick.payload["context_tokens"] == 1000


def test_累计是流水_逐条往上加(app_dir):
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>一</USER_REQUEST>"),
            _planner(1, content="答一", input_tokens=100, output_tokens=10),
            _user(2, "<USER_REQUEST>二</USER_REQUEST>"),
            _planner(3, content="答二", input_tokens=200, output_tokens=20),
        ],
    )
    ticks = [r for r in records if r.kind == "usage.tick"]
    assert [t.payload["total_tokens"] for t in ticks] == [110, 330]
    # 水位不累加——累加出来的数没有任何含义。
    assert [t.payload["context_tokens"] for t in ticks] == [100, 200]


def test_没带用量的那一条不出刻度(app_dir):
    """只有想、只有工具调用的那一拍没有用量，凭空出一道 0 的刻度是编数据。"""
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _planner(1, tool_calls=[{"name": "search_web", "args": {}}]),
        ],
    )
    assert [r.kind for r in records if r.kind == "usage.tick"] == []


def test_刻度按编号回查不到原文(app_dir):
    """刻度是算出来的，不是档案里的某一行。挂一个点不开的入口比不挂更糟。"""
    _write(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _planner(1, content="答", input_tokens=1, output_tokens=1),
        ],
    )
    tick = next(r for r in agy_records.translate_session(CONVERSATION_ID) if r.kind == "usage.tick")
    assert tick.raw_available is False


def test_刻度独立成行_不进那一轮的归组容器(app_dir):
    """它说的不是"这次回复的一部分"，是"到这里为止烧了多少"。"""
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _planner(1, content="答", input_tokens=1, output_tokens=1),
        ],
    )
    tick = next(r for r in records if r.kind == "usage.tick")
    assert tick.group_id is None


# ── 模型名：转录里没有，去另一处问 ──────────────────────────────────
def _write_conversation_db(app_dir, blob, conversation_id=CONVERSATION_ID, table="gen_metadata"):
    import sqlite3

    path = agy_store.conversation_db_path(conversation_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(f"CREATE TABLE {table} (idx INTEGER, data BLOB, size INTEGER)")
    conn.execute(f"INSERT INTO {table} VALUES (0, ?, ?)", (blob, len(blob)))
    conn.commit()
    conn.close()


def test_模型名从会话库的二进制块里抠出来(app_dir):
    """转录一个字都没写是谁答的，全机只有这一处记着。"""
    _write_conversation_db(
        app_dir,
        b"\x00\x12sessionID\x00\x1a\x0bclaude-sonnet-5-5-medium\x00"
        b"used_non_gemini_model\x00true\x00model_enum\x00MODEL_PLACEHOLDER_M404\x00",
    )
    assert agy_store.session_model(CONVERSATION_ID) == "claude-sonnet-5-5-medium"


def test_近邻那些像模型名的串都挡在外面(app_dir):
    """同一个块里还躺着 ``disable-teamwork-forced-flash-model`` 这类近邻。

    式子收尾必须落在档位词上，才分得开——收在别的词上的串一律不算。
    """
    _write_conversation_db(
        app_dir,
        b"disable-teamwork-forced-flash-model\x00gemini-3.8-flash-n\x00gemini-3.8-flash-medium\x00",
    )
    assert agy_store.session_model(CONVERSATION_ID) == "gemini-3.8-flash-medium"


def test_库不在或没有这个表时不给模型名(app_dir):
    """失效方式是静默降级：那一格空着，其余两个数照常，绝不编一个名字顶上。"""
    assert agy_store.session_model(CONVERSATION_ID) is None
    _write_conversation_db(app_dir, b"nothing here", table="executor_metadata")
    assert agy_store.session_model(CONVERSATION_ID) is None


def test_模型名落到刻度与回复上(app_dir):
    _write_conversation_db(app_dir, b"\x00gemini-3.8-flash-medium\x00")
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _planner(1, content="答", input_tokens=1, output_tokens=1),
        ],
    )
    assert next(r for r in records if r.kind == "usage.tick").payload["model"] == (
        "gemini-3.8-flash-medium"
    )
    assert next(r for r in records if r.kind == "agent.say").payload["model"] == (
        "gemini-3.8-flash-medium"
    )


def test_没有模型名时不编一个(app_dir):
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _planner(1, content="答", input_tokens=1, output_tokens=1),
        ],
    )
    assert next(r for r in records if r.kind == "usage.tick").payload["model"] is None


def test_转录行内自带model字段时优先采用行内模型(app_dir):
    """transcript.jsonl 含行内 model: "gemini-4-argon-medium" 时优先采用行内模型，不被 .db 覆盖。"""
    _write_conversation_db(app_dir, b"\x00\x9a\x01\x0egemini-4-argon\x00")
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>x</USER_REQUEST>"),
            _planner(
                1,
                content="答",
                model="gemini-4-argon-medium",
                input_tokens=10,
                output_tokens=5,
            ),
        ],
    )
    assert next(r for r in records if r.kind == "agent.say").payload["model"] == (
        "gemini-4-argon-medium"
    )
    assert next(r for r in records if r.kind == "usage.tick").payload["model"] == (
        "gemini-4-argon-medium"
    )


def test_转录缺省行内model时回退会话库兜底(app_dir):
    """transcript.jsonl 某行缺省 model 字段时按需回退 .db 兜底提取。"""
    _write_conversation_db(app_dir, b"\x00\x9a\x01\x0egemini-4-argon\x00")
    records = _translate(
        app_dir,
        [
            _user(0, "<USER_REQUEST>一</USER_REQUEST>"),
            _planner(
                1,
                content="答一",
                model="gemini-4-argon-medium",
                input_tokens=10,
                output_tokens=5,
            ),
            _user(2, "<USER_REQUEST>二</USER_REQUEST>"),
            _planner(3, content="答二", input_tokens=20, output_tokens=8),
        ],
    )
    says = [r for r in records if r.kind == "agent.say"]
    ticks = [r for r in records if r.kind == "usage.tick"]
    assert [r.payload["model"] for r in says] == [
        "gemini-4-argon-medium",
        "gemini-4-argon",
    ]
    assert [r.payload["model"] for r in ticks] == [
        "gemini-4-argon-medium",
        "gemini-4-argon",
    ]


def test_会话库gen_metadata存无后缀argon且后续含子代理档位说明时精准提取argon(app_dir):
    """.db 的 gen_metadata 存无后缀 gemini-4-argon 且后续块含 flash_lite / flash / pro
    子代理说明段时，精准提取 gemini-4-argon 而不误抓 gemini-4-hydrogen-tiered-high。
    """
    import sqlite3

    path = agy_store.conversation_db_path(CONVERSATION_ID)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB, size INTEGER)")
    conn.execute("CREATE TABLE executor_metadata (idx INTEGER, data BLOB, size INTEGER)")
    gen_blob = (
        b"\x12\x14-3750763034362895579\x9a\x01\x0egemini-4-argon"
        b"\xa2\x01\x1e\n\x15used_non_gemini_model\x12\x05false"
        b"\xa2\x01$\n\nmodel_enum\x12\x16MODEL_PLACEHOLDER_M418"
        b"\xaa\x01\x17Gemini 4 Argon (Medium)"
    )
    subagent_and_exec_blob = (
        b"The lightest, fastest model for trivial or high-volume tasks.*%"
        b"\n\nflash_lite\x12\x17\n\x15gemini-3.5-flash-lite\nU\x1a)"
        b"A lighter, faster model for simple tasks.*("
        b"\n\x05flash\x12\x1f\n\x1dgemini-4-hydrogen-tiered-high\nK\x1a "
        b"A larger model for complex work.*'"
        b"\n\x03pro\x12 \n\x1egemini-4-hydrogen-tiered-xhigh"
        b":\rplanning_mode@\x00\xe2\x01\x15gemini-4-argon-medium"
    )
    conn.execute("INSERT INTO gen_metadata VALUES (0, ?, ?)", (gen_blob, len(gen_blob)))
    conn.execute(
        "INSERT INTO executor_metadata VALUES (0, ?, ?)",
        (subagent_and_exec_blob, len(subagent_and_exec_blob)),
    )
    conn.commit()
    conn.close()

    assert agy_store.session_model(CONVERSATION_ID) == "gemini-4-argon"


def test_会话库单块内先出现子代理档位说明段时同样剔除并提取真实模型(app_dir):
    """即便同一二进制块内子代理说明段（flash -> gemini-4-hydrogen-tiered-high）排在前面，
    剥离后也能准确命中后面的 gemini-4-argon-medium；若只有子代理说明段则返回 None。
    """
    subagent_only = (
        b"\n\nflash_lite\x12\x17\n\x15gemini-3.5-flash-lite"
        b"\n\x05flash\x12\x1f\n\x1dgemini-4-hydrogen-tiered-high"
        b"\n\x03pro\x12 \n\x1egemini-4-hydrogen-tiered-xhigh"
    )
    _write_conversation_db(app_dir, subagent_only, table="executor_metadata")
    assert agy_store.session_model(CONVERSATION_ID) is None

    with_real_model = subagent_only + b"\x00\xe2\x01\x15gemini-4-argon-medium\x00"
    _write_conversation_db(
        app_dir, with_real_model, conversation_id="11111111-2222-3333-4444-555555555555"
    )
    assert (
        agy_store.session_model("11111111-2222-3333-4444-555555555555")
        == "gemini-4-argon-medium"
    )


# ── 递给引擎复核那一趟的料 ──────────────────────────────────────────
def test_复核拿到本轮那句话与前面几轮的提要(app_dir):
    _write(
        app_dir,
        [
            _user(0, "<USER_REQUEST>第一句</USER_REQUEST>"),
            _planner(1, content="答一"),
            _user(2, "<USER_REQUEST>第二句</USER_REQUEST>"),
        ],
    )
    prompt, recent = agy_records.context_for_review(None, CONVERSATION_ID)
    assert prompt == "第二句"
    # 本轮那句不重复进提要——两边都给等于让复核把同一句读两遍。
    assert "第二句" not in recent
    assert "[用户] 第一句" in recent
    assert "[助手] 答一" in recent


def test_复核的提要带得动工具调用(app_dir):
    _write(
        app_dir,
        [
            _user(0, "<USER_REQUEST>查一下</USER_REQUEST>"),
            _planner(1, tool_calls=[{"name": "run_command", "args": {"CommandLine": "ls"}}]),
            _user(2, "<USER_REQUEST>再查</USER_REQUEST>"),
        ],
    )
    _prompt, recent = agy_records.context_for_review(None, CONVERSATION_ID)
    assert "[调用] run_command" in recent


def test_转录读不到时两样都给None(app_dir):
    """读不出来就什么都不给：引擎退化成"只有规则、没有复核"，比照着错的那句话判好。"""
    assert agy_records.context_for_review(None, "00000000-0000-0000-0000-000000000000") == (
        None,
        None,
    )
    assert agy_records.context_for_review(None, None) == (None, None)


# ── 一轮一次：哪一次才算是"用户刚提交" ────────────────────────────────
def test_本轮第一次模型调用认得出(app_dir):
    """最后一条 USER_INPUT 之后还没有 PLANNER_RESPONSE —— 这就是用户刚提交的那一下。"""
    _write(
        app_dir,
        [
            _user(0, "<USER_REQUEST>上一轮</USER_REQUEST>"),
            _planner(1, content="上一答"),
            _user(2, "<USER_REQUEST>本轮这句</USER_REQUEST>"),
        ],
    )
    prompt, _recent, is_first = agy_records.review_context(None, CONVERSATION_ID)
    assert prompt == "本轮这句"
    assert is_first is True


def test_同一轮的后续步骤认得出不是第一次(app_dir):
    """本轮已经跑过一拍模型了，眼下的 PreInvocation 是后续步骤，不该再跑复核。"""
    _write(
        app_dir,
        [
            _user(0, "<USER_REQUEST>本轮这句</USER_REQUEST>"),
            _planner(1, content="第一拍"),
        ],
    )
    _prompt, _recent, is_first = agy_records.review_context(None, CONVERSATION_ID)
    assert is_first is False


def test_后续步骤数个几拍都还是不是第一次(app_dir):
    """一轮之内第 2、3、5 拍都一样：只要本轮的 PLANNER_RESPONSE 出现过就不算第一次。"""
    for extra in (2, 3, 5):
        _write(
            app_dir,
            [
                _user(0, "<USER_REQUEST>本轮这句</USER_REQUEST>"),
                *[_planner(i, content=f"第{i}拍") for i in range(1, extra + 1)],
            ],
        )
        _prompt, _recent, is_first = agy_records.review_context(None, CONVERSATION_ID)
        assert is_first is False, f"本轮已有 {extra} 拍，不该判成第一次"


def test_转录读不到时当第一次处理(app_dir):
    """判不出来就放行：复核少跑一次的代价远小于它悄悄再也不跑。"""
    assert agy_records.review_context(None, "00000000-0000-0000-0000-000000000000")[2] is True
    assert agy_records.review_context(None, None)[2] is True


# ── 步骤中途报错或被拒不重跑 UserPromptSubmit ─────────────────────────
def _denied(step, reason="tool call denied by pre-tool hook: 先取后动"):
    """工具报错或被 hook 挡下的那一拍（``status: ERROR``）。"""
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "ERROR",
        "error": reason,
        "created_at": "2026-10-20T02:52:00Z",
    }


def test_步骤中途工具报错或被拒不重跑UserPromptSubmit(app_dir):
    """本轮已跑过 PLANNER_RESPONSE 后，哪怕上一步 status==ERROR 也不再重跑 UserPromptSubmit。

    否则任何工具自身报错（或拦截）都会在步骤序列中间重新插入整套 UserPromptSubmit 钩子卡片。
    """
    _write(
        app_dir,
        [
            _user(0, "<USER_REQUEST>本轮这句</USER_REQUEST>"),
            _planner(1, tool_calls=[{"name": "run_command", "args": {"CommandLine": "ls"}}]),
            _denied(2),
        ],
    )
    _prompt, _recent, should_review = agy_records.review_context(None, CONVERSATION_ID)
    assert should_review is False


def test_上一拍成功且非首拍就不跑(app_dir):
    """本轮的后续步骤，上一拍也好好地跑完了 —— 不递 prompt，省下这一趟模型调用。"""
    _write(
        app_dir,
        [
            _user(0, "<USER_REQUEST>本轮这句</USER_REQUEST>"),
            _planner(1, tool_calls=[{"name": "run_command", "args": {"CommandLine": "ls"}}]),
            _planner(2, content="查到了"),
        ],
    )
    _prompt, _recent, should_review = agy_records.review_context(None, CONVERSATION_ID)
    assert should_review is False


def test_命令自己失败不算被拒不补跑(app_dir):
    """命令跑了但 exit 1，记录是 DONE、失败信息在正文里。

    那不是"被拒"，模型拿到输出后照常往下走，不该为它多跑一趟复核——否则每遇到一次
    编译失败就多一趟，等于把要省的又还回去。
    """
    _write(
        app_dir,
        [
            _user(0, "<USER_REQUEST>本轮这句</USER_REQUEST>"),
            _planner(
                1,
                content="Completed At: …\nCommand exited with code 1.\n\nCommand output:\nError: …",
            ),
        ],
    )
    _prompt, _recent, should_review = agy_records.review_context(None, CONVERSATION_ID)
    assert should_review is False


def test_优先用agy递过来的路径(app_dir, tmp_path):
    """hook 载荷里那份路径是 agy 自己给的，比按编号去猜准。"""
    elsewhere = tmp_path / "别处" / "transcript.jsonl"
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_text(
        json.dumps(_user(0, "<USER_REQUEST>从别处读到的</USER_REQUEST>"), ensure_ascii=False),
        encoding="utf-8",
    )
    prompt, _recent = agy_records.context_for_review(str(elsewhere), CONVERSATION_ID)
    assert prompt == "从别处读到的"


# ── 家族判定 ────────────────────────────────────────────────────────
def test_编得出来这场会话就归agy(app_dir, monkeypatch):
    """agy 的编号是裸 UUID，与另外三家撞形状，所以判定要落盘看一眼。"""
    monkeypatch.setattr(record_reader, "_is_codex_session", lambda sid: False)
    monkeypatch.setattr(record_reader, "_is_coreagent_session", lambda sid: False)
    _write(app_dir, [_user(0, "<USER_REQUEST>x</USER_REQUEST>")])

    assert record_reader.detect_family(CONVERSATION_ID) == "agy"


def test_agy那边没有这场就退回ClaudeCode(app_dir, monkeypatch):
    monkeypatch.setattr(record_reader, "_is_codex_session", lambda sid: False)
    monkeypatch.setattr(record_reader, "_is_coreagent_session", lambda sid: False)

    assert record_reader.detect_family(CONVERSATION_ID) == "claude-code"


def test_brain目录整个不在时不当成agy(monkeypatch, tmp_path):
    """读不到不等于会话没了，但判家族不许把它归给 agy——那会让每一个裸 UUID 都成 agy。"""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "never-created"))
    assert record_reader._is_agy_session(CONVERSATION_ID) is False


# ── 归一成 monitor 认的形状 ─────────────────────────────────────────
def test_用户那半轮只取人那句话(app_dir):
    """外面那几段元数据不进实时流——进去了，前端每条提问都顶着一段环境说明。"""
    payloads = agy_records.record_payloads(
        _user(
            0,
            "<USER_REQUEST>帮我把这件事办完</USER_REQUEST><ADDITIONAL_METADATA>目录 /x</ADDITIONAL_METADATA>",
        ),
        CONVERSATION_ID,
        include_user=True,
    )
    assert [kind for kind, _ in payloads] == [agy_records.RECORD_USER_TEXT]
    kind, payload = payloads[0]
    assert payload["role"] == "user"
    assert payload["content"] == "帮我把这件事办完"
    assert payload["session_id"] == CONVERSATION_ID


def test_实时流里不重复投用户那句(app_dir):
    """实时流里用户消息由主路径自己投递，重复投会在前端出现两遍；归档那一路才要它。"""
    assert (
        agy_records.record_payloads(_user(0, "<USER_REQUEST>x</USER_REQUEST>"), CONVERSATION_ID)
        == []
    )


def test_模型说了话就出正文(app_dir):
    payloads = agy_records.record_payloads(
        _planner(2, thinking="想了点什么", content="答完了"), CONVERSATION_ID
    )
    assert [kind for kind, _ in payloads] == [agy_records.RECORD_TEXT]
    assert payloads[0][1]["content"] == "答完了"


def test_只说想不说话的模型不成一条记录(app_dir):
    """codex 那边的 ``reasoning`` 也是这么处理的：不是一轮的任一半，不进时间线。"""
    assert agy_records.record_payloads(_planner(2, thinking="只有想"), CONVERSATION_ID) == []


def test_要动手时出工具调用(app_dir):
    payloads = agy_records.record_payloads(
        _planner(2, tool_calls=[{"name": "search_web", "args": {"query": "x"}}]), CONVERSATION_ID
    )
    kind, payload = payloads[0]
    assert kind == agy_records.RECORD_TOOL_CALL
    assert payload["tool_calls"] == [
        {"id": "search_web", "name": "search_web", "input": {"query": "x"}}
    ]


def test_工具结果的编号就是工具名_两边对得上(app_dir):
    """agy 不给调用编号。两边都用工具名当编号，消费方取名字那一步才配得上。"""
    call = agy_records.record_payloads(
        _planner(2, tool_calls=[{"name": "search_web", "args": {}}]), CONVERSATION_ID
    )[0][1]
    result = agy_records.record_payloads(
        _tool_step(3, "SEARCH_WEB", "搜到的东西"), CONVERSATION_ID
    )[0][1]

    assert result["tool_results"][0]["tool_use_id"] == call["tool_calls"][0]["id"]
    assert result["tool_results"][0]["content"] == "搜到的东西"


def test_没跑成的工具结果标成错(app_dir):
    payload = agy_records.record_payloads(
        _tool_step(3, "SEARCH_WEB", "正文", status="INTERRUPTED"), CONVERSATION_ID
    )[0][1]

    assert payload["tool_results"][0]["is_error"] is True


def test_历史回放不成记录(app_dir):
    record = {"step_index": 0, "source": "SYSTEM", "type": "CONVERSATION_HISTORY"}
    assert agy_records.record_payloads(record, CONVERSATION_ID, include_user=True) == []


# ── monitor 那一侧的适配器 ──────────────────────────────────────────
def test_adapter_认原始转录行(app_dir):
    """``JsonlTranscriptSource`` 只会逐行 tail 再调 ``parse_record``，形状要在适配器里认。"""
    from frago.session.models import AgentType
    from frago.session.monitor import get_adapter

    adapter = get_adapter(AgentType.AGY)
    assert adapter is not None

    record = adapter.parse_record(
        {**_user(0, "<USER_REQUEST>问一句</USER_REQUEST>"), "session_id": CONVERSATION_ID}
    )

    assert record is not None
    assert record.record_type == "user"
    assert record.content_text == "问一句"
    assert record.session_id == CONVERSATION_ID


def test_adapter_也认driver递过来的纯文本轮次(app_dir):
    """两路输入都要能走：一路是转录行，一路是 driver 已经归一好的那半轮。"""
    from frago.session.models import AgentType
    from frago.session.monitor import get_adapter

    adapter = get_adapter(AgentType.AGY)
    record = adapter.parse_record({"role": "assistant", "content": "答一句", "session_id": "s"})

    assert record is not None
    assert record.content_text == "答一句"


# ── 定时器 SYSTEM_MESSAGE 销账与会话续接回放边界 ──────────────────────
def test_定时器到期系统消息sender销账后本轮正常完结(app_dir):
    """回归（c767deb5）：Timer 到期时 agy 写入 ``<SYSTEM_MESSAGE> sender=.../task-160``，
    不含 ``Task id "..." finished with result:``；且前一条过渡 PLANNER_RESPONSE 可能粘连
    fused 系统消息。收到独立 SYSTEM_MESSAGE 后必须销账并作废过渡播报，待后续终答落盘即判 done=True。
    """
    records = [
        _user(0, "<USER_REQUEST>推进本体改造并等待验证</USER_REQUEST>"),
        _planner(1, tool_calls=[{"name": "wait_timer", "args": {"seconds": 45}}]),
        {
            "step_index": 160,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-11-08T07:57:18Z",
            "content": (
                "Created At: 2026-11-08T15:57:18+08:00\n"
                f"Tool is running as a background task with task id: {CONVERSATION_ID}/task-160\n"
                "Task Description: Timer: 45s, Prompt: Check if worker finished.\n"
            ),
        },
        _planner(
            161,
            content=(
                "已设定 45 秒后台定时唤醒。\n\n\nfused\n"
                "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                "<SYSTEM_MESSAGE>\n"
                f"[Message] timestamp=2026-11-08T07:58:03Z sender={CONVERSATION_ID}/task-160 "
                "priority=MESSAGE_PRIORITY_HIGH content=Check if worker finished.\n"
                "</SYSTEM_MESSAGE>"
            ),
        ),
        _system_message(
            162,
            f"[Message] timestamp=2026-11-08T07:58:03Z sender={CONVERSATION_ID}/task-160 "
            "priority=MESSAGE_PRIORITY_HIGH content=Check if worker finished.",
            source="SYSTEM",
        ),
    ]
    _write(app_dir, records)
    # 定时器刚到期、模型尚未给出新答复时，过渡播报已作废，done 仍为 False
    mid_turn = agy_store.latest_turn(CONVERSATION_ID)
    assert mid_turn is not None
    assert mid_turn.done is False

    # 模型在定时器唤醒后完成检查并给出终答，此时 pending_bg_tasks 已清空，done 必须为 True
    records.append(_planner(163, content="全部 84 项单元测试已通过，等待容器实测回调。"))
    _write(app_dir, records)
    final_turn = agy_store.latest_turn(CONVERSATION_ID)
    assert final_turn is not None
    assert final_turn.done is True
    assert final_turn.text == "全部 84 项单元测试已通过，等待容器实测回调。"


def test_跨进程续接回放边界清空遗留后台任务(app_dir):
    """会话异常中断后通过 ``--conversation`` 续接时，``CONVERSATION_HISTORY`` 之前的遗留后台任务不得永久阻塞本轮。"""
    records = [
        _user(0, "<USER_REQUEST>执行长任务</USER_REQUEST>"),
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {CONVERSATION_ID}/task-99\n",
        },
        {"step_index": 2, "source": "SYSTEM", "type": "CONVERSATION_HISTORY", "status": "DONE"},
        _planner(3, content="续接后已完成收尾。"),
    ]
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is True
    assert turn.text == "续接后已完成收尾。"


def test_长转录超过256KB窗口时自适应倍增扩读找回用户输入与收尾态(app_dir):
    """复现 75d51ed1 现场：最后一条 USER_INPUT 之后追加了超过 530KB 的工具产出与长回复，
    固定 256KB 与第一跳 512KB 窗口均覆盖不到该 USER_INPUT；latest_turn 必须倍增扩读找回锚点并判定收尾。
    """
    chunk_body = "x" * 16_384
    records = [
        _user(0, "<USER_REQUEST>旧轮次提问</USER_REQUEST>"),
        _planner(1, content="旧轮次回答"),
        _user(287, "<USER_REQUEST>这设计有点丑，全面升华一下</USER_REQUEST>"),
    ]
    for idx in range(36):
        step = 288 + idx * 2
        records.append(
            _planner(step, tool_calls=[{"name": "edit_file", "args": {"idx": idx}}])
        )
        records.append(_tool_step(step + 1, "GENERIC", chunk_body))
    records.append(_planner(763, content="WebUI 全套改版已交付完成。"))

    path = _write(app_dir, records)
    assert path.stat().st_size > 530 * 1024

    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.turn_id == "287"
    assert turn.done is True
    assert turn.text == "WebUI 全套改版已交付完成。"

    # 若长输出末尾仍在调用工具尚未收尾，扩读后同样必须准确返回 done=False
    records.append(_planner(764, tool_calls=[{"name": "run_command", "args": {}}]))
    _write(app_dir, records)
    running_turn = agy_store.latest_turn(CONVERSATION_ID)
    assert running_turn is not None
    assert running_turn.turn_id == "287"
    assert running_turn.done is False


def test_全文件超过256KB且确无用户输入时有界终止返回None(app_dir):
    """全文件超过 256KB 但确无任何 USER_INPUT 记录时，倍增扩读到整文件后必须有界终止并返回 None。"""
    chunk_body = "y" * 16_384
    records = [_tool_step(idx, "GENERIC", chunk_body) for idx in range(20)]
    path = _write(app_dir, records)
    assert path.stat().st_size > agy_store._TAIL_BYTES

    assert agy_store.latest_turn(CONVERSATION_ID) is None


# ── agy 1.5.18 后台长命令超时心跳提醒、终态门控与周期 Cron 剥离（W3-2a）──────
def _wrapped_system_message(step: int, *message_lines: str) -> dict:
    """构造 agy 1.5.18 真实落盘形态的 ``<SYSTEM_MESSAGE>`` 包裹系统消息。"""
    inner = "\n".join(message_lines)
    body = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
        "It is provided by the system as important information to pay attention to.\n\n"
        f"<SYSTEM_MESSAGE>\n{inner}\n</SYSTEM_MESSAGE>"
    )
    return _system_message(step, body, source="SYSTEM")


def _bg_task_running(step: int, task_suffix: str, description: str) -> dict:
    """构造 ``run_command`` / ``schedule`` 转入后台的 ``GENERIC / RUNNING`` 记录。"""
    return {
        "step_index": step,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "RUNNING",
        "created_at": "2026-11-28T01:00:00Z",
        "content": (
            "Created At: 2026-11-28T09:00:00+08:00\n"
            f"Tool is running as a background task with task id: {CONVERSATION_ID}/{task_suffix}\n"
            f"Task Description: {description}\n"
            "Task logs are available at /workspace/project/task.log"
        ),
    }


def test_后台系统通知分段语义分类契约():
    """显式验证 ``_classify_bg_system_segment`` 对五类系统消息语义的分流契约。"""
    hb = agy_store._classify_bg_system_segment(
        f"[Message] timestamp=2026-11-28T01:05:00Z sender={CONVERSATION_ID}/task-95 "
        "priority=MESSAGE_PRIORITY_HIGH content=Background command is still running after 300s: "
        "uv run worker --wait"
    )
    assert hb.kind == agy_store._BgSystemEventKind.RUNNING_HEARTBEAT
    assert hb.task_ids == (f"{CONVERSATION_ID}/task-95",)

    done = agy_store._classify_bg_system_segment(
        f"[Message] timestamp=2026-11-28T01:10:00Z sender={CONVERSATION_ID}/task-95 "
        f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{CONVERSATION_ID}/task-95" '
        "finished with result:\nCommand exited with code 0."
    )
    assert done.kind == agy_store._BgSystemEventKind.TERMINAL_RESULT
    assert done.task_ids == (f"{CONVERSATION_ID}/task-95",)

    timer = agy_store._classify_bg_system_segment(
        f"[Message] timestamp=2026-11-28T01:12:00Z sender={CONVERSATION_ID}/task-160 "
        "priority=MESSAGE_PRIORITY_HIGH content=Check if worker finished."
    )
    assert timer.kind == agy_store._BgSystemEventKind.TIMER_OR_TRIGGER
    assert timer.task_ids == (f"{CONVERSATION_ID}/task-160",)

    stopped = agy_store._classify_bg_system_segment(
        "[Message] timestamp=2026-11-28T01:15:00Z sender=system priority=MESSAGE_PRIORITY_LOW "
        "content=[Notice] All your subagents and background tasks have been stopped due to server restart."
    )
    assert stopped.kind == agy_store._BgSystemEventKind.STOPPED_ALL

    other = agy_store._classify_bg_system_segment(
        "[Message] timestamp=2026-11-28T01:16:00Z sender=system priority=MESSAGE_PRIORITY_LOW "
        "content=Workspace index refreshed."
    )
    assert other.kind == agy_store._BgSystemEventKind.OTHER


def test_长后台命令跨多次still_running心跳提醒不早判且真完成后作废过渡文本(app_dir):
    """AC-1 + AC-2（脱敏自 4d0fe8fa / 744046dc 真实结构）：
    长耗时后台命令跨 1 次及以上 ``Background command is still running after <N>s:`` 提醒、
    伴随模型调用 ``manage_task``（返回 ``Status: RUNNING``）并输出过渡播报时，必须保留在
    ``pending`` 集合且 ``latest_turn()`` 返回 ``done=False``；待 ``finished with result:``
    真正到达后正常销账并作废陈旧过渡播报，仅在真实终答落盘后返回 ``done=True``。
    """
    task_id = f"{CONVERSATION_ID}/task-95"
    records = [
        _user(0, "<USER_REQUEST>运行端到端核验脚本并汇总结论</USER_REQUEST>"),
        _planner(1, tool_calls=[{"name": "run_command", "args": {"command": "uv run verify"}}]),
        _bg_task_running(2, "task-95", "uv run verify --suite all"),
        _planner(3, content="验证任务已转入后台执行，完成后回传汇总结果。"),
    ]
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False

    # 第 1 次 300s 超时心跳提醒：不销账且清空首条过渡播报
    records.append(
        _wrapped_system_message(
            4,
            f"[Message] timestamp=2026-11-28T04:11:33Z sender={task_id} "
            "priority=MESSAGE_PRIORITY_HIGH content=Background command is still running after 300s: "
            "uv run verify --suite all",
        )
    )
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False
    assert turn.text == ""

    # 模型调用 manage_task 返回 Status: RUNNING 并输出第二条过渡播报：仍必须 done=False
    records.extend(
        [
            _planner(5, tool_calls=[{"name": "manage_task", "args": {"task_id": task_id}}]),
            _tool_step(
                6,
                "GENERIC",
                f"Task: {task_id}\nStatus: RUNNING\nLog: file:///workspace/project/task.log",
            ),
            _planner(7, content="后台验证仍在执行中，继续等待完成回执。"),
        ]
    )
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False

    # 第 2 次 600s 超时心跳提醒 + 第三条过渡播报：依旧不提前判完
    records.extend(
        [
            _wrapped_system_message(
                8,
                f"[Message] timestamp=2026-11-28T04:16:33Z sender={task_id} "
                "priority=MESSAGE_PRIORITY_HIGH content=Background command is still running after 600s: "
                "uv run verify --suite all",
            ),
            _planner(9, content="已运行超过 10 分钟，仍在收尾阶段，继续等待。"),
        ]
    )
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False

    # 真实终态回执到达：销账并作废 step 9 的陈旧过渡播报，done 仍为 False
    records.append(
        _wrapped_system_message(
            10,
            f"[Message] timestamp=2026-11-28T04:17:08Z sender={task_id} "
            f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{task_id}" finished with result:\n'
            "Command exited with code 0.\n\nCommand output:\n[OK] all checks passed.",
        )
    )
    _write(app_dir, records)
    mid_done = agy_store.latest_turn(CONVERSATION_ID)
    assert mid_done is not None
    assert mid_done.done is False
    assert mid_done.text == ""

    # 模型读取结果后输出真实终态答复：done=True 且文本为真终答，不含陈旧过渡文本
    records.append(_planner(11, content="全部端到端核验已通过（0 失败）。"))
    _write(app_dir, records)
    final_turn = agy_store.latest_turn(CONVERSATION_ID)
    assert final_turn is not None
    assert final_turn.done is True
    assert final_turn.text == "全部端到端核验已通过（0 失败）。"


def test_双并行后台任务先后触发心跳提醒并分步完成(app_dir):
    """AC-1 + AC-2（脱敏自 50b57bcc 双路并发真实结构）：
    两路后台任务先后触发 360s 心跳提醒后，两路均须保留在 pending 中；先完成一路仍返回
    ``done=False``，直到两路全部完成并产出真终答才返回 ``done=True``。
    """
    task_a = f"{CONVERSATION_ID}/task-15"
    task_b = f"{CONVERSATION_ID}/task-16"
    records = [
        _user(0, "<USER_REQUEST>并行执行两路只读审计</USER_REQUEST>"),
        _planner(
            1,
            tool_calls=[
                {"name": "run_command", "args": {"command": "audit-a"}},
                {"name": "run_command", "args": {"command": "audit-b"}},
            ],
        ),
        _bg_task_running(2, "task-15", "audit-a --wait"),
        _bg_task_running(3, "task-16", "audit-b --wait"),
        _planner(4, content="两路审计已启动，等待完成回收。"),
        _wrapped_system_message(
            5,
            f"[Message] timestamp=2026-11-28T01:08:13Z sender={task_a} "
            "priority=MESSAGE_PRIORITY_HIGH content=Background command is still running after 360s: audit-a --wait",
        ),
        _planner(6, tool_calls=[{"name": "manage_task", "args": {"task_id": task_a}}]),
        _tool_step(7, "GENERIC", f"Task: {task_a}\nStatus: RUNNING"),
        _wrapped_system_message(
            8,
            f"[Message] timestamp=2026-11-28T01:08:25Z sender={task_b} "
            "priority=MESSAGE_PRIORITY_HIGH content=Background command is still running after 360s: audit-b --wait",
        ),
        _planner(9, content="两路审计均仍在推进中，继续等待两者完成回收。"),
    ]
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False

    # 仅 task-15 完成，task-16 仍在运行：仍必须 done=False
    records.extend(
        [
            _wrapped_system_message(
                10,
                f"[Message] timestamp=2026-11-28T01:11:00Z sender={task_a} "
                f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{task_a}" finished with result:\n'
                "Command exited with code 0.",
            ),
            _planner(11, content="第一路审计已完成，等待第二路结束。"),
        ]
    )
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False

    # task-16 也完成：过渡播报作废，等待模型给出最终汇总
    records.append(
        _wrapped_system_message(
            12,
            f"[Message] timestamp=2026-11-28T01:14:00Z sender={task_b} "
            f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{task_b}" finished with result:\n'
            "Command exited with code 0.",
        )
    )
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False
    assert turn.text == ""

    records.append(_planner(13, content="两路审计已全部完成并汇总完毕。"))
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is True
    assert turn.text == "两路审计已全部完成并汇总完毕。"


def test_单条系统消息拼接多段Message时仅销账终态段保留心跳段(app_dir):
    """单条 ``SYSTEM_MESSAGE`` 同时携带 ``task-1`` 的心跳提醒与 ``task-2`` 的终态回执时，
    必须按 ``[Message]`` 逐段分流：仅销账 ``task-2``，保留 ``task-1`` 且作废旧过渡播报。
    """
    task_1 = f"{CONVERSATION_ID}/task-1"
    task_2 = f"{CONVERSATION_ID}/task-2"
    records = [
        _user(0, "<USER_REQUEST>同时启动两个后台步骤</USER_REQUEST>"),
        _bg_task_running(1, "task-1", "long-step-1"),
        _bg_task_running(2, "task-2", "short-step-2"),
        _planner(3, content="两个步骤均已转入后台。"),
        _wrapped_system_message(
            4,
            f"[Message] timestamp=2026-11-28T02:05:00Z sender={task_1} "
            "priority=MESSAGE_PRIORITY_HIGH content=Background command is still running after 300s: long-step-1",
            f"[Message] timestamp=2026-11-28T02:05:01Z sender={task_2} "
            f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{task_2}" finished with result:\n'
            "Command exited with code 0.",
        ),
        _planner(5, content="步骤 2 已完成，步骤 1 仍在执行。"),
    ]
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False

    records.extend(
        [
            _wrapped_system_message(
                6,
                f"[Message] timestamp=2026-11-28T02:09:00Z sender={task_1} "
                f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{task_1}" finished with result:\n'
                "Command exited with code 0.",
            ),
            _planner(7, content="两个步骤已全部执行完成。"),
        ]
    )
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is True
    assert turn.text == "两个步骤已全部执行完成。"


def test_心跳后非零退出码与手动取消均正常销账并收敛(app_dir):
    """AC-1 + AC-2（脱敏自 37f86535 与 e636ac5b）：
    触发过 ``still running`` 后，以非 0 退出码或 ``manage_task`` 手动取消终结时均应正常销账。
    """
    task_fail = f"{CONVERSATION_ID}/task-16"
    task_cancel = f"{CONVERSATION_ID}/task-56"
    records = [
        _user(0, "<USER_REQUEST>跑构建与压测</USER_REQUEST>"),
        _bg_task_running(1, "task-16", "build-release"),
        _bg_task_running(2, "task-56", "stress-bench"),
        _wrapped_system_message(
            3,
            f"[Message] timestamp=2026-11-28T08:20:00Z sender={task_fail} "
            "priority=MESSAGE_PRIORITY_HIGH content=Background command is still running after 300s: build-release",
        ),
        _planner(4, content="构建仍在运行中。"),
        _wrapped_system_message(
            5,
            f"[Message] timestamp=2026-11-28T08:24:25Z sender={task_fail} "
            f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{task_fail}" finished with result:\n'
            "Command exited with code 1.",
        ),
        _tool_step(
            6,
            "GENERIC",
            f'Created At: 2026-11-28T11:18:49+08:00\nTask "{task_cancel}" cancelled.',
        ),
    ]
    _write(app_dir, records)
    mid_turn = agy_store.latest_turn(CONVERSATION_ID)
    assert mid_turn is not None
    assert mid_turn.done is False
    assert mid_turn.text == ""

    records.append(_planner(7, content="构建退出码为 1，已取消压测并整理报错信息。"))
    _write(app_dir, records)
    final_turn = agy_store.latest_turn(CONVERSATION_ID)
    assert final_turn is not None
    assert final_turn.done is True
    assert final_turn.text == "构建退出码为 1，已取消压测并整理报错信息。"


def test_正文含关键字的边界文本不导致误销账或误判心跳(app_dir):
    """命令原文含 ``finished with result:`` 的心跳提醒不得误销账；
    真实终态回执的命令输出中含 ``still running`` 或他任务 ``cancelled.`` 也不得干扰状态机。
    """
    task_1 = f"{CONVERSATION_ID}/task-11"
    task_2 = f"{CONVERSATION_ID}/task-12"
    records = [
        _user(0, "<USER_REQUEST>运行含特殊关键字的回归测试</USER_REQUEST>"),
        _bg_task_running(1, "task-11", f'pytest -k \'Task id "{task_1}" finished with result:\''),
        _bg_task_running(2, "task-12", "long-check"),
        # 心跳里回显的命令文本本身包含 finished with result:，仍必须判为 RUNNING_HEARTBEAT
        _wrapped_system_message(
            3,
            f"[Message] timestamp=2026-11-28T03:05:00Z sender={task_1} "
            "priority=MESSAGE_PRIORITY_HIGH content=Background command is still running after 300s: "
            f'pytest -k \'Task id "{task_1}" finished with result:\'',
        ),
        _planner(4, content="测试命令仍在运行。"),
    ]
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False

    # task-11 真实完成，但其 stdout 里包含 "Background command is still running" 与 task-12 的 cancelled 文本：
    # 必须准确销账 task-11，同时不得误销账仍在运行的 task-12
    records.extend(
        [
            _wrapped_system_message(
                5,
                f"[Message] timestamp=2026-11-28T03:08:00Z sender={task_1} "
                f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{task_1}" finished with result:\n'
                "Command exited with code 0.\n\nCommand output:\n"
                "Background command is still running after 300s: mock log\n"
                f'Task "{task_2}" cancelled.',
            ),
            _planner(6, content="task-11 已完成，继续等待 task-12。"),
        ]
    )
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False

    records.extend(
        [
            _wrapped_system_message(
                7,
                f"[Message] timestamp=2026-11-28T03:10:00Z sender={task_2} "
                f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{task_2}" finished with result:\n'
                "Command exited with code 0.",
            ),
            _planner(8, content="两项边界回归已全部完成。"),
        ]
    )
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is True
    assert turn.text == "两项边界回归已全部完成。"


def test_周期Cron后台任务剥离不致首次触发前假忙且不影响一次性命令追踪(app_dir):
    """AC-4（脱敏自 e636ac5b L87 真实结构）：
    1. 周期型 Cron（``Task Description: Cron: ...``）注册后不进入阻塞等待集合，模型回复总结即 ``done=True``；
    2. 同会话同时存在周期 Cron 与一次性后台命令（含命令行参数本身带 ``Cron:`` 字样的普通命令）时，
       一次性后台命令仍保持真实忙态追踪，不受 Cron 触发消息干扰。
    """
    cron_id = f"{CONVERSATION_ID}/task-86"
    cmd_id = f"{CONVERSATION_ID}/task-95"

    # 场景 1：仅注册周期 Cron，模型总结后必须立即 done=True（消除 15–20 分钟假忙）
    cron_only_records = [
        _user(0, "<USER_REQUEST>帮我设置每 20 分钟一次的巡检定时任务</USER_REQUEST>"),
        _planner(1, tool_calls=[{"name": "schedule", "args": {"cron": "*/20 * * * *"}}]),
        _bg_task_running(2, "task-86", "Cron: */20 * * * *, Prompt: 【每20分钟巡检进度汇报】"),
        _planner(3, content="已创建每 20 分钟执行一次的巡检定时任务。"),
    ]
    _write(app_dir, cron_only_records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is True
    assert turn.text == "已创建每 20 分钟执行一次的巡检定时任务。"

    # 场景 2：同会话既有周期 Cron 又有一次性后台命令（且命令行本身含 "Cron:" 字样）
    mixed_records = [
        _user(10, "<USER_REQUEST>设置定时巡检并同步执行一次长耗时检查</USER_REQUEST>"),
        _bg_task_running(11, "task-86", "Cron: */20 * * * *, Prompt: 【每20分钟巡检进度汇报】"),
        _bg_task_running(12, "task-95", 'echo "Cron: check" && uv run long-audit'),
        _planner(13, content="定时巡检已注册，一次性审计仍在后台执行中。"),
    ]
    _write(app_dir, mixed_records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False

    # 期间周期 Cron 首次触发 SYSTEM_MESSAGE，不应干扰或误销账一次性命令 task-95
    mixed_records.extend(
        [
            _wrapped_system_message(
                14,
                f"[Message] timestamp=2026-11-28T03:34:03Z sender={cron_id} "
                "priority=MESSAGE_PRIORITY_HIGH content=【每20分钟巡检进度汇报】",
            ),
            _planner(15, content="收到定时巡检提醒，一次性审计仍在运行。"),
        ]
    )
    _write(app_dir, mixed_records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False

    # 一次性后台命令真正完成并产出终答后才 done=True
    mixed_records.extend(
        [
            _wrapped_system_message(
                16,
                f"[Message] timestamp=2026-11-28T03:38:00Z sender={cmd_id} "
                f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{cmd_id}" finished with result:\n'
                "Command exited with code 0.",
            ),
            _planner(17, content="一次性审计已完成，巡检定时任务保持生效。"),
        ]
    )
    _write(app_dir, mixed_records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is True
    assert turn.text == "一次性审计已完成，巡检定时任务保持生效。"


def test_孤儿轮询Timer随后台任务终结唤醒而作废且保留普通后台命令保护(
    app_dir,
) -> None:
    """回归测试：
    1) 模型在等待后台任务时挂出的轮询 ``Timer:`` 若在到期前被真实后台任务
       ``TERMINAL_RESULT`` 抢先唤醒，该孤儿 Timer 必须随唤醒作废，不得拖死终答；
    2) 多段交替挂出后台任务与轮询 Timer 时，先完成的任务清掉早先孤儿 Timer，但尚未完成的
       另一条普通一次性后台命令必须继续留在 ``pending_bg_tasks`` 中保护轮次（done=False），
       直到其自身也拿到 ``TERMINAL_RESULT`` 后再收尾才返回 done=True。
    """
    t15 = f"{CONVERSATION_ID}/task-15"
    t16 = f"{CONVERSATION_ID}/task-16"
    t26 = f"{CONVERSATION_ID}/task-26"
    t33 = f"{CONVERSATION_ID}/task-33"
    t41 = f"{CONVERSATION_ID}/task-41"

    records = [
        _user(10, "<USER_REQUEST>并行执行两项后台任务</USER_REQUEST>"),
        _bg_task_running(15, "task-15", "uv run worker-a"),
        _bg_task_running(16, "task-16", "uv run worker-b"),
        _bg_task_running(26, "task-26", "Timer: 3m, Prompt: 检查 task-15 与 task-16"),
        _planner(27, content="两个后台任务运行中，已设 3 分钟轮询定时器。"),
    ]
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False
    assert turn.pending_bg_tasks is True

    # task-16 提前于 task-26 Timer 完成并唤醒模型：task-26 应随唤醒作废，但 task-15 仍在跑！
    records.extend(
        [
            _wrapped_system_message(
                28,
                f"[Message] timestamp=2026-11-30T10:01:00Z sender={t16} "
                f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{t16}" finished with result:\n'
                "Command exited with code 0.",
            ),
            _planner(29, content="task-16 已完成，但 task-15 仍在运行。"),
        ]
    )
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False
    assert turn.pending_bg_tasks is True

    # 模型随后再设一个 task-33 Timer 并到期；再设 task-41 Timer，结果 task-15 抢在 task-41 到期前完成
    records.extend(
        [
            _bg_task_running(33, "task-33", "Timer: 3m, Prompt: 再查 task-15"),
            _wrapped_system_message(
                35,
                f"[Message] timestamp=2026-11-30T10:04:00Z sender={t33} "
                "priority=MESSAGE_PRIORITY_HIGH content=再查 task-15",
            ),
            _bg_task_running(41, "task-41", "Timer: 3m, Prompt: 最后轮询 task-15"),
            _planner(42, content="继续等待 task-15 收尾。"),
            _wrapped_system_message(
                43,
                f"[Message] timestamp=2026-11-30T10:05:00Z sender={t15} "
                f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{t15}" finished with result:\n'
                "Command exited with code 0.",
            ),
            _planner(59, content="task-15 与 task-16 全部完成，最终交付报告已生成。"),
        ]
    )
    _write(app_dir, records)
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is True
    assert turn.pending_bg_tasks is False
    assert turn.text == "task-15 与 task-16 全部完成，最终交付报告已生成。"
    # task-26 和 task-41 均未收到独立 SYSTEM_MESSAGE，不得拖死终态
    assert t26 and t41



