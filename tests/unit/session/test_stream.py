"""SessionStream 的三条纪律各有一条测试兜着。

这三条都是"没人会一眼看出来"的那种病：不回放历史、去抖真的合并、没人看的会话不处理。
坏掉的时候界面上的症状是"更新很慢"或者"旧内容排在新内容后面"，从代码上看不出任何异常。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from frago.session import stream as stream_mod
from frago.session.stream import SessionStream


def _write_session(path: Path, count: int, start: int = 0) -> None:
    """往会话文件里追加 *count* 条最朴素的用户发言。"""
    with path.open("a", encoding="utf-8") as fh:
        for i in range(start, start + count):
            fh.write(
                json.dumps(
                    {
                        "type": "user",
                        "uuid": f"u{i}",
                        "sessionId": path.stem,
                        "timestamp": "2026-09-01T00:00:00.000Z",
                        "cwd": "/tmp/proj",
                        "message": {"role": "user", "content": f"第 {i} 句"},
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )


@pytest.fixture
def watch_dir(tmp_path, monkeypatch):
    """把 SessionStream 的会话目录指到 tmp_path，免得测试碰真档案。"""
    projects = tmp_path / "projects"
    encoded = "-tmp-proj"
    (projects / encoded).mkdir(parents=True)
    monkeypatch.setattr(stream_mod, "CLAUDE_PROJECTS_DIR", projects)
    monkeypatch.setattr(stream_mod, "encode_project_path", lambda _p: encoded)
    from frago.session.adapters import claude_code_records

    claude_code_records.clear_cache()
    yield projects / encoded
    claude_code_records.clear_cache()


def _drain(stream: SessionStream, timeout: float = 3.0) -> None:
    """等工作线程把手上的活干完。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with stream._cv:  # noqa: SLF001 — 测试要看内部队列
            if not stream._pending:  # noqa: SLF001
                break
        time.sleep(0.02)
    time.sleep(stream._debounce + 0.15)  # noqa: SLF001


def test_first_sight_of_existing_file_emits_nothing(watch_dir):
    """开始盯之前就在盘上的会话，第一次被碰不该把整场历史当成新内容推出去。

    坏掉时的症状：页面开着，某个老会话被碰一下，几千条旧记录接在流的尾巴上，
    最老的内容排在最新内容后面。
    """
    session = watch_dir / "aaaaaaaa-1111-2222-3333-444444444444.jsonl"
    _write_session(session, 5)

    seen: list[tuple[str, int]] = []
    stream = SessionStream(
        project_path="/tmp/proj",
        on_records=lambda sid, recs: seen.append((sid, len(recs))),
        debounce_seconds=0.05,
        session_id_filter=session.stem,
    )
    stream.start()
    try:
        stream._on_file_event(  # noqa: SLF001 — 直接喂事件，不依赖真的文件系统通知
            stream_mod.FileEvent(
                path=str(session), event_type="modified", is_directory=False, timestamp=0.0
            )
        )
        _drain(stream)
        assert seen == [], "第一次看见已存在的文件时不该出货"

        # 水位已经对齐，此后真正新长出来的那几条照常推。
        _write_session(session, 2, start=5)
        stream._on_file_event(  # noqa: SLF001
            stream_mod.FileEvent(
                path=str(session), event_type="modified", is_directory=False, timestamp=0.0
            )
        )
        _drain(stream)
        assert [n for _sid, n in seen] == [2]
    finally:
        stream.stop()


def test_new_file_created_after_start_is_emitted_whole(watch_dir):
    """开始盯之后才出现的会话文件照常全发——那是页面新开的那一场，本来就只有几行。"""
    stream = SessionStream(project_path="/tmp/proj", debounce_seconds=0.05)
    seen: list[int] = []
    stream._on_records = lambda _sid, recs: seen.append(len(recs))  # noqa: SLF001
    stream.start()
    try:
        session = watch_dir / "bbbbbbbb-1111-2222-3333-444444444444.jsonl"
        stream.watch_session(session.stem)
        _write_session(session, 3)
        stream._on_file_event(  # noqa: SLF001
            stream_mod.FileEvent(
                path=str(session), event_type="modified", is_directory=False, timestamp=0.0
            )
        )
        _drain(stream)
        assert seen == [3]
    finally:
        stream.stop()


def test_a_record_landing_on_an_already_used_number_is_still_emitted(watch_dir, monkeypatch):
    """整份记录是重新编号的：位置会动，身份不会。

    引擎重写一条记录（每轮的花费账本只留最后一条），它后面所有记录的编号整体往前挪一格。
    新写下来的那句话于是可能正好落在**已经交出去过的编号**上，按 ``seq > 水位`` 差就是
    "旧的"，当场丢掉。丢得无声无息：不报错、界面上也不显示那条消息，人看到的是"我对它
    说话它不理"。（2026-09-12 实测踩到过一次，那句话再没进过右栏。）
    """
    from frago.session.adapters import claude_code_records
    from frago.session.unified_record import UnifiedRecord

    session = watch_dir / "ffffffff-1111-2222-3333-444444444444.jsonl"
    _write_session(session, 2)

    def rec(seq, rid):
        return UnifiedRecord(
            id=rid,
            session_id=session.stem,
            group_id=None,
            seq=seq,
            ts=seq,
            kind="user.say",
            payload={"text": rid, "is_tool_result": False},
        )

    shape = [rec(0, "a"), rec(1, "b")]
    monkeypatch.setattr(claude_code_records, "to_unified", lambda _p: list(shape))

    seen: list[list[str]] = []
    stream = SessionStream(
        project_path="/tmp/proj",
        on_records=lambda _sid, recs: seen.append([r["id"] for r in recs]),
        debounce_seconds=0.05,
    )
    # 显式登记这场会话与它的文件：解析会话编号只看登记册，不再按 `.jsonl` 文件名猜。
    # （从前这里靠「没人登记时把文件名当会话编号」那条兜底跑通；那条路已删。）
    stream.watch_session(session.stem, watch_file=session)
    stream._preexisting = set()  # noqa: SLF001 — 当成开始盯之后才出现的文件，第一次就发货
    stream._process_file(str(session))  # noqa: SLF001
    assert seen == [["a", "b"]]

    # 重写掉最前面那条：身份没变的两条各往前挪一格，"c" 落在 1 号——老水位上。
    shape[:] = [rec(0, "b"), rec(1, "c")]
    stream._process_file(str(session))  # noqa: SLF001
    assert seen[-1] == ["c"], "挪位之后新出现的那条要发，已经交出去的不许重发"


def test_a_long_session_never_has_its_history_pushed_again(watch_dir):
    """已经交出去的记录要记**全场**，不是只记最近几十条。

    去重只记最近 64 条时，第 65 条往前的全部在下一次文件变动时被判成没见过——整份记录每次
    都是重新翻的。于是那场会话每动一次（agent 每调一次工具、引擎每记一笔账都写盘），几百条
    旧记录被当成新内容推给页面，页面接在流的尾巴上：人滚到底，看见的是一段几小时前的对话
    摆在最新内容前面。2026-09-12 实测，935 条的会话新增 3 条推出了 874 条。

    这一场特意写到 80 条——跨过那个上限，否则这条测试连症状都碰不到。
    """
    session = watch_dir / "eeeeeeee-1111-2222-3333-444444444444.jsonl"
    _write_session(session, 80)

    seen: list[int] = []
    stream = SessionStream(
        project_path="/tmp/proj",
        on_records=lambda _sid, recs: seen.append(len(recs)),
        debounce_seconds=0.05,
        session_id_filter=session.stem,
    )
    stream.start()
    try:
        stream._on_file_event(  # noqa: SLF001
            stream_mod.FileEvent(
                path=str(session), event_type="modified", is_directory=False, timestamp=0.0
            )
        )
        _drain(stream)
        assert seen == []

        _write_session(session, 2, start=80)
        stream._on_file_event(  # noqa: SLF001
            stream_mod.FileEvent(
                path=str(session), event_type="modified", is_directory=False, timestamp=0.0
            )
        )
        _drain(stream)
        assert seen == [2], "只该推新长出来的那两条，历史一条都不许再推"
    finally:
        stream.stop()


def test_unwatched_session_is_never_processed(watch_dir):
    """没人在看的那场会话，事件当场丢——一个项目目录下能躺一千个会话文件。"""
    watched = watch_dir / "cccccccc-1111-2222-3333-444444444444.jsonl"
    other = watch_dir / "dddddddd-1111-2222-3333-444444444444.jsonl"

    stream = SessionStream(project_path="/tmp/proj", debounce_seconds=0.05)
    stream.start()
    try:
        stream.watch_session(watched.stem)
        _write_session(other, 4)
        stream._on_file_event(  # noqa: SLF001
            stream_mod.FileEvent(
                path=str(other), event_type="modified", is_directory=False, timestamp=0.0
            )
        )
        with stream._cv:  # noqa: SLF001
            assert str(other) not in stream._pending  # noqa: SLF001
    finally:
        stream.stop()


def test_watchdog_thread_is_not_blocked(watch_dir):
    """事件回调必须立刻返回。它跑在 watchdog 的**单线程**分发器上，堵在这里等于整个
    观察者停摆，后面排队的事件全被拖住——从前正是在这里睡 0.3 秒。"""
    session = watch_dir / "eeeeeeee-1111-2222-3333-444444444444.jsonl"
    _write_session(session, 2)
    stream = SessionStream(project_path="/tmp/proj", debounce_seconds=0.5)
    stream.start()
    try:
        stream.watch_session(session.stem)
        started = time.monotonic()
        for _ in range(20):
            stream._on_file_event(  # noqa: SLF001
                stream_mod.FileEvent(
                    path=str(session), event_type="modified", is_directory=False, timestamp=0.0
                )
            )
        elapsed = time.monotonic() - started
        assert elapsed < 0.2, f"二十次事件登记花了 {elapsed:.2f} 秒，回调里还有重活"
    finally:
        stream.stop()


def test_debounce_actually_coalesces(watch_dir):
    """安静期内的多次改动合并成一次处理。

    从前这条去抖一次都没生效过：睡在分发线程上时后续事件根本进不来，"睡醒了看看有没有
    更新的事件"永远不成立，于是每一次落盘都各睡一次、各整翻一遍文件。
    """
    session = watch_dir / "ffffffff-1111-2222-3333-444444444444.jsonl"
    _write_session(session, 1)

    processed: list[str] = []
    stream = SessionStream(project_path="/tmp/proj", debounce_seconds=0.25)
    original = stream._process_file  # noqa: SLF001

    def counting(path: str) -> None:
        processed.append(path)
        original(path)

    stream._process_file = counting  # type: ignore[method-assign]  # noqa: SLF001
    stream.start()
    try:
        stream.watch_session(session.stem)
        for _ in range(10):
            stream._on_file_event(  # noqa: SLF001
                stream_mod.FileEvent(
                    path=str(session), event_type="modified", is_directory=False, timestamp=0.0
                )
            )
            time.sleep(0.02)
        _drain(stream, timeout=2.0)
        assert len(processed) == 1, f"十次改动被处理了 {len(processed)} 次，去抖没生效"
    finally:
        stream.stop()


def test_stop_joins_worker(watch_dir):
    """停了就是停了：工作线程要收得回来，不能留一条常驻线程在后台空转。"""
    stream = SessionStream(project_path="/tmp/proj", debounce_seconds=0.05)
    stream.start()
    worker = stream._worker  # noqa: SLF001
    assert worker is not None and worker.is_alive()
    stream.stop()
    assert not worker.is_alive()
    assert threading.active_count() >= 1


def test_watch_dir_is_used_verbatim_when_given(tmp_path, monkeypatch):
    """给了目录就用它，不再由工作目录推算。

    推算那条路有个致命前提：先得读得出这场会话的工作目录。而会话开头躺的常常是模式、
    权限之类不带工作目录的旁挂记录——实测抽样 300 场里 60 场（20%）读不出来，那些会话的
    实时推送因此**一次都没启动过**，页面只能靠轮询兜底，切到后台连轮询都被节流。
    会话文件本来就躺在它该被监听的目录里，用它既不用读内容，也不经过一次有损的编码往返。
    """
    elsewhere = tmp_path / "someone-elses-place"
    elsewhere.mkdir()

    def explode(_p):  # noqa: ANN001
        raise AssertionError("给了 watch_dir 就不该再去推算目录")

    monkeypatch.setattr(stream_mod, "encode_project_path", explode)
    stream = SessionStream(
        project_path="/whatever/does/not/matter",
        watch_dir=elsewhere,
        debounce_seconds=0.05,
    )
    stream.start()
    try:
        assert stream._watch_dir == elsewhere  # noqa: SLF001
    finally:
        stream.stop()


@pytest.mark.parametrize("terminal_state", ["error", "completed", "cancelled"])
def test_terminal_session_skips_inactive_bookkeeping_steps(
    watch_dir, tmp_path, monkeypatch, caplog, terminal_state
):
    """#157: 终态会话追加非活跃记账增量（如 usage.tick）时跳过 record_session_step，不抛 ActionContractError。"""
    from frago.session.adapters import claude_code_records
    from frago.session.service import SessionOntologyService, SessionOntologyStore
    from frago.session.unified_record import UnifiedRecord

    sid = f"11111111-2222-3333-4444-{terminal_state[:12].ljust(12, '0')}"
    session = watch_dir / f"{sid}.jsonl"
    _write_session(session, 1)

    ont = SessionOntologyService(SessionOntologyStore(tmp_path / f"ont-{terminal_state}.json"))
    ont.ensure_managed_session(session_id=sid, agent_kernel_id="claude", origin="channel")
    if terminal_state == "error":
        ont.reconcile_session_lifecycle(
            sid, agent_kernel_id="claude", origin="channel", is_alive=False, observed_error="boom"
        )
    else:
        ont.terminate_agent_session(session_id=sid, terminal_status=terminal_state)

    before_rec = ont.get_session(sid)
    assert before_rec is not None
    assert before_rec.lifecycle_state == terminal_state
    before_steps = before_rec.step_count

    records = [
        UnifiedRecord(
            id="u-tick-1",
            session_id=sid,
            group_id="g1",
            seq=10,
            ts=1000.0,
            kind="usage.tick",
            payload={"tokens": 42},
        )
    ]
    monkeypatch.setattr(claude_code_records, "to_unified", lambda _p: list(records))

    stream = SessionStream(
        project_path="/tmp/proj",
        debounce_seconds=0.05,
        ontology_service=ont,
    )
    stream.watch_session(sid, watch_file=session)
    stream._preexisting = set()  # noqa: SLF001

    with caplog.at_level("ERROR", logger="frago.session.stream"):
        stream._process_file(str(session))  # noqa: SLF001

    assert caplog.records == []
    after_rec = ont.get_session(sid)
    assert after_rec is not None
    assert after_rec.lifecycle_state == terminal_state
    assert after_rec.step_count == before_steps


def test_terminal_session_reopens_and_records_when_active_work_arrives(
    watch_dir, tmp_path, monkeypatch, caplog
):
    """#157 回归保护：终态会话收到真实新一轮活跃工作（user.say）时仍正常 start_turn 并记步。"""
    from frago.session.adapters import claude_code_records
    from frago.session.service import SessionOntologyService, SessionOntologyStore
    from frago.session.unified_record import UnifiedRecord

    sid = "22222222-3333-4444-5555-666666666666"
    session = watch_dir / f"{sid}.jsonl"
    _write_session(session, 1)

    ont = SessionOntologyService(SessionOntologyStore(tmp_path / "ont-reopen.json"))
    ont.ensure_managed_session(session_id=sid, agent_kernel_id="claude", origin="channel")
    ont.terminate_agent_session(session_id=sid, terminal_status="completed")

    records = [
        UnifiedRecord(
            id="u-active-1",
            session_id=sid,
            group_id="g2",
            seq=20,
            ts=2000.0,
            kind="user.say",
            payload={"text": "继续下一轮", "is_tool_result": False},
        )
    ]
    monkeypatch.setattr(claude_code_records, "to_unified", lambda _p: list(records))

    stream = SessionStream(
        project_path="/tmp/proj",
        debounce_seconds=0.05,
        ontology_service=ont,
    )
    stream.watch_session(sid, watch_file=session)
    stream._preexisting = set()  # noqa: SLF001

    with caplog.at_level("ERROR", logger="frago.session.stream"):
        stream._process_file(str(session))  # noqa: SLF001

    assert caplog.records == []
    after_rec = ont.get_session(sid)
    assert after_rec is not None
    assert after_rec.lifecycle_state == "running"
    assert after_rec.step_count >= 1


class TestWaitingReasonOnTurnCompletion:
    """PM-RELEASE-20261221-ANSWERED-CARD-STATUS-1：三类流/Runner 在回合结束时准确区分 pending_decision_card 与 end_turn。"""

    def test_session_stream_sets_pending_decision_card_vs_end_turn_waiting_reason(
        self, watch_dir, tmp_path, monkeypatch
    ):
        from frago.session.adapters import claude_code_records
        from frago.session.adapters.kernel_adapters import TurnCompletionVerdict
        from frago.session.service import SessionOntologyService, SessionOntologyStore
        from frago.session.unified_record import UnifiedRecord

        ont = SessionOntologyService(SessionOntologyStore(tmp_path / "ont-wr.json"))

        sid_card = "33333333-4444-4555-8666-777777777771"
        sid_plain = "33333333-4444-4555-8666-777777777772"
        p_card = watch_dir / f"{sid_card}.jsonl"
        p_plain = watch_dir / f"{sid_plain}.jsonl"
        _write_session(p_card, 1)
        _write_session(p_plain, 1)

        ont.start_turn(sid_card, agent_kernel_id="claude", origin="web")
        ont.start_turn(sid_plain, agent_kernel_id="claude", origin="web")

        done_flag = {"done": False}

        class _FakeAdapter:
            def read_unified_records(self, sid: str, *, path=None):
                if sid == sid_card:
                    return [
                        UnifiedRecord(
                            id="r1",
                            session_id=sid,
                            group_id="g1",
                            seq=1,
                            ts=1000.0,
                            kind="agent.say",
                            payload={
                                "text": (
                                    "```answer-needed-by-human\n"
                                    "type: single-choice\n"
                                    "question: 选哪个？\n"
                                    "options:\n"
                                    "  - key: A\n"
                                    "    label: 方案A\n"
                                    "    effect: 立即执行\n"
                                    "```"
                                )
                            },
                        )
                    ]
                return [
                    UnifiedRecord(
                        id="r2",
                        session_id=sid,
                        group_id="g2",
                        seq=1,
                        ts=1000.0,
                        kind="agent.say",
                        payload={"text": "本轮处理完毕，请查收。"},
                    )
                ]

            def probe_turn_completion(self, _sid: str, *, path=None):
                return TurnCompletionVerdict(done=done_flag["done"], stop_reason="end_turn")

        monkeypatch.setattr(stream_mod, "get_kernel_session_adapter", lambda _fam: _FakeAdapter())
        monkeypatch.setattr(claude_code_records, "to_unified", lambda _p: [])

        stream = SessionStream(
            project_path="/tmp/proj",
            debounce_seconds=0.05,
            ontology_service=ont,
        )
        stream.watch_session(sid_card, watch_file=p_card)
        stream.watch_session(sid_plain, watch_file=p_plain)
        stream._preexisting = set()  # noqa: SLF001

        # 第一遍：回合尚未完成（建立 prev_done=False 基线）
        stream._process_file(str(p_card))  # noqa: SLF001
        stream._process_file(str(p_plain))  # noqa: SLF001

        # 第二遍：回合翻面为 done=True
        done_flag["done"] = True
        stream._process_file(str(p_card))  # noqa: SLF001
        stream._process_file(str(p_plain))  # noqa: SLF001

        rec_card = ont.get_session(sid_card)
        rec_plain = ont.get_session(sid_plain)
        assert rec_card is not None
        assert rec_card.lifecycle_state == "awaiting_input"
        assert rec_card.waiting_reason == "pending_decision_card"

        assert rec_plain is not None
        assert rec_plain.lifecycle_state == "awaiting_input"
        assert rec_plain.waiting_reason == "end_turn"

    def test_opencode_stream_sets_pending_decision_card_vs_end_turn_waiting_reason(
        self, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace

        from frago.session import opencode_stream as oc_mod
        from frago.session.opencode_stream import OpencodeStream
        from frago.session.service import SessionOntologyService, SessionOntologyStore
        from frago.session.unified_record import UnifiedRecord

        ont = SessionOntologyService(SessionOntologyStore(tmp_path / "ont-oc-wr.json"))
        sid_card = "ses_waiting_card_001"
        sid_plain = "ses_waiting_plain_002"
        ont.start_turn(sid_card, agent_kernel_id="opencode", origin="web")
        ont.start_turn(sid_plain, agent_kernel_id="opencode", origin="web")

        done_flag = {"done": False}
        records_by_sid = {
            sid_card: [
                UnifiedRecord(
                    id="oc1",
                    session_id=sid_card,
                    group_id="g1",
                    seq=1,
                    ts=1000.0,
                    kind="agent.say",
                    payload={
                        "text": (
                            "```answer-needed-by-human\n"
                            "type: single-choice\n"
                            "question: 是否继续？\n"
                            "options:\n"
                            "  - key: A\n"
                            "    label: 继续\n"
                            "    effect: 继续执行\n"
                            "```"
                        )
                    },
                )
            ],
            sid_plain: [
                UnifiedRecord(
                    id="oc2",
                    session_id=sid_plain,
                    group_id="g2",
                    seq=1,
                    ts=1000.0,
                    kind="agent.say",
                    payload={"text": "普通结束回复。"},
                )
            ],
        }

        monkeypatch.setattr(oc_mod, "_safe_translate", lambda sid: list(records_by_sid[sid]))
        monkeypatch.setattr(
            oc_mod,
            "latest_turn",
            lambda _sid: SimpleNamespace(done=done_flag["done"]),
        )

        stream = OpencodeStream(ontology_service=ont)
        stream.watch_session(sid_card)
        stream.watch_session(sid_plain)

        # 首轮对齐 prev_done=False
        stream._process_session(sid_card)  # noqa: SLF001
        stream._process_session(sid_plain)  # noqa: SLF001

        # 翻面 done=True
        done_flag["done"] = True
        stream._process_session(sid_card)  # noqa: SLF001
        stream._process_session(sid_plain)  # noqa: SLF001

        rec_card = ont.get_session(sid_card)
        rec_plain = ont.get_session(sid_plain)
        assert rec_card is not None
        assert rec_card.lifecycle_state == "awaiting_input"
        assert rec_card.waiting_reason == "pending_decision_card"

        assert rec_plain is not None
        assert rec_plain.lifecycle_state == "awaiting_input"
        assert rec_plain.waiting_reason == "end_turn"

    def test_coreagent_runner_sets_pending_decision_card_vs_end_turn_waiting_reason(
        self, tmp_path, monkeypatch
    ):
        import io
        from types import SimpleNamespace

        from frago.server.services import coreagent_runner, workbench_queue
        from frago.session.service import SessionOntologyService
        from frago.session.store import SessionOntologyStore

        store = SessionOntologyStore(store_path=tmp_path / "ont-core-wr.json")
        svc = SessionOntologyService(store=store)
        monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)
        monkeypatch.setattr(workbench_queue, "schedule_auto_inject_after_settle", lambda *_a, **_k: None)

        sid_card = "core_wr_card_001"
        sid_plain = "core_wr_plain_002"
        t1 = svc.start_turn(sid_card, agent_kernel_id="coreagent", origin="web")
        t2 = svc.start_turn(sid_plain, agent_kernel_id="coreagent", origin="web")

        monkeypatch.setattr(
            coreagent_runner,
            "_coreagent_has_unanswered_card",
            lambda sid: sid == sid_card,
        )

        for sid, onto_seq in ((sid_card, t1.turn_seq), (sid_plain, t2.turn_seq)):
            fake_stdout = io.StringIO(
                json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok"})
                + "\n"
            )
            sess = coreagent_runner._Session(
                session_id=sid,
                cwd=str(tmp_path),
                state="busy",
                proc=SimpleNamespace(stdout=fake_stdout),
                in_flight=1,
                turn_seq=1,
                in_flight_turns=[1],
                onto_turn_seqs={1: onto_seq},
            )
            coreagent_runner._read_loop(sess)

        rec_card = store.get(sid_card)
        rec_plain = store.get(sid_plain)
        assert rec_card is not None
        assert rec_card.lifecycle_state == "awaiting_input"
        assert rec_card.waiting_reason == "pending_decision_card"

        assert rec_plain is not None
        assert rec_plain.lifecycle_state == "awaiting_input"
        assert rec_plain.waiting_reason == "end_turn"


