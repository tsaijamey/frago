"""Tests for the session observer — what fills the side panel.

Nothing here touches a real frago-core, a real session or the real settings: the
observer takes its reader, its asker and its binding check as arguments.
"""

import json
import os
import stat
import threading

import pytest

from frago.server.services import session_observer as so
from frago.session.session_index import FRAGO_WAKE_MARKERS
from frago.session.unified_record import UnifiedRecord

SID = "11111111-2222-3333-4444-555555555555"


def rec(seq, kind, **payload):
    return UnifiedRecord(
        id=f"r{seq}", session_id=SID, group_id=None, seq=seq, ts=seq, kind=kind, payload=payload
    )


def raw(seq, kind, **payload):
    """监听线上那批的样子：统一的记录还没造出来，传过来的是字典。"""
    return {"id": f"r{seq}", "session_id": SID, "seq": seq, "ts": seq, "kind": kind, "payload": payload}


def human(seq, text):
    return rec(seq, "user.say", text=text, is_tool_result=False)


class FakeSession:
    """Serves records the way record_reader.read_records does."""

    def __init__(self, records):
        self.records = list(records)

    def __call__(self, session_id, after=0, limit=200, tail=False):
        if tail:
            return self.records[-limit:]
        return [r for r in self.records if r.seq >= after][:limit]


def NOW(text):
    return {"kind": "now", "text": text}


def OUT(text):
    return {"kind": "output", "text": text}


def reply(**fields):
    """模型回答的正文。``now=`` / ``output=`` 是末条两种状态的简写。"""
    body = {"tail": None, "decision": "", "happened_add": [], "anchor_seq": None}
    if "now" in fields:
        body["tail"] = NOW(fields.pop("now"))
    if "output" in fields:
        body["tail"] = OUT(fields.pop("output"))
    body.update(fields)
    return json.dumps(body, ensure_ascii=False)


def answer(**fields):
    return {"ok": True, "text": reply(**fields), "model": "deepseek-v4-flash"}


def observer(tmp_path, session, ask, bound=True):
    return so.SessionObserver(
        ask=ask,
        read_records=session,
        bound=lambda: bound,
        base_dir=lambda sid, family: tmp_path / family / sid,
        detect_family=lambda sid: "claude-code",
        max_workers=2,
    )


def slots_of(tmp_path):
    return json.loads((tmp_path / "claude-code" / SID / so.SLOTS_FILENAME).read_text())


def runs_of(tmp_path):
    path = tmp_path / "claude-code" / SID / so.RUNS_FILENAME
    return [json.loads(line) for line in path.read_text().splitlines()]


class TestWhatCountsAsSomethingThePersonSaid:
    def test_typed_words_count(self):
        assert so.human_text(human(0, "把会话记录归一")) == "把会话记录归一"

    def test_tool_results_do_not(self):
        assert so.human_text(rec(0, "user.say", text="ok", is_tool_result=True)) is None

    def test_frago_waking_the_pa_does_not(self):
        wake = human(0, FRAGO_WAKE_MARKERS[0] + " 醒醒")
        assert so.human_text(wake) is None

    def test_the_same_rule_reads_the_dicts_the_watcher_hands_over(self):
        """监听线上那批还没变成记录，判据必须跟记录那一侧是同一条。"""
        assert so.spoken_text({"text": "把会话记录归一"}) == "把会话记录归一"
        assert so.spoken_text({"text": "ok", "is_tool_result": True}) is None
        assert so.spoken_text({"text": FRAGO_WAKE_MARKERS[0] + " 醒醒"}) is None
        assert so.spoken_text(None) is None
        assert so.human_text(rec(0, "agent.say", text="在")) is None, "kind is judged outside"

    def test_strips_frago_employee_context_block(self):
        prompt = (
            '<frago-employee id="stock" title="Stock 投研与策略专员" kernel="claude">\n'
            "【员工身份与工作范畴】\n岗位：Stock 投研与策略专员\n"
            "</frago-employee>\n\n"
            "评估 159518 明天可能的走势"
        )
        assert so.spoken_text({"text": prompt}) == "评估 159518 明天可能的走势"
        state = so.public_state({"anchor": {"seq": 1, "text": prompt}}, bound=True)
        assert state["anchor"] == "评估 159518 明天可能的走势"


class TestWhenTheObserverIsWoken:
    """人刚发话就该叫一次，不等 agent 把话交还——两格说的都是眼下。"""

    def test_a_person_speaking_wakes_it(self):
        assert so.person_spoke([raw(1, "user.say", text="把这件事改了", is_tool_result=False)])

    def test_a_tool_result_written_as_a_user_line_does_not(self):
        assert not so.person_spoke([raw(1, "user.say", text="ok", is_tool_result=True)])

    def test_nothing_but_the_agents_own_words_does_not(self):
        assert not so.person_spoke([raw(1, "agent.say", text="改好了"), raw(2, "tool.call", tool_name="Read")])

    def test_an_empty_batch_does_not(self):
        assert not so.person_spoke([])


class TestHeartbeat:
    def test_a_wake_word_and_an_empty_reply_is_skipped(self):
        batch = [human(0, FRAGO_WAKE_MARKERS[0]), rec(1, "agent.say", text="No response requested.")]
        assert so.is_heartbeat_batch(batch)

    def test_a_wake_word_followed_by_real_work_is_not(self):
        batch = [
            human(0, FRAGO_WAKE_MARKERS[0]),
            rec(1, "tool.call", tool_name="Bash", args={"command": "ls"}),
            rec(2, "agent.say", text="看了"),
        ]
        assert not so.is_heartbeat_batch(batch)


class TestWhatTheModelIsShown:
    def test_thinking_and_tool_output_are_left_out(self):
        assert so.record_line(rec(0, "agent.think", text="")) is None
        assert so.record_line(rec(1, "tool.result", body="x" * 9000)) is None

    def test_a_tool_call_is_named_with_its_target(self):
        line = so.record_line(rec(0, "tool.call", tool_name="Read", args={"file_path": "/a/b.py"}))
        assert line == "[工具] Read /a/b.py"

    def test_only_finished_or_running_todos_are_shown(self):
        line = so.record_line(
            rec(
                0,
                "todo.snapshot",
                items=[
                    {"content": "改 llm.rs", "status": "completed"},
                    {"content": "写测试", "status": "in_progress"},
                    {"content": "部署", "status": "pending"},
                ],
            )
        )
        assert "改 llm.rs" in line and "写测试" in line
        assert "部署" not in line, "a step that has not happened must not reach the model"

    def test_the_passive_todo_resend_is_skipped(self):
        assert so.record_line(rec(0, "todo.snapshot", items=[], source="engine-reminder")) is None


class TestTheRules:
    def test_percentages_counts_and_estimates_are_refused(self):
        for bad in ("测试过了 80%", "5 个里做完 3/5", "预计十分钟"):
            for tail in (NOW(bad), OUT(bad)):
                ans = so.parse_answer(reply(tail=tail))
                assert so.violation(ans), bad

    def test_future_steps_are_refused_outside_the_decision_slot(self):
        assert so.violation(so.parse_answer(reply(now="下一步改前端")))
        ok = so.parse_answer(reply(decision="下一步先改前端还是先部署？"))
        assert so.violation(ok) is None

    def test_dates_and_paths_are_not_counts(self):
        ans = so.parse_answer(reply(output="2026/09/11 写好了 src/v1/messages.rs"))
        assert so.violation(ans) is None

    def test_code_fences_around_the_answer_are_tolerated(self):
        ans = so.parse_answer('```json\n{"tail": {"kind": "now", "text": "在跑测试"}}\n```')
        assert ans["tail"] == NOW("在跑测试")

    def test_the_empty_marks_it_was_shown_are_not_taken_as_content(self):
        """The prompt writes （还没有） for an empty slot; a model copying it back is not saying anything."""
        ans = so.parse_answer(reply(tail=OUT(" （还没有） "), happened_add=["（还没有）", "真的一件事"]))
        assert ans["tail"] is None
        assert ans["happened_add"] == ["真的一件事"]

    def test_a_tail_of_an_unknown_kind_is_no_tail(self):
        assert so.parse_answer(reply(tail={"kind": "plan", "text": "改前端"}))["tail"] is None
        assert so.parse_answer(reply(tail="在改前端"))["tail"] is None

    def test_no_json_is_a_format_error(self):
        with pytest.raises(ValueError):
            so.parse_answer("我觉得挺好")


class TestMerging:
    def test_each_slot_follows_its_own_rule(self):
        slots = so.empty_slots(SID, "claude-code")
        slots.update(tail=NOW("在读代码"), decision="要不要部署", happened=["a"])
        changed = so.apply_answer(
            slots, so.parse_answer(reply(now="在改前端", happened_add=["a", "b"])), {7: "部署吧"}
        )
        assert changed
        assert slots["tail"] == NOW("在改前端")
        assert slots["decision"] == "", "an answered question clears the slot"
        assert slots["happened"] == ["a", "b"], "only appended, never repeated; a replaced 此刻 is not kept"

    def test_no_tail_in_the_answer_keeps_the_last_one(self):
        slots = so.empty_slots(SID, "claude-code")
        slots["tail"] = OUT("写好了 a.py")
        so.apply_answer(slots, so.parse_answer(reply(happened_add=["读了 b.py"])), {})
        assert slots["tail"] == OUT("写好了 a.py")


class TestTheTail:
    """「已经发生的事」的最后一条是眼下的状态：此刻或产出，同一时刻只有一个。

    截图里那场会话（2026-09-18）的毛病：「此刻在做什么」「最近一次产出」各占一格，跟
    「已经发生的事」最后一两条说的是同一件事，一屏里同一句话出现三遍。
    """

    def test_an_output_replaces_the_now_and_the_now_is_not_kept(self):
        slots = so.empty_slots(SID, "claude-code")
        so.apply_answer(slots, so.parse_answer(reply(now="人提出改配方，agent 还没回话")), {}, 1000)
        so.apply_answer(slots, so.parse_answer(reply(output="配方改好，测试 15 个通过")), {}, 2000)
        assert slots["tail"] == OUT("配方改好，测试 15 个通过")
        assert slots["tail_at"] == 2000
        assert slots["happened"] == [], "此刻说的是过程，被顶掉就不留"

    def test_new_work_after_an_output_retires_it_into_history_with_its_own_time(self):
        slots = so.empty_slots(SID, "claude-code")
        slots.update(happened=["更早的事"], happened_at=[500])
        so.apply_answer(slots, so.parse_answer(reply(output="配方改好")), {}, 2000)
        so.apply_answer(
            slots,
            so.parse_answer(reply(now="人同意 A 方案，agent 还没回话", happened_add=["人同意 A 方案"])),
            {9: "同意"},
            3000,
        )
        assert slots["tail"] == NOW("人同意 A 方案，agent 还没回话")
        assert slots["happened"] == ["更早的事", "配方改好", "人同意 A 方案"], "退下来的产出排在这一段的事前面"
        assert slots["happened_at"] == [500, 2000, 3000], "产出带着它当初落地的时刻"

    def test_one_output_after_another_keeps_both(self):
        slots = so.empty_slots(SID, "claude-code")
        so.apply_answer(slots, so.parse_answer(reply(output="提交了 a")), {}, 1000)
        so.apply_answer(slots, so.parse_answer(reply(output="提交了 b")), {}, 2000)
        assert slots["tail"] == OUT("提交了 b")
        assert slots["happened"] == ["提交了 a"]

    def test_the_same_tail_again_changes_nothing(self):
        slots = so.empty_slots(SID, "claude-code")
        so.apply_answer(slots, so.parse_answer(reply(output="提交了 a")), {}, 1000)
        assert not so.apply_answer(slots, so.parse_answer(reply(output="提交了 a")), {}, 2000)
        assert slots["tail_at"] == 1000
        assert slots["happened"] == []

    def test_history_does_not_repeat_what_the_tail_says(self):
        slots = so.empty_slots(SID, "claude-code")
        so.apply_answer(
            slots, so.parse_answer(reply(output="配方改好", happened_add=["读了配方", "配方改好"])), {}
        )
        assert slots["happened"] == ["读了配方"]

    def test_the_prompt_shows_the_tail_with_its_kind(self):
        slots = so.empty_slots(SID, "claude-code")
        slots["tail"] = OUT("配方改好")
        prompt = so.build_prompt(slots, [rec(1, "agent.say", text="在")], 0, {})
        assert "末条（眼下的状态）：[产出] 配方改好" in prompt
        assert "此刻在做什么" not in prompt and "最近一次产出" not in prompt

    def test_a_working_run_tells_the_model_the_agent_has_not_stopped(self):
        slots = so.empty_slots(SID, "claude-code")
        fed = [rec(1, "tool.call", tool_name="Bash", args={"command": "ls"})]
        assert "干活途中" in so.build_prompt(slots, fed, 0, {}, so.WORKING)
        assert "干活途中" not in so.build_prompt(slots, fed, 0, {}, "turn")

    def test_the_page_gets_the_tail_not_the_two_old_slots(self):
        slots = so.empty_slots(SID, "claude-code")
        slots.update(tail=OUT("配方改好"), tail_at=2000)
        view = so.public_state(slots, bound=True)
        assert view["tail"] == OUT("配方改好") and view["tail_at"] == 2000
        assert "now" not in view and "output" not in view


class TestAVersionOneSlotsFile:
    """1 版槽位文件就地转过来，不从头重算：已经发生的事和游标都留着。"""

    def write(self, tmp_path, **fields):
        directory = tmp_path / "claude-code" / SID
        directory.mkdir(parents=True)
        old = {
            "version": 1,
            "session_id": SID,
            "family": "claude-code",
            "cursor": 42,
            "cursor_id": "r41",
            "anchor": {"seq": 0, "text": "原目标"},
            "now": "",
            "decision": "",
            "output": "",
            "happened": ["a", "b"],
            "happened_at": [1, 2],
            "now_at": None,
            "output_at": None,
        }
        old.update(fields)
        (directory / so.SLOTS_FILENAME).write_text(json.dumps(old, ensure_ascii=False))
        return so.load_slots(directory, SID, "claude-code")

    def test_the_later_of_the_two_becomes_the_tail(self, tmp_path):
        slots = self.write(tmp_path, now="在跑测试", now_at=900, output="写好了 a.py", output_at=500)
        assert slots["version"] == 2
        assert slots["tail"] == NOW("在跑测试") and slots["tail_at"] == 900
        assert slots["happened"] == ["a", "b"] and slots["cursor"] == 42
        assert "now" not in slots and "output" not in slots

    def test_an_output_newer_than_the_now_wins(self, tmp_path):
        slots = self.write(tmp_path, now="在跑测试", now_at=500, output="写好了 a.py", output_at=900)
        assert slots["tail"] == OUT("写好了 a.py")

    def test_without_times_an_output_wins(self, tmp_path):
        slots = self.write(tmp_path, now="在跑测试", output="写好了 a.py")
        assert slots["tail"] == OUT("写好了 a.py")

    def test_both_empty_is_no_tail(self, tmp_path):
        assert self.write(tmp_path)["tail"] is None


class TestMergingTheRest:

    def test_a_pending_question_survives_a_stretch_where_nobody_answered_it(self):
        """「需要你决策」是常驻状态，不是「这一段里新出现的待决」。

        模型每次只看得见新增的那一段，而问题是上一段提的，这一段里不会再出现一遍。人没
        开口就把空回答当成「已经答了」，等于 agent 一问完、下一批记录一到就把问题擦掉。
        实测正是这么丢的：agent 摆出三条改法让人挑，两秒后一条轮次边界落盘，这一格就空了。
        """
        slots = so.empty_slots(SID, "claude-code")
        slots["decision"] = "三条改法要人挑一条"

        so.apply_answer(slots, so.parse_answer(reply(now="还在跑测试")), {})
        assert slots["decision"] == "三条改法要人挑一条", "人没开口，问题就还挂着"

        so.apply_answer(slots, so.parse_answer(reply(now="在改前端")), {9: "选 C"})
        assert slots["decision"] == "", "人开了口又没有新的待决，这一格才算清掉"

    def test_each_slot_carries_the_moment_it_last_changed(self):
        """右栏按时间线读，每一格要分得出是刚刚变的还是半小时前就停在那儿了。

        记的是「上次**变样**」不是「上次被写过」：旁路每轮都跑，值没变也照写一遍，跟着
        写时刻的话，一格几小时没动的内容会一直显示成「刚刚」。
        """
        slots = so.empty_slots(SID, "claude-code")
        so.apply_answer(slots, so.parse_answer(reply(now="在改前端", happened_add=["读了 a.py"])), {}, 1000)
        assert slots["tail_at"] == 1000
        assert slots["happened_at"] == [1000]
        assert slots["decision_at"] is None, "没填过的格子没有时刻"

        so.apply_answer(slots, so.parse_answer(reply(now="在改前端")), {}, 9000)
        assert slots["tail_at"] == 1000, "值没变，时刻不许动"

        so.apply_answer(slots, so.parse_answer(reply(now="在跑测试")), {}, 9000)
        assert slots["tail_at"] == 9000

    def test_an_old_slots_file_without_times_lines_up_instead_of_skewing(self):
        """老槽位文件只有正文没有时刻。新加的那条不能错位标到老内容头上。"""
        slots = so.empty_slots(SID, "claude-code")
        slots["happened"] = ["很久以前的 a", "很久以前的 b"]
        slots.pop("happened_at")
        so.apply_answer(slots, so.parse_answer('{"happened_add": ["刚发生的 c"]}'), {}, 7000)
        assert slots["happened"] == ["很久以前的 a", "很久以前的 b", "刚发生的 c"]
        assert slots["happened_at"] == [None, None, 7000]

        view = so.public_state(slots, bound=True)
        assert view["happened"] == ["刚发生的 c", "很久以前的 b", "很久以前的 a"]
        assert view["happened_at"] == [7000, None, None], "正文倒过来，时刻要跟着倒"

    def test_the_anchor_moves_only_to_something_the_person_said_in_this_stretch(self):
        slots = so.empty_slots(SID, "claude-code")
        slots["anchor"] = {"seq": 0, "text": "原目标"}
        so.apply_answer(slots, so.parse_answer('{"anchor_seq": 99}'), {7: "新目标"})
        assert slots["anchor"]["seq"] == 0, "a number not offered is ignored"
        so.apply_answer(slots, so.parse_answer('{"anchor_seq": 7}'), {7: "新目标"})
        assert slots["anchor"] == {"seq": 7, "text": "新目标"}


class TestOneRun:
    def test_first_run_fills_the_slots_and_moves_the_cursor(self, tmp_path):
        session = FakeSession(
            [
                human(0, "把会话记录归一成同一种形状"),
                rec(1, "tool.call", tool_name="Read", args={"file_path": "unified_record.py"}),
                rec(2, "agent.say", text="十五种形态已经对齐"),
            ]
        )
        seen = {}

        def ask(prompt):
            seen["prompt"] = prompt
            return answer(now="十五种形态已经对齐", happened_add=["读了 unified_record.py"])

        entry = observer(tmp_path, session, ask).run_once(SID, "turn")
        slots = slots_of(tmp_path)

        assert entry["changed"] is True
        assert slots["cursor"] == 3
        assert slots["anchor"] == {"seq": 0, "text": "把会话记录归一成同一种形状"}
        assert slots["tail"] == NOW("十五种形态已经对齐")
        assert "[工具] Read unified_record.py" in seen["prompt"]
        assert runs_of(tmp_path)[-1]["trigger"] == "turn"

    def test_nothing_new_asks_nothing(self, tmp_path):
        session = FakeSession([human(0, "你好"), rec(1, "agent.say", text="在")])
        calls = []
        obs = observer(tmp_path, session, lambda p: calls.append(p) or answer(now="在"))
        obs.run_once(SID, "turn")
        entry = obs.run_once(SID, "open")
        assert entry["skipped"] == "nothing-new"
        assert len(calls) == 1

    def test_a_failed_ask_keeps_the_cursor_so_nothing_is_lost(self, tmp_path):
        session = FakeSession([human(0, "你好"), rec(1, "agent.say", text="在")])
        obs = observer(
            tmp_path, session, lambda p: {"ok": False, "kind": "credential", "error": "WorkBuddy 没登录"}
        )
        obs.run_once(SID, "turn")
        slots = slots_of(tmp_path)
        assert slots["cursor"] == 0
        assert slots["status"] == "failed"
        assert "WorkBuddy" in slots["status_detail"]

    def test_a_rule_breaking_answer_changes_nothing_but_is_not_asked_again(self, tmp_path):
        session = FakeSession([human(0, "你好"), rec(1, "agent.say", text="在")])
        entry = observer(tmp_path, session, lambda p: answer(now="做完了 90%")).run_once(SID, "turn")
        slots = slots_of(tmp_path)
        assert entry["rejected"]
        assert slots["tail"] is None
        assert slots["cursor"] == 2

    def test_a_batch_with_nothing_to_read_never_reaches_the_model(self, tmp_path):
        """一批全是看不见的东西（思考、工具结果、注入、轮次边界）时，不许去问模型。

        问了也是白问：模型看到一份空记录，只会如实答「这一段什么都没有」，而那份空回答
        会盖掉右栏里本来有内容的格子。实测踩到过：agent 刚摆出三条改法等人挑，两秒后一条
        轮次边界落盘，「需要你决策」当场被清空，人什么都没看到。
        """
        session = FakeSession([human(0, "你好"), rec(1, "agent.say", text="三条改法你挑一条")])
        calls = []
        obs = observer(
            tmp_path, session, lambda p: calls.append(p) or answer(decision="三条改法要人挑")
        )
        obs.run_once(SID, "turn")
        assert slots_of(tmp_path)["decision"] == "三条改法要人挑"

        # 轮次边界落盘：一条记录，正文一行都露不出来。
        session.records.append(rec(2, "call.envelope"))
        entry = obs.run_once(SID, "turn")

        assert entry["skipped"] == "nothing-to-read"
        assert len(calls) == 1, "白问一次既花钱又会把右栏擦掉"
        assert slots_of(tmp_path)["decision"] == "三条改法要人挑", "等人挑的那件事还挂着"
        assert slots_of(tmp_path)["cursor"] == 3, "游标照样往前，免得这一批反复重读"

    def test_an_unbound_observer_writes_nothing(self, tmp_path):
        session = FakeSession([human(0, "你好")])
        entry = observer(tmp_path, session, lambda p: answer(), bound=False).run_once(SID, "turn")
        assert entry["skipped"] == "unbound"
        assert not (tmp_path / "claude-code").exists()

    def test_a_session_gone_by_the_time_the_answer_lands_is_dropped(self, tmp_path):
        session = FakeSession([human(0, "你好"), rec(1, "agent.say", text="在")])

        def ask(prompt):
            session.records.clear()
            return answer(now="在")

        entry = observer(tmp_path, session, ask).run_once(SID, "turn")
        assert entry["skipped"] == "session-gone"
        assert not (tmp_path / "claude-code" / SID / so.SLOTS_FILENAME).exists()

    def test_a_long_backlog_is_cut_to_the_most_recent_stretch(self, tmp_path):
        records = [human(0, "开头")] + [
            rec(i, "agent.say", text=f"第{i}句") for i in range(1, so.BACKLOG_CAP + 50)
        ]
        seen = {}

        def ask(prompt):
            seen["prompt"] = prompt
            return answer(now="在说话")

        observer(tmp_path, FakeSession(records), ask).run_once(SID, "open")
        assert "更早的 50 条太多" in seen["prompt"]
        assert slots_of(tmp_path)["anchor"]["text"] == "开头", "the anchor is found even when cut"


class TestWhenTheNumberingShifts:
    """位置会动，身份不会——游标记的是「上次读到哪条」，不是「读到第几号」。

    整场会话每次都是重新编号的：引擎重写一条记录（每轮的花费账本只留最后一条），它后面
    所有记录的编号整体往前挪一格。人刚说的那句话于是可能排在游标**之前**，按位置读就永远
    读不到它。（2026-09-12 实测踩到：那句话再没进过右栏，执行记录里连一笔都没有。）
    """

    def one(self, seq, rid, kind, **payload):
        return UnifiedRecord(
            id=rid, session_id=SID, group_id=None, seq=seq, ts=seq, kind=kind, payload=payload
        )

    def test_a_line_that_moved_behind_the_cursor_is_still_fed(self, tmp_path):
        session = FakeSession(
            [
                self.one(0, "h1", "user.say", text="开头", is_tool_result=False),
                self.one(1, "r1", "agent.say", text="第一轮"),
            ]
        )
        seen: dict[str, str] = {}

        def ask(prompt):
            seen["prompt"] = prompt
            return answer(now="第一轮说完")

        obs = observer(tmp_path, session, ask)
        obs.run_once(SID, "turn")
        assert slots_of(tmp_path)["cursor"] == 2
        assert slots_of(tmp_path)["cursor_id"] == "r1"

        # 砍掉最前面那条：身份没变的那条挪到 0 号，人刚说的话落在 1 号——游标之前。
        session.records = [
            self.one(0, "r1", "agent.say", text="第一轮"),
            self.one(1, "h2", "user.say", text="接着说这个", is_tool_result=False),
        ]
        entry = obs.run_once(SID, "prompt")

        assert entry.get("skipped") != "nothing-new", "读空了不能就当作没有新的"
        assert "接着说这个" in seen["prompt"], "人刚说的那句必须喂到模型面前"
        assert slots_of(tmp_path)["cursor_id"] == "h2"

    def test_an_old_slots_file_without_an_identity_re_reads_once(self, tmp_path):
        """老槽位文件里没有「上次读到哪条」这一格，位置对不对无从判断，就退回去重读一段。

        只遇到一次：这一跑把身份补上，此后按身份判。老槽位是这次改动之前写下的，里面
        的游标可能已经在挪位中跳过了一句话，重喂一遍正好把那一句捞回来。
        """
        directory = tmp_path / "claude-code" / SID
        directory.mkdir(parents=True)
        old = so.empty_slots(SID, "claude-code")
        old.update(cursor=99)
        old.pop("cursor_id")
        (directory / so.SLOTS_FILENAME).write_text(json.dumps(old))

        session = FakeSession([self.one(0, "h1", "user.say", text="你好", is_tool_result=False)])
        seen: dict[str, str] = {}

        def ask(prompt):
            seen["prompt"] = prompt
            return answer(now="在")

        obs = observer(tmp_path, session, ask)
        entry = obs.run_once(SID, "open")
        assert entry.get("skipped") != "nothing-new"
        assert "你好" in seen["prompt"]
        assert slots_of(tmp_path)["cursor_id"] == "h1", "跑完就把身份补上"

        # 补上之后按身份判：真的没有新的才允许读空。
        entry = obs.run_once(SID, "prompt")
        assert entry["skipped"] == "nothing-new"

    def test_a_prompt_that_reads_nothing_leaves_a_trace(self, tmp_path):
        """人说了话，监听那边是看见了才叫我们的，这里却一条都没读到——要留一笔。

        坏掉时的症状：右栏毫无变化，而且事后查不出来——执行记录也干净得像什么都没发生。
        页面补读时读空是常态，那种不记。
        """
        session = FakeSession(
            [
                self.one(0, "h1", "user.say", text="你好", is_tool_result=False),
                self.one(1, "r1", "agent.say", text="在"),
            ]
        )
        obs = observer(tmp_path, session, lambda p: answer(now="在"))
        obs.run_once(SID, "turn")
        before = len(runs_of(tmp_path))

        entry = obs.run_once(SID, "prompt")
        assert entry["skipped"] == "nothing-new"
        assert len(runs_of(tmp_path)) == before + 1, "叫了却读空，执行记录里要留一笔"

        obs.run_once(SID, "open")
        assert len(runs_of(tmp_path)) == before + 1, "平时读空不记，免得把执行记录泡满"


class TestLanes:
    def test_a_trigger_during_a_run_is_owed_not_lost_and_not_run_in_parallel(self, tmp_path):
        session = FakeSession([human(0, "你好"), rec(1, "agent.say", text="在")])
        release = threading.Event()
        started = threading.Event()
        calls = []
        in_flight = []

        def ask(prompt):
            in_flight.append(1)
            assert len(in_flight) == 1, "one session never runs twice at once"
            calls.append(prompt)
            started.set()
            release.wait(5)
            in_flight.pop()
            return answer(now=f"第{len(calls)}次")

        obs = observer(tmp_path, session, ask)
        obs.notify(SID, "turn")
        assert started.wait(5)
        session.records.append(rec(2, "agent.say", text="又说了一句"))
        obs.notify(SID, "turn")
        obs.notify(SID, "interrupt")
        release.set()
        obs._pool.shutdown(wait=True)

        assert len(calls) == 2, "two triggers during one run fold into one more run"
        assert slots_of(tmp_path)["cursor"] == 3

    def test_work_wakes_it_at_most_once_a_minute(self, tmp_path, monkeypatch):
        """干活途中每批记录都会来叫，离上次开跑不满一分钟的一律丢掉。"""
        session = FakeSession([human(0, "你好"), rec(1, "tool.call", tool_name="Bash")])
        calls = []
        clock = [1000.0]
        monkeypatch.setattr(so.time, "monotonic", lambda: clock[0])
        obs = observer(tmp_path, session, lambda p: calls.append(p) or answer(now="在跑命令"))
        try:
            obs.notify(SID, so.WORKING)
            _wait_idle(obs)
            assert len(calls) == 1

            session.records.append(rec(2, "tool.call", tool_name="Read"))
            clock[0] += so.WORKING_GAP_S - 1
            obs.notify(SID, so.WORKING)
            _wait_idle(obs)
            assert len(calls) == 1, "不满一分钟，不叫"

            obs.notify(SID, "turn")
            _wait_idle(obs)
            assert len(calls) == 2, "一轮结束、人发话不受节流"

            session.records.append(rec(3, "tool.call", tool_name="Edit"))
            clock[0] += so.WORKING_GAP_S
            obs.notify(SID, so.WORKING)
            _wait_idle(obs)
            assert len(calls) == 3
        finally:
            obs.shutdown()

    def test_work_does_not_push_out_an_owed_prompt(self, tmp_path):
        """跑着的时候人说了话又来了一批干活记录：欠着的那一次要记成「人发话」。"""
        session = FakeSession([human(0, "你好"), rec(1, "agent.say", text="在")])
        release = threading.Event()
        started = threading.Event()

        def ask(prompt):
            started.set()
            release.wait(5)
            return answer(now="在")

        obs = observer(tmp_path, session, ask)
        obs.notify(SID, "turn")
        assert started.wait(5)
        session.records.append(human(2, "停一下"))
        obs.notify(SID, "prompt")
        with obs._lock:
            obs._lanes[SID].last_started = float("-inf")
        obs.notify(SID, so.WORKING)
        assert obs._lanes[SID].owed == "prompt"
        release.set()
        obs._pool.shutdown(wait=True)
        assert [r["trigger"] for r in runs_of(tmp_path)] == ["turn", "prompt"]


def _wait_idle(obs, timeout=5.0):
    """等这场会话的队列跑空。"""
    import time as _time

    deadline = _time.perf_counter() + timeout
    while _time.perf_counter() < deadline:
        with obs._lock:
            lane = obs._lanes.get(SID)
            if lane is None or not lane.running:
                return
        _time.sleep(0.01)
    raise AssertionError("observer lane never went idle")


class TestTheExtraWakePoints:
    """监听线上按「攒够 3 个已发生对话块成组触发 + 会话停下时间兜底」唤醒旁路观察。"""

    @pytest.fixture
    def woken(self, monkeypatch):
        from frago.server.services.workbench_stream_bridge import WorkbenchStreamBridge

        seen: list[str] = []

        class FakeObserver:
            def notify(self, session_id, trigger):
                seen.append(trigger)

        monkeypatch.setattr(so, "get_observer", lambda *a, **k: FakeObserver())
        bridge = WorkbenchStreamBridge(loop=None)
        yield bridge, seen
        bridge.stop_all()

    def test_a_person_speaking_alone_does_not_wake_it_prematurely(self, woken):
        """人刚发话、agent 还没回话时不抢跑建槽，避免产出「agent 还没回话」的预设槽位。"""
        bridge, seen = woken
        bridge._trigger_the_observer(SID, [raw(1, "user.say", text="把这件事改了")])
        assert seen == []
        assert bridge._pending_blocks[SID] == 1

    def test_three_substantive_blocks_including_thinking_and_tool_use_wake_it_as_a_batch(
        self, woken
    ):
        """All 视图里所有包含实质内容的类型（thinking、tool.call、agent.say、user.say 等）连续满 3 个即触发 batch。"""
        bridge, seen = woken
        bridge._settle_timeout_s = 10.0
        bridge._trigger_the_observer(SID, [raw(1, "agent.think", text="先梳理调用链")])
        assert seen == []
        bridge._trigger_the_observer(SID, [raw(2, "tool.call", tool_name="Read", args={"path": "a.py"})])
        assert seen == []
        bridge._trigger_the_observer(SID, [raw(3, "tool.call", tool_name="Edit", args={"path": "a.py"})])
        assert seen == [so.BATCH_TRIGGER]
        assert bridge._pending_blocks[SID] == 0

    def test_three_occurred_dialogue_blocks_wake_it_as_a_batch(self, woken):
        """攒够 3 个已发生对话块（如 1 条提问 + 2 条回复）时，立即成组触发 batch。"""
        bridge, seen = woken
        bridge._settle_timeout_s = 10.0
        bridge._trigger_the_observer(SID, [raw(1, "user.say", text="浮动按钮L和数字是什么含义？")])
        assert seen == []
        bridge._trigger_the_observer(SID, [raw(2, "agent.say", text="L是行号的缩写。")])
        assert seen == []
        bridge._trigger_the_observer(SID, [raw(3, "agent.say", text="需要简化成只显示批注吗？")])
        assert seen == [so.BATCH_TRIGGER]
        assert bridge._pending_blocks[SID] == 0

    def test_fewer_than_three_blocks_fall_back_to_settle_timer_when_turn_stops(self, woken):
        """凑不齐 3 个对话块但会话已停下时，由时间维度兜底触发 settle。"""
        import time as _time

        bridge, seen = woken
        bridge._settle_timeout_s = 0.03
        bridge._trigger_the_observer(SID, [raw(1, "user.say", text="你好")])
        bridge._trigger_the_observer(SID, [raw(2, "agent.say", text="在")])
        bridge._on_turn_complete(SID, True, "end_turn")
        assert seen == []
        deadline = _time.perf_counter() + 1.0
        while _time.perf_counter() < deadline and not seen:
            _time.sleep(0.01)
        assert seen == [so.SETTLE_TRIGGER]
        assert bridge._pending_blocks.get(SID, 0) == 0

    def test_new_human_message_cancels_pending_settle_timer_until_agent_replies(self, woken):
        """停顿兜底计时期间人又开口提问，取消旧定时器，等新回复落地凑够 3 块再触发。"""
        import time as _time

        bridge, seen = woken
        bridge._settle_timeout_s = 0.05
        bridge._trigger_the_observer(SID, [raw(1, "user.say", text="第一问")])
        bridge._trigger_the_observer(SID, [raw(2, "agent.say", text="第一答")])
        bridge._on_turn_complete(SID, True, "end_turn")
        # 人紧接着发出第二问：取消停顿兜底，此时共 3 块但最后一块是未回答提问，不抢跑
        bridge._trigger_the_observer(SID, [raw(3, "user.say", text="第二问")])
        _time.sleep(0.08)
        assert seen == []
        # 第二答落地：累计 4 块 >= 3 且含 agent 回复，立即成组触发
        bridge._trigger_the_observer(SID, [raw(4, "agent.say", text="第二答")])
        assert seen == [so.BATCH_TRIGGER]

    def test_records_that_show_no_work_do_not(self, woken):
        bridge, seen = woken
        bridge._trigger_the_observer(SID, [raw(1, "tool.result", body="ok"), raw(2, "usage.tick")])
        assert seen == []

    def test_an_interrupt_is_named_and_does_not_wake_it_twice(self, woken):
        bridge, seen = woken
        records = [raw(1, "interrupt"), raw(2, "user.say", text="别改了")]
        bridge._trigger_the_observer(SID, records)
        assert seen == ["interrupt"]

    def test_the_broadcast_path_hands_new_records_to_it(self, monkeypatch, woken):
        bridge, _ = woken
        seen: list[tuple[str, list]] = []
        monkeypatch.setattr(
            bridge, "_trigger_the_observer", lambda sid, records: seen.append((sid, records))
        )
        monkeypatch.setattr(so.asyncio, "run_coroutine_threadsafe", lambda *a, **k: None)

        records = [raw(1, "user.say", text="你好")]
        bridge._on_new_records(SID, records)
        assert seen == [(SID, records)]
        assert bridge._on_new_records(SID, []) is None and seen == [(SID, records)]


class TestTheCoreAgentFamily:
    """CoreAgent 那一家：记录另有根目录，右栏与标注照旧要能用。

    这两处从前各漏一格接线（2026-09-29 实测）：槽位落点表只登记了三家，``session_dir``
    遇到 CoreAgent 的编号当场抛 ``KeyError``，接口回 500；实时监听只在 Claude Code 的目录
    里找记录文件，于是那一家的会话**一次都没被监听过**，右栏连被叫醒的机会都没有。
    """

    CORE_SID = "core_e2edemo0001"

    def test_its_slots_live_beside_the_other_three(self, tmp_path, monkeypatch):
        """槽位与标注落 ``~/.frago/sessions/coreagent/<编号>/``，与另外三家同级。"""
        from frago.session import record_reader, storage

        monkeypatch.setattr(record_reader, "detect_family", lambda sid: "coreagent")
        monkeypatch.setattr(storage, "get_session_base_dir", lambda: tmp_path)

        assert so.session_dir(self.CORE_SID, "coreagent") == tmp_path / "coreagent" / self.CORE_SID
        # 读与写整条路都要通：从前这里是 KeyError，页面拿到的是 500。
        assert so.load_public_state(self.CORE_SID)["status"] in ("empty", "unbound")

    def test_every_registered_record_family_has_a_slot_directory(self, tmp_path, monkeypatch):
        """登记进 RecordFamily 的每一家（含 agy）都能算出备份目录并读出右栏与标注。"""
        from frago.server.services import workbench_marks as wm
        from frago.session import record_reader, storage
        from frago.session.unified_record import RECORD_FAMILIES

        monkeypatch.setattr(storage, "get_session_base_dir", lambda: tmp_path)
        for family in RECORD_FAMILIES:
            monkeypatch.setattr(record_reader, "detect_family", lambda sid, f=family: f)
            assert so.session_dir(SID, family) == tmp_path / so._FAMILY_DIR[family] / SID
            assert so.load_public_state(SID)["status"] in ("empty", "unbound")
            assert wm.load_marks(SID) == {"version": 1, "marks": []}

    def test_records_are_looked_up_in_the_root_of_their_own_family(self, tmp_path, monkeypatch):
        """实时监听按会话编号找对家的记录文件，不是只在 Claude Code 的目录里找。"""
        from frago.session import coreagent_store, record_reader
        from frago.session.adapters import claude_code_records

        core_file = tmp_path / "coreagent" / "-tmp-work" / f"{self.CORE_SID}.jsonl"
        core_file.parent.mkdir(parents=True)
        core_file.write_text("{}\n", encoding="utf-8")
        cc_file = tmp_path / "claude" / "some-project" / f"{SID}.jsonl"
        cc_file.parent.mkdir(parents=True)
        cc_file.write_text("{}\n", encoding="utf-8")

        def core_file_of(sid, root=None):
            return core_file if sid == self.CORE_SID else None

        def cc_file_of(sid, root=None):
            return cc_file if sid == SID else None

        def family_of(sid):
            return "coreagent" if sid.startswith("core_") else "claude-code"

        # 打桩点随收口下移了一格：实时监听不再自己找文件（`wsb.find_session_file`
        # 已随收口删除），而是委托 `record_reader.locate_session_file`，后者按家族
        # 取内核会话适配器、调它的 `locate_transcript`。只把「文件在哪」这一格替掉、
        # 保留真实的适配器分派——这才是这条测试要守的东西：两家各找各的根。
        monkeypatch.setattr(coreagent_store, "find_session_file", core_file_of)
        monkeypatch.setattr(claude_code_records, "find_session_file", cc_file_of)
        monkeypatch.setattr(record_reader, "detect_family", family_of)

        from frago.server.services import workbench_stream_bridge as wsb

        assert wsb.locate_stream_file(self.CORE_SID) == core_file
        assert wsb.locate_stream_file(SID) == cc_file

    def test_a_family_whose_records_are_not_claude_shaped_is_not_fed_this_stream(self, monkeypatch):
        """opencode 的记录在库里、codex 是另一种形状，各有各的路，不喂这条流。"""
        from frago.server.services import workbench_stream_bridge as wsb
        from frago.session import record_reader

        monkeypatch.setattr(record_reader, "detect_family", lambda sid: "opencode")
        assert wsb.locate_stream_file("ses_058288655ffe") is None

        def unknown(sid):
            raise record_reader.UnknownSessionFamily(sid)

        monkeypatch.setattr(record_reader, "detect_family", unknown)
        assert wsb.locate_stream_file("not-a-session") is None


class TestOldBinaryGuard:
    def test_a_binary_without_ask_is_never_handed_a_question(self, tmp_path):
        """An old frago-core runs its full agent loop on an unknown first argument."""
        fake = tmp_path / "frago-core"
        fake.write_text("#!/bin/sh\necho 'frago-core — models list / add / remove'\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        obs = so.SessionObserver()
        try:
            assert obs._supports_ask(str(fake)) is False
            fake.write_text("#!/bin/sh\necho '  frago-core ask --role <lightagent|observer>'\n")
            os.utime(fake, (1, 1))
            assert obs._supports_ask(str(fake)) is True, "a changed binary is looked at again"
        finally:
            obs.shutdown()


class TestPeriodicWatcherRuns:
    def test_each_run_records_cursor_window_and_summary_in_runs_list(self):
        slots = so.empty_slots(SID, "claude-code")
        so.apply_answer(
            slots,
            so.parse_answer(reply(now="正在扫描仓库目录", happened_add=["读取了配置文件"])),
            {0: "开始重构"},
            stamp_ms=1000,
            cursor_from=0,
            cursor_to=4,
        )
        so.apply_answer(
            slots,
            so.parse_answer(reply(output="完成了模块拆分", decision="是否继续发布？")),
            {},
            stamp_ms=2000,
            cursor_from=4,
            cursor_to=9,
        )
        view = so.public_state(slots, bound=True)
        assert len(view["runs"]) == 2
        assert view["runs"][0]["cursor_from"] == 0
        assert view["runs"][0]["cursor_to"] == 4
        assert "读取了配置文件" in view["runs"][0]["summary"]
        assert "正在扫描仓库目录" in view["runs"][0]["summary"]
        assert view["runs"][1]["cursor_from"] == 4
        assert view["runs"][1]["cursor_to"] == 9
        assert "完成了模块拆分" in view["runs"][1]["summary"]
        assert "是否继续发布？" in view["runs"][1]["summary"]

    def test_legacy_slots_without_runs_synthesize_fallback_run_in_public_state(self):
        slots = so.empty_slots(SID, "claude-code")
        slots.pop("runs", None)
        slots.update(
            cursor=6,
            anchor="重构观察者面板",
            happened=["梳理了游标切片"],
            tail=OUT("测试全部通过"),
            updated_at=3000,
        )
        view = so.public_state(slots, bound=True)
        assert len(view["runs"]) == 1
        assert view["runs"][0]["cursor_from"] == 0
        assert view["runs"][0]["cursor_to"] == 6
        assert "测试全部通过" in view["runs"][0]["summary"]

    def test_run_once_trims_trailing_unanswered_human_prompt_after_completed_records(
        self, tmp_path
    ):
        """前一段已完成记录后面如果紧跟着一句尚未回答的新提问，本次只总结已完成部分，不把未回答提问吞入本段。"""
        session = FakeSession(
            [
                human(0, "第一轮问题"),
                rec(1, "agent.say", text="第一轮回答"),
                human(2, "刚发出的第二轮问题，agent还没答"),
            ]
        )
        seen_prompts: list[str] = []

        def ask(prompt):
            seen_prompts.append(prompt)
            return answer(output="答完了第一轮问题")

        obs = observer(tmp_path, session, ask)
        entry = obs.run_once(SID, so.BATCH_TRIGGER)
        slots = slots_of(tmp_path)
        assert entry["cursor_to"] == 2
        assert slots["cursor"] == 2
        assert "刚发出的第二轮问题" not in seen_prompts[0]
        assert slots["runs"][0]["cursor_from"] == 0
        assert slots["runs"][0]["cursor_to"] == 2

    def test_phase_goal_evolves_across_stages_without_overwriting_session_anchor(self):
        """阶段目标 phase_goal 可随阶段演进并记入每次 Watcher 通报，同时保留整场会话首句总目标 anchor。"""
        slots = so.empty_slots(SID, "claude-code")
        slots["anchor"] = {"seq": 0, "text": "重构会话工作台并支持旁路解读"}
        so.apply_answer(
            slots,
            so.parse_answer(
                reply(
                    phase_goal="第一阶段：替换右栏浮窗并落地 Watcher 菜单",
                    output="已完成 Watcher 档位与 Talk 折叠包裹",
                )
            ),
            {},
            stamp_ms=1000,
            cursor_from=0,
            cursor_to=3,
        )
        so.apply_answer(
            slots,
            so.parse_answer(
                reply(
                    phase_goal="第二阶段：实现定量成组触发与停顿时间兜底",
                    output="已落成 3 块成组触发与 10 秒停顿兜底",
                )
            ),
            {},
            stamp_ms=2000,
            cursor_from=3,
            cursor_to=6,
        )
        view = so.public_state(slots, bound=True)
        assert view["anchor"] == "重构会话工作台并支持旁路解读"
        assert view["phase_goal"] == "第二阶段：实现定量成组触发与停顿时间兜底"
        assert view["runs"][0]["phase_goal"] == "第一阶段：替换右栏浮窗并落地 Watcher 菜单"
        assert view["runs"][1]["phase_goal"] == "第二阶段：实现定量成组触发与停顿时间兜底"
        prompt = so.build_prompt(slots, [rec(6, "agent.say", text="继续")], 0, {})
        assert "这场在做什么（人的原话）：重构会话工作台并支持旁路解读" in prompt
        assert "当前阶段目标：第二阶段：实现定量成组触发与停顿时间兜底" in prompt

    def test_decision_card_in_tool_result_is_fed_and_backfills_decision_when_unanswered(
        self, tmp_path
    ):
        """tool.result 里的 frago ask 交互卡必须喂给旁路 AI，且未答复时兜底填入待拍板背景并产出三段式。"""
        card_body = json.dumps(
            {
                "frago_ui_component": "decision-card",
                "component_type": "single-choice",
                "data": {
                    "type": "single-choice",
                    "question": "是否立即执行本机装机部署？",
                    "why": "前端与旁路观察代码已通过单测，需装机验证真实会话效果",
                    "options": [
                        {"key": "A", "label": "立即装机", "effect": "构建前端并重启 8093"},
                        {"key": "B", "label": "暂不装机", "effect": "仅保留代码改动"},
                    ],
                },
            },
            ensure_ascii=False,
        )
        session = FakeSession(
            [
                human(0, "重构旁路观察为当前目标加三段式"),
                rec(1, "tool.call", tool_name="Bash", args={"command": "frago app ask ..."}),
                rec(2, "tool.result", status="ok", body=f"Command output:\n{card_body}"),
                rec(3, "agent.say", text="请在下方卡片中选择。"),
            ]
        )
        seen_prompts: list[str] = []

        def ask(prompt):
            seen_prompts.append(prompt)
            return answer(
                phase_goal="完成三段式改造并确认装机部署",
                output="已完成三段式结构与交互卡背景提取改造",
                happened_add=["补齐了 tool.result 交互卡提取与 anchor 保护"],
                decision="",
            )

        obs = observer(tmp_path, session, ask)
        obs.run_once(SID, so.BATCH_TRIGGER)
        slots = slots_of(tmp_path)
        assert "[待拍板卡片] 问题：是否立即执行本机装机部署？" in seen_prompts[0]
        assert "背景：前端与旁路观察代码已通过单测" in seen_prompts[0]
        assert "是否立即执行本机装机部署？" in slots["decision"]
        run0 = slots["runs"][0]
        assert "当前在做什么：补齐了 tool.result 交互卡提取与 anchor 保护" in run0["summary"]
        assert "关键发现或产出：已完成三段式结构与交互卡背景提取改造" in run0["summary"]
        assert "待拍板背景：是否立即执行本机装机部署？" in run0["summary"]

    def test_card_answer_receipt_clears_pending_decision_but_never_overwrites_anchor(self):
        """人点击交互卡发出的【answer】回执用于清掉已答待决，但绝不进入 anchor_seq 候选或覆盖首句总目标。"""
        slots = so.empty_slots(SID, "claude-code")
        slots["anchor"] = {"seq": 0, "text": "重构会话工作台并支持旁路解读"}
        slots["decision"] = "是否立即执行本机装机部署？"
        candidates = {10: "【answer】A · 立即装机 —— 构建前端并重启 8093"}
        prompt = so.build_prompt(slots, [human(10, candidates[10])], 0, candidates)
        assert "【answer】" not in prompt.split("## 这一段里人说过的话")[1]

        so.apply_answer(
            slots,
            so.parse_answer(
                reply(
                    phase_goal="执行本机装机部署并验证",
                    now="正在构建前端静态产物并重启 8093",
                    decision="",
                    anchor_seq=10,
                )
            ),
            candidates,
            stamp_ms=3000,
            cursor_from=8,
            cursor_to=12,
        )
        assert slots["decision"] == "", "卡片回执代表人已拍板，清掉旧待决"
        assert slots["anchor"] == {"seq": 0, "text": "重构会话工作台并支持旁路解读"}, "严禁被【answer】覆盖"

    def test_multiple_items_ending_with_period_never_produce_double_punctuation(self):
        """模型产出的每条记录自带句号结尾时，拼接多条不产生『。；』重标点。"""
        summary = so._compose_run_summary(
            NOW("正在给 observer 改造收尾。"),
            [
                "observer.md 提示词改成当前目标加三段式。",
                "前端 WatcherSlice 新增三个字段。",
                "服务端补齐了待拍板卡片提取单测。",
            ],
            "",
        )
        assert "。；" not in summary
        assert "observer.md 提示词改成当前目标加三段式；前端 WatcherSlice 新增三个字段；服务端补齐了待拍板卡片提取单测" in summary


class TestWatcherTableTasksAndRuns:
    def test_parses_task_upserts_and_run_row_and_enforces_ban_rules(self):
        raw_ok = json.dumps(
            {
                "phase_goal": "升级 Watcher 为表格进度表",
                "tail": {"kind": "now", "text": "正在实现后端数据结构"},
                "decision": "",
                "happened_add": ["更新 observer.md 规范"],
                "anchor_seq": None,
                "task_upserts": [
                    {
                        "id": "T1",
                        "title": "更新 observer.md 与提示词",
                        "status": "done",
                        "actor": "主会话",
                        "conclusion": "两处 `observer.md` 已同步",
                    },
                    {
                        "id": "T2",
                        "title": "扩展 session_observer.py",
                        "status": "doing",
                        "actor": "源码核验",
                        "conclusion": "正在编写 tasks upsert 逻辑",
                    },
                ],
                "run_row": {
                    "task_id": "T2",
                    "actor": "主会话 · 源码核验",
                    "doing": "在 `session_observer.py` 中新增 `task_upserts` 与 `run_row` 解析。",
                    "findings": ["保持向后兼容旧版返回字段"],
                },
            },
            ensure_ascii=False,
        )
        parsed = so.parse_answer(raw_ok)
        assert so.violation(parsed) is None
        assert len(parsed["task_upserts"]) == 2
        assert parsed["task_upserts"][0]["status"] == "done"
        assert parsed["run_row"]["task_id"] == "T2"

        bad_pct = so.parse_answer(
            reply(
                task_upserts=[
                    {
                        "id": "T1",
                        "title": "完成 80% 改造",
                        "status": "doing",
                        "actor": "主会话",
                        "conclusion": "进展顺利",
                    }
                ]
            )
        )
        assert so.violation(bad_pct)

        bad_future = so.parse_answer(
            reply(
                run_row={
                    "task_id": "T1",
                    "actor": "主会话",
                    "doing": "下一步准备修改前端",
                    "findings": [],
                }
            )
        )
        assert so.violation(bad_future)

    def test_apply_answer_upserts_tasks_preserves_proposed_at_and_feeds_build_prompt(self):
        slots = so.empty_slots(SID, "claude-code")
        slots["anchor"] = {"seq": 0, "text": "改造 Watcher 表格"}
        first = so.parse_answer(
            reply(
                phase_goal="改造后端结构",
                now="正在改 observer.md",
                task_upserts=[
                    {
                        "id": "T1",
                        "title": "更新 observer.md",
                        "status": "doing",
                        "actor": "主会话",
                        "conclusion": "编写表格 JSON 规约",
                    }
                ],
                run_row={
                    "task_id": "T1",
                    "actor": "主会话",
                    "doing": "起草 `observer.md` 新字段规约。",
                    "findings": ["保留兼容旧字段"],
                },
            )
        )
        assert so.apply_answer(slots, first, {}, stamp_ms=1000, cursor_from=0, cursor_to=3)
        assert len(slots["tasks"]) == 1
        assert slots["tasks"][0]["proposed_at"] == 1000
        assert slots["tasks"][0]["updated_at"] == 1000

        prompt = so.build_prompt(slots, [rec(3, "agent.say", text="继续")], 0, {})
        assert "事项总控表" in prompt
        assert "[T1] (doing) 更新 observer.md" in prompt

        # 相同内容再次 apply 不修改 updated_at
        assert not so.apply_answer(slots, first, {}, stamp_ms=2000, cursor_from=3, cursor_to=4)
        assert slots["tasks"][0]["updated_at"] == 1000

        # 状态变更为 done 并新增 T2
        second = so.parse_answer(
            reply(
                phase_goal="改造前端页面",
                now="正在更新 RecordStream",
                task_upserts=[
                    {
                        "id": "T1",
                        "title": "更新 observer.md",
                        "status": "done",
                        "actor": "主会话",
                        "conclusion": "两份 `observer.md` 已保存",
                    },
                    {
                        "id": "T2",
                        "title": "升级 RecordStream Watcher 视图",
                        "status": "waiting",
                        "actor": "前端开发",
                        "conclusion": "等待拍板表头文案",
                    },
                ],
                decision="表头用中文还是双语？",
                run_row={
                    "task_id": "T2",
                    "actor": "前端开发",
                    "doing": "完成事项总控表渲染。",
                    "findings": ["对齐原型 `.w-tbl` 样式"],
                },
            )
        )
        assert so.apply_answer(slots, second, {}, stamp_ms=3000, cursor_from=3, cursor_to=6)
        assert slots["tasks"][0]["proposed_at"] == 1000
        assert slots["tasks"][0]["updated_at"] == 3000
        assert slots["tasks"][0]["status"] == "done"
        assert slots["tasks"][1]["id"] == "T2"
        assert slots["tasks"][1]["status"] == "waiting"

        state = so.public_state(slots, bound=True)
        assert len(state["tasks"]) == 2
        assert state["runs"][0]["task_id"] == "T1"
        assert state["runs"][1]["task_id"] == "T2"
        assert state["runs"][1]["actor"] == "前端开发"
        assert state["runs"][1]["doing"] == "完成事项总控表渲染。"

    def test_public_state_synthesizes_tasks_and_run_metadata_from_legacy_slots(self):
        slots = so.empty_slots(SID, "claude-code")
        slots.pop("tasks", None)
        slots.update(
            anchor={"seq": 0, "text": "分析定时任务性能"},
            phase_goal="确认根因并待拍板",
            tail={"kind": "output", "text": "已交付 `summary.md`"},
            decision="是否将 3 项隐患记入 Todo？",
            updated_at=5000,
            runs=[
                {
                    "id": "run-1",
                    "at": 2000,
                    "cursor_from": 0,
                    "cursor_to": 5,
                    "phase_goal": "盘点定时任务账本",
                    "tail": {"kind": "output", "text": "定位 17 份历史会话"},
                    "happened_add": ["排除脚本任务"],
                    "decision": "",
                    "summary": "当前在做什么：排除脚本任务\n关键发现或产出：定位 17 份历史会话",
                },
                {
                    "id": "run-2",
                    "at": 5000,
                    "cursor_from": 5,
                    "cursor_to": 10,
                    "phase_goal": "确认根因并待拍板",
                    "tail": {"kind": "output", "text": "已交付 `summary.md`"},
                    "happened_add": ["确认 8192 token 上限"],
                    "decision": "是否将 3 项隐患记入 Todo？",
                    "summary": "当前在做什么：确认 8192 token 上限\n关键发现或产出：已交付 `summary.md`\n待拍板背景：是否将 3 项隐患记入 Todo？",
                },
            ],
        )
        state = so.public_state(slots, bound=True)
        assert len(state["runs"]) == 2
        assert state["runs"][0]["task_id"] == "T1"
        assert state["runs"][0]["actor"] == "主会话"
        assert state["runs"][1]["task_id"] == "T2"
        assert len(state["tasks"]) == 2
        assert state["tasks"][0]["id"] == "T1"
        assert state["tasks"][0]["status"] == "done"
        assert state["tasks"][0]["proposed_at"] == 2000
        assert state["tasks"][1]["id"] == "T2"
        assert state["tasks"][1]["status"] == "waiting"
        assert state["tasks"][1]["conclusion"] == "已交付 `summary.md`"


class TestGoalAnchorCleaningAndSummary:
    """GOAL ANCHOR 清洗系统注入脚手架并提炼长任务书核心目标。"""

    def test_strips_leading_image_tag_employee_skill_and_attachment_blocks(self):
        raw_prompt = (
            '<image name=[Image #1] path="/Users/frago/.frago/webui_uploads/abc/1.png"></image>'
            '<frago-employee id="frago-developer" title="frago Developer" kernel="claude">\n'
            "【员工身份与工作范畴】\n岗位：frago Developer\n"
            "</frago-employee>\n"
            '<must-use-skill name="git-push" path="/Users/frago/.frago/skills/git-push/SKILL.md">\n'
            "技能正文\n"
            "</must-use-skill>\n\n"
            "修复进展页顶部卡片高度暴涨问题。\n\n"
            "[附带图片，请用读文件的工具逐一打开查看]:\n"
            "/Users/frago/.frago/webui_uploads/abc/1.png\n\n"
            "[附带文档，请用读文件的工具逐一打开阅读]:\n"
            "/Users/frago/.frago/webui_uploads/abc/spec.md"
        )
        assert so.spoken_text({"text": raw_prompt}) == "修复进展页顶部卡片高度暴涨问题。"
        state = so.public_state({"anchor": {"seq": 0, "text": raw_prompt}}, bound=True)
        assert state["anchor"] == "修复进展页顶部卡片高度暴涨问题。"
        assert state["anchor_summary"] == "修复进展页顶部卡片高度暴涨问题。"
        assert "webui_uploads" not in (state["anchor"] or "")
        assert "frago-employee" not in (state["anchor"] or "")

    def test_extracts_compact_summary_for_long_task_brief_while_preserving_full_anchor(self):
        long_brief = (
            "你是 frago recipe 开发专家。\n\n"
            "任务：根据 spec 创建 recipe 'focus_compass'。\n\n"
            "先运行以下命令获取规范：\n"
            "  frago book recipe-creation\n\n"
            "# 任务书：构建 focus_compass 专注指南工作流\n\n"
            "## 1. 背景与目标\n\n"
            "提供一个单页可回放的专注罗盘控制台，支持任务计时、复盘归档与双主题适配。\n\n"
            "## 2. 约束\n\n"
            "- 必须通过 recipe validate。\n"
            "- 严禁硬编码本地绝对路径。"
        )
        state = so.public_state({"anchor": {"seq": 0, "text": long_brief}}, bound=True)
        assert state["anchor"] == long_brief
        summary = state["anchor_summary"] or ""
        assert "任务书：构建 focus_compass 专注指南工作流" in summary
        assert "任务：根据 spec 创建 recipe 'focus_compass'" in summary
        assert "构建 focus_compass" in summary
        assert len(summary) < len(long_brief)
        assert "你是 frago recipe 开发专家" not in summary


class TestDecisionTaskInvariantReconciliation:
    """tasks 与 decision 本体一致性收敛：事项已推进/办结且无 waiting 事项时绝不残留过期 decision。"""

    def test_apply_answer_clears_stale_decision_when_tasks_advance_to_done_without_human_reply(self):
        slots = so.empty_slots(SID, "agy")
        slots["anchor"] = {"seq": 0, "text": "优化输入区布局"}
        slots["decision"] = "需等待前端视觉主审 ui-designer 返回双主题视觉细节后启动实施"
        slots["tasks"] = [
            {
                "id": "T4",
                "proposed_at": 1000,
                "updated_at": 1000,
                "title": "优化输入区非输入状态布局视觉",
                "status": "doing",
                "actor": "主会话",
                "conclusion": "等待 ui-designer 回传",
            }
        ]

        # 即使人没有新发言 (candidates={}) 且模型仍机械抄回旧 decision，T4 已变为 done 且无任何 waiting 事项
        ans = so.parse_answer(
            reply(
                output="Composer 胶囊态已在 8093 上线",
                decision="需等待前端视觉主审 ui-designer 返回双主题视觉细节后启动实施",
                task_upserts=[
                    {
                        "id": "T4",
                        "title": "优化输入区非输入状态布局视觉",
                        "status": "done",
                        "actor": "研发工作会话",
                        "conclusion": "8093 双主题实拍已归档",
                    }
                ],
                run_row={
                    "task_id": "T4",
                    "actor": "研发工作会话",
                    "doing": "Composer 胶囊态改造已在 8093 上线。",
                    "findings": ["亮暗双主题实拍已归档"],
                },
            )
        )
        assert so.apply_answer(slots, ans, {}, stamp_ms=2000, cursor_from=10, cursor_to=20)
        assert slots["tasks"][0]["status"] == "done"
        assert slots["decision"] == "", "无 waiting 事项时，过期 decision 必须强制清零"
        assert slots["runs"][-1]["decision"] == ""

    def test_public_state_reconciles_legacy_slots_when_all_tasks_done_but_decision_remains(self):
        slots = so.empty_slots(SID, "agy")
        slots.update(
            anchor={"seq": 0, "text": "11月16日迭代"},
            tail={"kind": "output", "text": "Composer 改造已上线"},
            decision="需等待 ui-designer 返回细节",
            tasks=[
                {
                    "id": "T1",
                    "proposed_at": 1000,
                    "updated_at": 1000,
                    "title": "任务一",
                    "status": "done",
                    "actor": "主会话",
                    "conclusion": "已办结",
                },
                {
                    "id": "T4",
                    "proposed_at": 2000,
                    "updated_at": 3000,
                    "title": "优化输入区非输入状态布局视觉",
                    "status": "done",
                    "actor": "研发工作会话",
                    "conclusion": "已上线",
                },
            ],
        )
        state = so.public_state(slots, bound=True)
        assert state["decision"] == "", "public_state 输出层也必须按 tasks 强一致清掉过期 decision"

    def test_trailing_interactive_card_keeps_decision_and_marks_task_waiting(self):
        slots = so.empty_slots(SID, "claude-code")
        slots["anchor"] = {"seq": 0, "text": "选型"}
        ans = so.parse_answer(
            reply(
                now="等待用户从卡片选定方案",
                decision="采用哪套交互方案？",
                task_upserts=[
                    {
                        "id": "T1",
                        "title": "方案选型",
                        "status": "doing",
                        "actor": "主会话",
                        "conclusion": "已产出备选方案",
                    }
                ],
                run_row={
                    "task_id": "T1",
                    "actor": "主会话",
                    "doing": "已发出决策卡等人拍板。",
                    "findings": [],
                },
            )
        )
        so.apply_answer(slots, ans, {}, stamp_ms=1000, has_trailing_card=True)
        assert slots["tasks"][0]["status"] == "waiting"
        assert slots["decision"] == "采用哪套交互方案？"

    def test_load_slots_and_public_state_lazy_converge_stale_waiting_when_decision_empty_or_later_done(
        self, tmp_path
    ):
        slots_dir = tmp_path / "slots"
        slots = so.empty_slots(SID, "agy")
        slots.update(
            decision="",
            decision_at=1234,
            tasks=[
                {
                    "id": "T1",
                    "proposed_at": 1000,
                    "updated_at": 1000,
                    "title": "旧待决事项",
                    "status": "waiting",
                    "actor": "主会话",
                    "conclusion": "等待确认",
                }
            ],
        )
        so.save_slots(slots_dir, slots)
        raw_before = (slots_dir / so.SLOTS_FILENAME).read_text(encoding="utf-8")

        loaded = so.load_slots(slots_dir, SID, "agy")
        assert loaded["tasks"][0]["status"] == "done"
        assert loaded["decision"] == ""
        assert loaded["decision_at"] is None
        # 读取只做无损惰性收敛，不改写磁盘文件
        assert (slots_dir / so.SLOTS_FILENAME).read_text(encoding="utf-8") == raw_before

        # 后续任务推进到 done 时，位于其前的 stale waiting 与 doing 一并收敛为 done，并清空 decision
        stale_slots = so.empty_slots(SID, "agy")
        stale_slots.update(
            decision="旧的过期问题",
            decision_at=1500,
            tasks=[
                {"id": "T1", "proposed_at": 1000, "updated_at": 1000, "title": "旧等待", "status": "waiting", "actor": "主会话", "conclusion": ""},
                {"id": "T2", "proposed_at": 1500, "updated_at": 1500, "title": "旧进行中", "status": "doing", "actor": "主会话", "conclusion": ""},
                {"id": "T3", "proposed_at": 2000, "updated_at": 2000, "title": "后续已办结", "status": "done", "actor": "主会话", "conclusion": "已交付"},
            ],
        )
        view = so.public_state(stale_slots, bound=True)
        assert [t["status"] for t in view["tasks"]] == ["done", "done", "done"]
        assert view["decision"] == ""
        assert view["decision_at"] is None

    def test_apply_answer_clears_echoed_decision_and_waiting_on_human_reply_without_card(self):
        slots = so.empty_slots(SID, "agy")
        slots["anchor"] = {"seq": 0, "text": "重构状态"}
        slots["decision"] = "是否保留旧开关？"
        slots["decision_at"] = 1000
        slots["tasks"] = [
            {
                "id": "T1",
                "proposed_at": 1000,
                "updated_at": 1000,
                "title": "确认旧开关",
                "status": "waiting",
                "actor": "主会话",
                "conclusion": "等拍板",
            }
        ]
        # 新一轮人已发言（candidates 非空），主会话末尾无交互卡，即便模型机械抄回旧 decision 也必须收敛
        ans = so.parse_answer(
            reply(
                output="已按要求移除旧开关并完成构建",
                decision="是否保留旧开关？",
            )
        )
        so.apply_answer(
            slots,
            ans,
            {5: "直接删掉继续做完"},
            stamp_ms=3000,
            has_trailing_card=False,
        )
        assert slots["decision"] == ""
        assert slots["decision_at"] is None
        assert all(t["status"] == "done" for t in slots["tasks"])

    def test_synthesize_tasks_ignores_stale_run_decision_when_global_decision_empty(self):
        slots = so.empty_slots(SID, "claude-code")
        slots.pop("tasks", None)
        slots.update(
            decision="",
            tail={"kind": "output", "text": "全部检查通过"},
            runs=[
                {
                    "id": "run-1",
                    "at": 2000,
                    "phase_goal": "核查历史任务",
                    "tail": {"kind": "output", "text": "全部检查通过"},
                    "decision": "历史轮次残余问题",
                    "summary": "已完成核查",
                }
            ],
        )
        state = so.public_state(slots, bound=True)
        assert len(state["tasks"]) == 1
        assert state["tasks"][0]["status"] == "done"
        assert state["decision"] == ""







