"""agy driver 与 agy_store 的单测。

重点守四件事：

1. **忙碌中不许判就绪**。agy 的输入框在忙碌时本来就是空的 ``>``，提问行也以 ``>``
   开头。只认"有一行是裸 ``>``"会在模型还在干活时判就绪，提示词被投进去，本轮
   要么串轮要么空等超时。三态的分界在状态栏那一句。
2. **就绪信号绝不命中启动命令的回显**。敲进 shell 的那行 ``agy
   --dangerously-skip-permissions`` 在 TUI 起来之前就在屏上；命中它等于在 TUI 还没
   起来时投喂，这是 codex driver 历史上最贵的一个 bug。
3. **写信任 NEVER 动用户的其余配置**。``settings.json`` 里还存着 ``colorScheme`` 与
   ``model``，只许增 ``trustedWorkspaces`` 的一个元素。
4. **完成判定认记录不认屏**。用户输入之后出现带 ``content`` 的 ``PLANNER_RESPONSE``
   才算答完；只有 ``tool_calls`` 的那一拍不算。

屏面样本原样抄自 2026-10-13 的取证抓屏（去掉了颜色转义），一个字都没改。
"""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from frago.agent_driver.drivers import agy as agy_driver
from frago.session import agy_store

# ── 屏面样本 ────────────────────────────────────────────────────────
READY_PANE = (
    " Verbosity is now medium by default, so tool calls and thoughts roll up into summaries.\n"
    "\n"
    ">\n"
    "\n"
    "? for shortcuts                                                                 Gemini 3.8 Flash · medium\n"
)

# 忙碌：提问行还在，输入框（第二处 ``>``）也是空的，状态栏换成了取消提示。
BUSY_PANE = (
    ">\n"
    "\n"
    ">\n"
    "\n"
    "⣻  Generating...\n"
    "\n"
    "esc to cancel                                                                  Gemini 3.8 Flash · medium\n"
)

# 新目录首启那道菜单。原样抄自 2026-10-13 实测抓屏。
TRUST_PANE = (
    "Accessing workspace:\n"
    "\n"
    "/tmp/agy-spike-fresh-a\n"
    "\n"
    "Do you trust the contents of this project?\n"
    "\n"
    "Antigravity CLI requires permission to read, edit, and execute files here.\n"
    "\n"
    "> Yes, I trust this folder\n"
    "  No, exit\n"
    "\n"
    "  ↑/↓ Navigate · enter Confirm\n"
    "                                                                 Gemini 3.8 Flash · medium\n"
)

# tmux 往 shell 里敲启动命令之后、TUI 起来之前那一屏。
SHELL_ECHO_PANE = (
    " ~/Repos/frago  main ····················· 20:11:07 ─╮\n"
    "❯ agy --dangerously-skip-permissions\n"
    "                                                      ─╯\n"
)


# ── 就绪 / 完成 / 阻断 ──────────────────────────────────────────────
def test_ready_matches_a_live_tui():
    assert agy_driver._READY.matches(READY_PANE) is True


def test_ready_never_matches_the_launch_command_echo():
    """回归：命中这一屏就等于在 TUI 起来之前投喂，本轮必定静默挂死。"""
    assert agy_driver._READY.matches(SHELL_ECHO_PANE) is False


def test_ready_never_matches_the_trust_menu():
    """信任菜单挡在就绪前面。把它当就绪会把提示词打进一道选择题。"""
    assert agy_driver._READY.matches(TRUST_PANE) is False


def test_ready_never_matches_while_generating():
    """回归：忙碌时输入框本来就空着，只看输入框会判成就绪。"""
    assert agy_driver._READY.matches(BUSY_PANE) is False


def test_done_signal_is_the_ready_screen():
    assert agy_driver._DONE.matches(READY_PANE) is True
    assert agy_driver._DONE.matches(BUSY_PANE) is False


def test_needs_input_matches_the_trust_menu():
    assert agy_driver._NEEDS_INPUT.matches(TRUST_PANE) is True


def test_needs_input_never_matches_a_normal_answer():
    """裸 login / sign in 会出现在正常答案正文里，判据只认带失败语义的组合。"""
    body = "You can sign in later if you want. The login flow lives in auth.py."
    assert agy_driver._NEEDS_INPUT.matches(body) is False


# ── 目录信任 ────────────────────────────────────────────────────────
@pytest.fixture()
def app_dir(tmp_path, monkeypatch):
    """把 agy 的应用数据目录指到临时目录，别碰用户真实配置。"""
    root = tmp_path / "antigravity-cli"
    root.mkdir()
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(root))
    return root


def _settings(app_dir):
    return json.loads((app_dir / "settings.json").read_text(encoding="utf-8"))


def test_trust_preserves_other_keys(app_dir):
    """只增 trustedWorkspaces，colorScheme 与 model 一个字节不动。"""
    (app_dir / "settings.json").write_text(
        json.dumps({"colorScheme": "dark", "model": "Gemini 3.8 Flash (Medium)"}),
        encoding="utf-8",
    )
    agy_driver._ensure_workspace_trusted("/tmp/some-project")

    data = _settings(app_dir)
    assert data["colorScheme"] == "dark"
    assert data["model"] == "Gemini 3.8 Flash (Medium)"
    assert data["trustedWorkspaces"] == agy_driver._workspace_trust_candidates("/tmp/some-project")


def test_trust_is_idempotent(app_dir):
    """已经信过就不再写：值没变就一个字节都不动，不与正在跑的 agy 抢盘。"""
    path = app_dir / "settings.json"
    path.write_text(
        json.dumps({"trustedWorkspaces": agy_driver._workspace_trust_candidates("/tmp/some-project")}),
        encoding="utf-8",
    )
    before = path.read_text(encoding="utf-8")

    agy_driver._ensure_workspace_trusted("/tmp/some-project")

    assert path.read_text(encoding="utf-8") == before


def test_trust_appends_without_dropping_existing_entries(app_dir):
    (app_dir / "settings.json").write_text(
        json.dumps({"trustedWorkspaces": ["/a", "/b"]}), encoding="utf-8"
    )
    agy_driver._ensure_workspace_trusted("/c")

    assert _settings(app_dir)["trustedWorkspaces"] == ["/a", "/b", "/c"]


def test_trust_gives_up_on_unparsable_settings(app_dir):
    """读不动就一个字节都不写——那份文件里有用户的主题与模型，宁可菜单照弹。"""
    path = app_dir / "settings.json"
    path.write_text("{ this is not json", encoding="utf-8")

    agy_driver._ensure_workspace_trusted("/tmp/some-project")

    assert path.read_text(encoding="utf-8") == "{ this is not json"


def test_trust_creates_the_file_when_absent(app_dir):
    agy_driver._ensure_workspace_trusted("/tmp/fresh")

    assert _settings(app_dir)["trustedWorkspaces"] == agy_driver._workspace_trust_candidates("/tmp/fresh")


def test_trust_records_both_realpath_and_logical_symlink_path(app_dir, tmp_path):
    """经软链传入 cwd 时，trustedWorkspaces 须同时记录真实路径与逻辑软链路径，且幂等补缺。"""
    real_ws = tmp_path / "real-workspace"
    real_ws.mkdir()
    link_ws = tmp_path / "symlink-workspace"
    link_ws.symlink_to(real_ws)

    expected_real = os.path.realpath(real_ws)
    expected_logical = os.path.normpath(os.path.abspath(str(link_ws)))

    # 场景 1：仅已有真实路径（旧版写入遗留）时，补齐逻辑软链路径且不重复写真实路径
    path = app_dir / "settings.json"
    path.write_text(json.dumps({"trustedWorkspaces": [expected_real]}), encoding="utf-8")
    agy_driver._ensure_workspace_trusted(str(link_ws))

    assert _settings(app_dir)["trustedWorkspaces"] == [expected_real, expected_logical]

    # 场景 2：幂等——再次经软链或真实路径调用不再重写文件
    before = path.read_text(encoding="utf-8")
    agy_driver._ensure_workspace_trusted(str(link_ws))
    agy_driver._ensure_workspace_trusted(str(real_ws))
    assert path.read_text(encoding="utf-8") == before


# ── 完成探针读记录 ──────────────────────────────────────────────────
CONVERSATION_ID = "481b5141-cdf9-4a3a-aeea-535dfa1c0df0"


def _write_transcript(app_dir, records, conversation_id=CONVERSATION_ID):
    path = agy_store.transcript_path(conversation_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    return path


def _summary_db(app_dir, rows):
    """造一份摘要库。只造代码真正读的那几列（见 ``agy_store.list_conversations``）。

    **按列名写，不按位置。** 真实那张表有二十来列（``status`` / ``agent_name`` /
    ``parent_conversation_id`` 等），按位置摆的话哪天上游插进一列，这里会**静默**错位——
    用例照样通过，读出来的却是别的东西。
    """
    conn = sqlite3.connect(app_dir / "conversation_summaries.db")
    conn.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id text PRIMARY KEY, title text, preview text, step_count integer,"
        " last_modified_time datetime, workspace_uris text, last_user_input_time datetime)"
    )
    conn.executemany(
        "INSERT INTO conversation_summaries"
        " (conversation_id, title, preview, step_count, last_modified_time, workspace_uris,"
        "  last_user_input_time)"
        " VALUES (?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()


def test_turn_is_not_done_while_the_model_only_wants_a_tool(app_dir):
    _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>hi</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "search_web"}]},
        ],
    )
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None and turn.done is False


def test_turn_is_done_once_the_model_answers(app_dir):
    _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>hi</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "search_web"}]},
            {"step_index": 2, "type": "SEARCH_WEB", "content": "tool output, not an answer"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "OK"},
        ],
    )
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None and turn.done is True
    assert turn.text == "OK"


def test_tool_output_is_never_taken_as_the_answer(app_dir):
    """工具步也带 content，但它不是给用户的话。最后一拍只在调工具时不许判答完。"""
    _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>hi</USER_REQUEST>"},
            {"step_index": 1, "type": "SEARCH_WEB", "content": "tool output"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "view_file"}]},
        ],
    )
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None and turn.done is False


def test_second_turn_ignores_the_first_turns_answer(app_dir):
    """多轮的要点：上一轮的收尾回复 MUST NOT 被当成这一轮已答完。"""
    _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>one</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "first answer"},
            {"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>two</USER_REQUEST>"},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "view_file"}]},
        ],
    )
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None and turn.done is False
    assert turn.turn_id == "2"


def test_missing_transcript_reads_as_unknown(app_dir):
    assert agy_store.latest_turn(CONVERSATION_ID) is None


def test_turn_is_not_done_while_background_task_is_running(app_dir):
    """回归（26c4680e）：run_command 超 5s 转后台后，agy 写的进度播报不带 tool_calls，
    但后台任务仍在 RUNNING，此时绝不可判本轮已完成。
    """
    _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>check disk</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]},
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "content": (
                    "Created At: 2026-10-18T11:19:12+08:00\n"
                    f"Tool is running as a background task with task id: {CONVERSATION_ID}/task-4\n"
                    "YOU MUST TAKE ONE OF THE FOLLOWING TWO ACTIONS..."
                ),
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "content": "正在统计本机磁盘占用，等待命令返回结果。",
            },
        ],
    )
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None and turn.done is False
    assert turn.turn_id == "0"


def test_turn_is_done_only_after_background_task_finishes_and_model_replies(app_dir):
    """后台任务回调到达后，旧的等待播报必须作废，等模型基于回调结果给出真正终答才算完。"""
    records = [
        {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>check disk</USER_REQUEST>"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command"}]},
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {CONVERSATION_ID}/task-4\n",
        },
        {"step_index": 3, "type": "PLANNER_RESPONSE", "content": "正在等待后台命令完成…"},
        {
            "step_index": 4,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "content": (
                "<SYSTEM_MESSAGE>\n"
                f'[Message] sender={CONVERSATION_ID}/task-4 content=Task id "{CONVERSATION_ID}/task-4" '
                "finished with result:\nThe command exited with code 0.\n</SYSTEM_MESSAGE>"
            ),
        },
    ]
    _write_transcript(app_dir, records)
    # 回调刚写入、模型还没回答时，不应把 step 3 的过渡播报当成终答
    mid_turn = agy_store.latest_turn(CONVERSATION_ID)
    assert mid_turn is not None and mid_turn.done is False

    # 模型拿到后台结果给出正式答复后，才算本轮完成
    records.append({"step_index": 5, "type": "PLANNER_RESPONSE", "content": "磁盘检查完毕，剩余 9.6G。"})
    _write_transcript(app_dir, records)
    done_turn = agy_store.latest_turn(CONVERSATION_ID)
    assert done_turn is not None and done_turn.done is True
    assert done_turn.text == "磁盘检查完毕，剩余 9.6G。"


def test_turn_is_not_done_when_planner_response_is_interrupted_by_stream_error(app_dir):
    """回归（36f51a51）：流式连接中途断开时，agy 先把半截 PLANNER_RESPONSE（无 tool_calls）
    落盘，紧接着写一条 ERROR_MESSAGE 并准备自动续写。若把半截残片判成 done=True，调用方
    会当场把还在自动续写的会话当已完成收尾。
    """
    records = [
        {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>检查未合并分支</USER_REQUEST>"},
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "content": "**我将先查阅配置并检索历史，随后检查所有分支的合并状态。** `gitlab_mr",
        },
        {
            "step_index": 2,
            "source": "SYSTEM",
            "type": "ERROR_MESSAGE",
            "status": "DONE",
            "error": "The stream was interrupted. Please continue the task you were working on.",
        },
    ]
    _write_transcript(app_dir, records)
    interrupted = agy_store.latest_turn(CONVERSATION_ID)
    assert interrupted is not None and interrupted.done is False

    # agy 自动续写启动新一拍（PreInvocation 注入 EPHEMERAL_MESSAGE）期间仍未完成
    records.append(
        {
            "step_index": 3,
            "source": "SYSTEM_SDK",
            "type": "EPHEMERAL_MESSAGE",
            "status": "DONE",
            "content": "[主控提醒] ...",
        }
    )
    _write_transcript(app_dir, records)
    resuming = agy_store.latest_turn(CONVERSATION_ID)
    assert resuming is not None and resuming.done is False

    # 自动续写最终给出完整收尾回复后，才算本轮完成
    records.append(
        {
            "step_index": 4,
            "type": "PLANNER_RESPONSE",
            "content": "所有远端分支均已合并。",
        }
    )
    _write_transcript(app_dir, records)
    completed = agy_store.latest_turn(CONVERSATION_ID)
    assert completed is not None and completed.done is True
    assert completed.text == "所有远端分支均已合并。"


# ── 会话编号认领 ────────────────────────────────────────────────────
def test_claim_falls_back_to_the_summaries_table(app_dir):
    """没有 last_conversations 线索时，按工作目录与时刻从摘要库里挑。"""
    other = "11111111-1111-1111-1111-111111111111"
    _write_transcript(app_dir, [{"step_index": 0, "type": "USER_INPUT"}], other)
    _summary_db(
        app_dir,
        [
            (
                other,
                "t",
                "",
                1,
                "2026-10-13 11:40:00.000000+00:00",
                json.dumps(["file:///tmp/proj"]),
                "",
            )
        ],
    )

    # 锚点在会话建立之前，故能认到。
    claimed = agy_store.claim_conversation("/tmp/proj", since_ms=0)
    assert claimed == other


def test_claim_ignores_conversations_started_before_the_anchor(app_dir):
    _summary_db(
        app_dir,
        [
            (
                CONVERSATION_ID,
                "t",
                "",
                1,
                "2026-10-13 11:40:00.000000+00:00",
                json.dumps(["file:///tmp/proj"]),
                "",
            )
        ],
    )
    # 锚点在它之后（2026-10-13 11:41 UTC = 1791...），这一场是别人起的，不许认。
    since_ms = 1_900_000_000_000
    assert agy_store.claim_conversation("/tmp/proj", since_ms=since_ms) is None


def test_claim_trusts_the_directory_hint_when_it_is_new_enough(app_dir):
    (app_dir / "cache").mkdir()
    (app_dir / "cache" / "last_conversations.json").write_text(
        json.dumps({"/tmp/proj": CONVERSATION_ID}), encoding="utf-8"
    )
    _summary_db(
        app_dir,
        [
            (
                CONVERSATION_ID,
                "t",
                "",
                1,
                "2026-10-13 11:40:00.000000+00:00",
                json.dumps(["file:///tmp/proj"]),
                "",
            )
        ],
    )

    assert agy_store.claim_conversation("/tmp/proj", since_ms=0) == CONVERSATION_ID


def test_claim_returns_none_when_agy_never_ran(app_dir):
    """agy 没跑过任何会话是完全正常的状态，认不到就是认不到，不许抛。"""
    assert agy_store.claim_conversation("/tmp/proj", since_ms=0) is None


# ── 认领的起算点 ────────────────────────────────────────────────────
class _FakeSession:
    """只够 driver 问出"这场会话什么时候起的"。"""

    def __init__(self, created):
        self.session_id = "e2e"
        self.cwd = "/tmp/proj"
        self._created = created

    def created_at(self):
        return self._created


def test_anchor_falls_back_to_the_tmux_session(monkeypatch):
    """**进程内记的锚点活不过第一条命令。**

    ``frago agent start`` 与之后的每一次 ``frago agent send`` 是各自独立的进程；agy 的
    会话编号要等第一轮提交之后才进摘要库，认领因此正好发生在启动进程早已退出的那一刻。
    只信进程内的话永远认不到——完成探针永远 None，静默退回读屏，回文本全空
    （2026-10-14 实机就是这么错的）。
    """
    monkeypatch.setattr(agy_driver, "_LAUNCH_ANCHORS", {})
    session = _FakeSession(created=1791941895.0)

    assert agy_driver._claim_anchor(session) == 1791941895000


def test_anchor_prefers_the_launch_moment_when_it_is_still_around(monkeypatch):
    """同一进程里（启动那一趟）那个时刻更早也更准，仍优先用它。"""
    monkeypatch.setattr(agy_driver, "_LAUNCH_ANCHORS", {"e2e": 1791941000000})
    monkeypatch.setattr(agy_driver, "_CLAIM_ANCHORS", {})
    session = _FakeSession(created=1791941895.0)

    assert agy_driver._claim_anchor(session) == 1791941000000


def test_anchor_is_unknown_when_nothing_can_say(monkeypatch):
    """三处都问不出来时不硬编一个——编一个会把同一目录里别人的会话认成自己的。"""
    monkeypatch.setattr(agy_driver, "_LAUNCH_ANCHORS", {})
    monkeypatch.setattr(agy_driver, "_CLAIM_ANCHORS", {})

    assert agy_driver._claim_anchor(_FakeSession(created=None)) is None


# ── 注册 ────────────────────────────────────────────────────────────
def test_driver_is_registered():
    from frago.agent_driver.driver import load_driver

    driver = load_driver("agy")
    assert driver.display_name == "Antigravity CLI"
    assert driver.accepts_session_id is False
    assert "gemini-4-neon-medium" in driver.known_models


# ── 上下文窗口三档（256K / 512K / 900K）与 Argon 白名单 ────────────
def test_supports_agy_context_window_strips_parenthesized_suffix():
    """agy 1.4.12 先剥离模型名末尾括号后缀再比对 Gemini 4 Argon 白名单。"""
    for allowed in (
        "Gemini 4 Argon",
        "Gemini 4 Argon (High)",
        "Gemini 4 Argon (Medium)",
        "Gemini 4 Argon (Max)",
        "gemini-4-argon-high",
    ):
        assert agy_driver.supports_agy_context_window(allowed) is True, allowed

    for disallowed in (
        "",
        None,
        "Gemini 3.8 Flash (Medium)",
        "gemini-3.8-flash-high",
        "claude-opus-5-5-high",
        "gpt-oss-120b-medium",
    ):
        assert agy_driver.supports_agy_context_window(disallowed) is False, disallowed


def test_normalize_agy_context_window_accepts_only_three_fixed_tiers():
    assert agy_driver.normalize_agy_context_window("256K") == "256K"
    assert agy_driver.normalize_agy_context_window("512k") == "512K"
    assert agy_driver.normalize_agy_context_window("900K") == "900K"
    assert agy_driver.normalize_agy_context_window(256_000) == "256K"
    assert agy_driver.normalize_agy_context_window(512_000) == "512K"
    assert agy_driver.normalize_agy_context_window(900_000) == "900K"
    for invalid in (None, "", "300K", "80%", "1M", 200_000, 500_000, 1_000_000, True):
        assert agy_driver.normalize_agy_context_window(invalid) is None, invalid


def test_apply_agy_context_window_updates_and_clears_settings_json(app_dir):
    settings = app_dir / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "model": "Gemini 4 Argon (High)",
                "vimMode": True,
                "trustedWorkspaces": ["/tmp/proj"],
            }
        ),
        encoding="utf-8",
    )

    assert agy_driver.apply_agy_context_window("512K") == "512K"
    saved = json.loads(settings.read_text(encoding="utf-8"))
    assert saved["contextWindow"] == "512K"
    assert saved["model"] == "Gemini 4 Argon (High)"
    assert saved["vimMode"] is True
    assert saved["trustedWorkspaces"] == ["/tmp/proj"]

    assert agy_driver.apply_agy_context_window("900K") == "900K"
    assert json.loads(settings.read_text(encoding="utf-8"))["contextWindow"] == "900K"

    assert agy_driver.apply_agy_context_window(None) is None
    cleared = json.loads(settings.read_text(encoding="utf-8"))
    assert "contextWindow" not in cleared
    assert cleared["model"] == "Gemini 4 Argon (High)"


def test_profile_apply_and_revert_manage_context_window(app_dir, monkeypatch):
    from frago.init import profile_target_backup
    from frago.init.profile_manager import APIProfile

    monkeypatch.setattr(
        profile_target_backup, "BACKUP_PATH", app_dir / "profile-target-backup.json"
    )
    settings = app_dir / "settings.json"
    settings.write_text(
        json.dumps({"model": "Gemini 4 Argon (High)", "colorScheme": "dark"}),
        encoding="utf-8",
    )

    profile = APIProfile(
        name="Argon 512K",
        endpoint_type="custom",
        url="https://example.com",
        default_model="Gemini 4 Argon (High)",
        agy_context_window="512K",
    )
    agy_driver._profile_apply(profile)
    applied = json.loads(settings.read_text(encoding="utf-8"))
    assert applied["contextWindow"] == "512K"
    assert applied["colorScheme"] == "dark"

    agy_driver._profile_revert()
    reverted = json.loads(settings.read_text(encoding="utf-8"))
    assert "contextWindow" not in reverted
    assert reverted["model"] == "Gemini 4 Argon (High)"
    assert reverted["colorScheme"] == "dark"


# Real terminal shape from #233: optional feedback menu occupies the input.
_AGY_SURVEY_PANE = (
    "⚠ There was a network issue connecting to the server, please try again.\n"
    "Error ID: 00000000-0000-0000-0000-000000000000-71\n\n"
    " How's the CLI experience so far? Help us improve:\n"
    " [1] Good  [2] Fine  [3] Bad  [0] Skip\n\n"
    " ? for shortcuts                                    Model · high\n"
)


@pytest.mark.parametrize(
    "error",
    [
        'API error (attempt 8): request failed: Post "https://api.example.invalid/v1": EOF',
        "API error (attempt 8): request failed: stream idle timeout (5m0s): context deadline exceeded",
    ],
)
def test_agy_native_transport_failure_on_survey_screen(app_dir, error):
    _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>run</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "SYSTEM",
                "type": "ERROR_MESSAGE",
                "status": "DONE",
                "error": error,
            },
        ],
    )
    assert agy_driver._is_fatal_system_error(error)
    assert agy_driver._extract_fatal_pane_banner(_AGY_SURVEY_PANE) == (
        "⚠ There was a network issue connecting to the server, please try again."
    )

    class _SurveySession:
        session_id = CONVERSATION_ID
        native_session_id = True
        cwd = "/tmp/proj"

        def capture_pane(self):
            return _AGY_SURVEY_PANE

    verdict = agy_driver._completion_probe(_SurveySession())
    assert verdict is not None and verdict.done and verdict.status == "error"
    assert verdict.text == error

    # A transient failure in the transcript is not the final failure while
    # the CLI is visibly retrying, even if the final footer looks ready.
    class _RetryingSession(_SurveySession):
        def capture_pane(self):
            return "Retrying in 2 seconds...\n" + _AGY_SURVEY_PANE

    retrying = agy_driver._completion_probe(_RetryingSession())
    assert retrying is not None and not retrying.done


@pytest.mark.parametrize("operation", ["submit", "clear-input"])
@pytest.mark.parametrize(
    "after_skip",
    [READY_PANE, _AGY_SURVEY_PANE, BUSY_PANE, TRUST_PANE, "◆ New conversation\n" + READY_PANE],
    ids=["idle", "still-survey", "busy", "trust-menu", "wrong-conversation"],
)
def test_dismisses_only_optional_survey_before_typing(monkeypatch, after_skip, operation):
    from frago.agent_driver.tmux_session import TmuxSendError

    actions = []
    size = 128

    class _SurveySession:
        session_id = "test-survey"
        native_session_id = True
        cwd = "/tmp/proj"
        tmux_name = "test-survey"
        _poll_interval_s = 0.0
        pane = _AGY_SURVEY_PANE

        def capture_pane(self):
            return self.pane

        def send_text(self, text):
            actions.append(("text", text))

        def send_keys(self, key):
            nonlocal size
            actions.append(("key", key))
            if key == "0":
                self.pane = after_skip
            if key == "Enter":
                size += 1

        def _sleep(self, _seconds):
            pass

    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
    monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: size)
    session = _SurveySession()
    if operation == "clear-input":
        assert agy_driver._clear_input(session) is (after_skip == READY_PANE)
        assert actions == [("key", "0")]
        return
    if after_skip == READY_PANE:
        agy_driver._submit(session, "continue")
        assert actions == [("key", "0"), ("text", "continue"), ("key", "Enter")]
    else:
        with pytest.raises(TmuxSendError):
            agy_driver._submit(session, "continue")
        assert actions == [("key", "0")]


def test_submit_does_not_skip_a_survey_quoted_by_the_model(monkeypatch):
    from frago.agent_driver.tmux_session import TmuxSendError

    class _QuotedSurveySession:
        session_id = "quoted-survey"
        native_session_id = True
        cwd = "/tmp/proj"
        tmux_name = "quoted-survey"
        _poll_interval_s = 0.0

        def capture_pane(self):
            return "● Here is a quoted screenshot:\n" + _AGY_SURVEY_PANE

        def send_keys(self, key):
            pytest.fail(f"Unexpected key into ambiguous UI: {key}")

        def send_text(self, text):
            pytest.fail("Unexpected prompt into ambiguous UI")

        def _sleep(self, _seconds):
            pass

    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
    monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: 128)
    with pytest.raises(TmuxSendError):
        agy_driver._submit(_QuotedSurveySession(), "continue")


def test_submit_first_turn_does_not_resend_enter_once_transcript_appears(monkeypatch):
    """回归：新会话首轮提交前 baseline 为 None；Enter #1 后一旦 transcript 出现且非空，
    应立即视为 landed=True，绝不能 break 后重发第二次 Enter。
    """
    keys_sent: list[str] = []
    texts_sent: list[str] = []

    class _SubmitSession:
        session_id = "webui-test"
        cwd = "/tmp/proj"
        native_session_id = False
        _poll_interval_s = 0.0

        def send_text(self, text: str) -> None:
            texts_sent.append(text)

        def send_keys(self, key: str) -> None:
            keys_sent.append(key)

        def _sleep(self, _seconds: float) -> None:
            pass

    sizes = iter([None, 128])
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
    monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: next(sizes, 128))

    agy_driver._submit(_SubmitSession(), "hello employee")

    assert texts_sent == ["hello employee"]
    assert keys_sent == ["Enter"]


def test_submit_spools_long_employee_and_skill_blocks_while_preserving_contracts(
    app_dir, monkeypatch
):
    """长 <frago-employee> 与 <must-use-skill> 语境块在投喂给 agy 前落盘为临时文件，
    TUI 输入框只敲单行读取指令（避免 15000 字逐行重绘卡死），且下游的员工/技能拆解
    契约（split_employee_block / split_skill_blocks）与用户提问原文完全保持不变。
    """
    from frago.session.session_index import _first_user_text_and_employee, split_employee_block
    from frago.skills.skill_prompt import split_skill_blocks

    texts_sent: list[str] = []

    class _SubmitSession:
        session_id = "webui-emp"
        cwd = "/tmp/proj"
        native_session_id = False
        _poll_interval_s = 0.0

        def send_text(self, text: str) -> None:
            texts_sent.append(text)

        def send_keys(self, key: str) -> None:
            pass

        def _sleep(self, _seconds: float) -> None:
            pass

    sizes = iter([None, 256])
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
    monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: next(sizes, 256))

    huge_employee_body = "\n".join([f"第 {i} 行岗位职责与数据底账说明：" + "股票投研" * 20 for i in range(180)])
    huge_skill_body = "\n".join([f"步骤 {i}：" + "执行规范" * 20 for i in range(40)])
    question = "查一下 腾讯的stock接口有没有日内成交明细数据？"
    raw_prompt = (
        f'<frago-employee id="stock" title="Stock 投研与策略专员" kernel="claude">\n'
        f"{huge_employee_body}\n"
        f"</frago-employee>\n\n"
        f'<must-use-skill name="stock-research" path="/tmp/SKILL.md">\n'
        f"{huge_skill_body}\n"
        f"</must-use-skill>\n\n"
        f"{question}"
    )

    agy_driver._submit(_SubmitSession(), raw_prompt)

    assert len(texts_sent) == 1
    sent = texts_sent[0]
    # 原本近两万字、220 多行的提示词被压到数百字以内（含 pytest 临时目录长路径），行数 <= 6
    assert len(sent) < 800
    assert len(sent) < len(raw_prompt) // 20
    assert sent.count("\n") <= 6
    assert '<frago-employee id="stock" title="Stock 投研与策略专员" kernel="claude">' in sent
    assert '<must-use-skill name="stock-research" path="/tmp/SKILL.md">' in sent

    # 下游索引与前端同款拆分规则依然准确识别 employee_id、skill 与用户问题
    emp_id, after_emp = split_employee_block(sent)
    assert emp_id == "stock"
    skills, clean_said = split_skill_blocks(after_emp)
    assert skills == ["stock-research"]
    assert clean_said == question

    first_user, detected_emp = _first_user_text_and_employee(sent)
    assert detected_emp == "stock"
    assert first_user == f"/stock-research {question}"

    # 落盘的载体文件包含完整原文
    spool_files = sorted((app_dir / "frago-prompts").glob("*.md"))
    assert len(spool_files) == 2
    contents = [f.read_text(encoding="utf-8") for f in spool_files]
    assert any(huge_employee_body in c for c in contents)
    assert any(huge_skill_body in c for c in contents)


def test_submit_spools_long_user_message_and_agy_records_restores_it(app_dir, monkeypatch):
    """用户自身发送超长多行文本时，投喂端包入 <frago-prompt-file>，翻译端从载体文件无损还原。"""
    from frago.session.adapters import agy_records

    texts_sent: list[str] = []

    class _SubmitSession:
        session_id = "webui-long"
        cwd = "/tmp/proj"
        native_session_id = False
        _poll_interval_s = 0.0

        def send_text(self, text: str) -> None:
            texts_sent.append(text)

        def send_keys(self, key: str) -> None:
            pass

        def _sleep(self, _seconds: float) -> None:
            pass

    sizes = iter([None, 256])
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
    monkeypatch.setattr(agy_driver, "_transcript_size", lambda _s: next(sizes, 256))

    long_user_text = "\n".join([f"日志行 {i}: " + "错误堆栈详情" * 15 for i in range(30)])
    agy_driver._submit(_SubmitSession(), long_user_text)

    sent = texts_sent[0]
    assert "<frago-prompt-file " in sent
    assert len(sent) < 600
    assert sent.count("\n") <= 2

    restored, extra = agy_records._split_user_input(
        f"<USER_REQUEST>\n{sent}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>"
    )
    assert restored == long_user_text
    assert extra == "<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>"


def test_claim_succeeds_from_live_transcript_before_summary_db_flushes(app_dir):
    """回归（82d53e1b）：agy 在首轮密集调工具时 conversation_summaries.db 可能滞后 90+ 秒才写入，
    但 brain/<cid>/.../transcript.jsonl 在 4 秒内即落盘第 0 步 USER_INPUT。认领必须直接从实时转录
    命中，不再苦等摘要库刷新导致前端 86.4 秒超时误报失败。
    """
    cid = "82d53e1b-fe99-4d8a-888c-42c4c1936473"
    handle = "webui-f622777a-4561-4fc5-a61e-f76986e12ae0"
    _write_transcript(
        app_dir,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-11-06T05:28:54Z",
                "content": (
                    "<USER_REQUEST>\n"
                    f"请先用读文件工具完整读取：/tmp/employee-{handle}-1793942930915-7.md\n"
                    "帮我排查输入框回车问题\n"
                    "</USER_REQUEST>"
                ),
            }
        ],
        cid,
    )
    # 此时 conversation_summaries.db 尚不存在（或尚未写入该行），锚点含同秒毫秒小数
    since_ms = 1_793_942_934_812
    assert (
        agy_store.claim_conversation(
            "/tmp/proj",
            since_ms=since_ms,
            prompt_tail="帮我排查输入框回车问题",
            handle=handle,
        )
        == cid
    )


def test_list_conversations_includes_bound_session_before_summary_db_flushes(app_dir):
    """一旦会话已完成认领（写入 agy-sessions.json）且实时转录在盘上，即使摘要库尚未写入该行，
    list_conversations 也必须返回该会话，确保左栏卡片与备份同步无需再等 90 秒。
    """
    cid = "82d53e1b-fe99-4d8a-888c-42c4c1936473"
    handle = "webui-f622777a-4561-4fc5-a61e-f76986e12ae0"
    _write_transcript(
        app_dir,
        [{"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>hi</USER_REQUEST>"}],
        cid,
    )
    agy_store.put_binding(handle, cid, "/tmp/proj")

    convs = agy_store.list_conversations()
    assert [c.conversation_id for c in convs] == [cid]
    assert convs[0].workspace == agy_store.normalize_directory("/tmp/proj")
    assert convs[0].last_modified > 0


def test_claim_once_finalizes_rename_when_hook_bound_first(app_dir, monkeypatch):
    """当 SessionStart 钩子已抢先把 handle -> cid 写入 agy-sessions.json 时，驱动侧首次调用
    _claim_once 仍须补齐 tmux 窗口重命名，不能因 get_binding 非空就直接跳过。
    """
    cid = "82d53e1b-fe99-4d8a-888c-42c4c1936473"
    handle = "webui-hook-first"
    agy_store.put_binding(handle, cid, "/tmp/proj")
    monkeypatch.setattr(agy_driver, "_LAUNCH_ANCHORS", {handle: 1_793_942_929_000})
    monkeypatch.setattr(agy_driver, "_CLAIM_ANCHORS", {})
    monkeypatch.setattr(agy_driver, "_FINALIZED_CLAIMS", {})

    renamed: list[str] = []

    class _HookBoundSession:
        session_id = handle
        cwd = "/tmp/proj"
        native_session_id = False
        origin = "human"
        tmux_name = f"frago-agent-{handle}"

        def rename_tmux(self, new_id: str) -> bool:
            renamed.append(new_id)
            return True

    sess = _HookBoundSession()
    assert agy_driver._claim_once(sess) == cid
    assert renamed == [cid]
    # 第二次调用已收尾，不再重复重命名
    assert agy_driver._claim_once(sess) is None
    assert renamed == [cid]


def test_submit_refuses_to_type_into_input_box_when_pane_is_busy(app_dir, monkeypatch):
    """回归（98dae23a + RCA 02-rca-report）：当 agy 终端窗格处于前台生成忙碌状态时，
    _submit 必须在调用 send_text 前立即抛出 TmuxSendError（不再静默 return None 导致 180s 空等假死），
    禁止把长文本或载体文件引用敲入输入框滞留。
    """
    from frago.agent_driver.tmux_session import TmuxSendError

    texts_sent: list[str] = []
    keys_sent: list[str] = []

    class _BusySubmitSession:
        session_id = "98dae23a-483c-45a1-b335-5464cb994225"
        cwd = "/tmp/proj"
        native_session_id = True
        tmux_name = "frago-agent-98dae23a"
        _poll_interval_s = 0.0

        def capture_pane(self) -> str:
            return BUSY_PANE

        def send_text(self, text: str) -> None:
            texts_sent.append(text)

        def send_keys(self, key: str) -> None:
            keys_sent.append(key)

        def _sleep(self, _seconds: float) -> None:
            pass

    assert agy_driver._pane_looks_busy(BUSY_PANE) is True
    assert agy_driver._pane_looks_busy(READY_PANE) is False

    with pytest.raises(TmuxSendError):
        agy_driver._submit(
            _BusySubmitSession(),
            '<frago-async-callback kind="worker" mode="new" job_id="disp-0c1150941a47">...</frago-async-callback>',
        )
    assert texts_sent == []
    assert keys_sent == []


def test_cron_status_with_idle_input_box_is_not_busy_and_submits(app_dir, monkeypatch):
    """回归（RCA 02-rca-report）：后台常驻 cron 导致底部状态栏带 `esc to cancel` 但同时存在
    空闲输入提示符 `>` 且无实时生成转轮时，is_terminal_busy 必须为 False、_READY 为 True，可正常提交。
    """
    cid = "65d3f6ba-2501-43b5-977c-16e116f0c415"
    path = _write_transcript(
        app_dir,
        [{"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>init</USER_REQUEST>"}],
        cid,
    )
    cron_idle_pane = (
        "● 已设好 5 分钟轮询。\n\n"
        ">\n\n"
        "esc to cancel · 1 cron active · ? for shortcuts\n"
    )
    assert agy_driver.is_terminal_busy(cron_idle_pane) is False
    assert agy_driver._READY.matches(cron_idle_pane) is True

    # 但若同时有实时生成转轮 + esc to cancel，即使有 > 也必须判忙并立即抛 TmuxSendError
    live_spinner_pane = (
        "⠋ Generating response...\n\n"
        ">\n\n"
        "esc to cancel\n"
    )
    assert agy_driver.is_terminal_busy(live_spinner_pane) is True
    assert agy_driver._READY.matches(live_spinner_pane) is False

    texts_sent: list[str] = []
    keys_sent: list[str] = []

    class _CronIdleSession:
        session_id = cid
        cwd = "/tmp/proj"
        native_session_id = True
        _poll_interval_s = 0.0

        def capture_pane(self) -> str:
            return cron_idle_pane

        def send_text(self, text: str) -> None:
            texts_sent.append(text)

        def send_keys(self, key: str) -> None:
            keys_sent.append(key)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "ok"}) + "\n")

        def _sleep(self, _seconds: float) -> None:
            pass

    agy_driver._submit(_CronIdleSession(), "【answer】A · 继续")
    assert len(texts_sent) == 1
    assert keys_sent == ["Enter"]


def test_send_when_idle_catches_tmux_send_error_and_returns_not_now(monkeypatch):
    """P0 修复：当底层 submit_when_idle / driver.submit 抛出 TmuxSendError 时，
    session_send.send_when_idle 必须立刻捕获并退回 not_now（0.3s 级失败回退，而非卡死或漏掉异常）。
    """
    from frago.agent_driver.tmux_session import TmuxSendError
    from frago.server.services import session_send, ui_session_runner

    sid = "98dae23a-483c-45a1-b335-5464cb994225"
    monkeypatch.setattr(
        session_send,
        "resolve_target",
        lambda _sid, **_k: session_send.SendTarget(
            session_id=sid,
            family="agy",
            agent_type="agy",
            cwd="/tmp/proj",
            is_new=False,
        ),
    )

    class _BusyFakeRunner:
        def submit_when_idle(self, _sid, _prompt, **_kwargs):
            raise TmuxSendError(sid, "agy busy", tmux_name="frago-agy-test", tail="⏳ Running")

    monkeypatch.setattr(ui_session_runner, "get_runner", lambda: _BusyFakeRunner())

    verdict = session_send.send_when_idle(sid, "hi", landed=lambda: False)
    assert verdict == "not_now"


def test_prose_generating_in_upper_pane_never_locks_out_idle_session(app_dir):
    """回归（12792dfe 实机故障）：上方历史区含 ``○ Thought ... before generating the final response.``
    或 Markdown 表格含 ``Generating``，而底部控制区已是 ``>`` + ``? for shortcuts`` 空闲态时，
    _READY / _DONE 必须判就绪，is_terminal_busy 必须为 False，_submit 必须正常送入输入框。
    """
    cid = "12792dfe-fb5d-40c2-a6e6-e9cff42ec792"
    path = _write_transcript(
        app_dir,
        [{"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>check</USER_REQUEST>"}],
        cid,
    )
    idle_pane_with_prose_generating = (
        "○ Thought for 11s · The user wants to check the status before generating the final response.\n"
        "| 环节 | 状态 |\n"
        "| --- | --- |\n"
        "| 2 | Generating report summary |\n"
        "\n"
        "● 结论：已排查完毕。\n"
        "\n"
        ">\n"
        "\n"
        "? for shortcuts                                                                 Gemini 4 Argon · high\n"
    )
    assert agy_driver.is_terminal_busy(idle_pane_with_prose_generating) is False
    assert agy_driver._READY.matches(idle_pane_with_prose_generating) is True
    assert agy_driver._DONE.matches(idle_pane_with_prose_generating) is True

    texts_sent: list[str] = []
    keys_sent: list[str] = []

    class _IdleProseSession:
        session_id = cid
        cwd = "/tmp/proj"
        native_session_id = True
        _poll_interval_s = 0.0

        def capture_pane(self) -> str:
            return idle_pane_with_prose_generating

        def send_text(self, text: str) -> None:
            texts_sent.append(text)

        def send_keys(self, key: str) -> None:
            keys_sent.append(key)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "ok"}) + "\n")

        def _sleep(self, _seconds: float) -> None:
            pass

    ret = agy_driver._submit(_IdleProseSession(), "交互卡选择：立即修复")
    assert ret is None
    assert len(texts_sent) == 1
    assert "交互卡选择：立即修复" in texts_sent[0]
    assert keys_sent == ["Enter"]


def test_completion_probe_surfaces_system_error_message_when_pane_is_idle(app_dir):
    """修复 2（问题 2 · P0）：当 USER_INPUT 之后末尾停在 source=='SYSTEM', type=='ERROR_MESSAGE'，
    且终端窗格已回到就绪空闲态（READY_PANE）时，_completion_probe 应立即返回 done=True, status='error'
    并携带错误文本；若终端仍在忙碌态（BUSY_PANE），则继续等待。
    """
    err_text = "API error (attempt 1): UNAUTHENTICATED (code 401)"
    _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>run</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file"}]},
            {
                "step_index": 2,
                "source": "SYSTEM",
                "type": "ERROR_MESSAGE",
                "status": "DONE",
                "error": err_text,
            },
        ],
    )
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False
    assert turn.error == err_text

    class _BusyErrSession:
        session_id = CONVERSATION_ID
        cwd = "/tmp/proj"
        native_session_id = True

        def capture_pane(self) -> str:
            return BUSY_PANE

    verdict_busy = agy_driver._completion_probe(_BusyErrSession())
    assert verdict_busy is not None
    assert verdict_busy.done is False

    class _IdleErrSession:
        session_id = CONVERSATION_ID
        cwd = "/tmp/proj"
        native_session_id = True

        def capture_pane(self) -> str:
            return READY_PANE

    verdict_idle = agy_driver._completion_probe(_IdleErrSession())
    assert verdict_idle is not None
    assert verdict_idle.done is True
    assert verdict_idle.status == "error"
    assert verdict_idle.text == err_text


def test_agy_hook_passes_employee_id_to_engine_even_if_worker_role_inherited(
    app_dir, monkeypatch
):
    """修复 4（问题 5 Python 侧 · P1）：当 agy 会话首轮包含 <frago-employee id='...'> 时，
    即使外层环境残留了 FRAGO_AGENT_ROLE=worker，agy_hook 也必须识别出 employee_id 并向
    frago-core --engine 子进程注入 FRAGO_EMPLOYEE_ID 与 FRAGO_AGENT_ROLE=employee。
    """
    from frago.cli import agy_hook

    monkeypatch.setenv("FRAGO_AGENT_ROLE", "worker")
    monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)

    t_path = _write_transcript(
        app_dir,
        [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "content": (
                    '<USER_REQUEST><frago-employee id="personal-assistant" title="个人助理">'
                    "职责说明</frago-employee>\n\n核查定时任务</USER_REQUEST>"
                ),
            }
        ],
    )
    payload = {
        "conversationId": CONVERSATION_ID,
        "transcriptPath": str(t_path),
        "workspacePaths": ["/tmp/proj"],
    }
    engine_in = agy_hook.translate_input(payload, "PreInvocation")
    assert engine_in.get("employee_id") == "personal-assistant"

    captured_sub_env: dict[str, str] = {}

    def fake_run(argv, **kwargs):
        captured_sub_env.update(kwargs.get("env") or {})

        class _Proc:
            returncode = 0
            stdout = "{}"

        return _Proc()

    monkeypatch.setattr("frago.init.hook_binary.get_hook_binary_path", lambda: "/bin/echo")
    monkeypatch.setattr("frago.init.hook_binary.get_engine_argv", lambda: ["--engine"])
    monkeypatch.setattr(agy_hook.subprocess, "run", fake_run)

    agy_hook._call_engine(engine_in)
    assert captured_sub_env.get("FRAGO_EMPLOYEE_ID") == "personal-assistant"
    assert captured_sub_env.get("FRAGO_AGENT_ROLE") == "employee"


def test_completion_probe_done_turn_separates_error_empty_and_needs_input(app_dir, monkeypatch):
    """验证 agy._completion_probe 在 turn.done=True 时对 turn.error、空答、needs_input 与正常答复的剥离。"""
    from frago.session.agy_store import AgyTurn

    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: CONVERSATION_ID)
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)

    class _Sess:
        session_id = CONVERSATION_ID
        cwd = "/tmp/proj"
        native_session_id = True

        def __init__(self, pane: str) -> None:
            self._pane = pane

        def capture_pane(self) -> str:
            return self._pane

    # 1. turn.done=True 但带 error -> status="error"
    monkeypatch.setattr(
        agy_store,
        "latest_turn",
        lambda _sid: AgyTurn(turn_id="0", done=True, text="", error="HTTP 500 internal error"),
    )
    v_err = agy_driver._completion_probe(_Sess(READY_PANE))
    assert v_err is not None and v_err.done is True and v_err.status == "error"

    # 2. turn.done=True 但文本为空：空闲窗格 -> error；授权/认证窗格 -> needs_input
    monkeypatch.setattr(
        agy_store,
        "latest_turn",
        lambda _sid: AgyTurn(turn_id="1", done=True, text="   ", error=None),
    )
    v_empty_err = agy_driver._completion_probe(_Sess(READY_PANE))
    assert v_empty_err is not None and v_empty_err.done is True and v_empty_err.status == "error"

    v_empty_auth = agy_driver._completion_probe(_Sess("Error: invalid api key\n" + READY_PANE))
    assert v_empty_auth is not None and v_empty_auth.done is True and v_empty_auth.status == "needs_input"

    # 3. turn.done=True 正常答复 -> status="ok"
    monkeypatch.setattr(
        agy_store,
        "latest_turn",
        lambda _sid: AgyTurn(turn_id="2", done=True, text="完成答复", error=None),
    )
    v_ok = agy_driver._completion_probe(_Sess(READY_PANE))
    assert v_ok is not None and v_ok.done is True and v_ok.status == "ok" and v_ok.text == "完成答复"


# ── UT-02 / UT-03 / UT-04：范围化 _NEEDS_INPUT 与启动/空闲空回探针 ────────
def test_ut02_needs_input_accepts_real_blocking_prompts():
    """UT-02：真实人工阻塞提示（信任菜单、密钥失效、未登录、401/403/429、配额耗尽）准确命中 needs_input。"""
    assert agy_driver._NEEDS_INPUT.matches(TRUST_PANE) is True
    for prompt_line in (
        "Error: invalid api key provided",
        "API error (attempt 1): UNAUTHENTICATED (code 401)",
        "401 Unauthorized: check credentials",
        "Please run /login to continue",
        "Quota exceeded for current plan",
        "not logged in — run login first",
    ):
        pane = f"{prompt_line}\n\n>\n\n? for shortcuts\n"
        assert agy_driver._NEEDS_INPUT.matches(pane) is True, prompt_line


def test_ut03_needs_input_blocks_upper_pane_prose_and_thought_false_positives():
    """UT-03：历史正文、折叠思考块、Markdown 表格、工具框线内出现 unauthorized/please sign in/quota exceeded
    等散文词，而底部控制区为就绪或忙碌态时，绝不误触发 _NEEDS_INPUT。
    """
    prose_above_ready = (
        "○ Thought for 9s · Earlier the server returned unauthorized so user may please sign in later.\n"
        "| Case | Message |\n"
        "| --- | --- |\n"
        "| 401 | quota exceeded when token expires |\n"
        "│ API returned unauthorized during dry-run test │\n"
        "\n"
        "● The tool returned unauthorized during the check; everything else is ready.\n"
        "\n"
        ">\n\n"
        "? for shortcuts                                                                 Gemini 4 Argon · high\n"
    )
    assert agy_driver._NEEDS_INPUT.matches(prose_above_ready) is False

    # 忙碌生成态即使尾部出现上述词也不触发 needs_input
    busy_with_prose = (
        "The tool returned unauthorized on step 1.\n"
        "⣻  Generating...\n"
        "esc to cancel                                                                  Gemini 4 Argon · high\n"
    )
    assert agy_driver._NEEDS_INPUT.matches(busy_with_prose) is False


def test_ut04_completion_probe_detects_startup_silent_exit_and_idle_unfinished_turn(
    app_dir, monkeypatch
):
    """UT-04：agy 启动期无声退出（未认领或已认领但无转录且 shell 已死）与未完结转录退回空闲态。"""
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)

    # 1) 尚未认领时前台已退回登录 shell -> 立即判定为启动空退 error（非阻塞弹窗）
    class _DeadBeforeClaim:
        session_id = "pre-handle-dead"
        cwd = "/tmp/proj"
        native_session_id = False

        def capture_pane(self) -> str:
            return SHELL_ECHO_PANE

        def has_live_agent(self):
            return False

    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: None)
    v_dead_pre = agy_driver._completion_probe(_DeadBeforeClaim())
    assert v_dead_pre is not None and v_dead_pre.done is True and v_dead_pre.status == "error"

    # 若退回前屏幕是信任菜单，仍准确归为 needs_input
    class _DeadOnTrust:
        session_id = "pre-handle-trust"
        cwd = "/tmp/proj"
        native_session_id = False

        def capture_pane(self) -> str:
            return TRUST_PANE

        def has_live_agent(self):
            return False

    v_trust_pre = agy_driver._completion_probe(_DeadOnTrust())
    assert v_trust_pre is not None and v_trust_pre.done is True and v_trust_pre.status == "needs_input"

    # 2) 已认领会话，但无转录文件且进程已退出 -> error
    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: CONVERSATION_ID)

    class _DeadAfterClaim:
        session_id = CONVERSATION_ID
        cwd = "/tmp/proj"
        native_session_id = True

        def capture_pane(self) -> str:
            return SHELL_ECHO_PANE

        def has_live_agent(self):
            return False

    v_dead_post = agy_driver._completion_probe(_DeadAfterClaim())
    assert v_dead_post is not None and v_dead_post.done is True and v_dead_post.status == "error"

    # 3) 转录停在 USER_INPUT/tool.result（done=False, pending_bg_tasks=False），底部已回到 READY_PANE ->
    #    连续空闲 3 拍（带 _poll_interval_s 的真实会话模型）后收口为 error，而非永久空等
    _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>do work</USER_REQUEST>"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file"}]},
        ],
    )

    # A claimed turn with an actual tool call is not a startup failure.
    v_interrupted = agy_driver._completion_probe(_DeadAfterClaim())
    assert v_interrupted is not None and v_interrupted.status == "error"
    assert v_interrupted.marker == "0:shell-exited"
    assert "中途退出" in v_interrupted.text
    assert "启动期/早期" not in v_interrupted.text

    class _IdleUnfinishedSession:
        session_id = CONVERSATION_ID
        cwd = "/tmp/proj"
        native_session_id = True
        _poll_interval_s = 0.0

        def __init__(self, pane: str) -> None:
            self.pane = pane

        def capture_pane(self) -> str:
            return self.pane

        def has_live_agent(self):
            return True

    idle_sess = _IdleUnfinishedSession(READY_PANE)
    v1 = agy_driver._completion_probe(idle_sess)
    v2 = agy_driver._completion_probe(idle_sess)
    v3 = agy_driver._completion_probe(idle_sess)
    assert v1 is not None and v1.done is False
    assert v2 is not None and v2.done is False
    assert v3 is not None and v3.done is True and v3.status == "error"
    assert v3.marker == "0:idle-empty-exit"

    # 4) 若 pending_bg_tasks=True（后台任务运行中），即使底部在 READY_PANE 也绝不误判失败
    _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>bg</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {CONVERSATION_ID}/task-9\n",
            },
        ],
    )
    bg_sess = _IdleUnfinishedSession(READY_PANE)
    for _ in range(4):
        vb = agy_driver._completion_probe(bg_sess)
        assert vb is not None and vb.done is False


def test_agy_submit_with_baseline_retries_with_backoff_clears_and_raises(app_dir, monkeypatch):
    """Phase 1 (3A)：agy 已有 transcript 基线且吞回车耗尽 2 次退避重试时，清框并显性抛出 TmuxSendError。"""
    from frago.agent_driver.tmux_session import TmuxSendError

    _write_transcript(
        app_dir,
        [{"step_index": 0, "type": "USER_INPUT", "content": "prev"}],
    )
    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: CONVERSATION_ID)
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: CONVERSATION_ID)

    keys_sent: list[str] = []
    sleeps: list[float] = []

    class _StuckAgySession:
        session_id = CONVERSATION_ID
        cwd = "/tmp/proj"
        native_session_id = True
        tmux_name = "frago-agy-stuck"
        _poll_interval_s = 0.0

        def capture_pane(self) -> str:
            return READY_PANE

        def send_text(self, _text: str) -> None:
            pass

        def send_keys(self, key: str) -> None:
            keys_sent.append(key)

        def _sleep(self, seconds: float) -> None:
            sleeps.append(seconds)

    with pytest.raises(TmuxSendError) as exc_info:
        agy_driver._submit(_StuckAgySession(), "next turn")

    assert keys_sent.count("Enter") == 1 + agy_driver._ENTER_RETRIES == 3
    assert "C-u" in keys_sent
    assert exc_info.value.attempts == 3
    assert [s for s in sleeps if s > 0] == [agy_driver._PASTE_SETTLE_S, 0.5, 1.0]


def test_pending_bg_tasks_does_not_mask_terminal_system_error_and_probe_finalizes_error(
    app_dir, monkeypatch
):
    """P0-1 复现（4dcc73ca）：后台任务未销账但末尾已落盘 SYSTEM ERROR_MESSAGE 时，
    latest_turn 不得吞掉 error，且完成探针在 READY_PANE 下立即以 error 收口。"""
    _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>run job</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {CONVERSATION_ID}/task-12\n",
            },
            {
                "step_index": 2,
                "source": "SYSTEM",
                "type": "ERROR_MESSAGE",
                "error": "upstream stream interrupted: unexpected EOF",
            },
        ],
    )
    turn = agy_store.latest_turn(CONVERSATION_ID)
    assert turn is not None
    assert turn.done is False
    assert turn.pending_bg_tasks is True
    assert turn.turn_outcome == "error"
    assert turn.error == "upstream stream interrupted: unexpected EOF"

    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: CONVERSATION_ID)
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: CONVERSATION_ID)

    class _IdleReadySession:
        session_id = CONVERSATION_ID
        cwd = "/tmp/proj"
        native_session_id = True
        _poll_interval_s = 0.0

        def capture_pane(self) -> str:
            return READY_PANE

        def has_live_agent(self) -> bool:
            return True

    verdict = agy_driver._completion_probe(_IdleReadySession())
    assert verdict is not None
    assert verdict.done is True
    assert verdict.status == "error"
    assert "unexpected EOF" in (verdict.text or "")


def test_pending_bg_tasks_long_idle_frozen_transcript_finalizes_with_reply_or_error(
    app_dir, monkeypatch
):
    """P0-1 复现（cc08669f + 无回复死锁，收归 AgySessionAdapter 双静默唯一真源）：
    1) 挂账 + 已有收尾回复（形态 B 纯过渡播报）+ 终端长期空闲且双静默超窗 -> 以 ok 收口并保留正文；
    2) 挂账 + 无回复 + transcript 有新写入时重置静默计时 -> 真正冻结超窗后以 error 收口。"""
    import os

    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: CONVERSATION_ID)
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: CONVERSATION_ID)
    monkeypatch.setenv("FRAGO_AGY_PENDING_BG_IDLE_TIMEOUT_S", "120")

    now_box = [1000.0]
    monkeypatch.setattr(agy_store.time, "time", lambda: now_box[0])

    class _IdleReadySession:
        session_id = CONVERSATION_ID
        cwd = "/tmp/proj"
        native_session_id = True
        _poll_interval_s = 0.0

        def capture_pane(self) -> str:
            return READY_PANE

        def has_live_agent(self) -> bool:
            return True

    # 1) 挂账但模型已输出完整交付报告（中间无其他工具 -> 形态 B）
    tpath = _write_transcript(
        app_dir,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>ship</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {CONVERSATION_ID}/task-25\n",
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "完整交付报告已完成，所有步骤已落地。",
            },
        ],
    )
    os.utime(tpath, (1000.0, 1000.0))
    sess_with_reply = _IdleReadySession()
    v0 = agy_driver._completion_probe(sess_with_reply)
    assert v0 is not None and v0.done is False

    now_box[0] = 1060.0  # 60s < 120s，形态 B 不提前收口
    v1 = agy_driver._completion_probe(sess_with_reply)
    assert v1 is not None and v1.done is False

    now_box[0] = 1125.0  # 125s >= 120s，强制安全收口且保留已生成正文
    v2 = agy_driver._completion_probe(sess_with_reply)
    assert v2 is not None
    assert v2.done is True
    assert v2.status == "ok"
    assert v2.marker == "0:pending-bg-idle-complete"
    assert "完整交付报告已完成" in (v2.text or "")

    # 2) 挂账且无任何收尾回复：期间 transcript 增长会重置静默计时；真正冻结超窗后以 error 收口
    base_records = [
        {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>wait</USER_REQUEST>"},
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {CONVERSATION_ID}/task-30\n",
        },
    ]
    tpath = _write_transcript(app_dir, base_records)
    os.utime(tpath, (2000.0, 2000.0))
    sess_no_reply = _IdleReadySession()
    now_box[0] = 2000.0
    assert agy_driver._completion_probe(sess_no_reply).done is False

    now_box[0] = 2100.0  # 100s 时 transcript 有新心跳落盘 -> mtime 推进，静默计时重置
    tpath = _write_transcript(
        app_dir,
        base_records
        + [
            {
                "step_index": 2,
                "source": "SYSTEM",
                "type": "SYSTEM_MESSAGE",
                "content": f'[Message] content=Task id "{CONVERSATION_ID}/task-30" is still running.',
            }
        ],
    )
    os.utime(tpath, (2100.0, 2100.0))
    assert agy_driver._completion_probe(sess_no_reply).done is False

    now_box[0] = 2150.0  # 距离 2100.0 仅 50s < 120s，不能收口
    assert agy_driver._completion_probe(sess_no_reply).done is False

    now_box[0] = 2225.0  # 距离 2100.0 已 125s >= 120s，收口为 error
    v_timeout = agy_driver._completion_probe(sess_no_reply)
    assert v_timeout is not None
    assert v_timeout.done is True
    assert v_timeout.status == "error"
    assert v_timeout.marker == "0:pending-bg-idle-timeout"


def test_async_dispatch_default_wall_timeout_safety_net(monkeypatch):
    """P0-1 异步派发兜底墙钟上限：未显式指定 timeout 时应用默认 6h 安全网，支持环境变量覆写。"""
    from frago.session.async_dispatch import (
        DEFAULT_ASYNC_DISPATCH_MAX_WALL_S,
        AsyncDispatchJob,
        _resolve_effective_dispatch_timeout,
    )

    def _make_job(timeout):
        return AsyncDispatchJob(
            job_id="disp-test",
            kind="employee",
            mode="invoke",
            caller_session_id="caller-1",
            caller_employee_id=None,
            caller_cwd="/tmp",
            target_session_id="target-1",
            target_name=None,
            employee_id="frago-developer",
            agent="agy",
            prompt="hi",
            task_summary="test",
            cwd="/tmp",
            timeout=timeout,
        )

    monkeypatch.delenv("FRAGO_ASYNC_DISPATCH_MAX_WALL_S", raising=False)
    assert _resolve_effective_dispatch_timeout(_make_job(None)) == DEFAULT_ASYNC_DISPATCH_MAX_WALL_S
    assert _resolve_effective_dispatch_timeout(_make_job(900)) == 900.0

    monkeypatch.setenv("FRAGO_ASYNC_DISPATCH_MAX_WALL_S", "3600")
    assert _resolve_effective_dispatch_timeout(_make_job(None)) == 3600.0

    monkeypatch.setenv("FRAGO_ASYNC_DISPATCH_MAX_WALL_S", "0")
    assert _resolve_effective_dispatch_timeout(_make_job(None)) == 0.0


def test_prepare_agy_prompt_spools_short_message_with_chinese_quotes_and_sanitizes_preview(
    app_dir,
):
    """回归（d292e410 实机）：短消息含中文双引号 “ / ” 或单引号 ‘ / ’ 时必须走文件载体且预览行无触发字符。"""
    from frago.session.adapters import agy_records

    repro_multiline = (
        "理解不正确。\n\n"
        "1，酷炫而低调的彩色背景\n"
        "2，所有的界面不是“窗口”的体感，而是整个背景就是每一个窗口的最外层容器。\n\n"
        "其他菜单也类似。"
    )
    prepared = agy_driver._prepare_agy_prompt(repro_multiline, session_id="webui-quote-repro")
    assert "<frago-prompt-file " in prepared
    assert agy_driver._AGY_MAC_OPTION_TRIGGER_RE.search(prepared) is None

    restored, _ = agy_records._split_user_input(f"<USER_REQUEST>\n{prepared}\n</USER_REQUEST>")
    assert restored == repro_multiline

    # 首行本身含中文双引号 / 单引号时，preview_suffix 同样不能残留 “ / ” / ‘ / ’
    single_line_quote = "请把“窗口”改成‘平铺’样式，≤ 3 列"
    prepared_single = agy_driver._prepare_agy_prompt(
        single_line_quote, session_id="webui-quote-first-line"
    )
    assert "<frago-prompt-file " in prepared_single
    assert agy_driver._AGY_MAC_OPTION_TRIGGER_RE.search(prepared_single) is None
    assert '"窗口"' in prepared_single
    restored_single, _ = agy_records._split_user_input(
        f"<USER_REQUEST>\n{prepared_single}\n</USER_REQUEST>"
    )
    assert restored_single == single_line_quote


def test_prepare_agy_prompt_keeps_plain_short_messages_and_decision_answers_inline(app_dir):
    """不含 macOS Option-as-Alt 触发字符的短消息与决策卡回传维持内联直投，不额外落文件。"""
    answer = "【answer】A · 修复并恢复会话 —— 注入官方关闭开关并重启生效（不提交推送）"
    assert agy_driver._prepare_agy_prompt(answer, session_id="webui-plain") == answer


def test_tmux_open_injects_agy_mac_option_as_alt_disable_by_default(app_dir):
    """agy 会话经 TmuxAgentSession.open() 启动时默认注入 AGY_CLI_MAC_OPTION_AS_ALT=0，允许显式覆写。"""
    from frago.agent_driver.driver import load_driver
    from frago.agent_driver.tmux_session import TmuxAgentSession

    calls: list[list[str]] = []

    def _fake_runner(argv: list[str]) -> str:
        calls.append(list(argv))
        if Path(argv[0]).name == "tmux" and argv[1:2] == ["capture-pane"]:
            return ">\n? for shortcuts\n"
        return ""

    drv = load_driver("agy")
    sess = TmuxAgentSession(
        "webui-mac-opt-default",
        drv,
        str(app_dir),
        runner=_fake_runner,
        sleep=lambda _s: None,
    )
    sess.open(ready_timeout_s=1.0)
    new_session_cmd = next(
        c for c in calls if Path(c[0]).name == "tmux" and c[1:2] == ["new-session"]
    )
    assert "AGY_CLI_MAC_OPTION_AS_ALT=0" in new_session_cmd

    calls.clear()
    sess_override = TmuxAgentSession(
        "webui-mac-opt-override",
        drv,
        str(app_dir),
        env={"AGY_CLI_MAC_OPTION_AS_ALT": "1"},
        runner=_fake_runner,
        sleep=lambda _s: None,
    )
    sess_override.open(ready_timeout_s=1.0)
    override_cmd = next(
        c for c in calls if Path(c[0]).name == "tmux" and c[1:2] == ["new-session"]
    )
    assert "AGY_CLI_MAC_OPTION_AS_ALT=1" in override_cmd
    assert "AGY_CLI_MAC_OPTION_AS_ALT=0" not in override_cmd










