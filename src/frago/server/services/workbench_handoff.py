"""会话页「交接到新会话」—— 任何时候都可以把当前会话交给一场新会话接着做。

## 现象先说

无论是上下文变长、想换一场清爽的对话、还是会话仍在运行/等待确认中想分出干净接续，
人都可能随时想换一场接着干，但新会话什么都不知道：这件事是什么、做到哪了、停在哪、
改过哪些文件。从前人只能自己写一段交代，或者让旧会话再费力写一份交接。

这里用**已经现成的材料**直接拼出新会话的第一句话，不再问任何模型：

| 段落 | 出处 |
|---|---|
| 这场在做什么 / 已经发生的事 / 停在哪 / 等人拍板的事 | 右栏旁路 AI 每轮写的槽位文件 |
| 人的原话（最近几句，逐字） | 会话记录 |
| 原会话最后一段回复（逐字） | 会话记录 |
| 动过的文件 | 会话记录里写文件那一类工具调用的目标路径 |

人的原话与最后一段回复一律逐字给：目标和约束最准的出处是人说过的话，停在哪一步最准的
出处是 agent 最后说的话，经过模型转述都会走样。

**只给回原话的办法，不复述整场。** 换场就是为了躲开那三十多万 token，把它们搬进新会话
等于白换。新会话需要细节时，自己按会话编号回去翻。

## 新会话起在哪

同一家 agent、同一个目录——判法与「对着这场会话发话」完全相同
（:func:`~frago.server.services.session_send.resolve_target`），NEVER 另写一份：同一场
会话两条路判出两个目录，新会话就会在另一个仓库里接手。

## 两场各叫什么

交接之后左栏并排两场说同一件事的会话。原会话改叫「甲 #1」，新会话叫「甲 #2」，名字只写进
frago 自己的名字表（:mod:`~frago.server.services.workbench_titles`），档案不动。

分层：服务层。可以 import ``session/``，NEVER import ``cli/``。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from frago.server.services import (
    session_observer,
    session_send,
    workbench_new_session,
    workbench_titles,
)
from frago.session import record_reader, session_origin
from frago.session.unified_record import UnifiedRecord

logger = logging.getLogger(__name__)

#: 人的原话最多带几句。
HUMAN_KEEP = 5
#: 单句人话最多带多少字。人偶尔贴进来一整份日志，全带上会把交接本身撑成下一个长上下文。
HUMAN_CLIP = 1500
#: 最后一段回复最多带多少字。
LAST_REPLY_CLIP = 2000
#: 「已经发生的事」带最近几条。
HAPPENED_KEEP = 8
#: 动过的文件最多列几个。
FILES_KEEP = 30
#: 往回翻记录时一页多少条、最多翻几页。人的原话可能在很早之前——agent 一轮干上百个工具
#: 调用很常见——但一场会话不必全翻：翻满这么多还凑不够就用已经凑到的。
PAGE = record_reader.MAX_LIMIT
MAX_PAGES = 8

#: 家族在第一句话里的叫法。
_FAMILY_LABEL = {
    "claude-code": "Claude Code",
    "codex": "codex",
    "opencode": "opencode",
    "coreagent": "CoreAgent",
    "agy": "agy",
}

#: 写文件的工具把目标路径放在这几个参数里（三家各有各的写法）。
_PATH_KEYS = ("file_path", "filePath", "path", "notebook_path")
#: codex 的 apply_patch 没有路径参数，路径写在补丁正文里。
_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.MULTILINE)
#: Claude Code 输入框里「第 N 张粘贴的图」的写法。见 :func:`strip_image_refs`。
_IMAGE_REF = re.compile(r"\[Image #\d+\]")


class HandoffUnavailable(LookupError):
    """这场会话交接不了（还没有任何记录）。服务层据此回 409。"""


class HandoffInProgress(RuntimeError):
    """这场会话此刻正在交接中，不能并发重复发起。服务层据此回 409。"""


_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_SESSIONS: set[str] = set()


def acquire_handoff(session_id: str) -> None:
    """为单场会话占位，防止并发重复提交同时起多场新会话。"""
    key = session_id.strip()
    with _INFLIGHT_LOCK:
        if key in _INFLIGHT_SESSIONS:
            raise HandoffInProgress(f"会话 {session_id} 正在交接中，请稍候，勿重复提交")
        _INFLIGHT_SESSIONS.add(key)


def release_handoff(session_id: str) -> None:
    """释放单场会话的交接占位。无论成功或失败都必须在 finally 里调用。"""
    key = session_id.strip()
    with _INFLIGHT_LOCK:
        _INFLIGHT_SESSIONS.discard(key)


@dataclass(frozen=True)
class Handoff:
    """一次交接：新会话由哪一家、在哪个目录起，第一句话是什么。"""

    agent_type: str
    cwd: str
    text: str


def compose(session_id: str) -> Handoff:
    """拼出交接给新会话的第一句话。

    抛 :class:`~frago.session.record_reader.UnknownSessionFamily`（编号不属于任何一家）、
    ``session_send`` 那几种判不出落点的异常（记录没了、问不出目录、这一家接不上话），以及
    :class:`HandoffUnavailable`（这场会话还没有记录，没有东西可交接）。
    """
    record_reader.detect_family(session_id)
    target = session_send.resolve_target(session_id)
    if target.is_new or not target.cwd:
        raise HandoffUnavailable(f"会话 {session_id} 还没有任何记录，没有东西可交接")

    slots = _load_slots(session_id, target.family)
    records = _recent_records(session_id)
    text = render(
        session_id=session_id,
        family=target.family,
        cwd=target.cwd,
        slots=slots,
        humans=human_lines(records),
        last_reply=last_reply(records),
        files=touched_files(records),
    )
    return Handoff(agent_type=target.agent_type, cwd=target.cwd, text=text)


#: 编号要等认领的那两家，最多等多久给新会话起名。首轮本身的上限是十分钟，认领远早于它。
CLAIM_WAIT_S = 600.0
CLAIM_POLL_S = 1.0


def current_title(session_id: str) -> str:
    """原会话此刻在左栏叫什么：起过名的用起过的，否则用清单里那个标题。"""
    named = workbench_titles.load().get(session_id)
    if named:
        return named
    for card in record_reader.list_sessions():
        if card.session_id == session_id:
            return card.title
    return session_id[:8]


def record_handoff_relation(
    parent_session_id: str,
    child_session_id: str,
    *,
    agent_type: str = "",
    cwd: str = "",
    prompt_head: str = "",
) -> bool:
    """往会话关系账里记一条交接关系（``kind="handoff"``）。"""
    return session_origin.record_relation(
        kind="handoff",
        child_session_id=child_session_id,
        parent_session_id=parent_session_id,
        agent_type=agent_type,
        cwd=cwd,
        prompt_head=prompt_head,
    )


def name_pair(
    session_id: str,
    launch: workbench_new_session.PendingLaunch,
    *,
    handoff: Handoff | None = None,
) -> tuple[str, str]:
    """给交接的两场各起一个带序号的名字，并记下交接关系，回 ``(原会话的名字, 新会话的名字)``。

    起名失败不拦交接：新会话已经起来了，名字只是让人分得清，写不进去就照旧叫原来的名字。
    """
    old_title, new_title = workbench_titles.numbered_pair(current_title(session_id))
    agent_type = handoff.agent_type if handoff else launch.agent_type
    cwd = handoff.cwd if handoff else launch.cwd
    if launch.session_id:
        record_handoff_relation(
            session_id,
            launch.session_id,
            agent_type=agent_type,
            cwd=cwd,
            prompt_head=new_title,
        )
    try:
        workbench_titles.set_title(session_id, old_title)
        if launch.session_id:
            workbench_titles.set_title(launch.session_id, new_title)
        else:
            threading.Thread(
                target=_name_when_claimed,
                args=(launch.handle, new_title, session_id, agent_type, cwd),
                name=f"webui-handoff-name-{launch.handle[:12]}",
                daemon=True,
            ).start()
    except (OSError, ValueError):
        logger.warning("交接时给会话起名失败（%s）", session_id, exc_info=True)
    return old_title, new_title


def _name_when_claimed(
    handle: str,
    title: str,
    parent_session_id: str | None = None,
    agent_type: str = "",
    cwd: str = "",
) -> None:
    """等认领到新会话的编号再起名并补记交接关系。首轮跑完还没认到就算了——那一场多半没起来。"""
    deadline = time.monotonic() + CLAIM_WAIT_S
    while time.monotonic() < deadline:
        launch = workbench_new_session.status(handle)
        if launch is None:
            return
        if launch.session_id:
            if parent_session_id:
                record_handoff_relation(
                    parent_session_id,
                    launch.session_id,
                    agent_type=agent_type or launch.agent_type,
                    cwd=cwd or launch.cwd,
                    prompt_head=title,
                )
            try:
                workbench_titles.set_title(launch.session_id, title)
            except (OSError, ValueError):
                logger.warning("给新会话 %s 起名失败", launch.session_id, exc_info=True)
            return
        if launch.finished:
            return
        time.sleep(CLAIM_POLL_S)


def _load_slots(session_id: str, family: str) -> dict[str, Any]:
    """右栏的槽位。没有（旁路 AI 没配连接、没跑过、或者这一家不归它管）就是空的一份。"""
    try:
        directory = session_observer.session_dir(session_id, family)
    except KeyError:
        return session_observer.empty_slots(session_id, family)
    return session_observer.load_slots(directory, session_id, family)


def _recent_records(session_id: str) -> list[UnifiedRecord]:
    """从尾巴往回翻，直到凑够人的原话或翻满 :data:`MAX_PAGES` 页。按物理序从旧到新。"""
    records = list(record_reader.read_records(session_id, limit=PAGE, tail=True))
    pages = 1
    while (
        records
        and records[0].seq > 0
        and pages < MAX_PAGES
        and len(human_lines(records)) < HUMAN_KEEP
    ):
        first = records[0].seq
        start = max(0, first - PAGE)
        older = record_reader.read_records(session_id, after=start, limit=first - start)
        older = [r for r in older if r.seq < first]
        if not older:
            break
        records = older + records
        pages += 1
    return records


def human_lines(records: Sequence[UnifiedRecord]) -> list[str]:
    """最近几句人亲口说的话，从旧到新。工具结果、唤醒词、hook 注入都不算。"""
    said = [
        text.strip()
        for text in (session_observer.human_text(r) for r in records if not r.agent_path)
        if text and text.strip()
    ]
    return [_clip(text, HUMAN_CLIP) for text in said[-HUMAN_KEEP:]]


def last_reply(records: Sequence[UnifiedRecord]) -> str:
    """主会话最后一段有字的 agent 回复。子 agent 说的话不算——那是它交回来的中间结果。"""
    for record in reversed(records):
        if record.kind != "agent.say" or record.agent_path:
            continue
        text = record.payload.get("text")
        if isinstance(text, str) and text.strip():
            return _clip(text.strip(), LAST_REPLY_CLIP)
    return ""


def touched_files(records: Sequence[UnifiedRecord]) -> list[str]:
    """写过的文件，去重，按最后一次写的先后排，最近写的在最后。"""
    seen: dict[str, None] = {}
    for record in records:
        if record.kind != "tool.call" or record.payload.get("tool_family") != "file-write":
            continue
        for path in _write_targets(record.payload.get("args")):
            seen.pop(path, None)
            seen[path] = None
    return list(seen)[-FILES_KEEP:]


def _write_targets(args: Any) -> list[str]:
    if isinstance(args, dict):
        for key in _PATH_KEYS:
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                return [value.strip()]
        args = json.dumps(args, ensure_ascii=False).replace("\\n", "\n")
    if isinstance(args, str):
        return [m.strip() for m in _PATCH_FILE.findall(args)]
    return []


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…（后略）"


def render(
    *,
    session_id: str,
    family: str,
    cwd: str,
    slots: dict[str, Any],
    humans: Sequence[str],
    last_reply: str,
    files: Sequence[str],
) -> str:
    """拼第一句话。哪一段没有材料就整段不写，NEVER 留一个空标题让新会话去猜。"""
    label = _FAMILY_LABEL.get(family, family)
    parts = [
        f"你接手会话 {session_id}（{label}，目录 {cwd}）。"
        "从这里换到新会话接着聊。下面是原会话的现状，读完记住就行。\n\n"
        "**现在不要做任何事**：不跑命令、不读文件、不翻原会话。只回一句「已接手，等你下一句」，"
        "然后停下。\n\n"
        "**人发来下一句之后**：\n"
        "1. 把它当成原会话的下一句来接，不要当成新话题从头问起。\n"
        "2. 起点就是下面「停在哪」和「原会话最后一段回复」：原会话停在那一步，你从那一步往下走。\n"
        "3. 如果「等人拍板的事」有内容，人这一句多半就是在答它，按他的答复接着做。\n"
        "4. 人的话里指到原会话的内容（「刚才那个报错」「那张截图」），先对照下面的材料；"
        "材料里没有，再回原会话按需翻。"
    ]

    anchor = slots.get("anchor")
    anchor_text = anchor.get("text") if isinstance(anchor, dict) else None
    if isinstance(anchor_text, str) and anchor_text.strip():
        parts.append(f"## 这场在做什么\n{anchor_text.strip()}")

    happened = [
        h.strip() for h in (slots.get("happened") or []) if isinstance(h, str) and h.strip()
    ]
    if happened:
        recent = happened[-HAPPENED_KEEP:]
        lines = "\n".join(f"- {h}" for h in recent)
        parts.append(f"## 已经发生的事（最近 {len(recent)} 条）\n{lines}")

    tail = slots.get("tail")
    tail_text = tail.get("text") if isinstance(tail, dict) else None
    if isinstance(tail_text, str) and tail_text.strip():
        kind = "产出" if tail.get("kind") == session_observer.TAIL_OUTPUT else "此刻"
        parts.append(f"## 停在哪\n（{kind}）{tail_text.strip()}")

    decision = str(slots.get("decision") or "").strip()
    if decision:
        parts.append(f"## 等人拍板的事\n{decision}")

    if humans:
        quoted = "\n\n".join(f'"""\n{h}\n"""' for h in humans)
        parts.append(f"## 人的原话（最近 {len(humans)} 句，逐字，从旧到新）\n{quoted}")

    if last_reply:
        parts.append(f'## 原会话最后一段回复（逐字）\n"""\n{last_reply}\n"""')

    if files:
        parts.append("## 动过的文件\n" + "\n".join(f"- {f}" for f in files))

    parts.append("## 之后需要细节时回原话\n" + lookup_hint(session_id) + "——换场就是为了躲开它。")
    return strip_image_refs("\n\n".join(parts))


def lookup_hint(session_id: str) -> str:
    """告诉新会话怎么回原会话翻记录。交接与分支（``workbench_branch``）共用这一句，
    NEVER 各写一份——翻法改了，两处得一起跟着改。"""
    return (
        f"`frago session show {session_id} --steps`（查不到就先 `frago session sync`），"
        '或 `frago session search "<一句话>"`。原话里附过的图也在那里。只按需翻，'
        "不要整场读进来"
    )


def strip_image_refs(text: str) -> str:
    """把 ``[Image #N]`` 换成一句说明。

    投进新会话的第一句话是当成人的输入送过去的。Claude Code 会把输入里的 ``[Image #N]``
    认成「附上第 N 张粘贴的图」，真的挂上图（2026-09-24 实测，挂上的是新会话那边编号对得上
    的图，不是原话里那张）。图不随交接、分支带过去：新会话要看，自己回原会话翻。
    """
    return _IMAGE_REF.sub("（这里附了图）", text)


#: 渠道自动/手动换场交接制品字符硬上限（对齐 ChannelSessionRolloverPolicy.handoff_artifact_max_chars）。
CHANNEL_HANDOFF_MAX_CHARS = 12_000
_CHANNEL_HANDOFF_HEADER = (
    "【前情衔接（内部上下文，严禁向用户播报换场/代际/编号）】\n"
    "以下是同一对话上一阶段的核心上下文。读完记住即可，直接回应本轮用户消息；"
    "需要细节时按末尾指针按需回查，不要整场读取。"
)


def _format_pending_decisions(
    pending_decisions: Sequence[Mapping[str, Any] | str],
) -> list[str]:
    lines: list[str] = []
    for item in pending_decisions:
        if isinstance(item, str):
            clean = item.strip()
            if clean:
                lines.append(f"- {clean}")
        elif isinstance(item, Mapping):
            pid = str(item.get("proposal_id") or item.get("id") or "").strip()
            q = str(
                item.get("question")
                or item.get("title")
                or item.get("summary")
                or ""
            ).strip()
            st = str(item.get("status") or "pending").strip()
            label = f"[{pid}] " if pid else ""
            if q:
                lines.append(f"- {label}{q}（{st}）")
            elif pid:
                lines.append(f"- {label}待决事项（{st}）")
    return lines


def _safe_load_channel_slots_and_records(
    session_id: str,
    records: Sequence[UnifiedRecord] | None,
) -> tuple[dict[str, Any], list[UnifiedRecord]]:
    """无侵入读取已有槽位与会话记录（缺失转录时不报错，保留回查指针兜底）。"""
    clean_sid = (session_id or "").strip()
    slots: dict[str, Any] = {}
    if clean_sid:
        try:
            family = record_reader.detect_family(clean_sid)
            slots = _load_slots(clean_sid, family)
        except Exception:  # noqa: BLE001
            slots = {}
    if records is not None:
        return slots, list(records)
    if not clean_sid:
        return slots, []
    try:
        return slots, _recent_records(clean_sid)
    except Exception:  # noqa: BLE001
        return slots, []


def _clip_to_budget(text: str, budget: int) -> tuple[str, bool]:
    if budget <= 0:
        return "", bool(text)
    if len(text) <= budget:
        return text, False
    suffix = "…（已按预算截断）"
    if budget <= len(suffix):
        return text[:budget], True
    return text[: budget - len(suffix)].rstrip() + suffix, True


def compose_channel_handoff(
    session_id: str,
    *,
    conv_key: str,
    generation_from: int,
    generation_to: int,
    pending_decisions: Sequence[Mapping[str, Any] | str] = (),
    carry_context: bool = True,
    core_constraints: Sequence[str] = (),
    recent_conclusions: Sequence[str] = (),
    records: Sequence[UnifiedRecord] | None = None,
    max_chars: int = CHANNEL_HANDOFF_MAX_CHARS,
) -> dict[str, Any]:
    """100% 零 LLM 确定性拼装渠道换代 ``SessionHandoffArtifact``（硬封顶 ``<= 12,000`` 字符）。

    优先级保留顺序：
    1. 核心约束（``core_constraints`` + ``anchor`` 槽位）
    2. 近期结论与待决（``recent_conclusions`` + ``happened``/``tail``/``decision`` + ``pending_decisions``）
    3. 末 5 轮原话（最近 5 句人类原话 + 最后一段助手回复）
    4. 关键文件路径（``touched_files``）
    5. ``frago session show/search`` 回查指针（恒定保留）

    严禁包含 WebUI 手动交接的「已接手，等你下一句 / 请停下」阻塞话术。
    """
    clean_sid = str(session_id or "").strip()
    clean_conv = str(conv_key or "").strip()
    safe_conv = re.sub(r"[^A-Za-z0-9_-]+", "_", clean_conv)[-24:] or "conv"
    handoff_id = f"ho-{safe_conv}-g{generation_from}to{generation_to}-{uuid.uuid4().hex[:8]}"
    created_at = int(time.time())

    if not carry_context:
        return {
            "handoff_id": handoff_id,
            "conv_key": clean_conv,
            "from_session_id": clean_sid,
            "generation_from": int(generation_from),
            "generation_to": int(generation_to),
            "carry_context": False,
            "content": "",
            "char_count": 0,
            "truncated": False,
            "sections": [],
            "llm_calls": 0,
            "created_at": created_at,
        }

    cap = min(max(1, int(max_chars)), CHANNEL_HANDOFF_MAX_CHARS)
    slots, loaded_records = _safe_load_channel_slots_and_records(clean_sid, records)

    # 1. 核心约束
    constraint_lines: list[str] = [
        f"- {c.strip()}" for c in core_constraints if isinstance(c, str) and c.strip()
    ]
    anchor = slots.get("anchor")
    anchor_text = anchor.get("text") if isinstance(anchor, dict) else None
    if isinstance(anchor_text, str) and anchor_text.strip():
        constraint_lines.append(f"- 当前主线：{anchor_text.strip()}")
    sec_constraints = (
        ("constraints", "## 核心约束\n" + "\n".join(constraint_lines))
        if constraint_lines
        else None
    )

    # 2. 近期结论与待决
    conclusion_lines: list[str] = [
        f"- {c.strip()}" for c in recent_conclusions if isinstance(c, str) and c.strip()
    ]
    happened = [
        h.strip() for h in (slots.get("happened") or []) if isinstance(h, str) and h.strip()
    ]
    for item in happened[-HAPPENED_KEEP:]:
        conclusion_lines.append(f"- {item}")
    tail = slots.get("tail")
    tail_text = tail.get("text") if isinstance(tail, dict) else None
    if isinstance(tail_text, str) and tail_text.strip():
        kind = "产出" if tail.get("kind") == session_observer.TAIL_OUTPUT else "停点"
        conclusion_lines.append(f"- （{kind}）{tail_text.strip()}")
    slot_decision = str(slots.get("decision") or "").strip()
    if slot_decision:
        conclusion_lines.append(f"- 待拍板：{slot_decision}")
    conclusion_lines.extend(_format_pending_decisions(pending_decisions))
    sec_conclusions = (
        ("conclusions_and_pending", "## 近期结论与待决\n" + "\n".join(conclusion_lines))
        if conclusion_lines
        else None
    )

    # 3. 末 5 轮原话与最后一段回复
    humans = human_lines(loaded_records)
    reply_text = last_reply(loaded_records)
    turn_parts: list[str] = []
    if humans:
        quoted = "\n\n".join(f'"""\n{h}\n"""' for h in humans)
        turn_parts.append(f"### 末 {len(humans)} 轮用户原话（从旧到新）\n{quoted}")
    if reply_text:
        turn_parts.append(f'### 上一阶段最后回复\n"""\n{reply_text}\n"""')
    sec_turns = (
        ("recent_turns", "## 末 5 轮原话\n" + "\n\n".join(turn_parts))
        if turn_parts
        else None
    )

    # 4. 关键文件路径
    files = touched_files(loaded_records)
    sec_files = (
        ("key_files", "## 关键文件路径\n" + "\n".join(f"- {f}" for f in files))
        if files
        else None
    )

    # 5. 回查指针（恒定保留）
    pointer_sid = clean_sid or clean_conv
    pointer_body = "## 按需回查指针\n" + lookup_hint(pointer_sid)
    sec_pointer = ("lookup_pointer", pointer_body)

    # 先锁定头部与回查指针的最小预算，再按优先级填满剩余额度
    header_text = strip_image_refs(_CHANNEL_HANDOFF_HEADER)
    pointer_text = strip_image_refs(sec_pointer[1])
    sep = "\n\n"

    ordered_optional = [
        sec for sec in (sec_constraints, sec_conclusions, sec_turns, sec_files) if sec is not None
    ]
    truncated = False
    chosen_blocks: list[tuple[str, str]] = [("header", header_text)]
    fixed_pointer_reserve = len(sep) + len(pointer_text)
    if len(header_text) + fixed_pointer_reserve > cap:
        # 极端小 max_chars 兜底
        combined = strip_image_refs(f"{header_text}{sep}{pointer_text}")
        clipped, _ = _clip_to_budget(combined, cap)
        return {
            "handoff_id": handoff_id,
            "conv_key": clean_conv,
            "from_session_id": clean_sid,
            "generation_from": int(generation_from),
            "generation_to": int(generation_to),
            "carry_context": True,
            "content": clipped,
            "char_count": len(clipped),
            "truncated": len(clipped) < len(combined),
            "sections": ["header", "lookup_pointer"],
            "llm_calls": 0,
            "created_at": created_at,
        }

    used = len(header_text) + fixed_pointer_reserve
    for sec_name, sec_raw in ordered_optional:
        sec_clean = strip_image_refs(sec_raw)
        remaining = cap - used - len(sep)
        if remaining <= 0:
            truncated = True
            continue
        if len(sec_clean) <= remaining:
            chosen_blocks.append((sec_name, sec_clean))
            used += len(sep) + len(sec_clean)
        else:
            clipped, was_clipped = _clip_to_budget(sec_clean, remaining)
            if clipped:
                chosen_blocks.append((sec_name, clipped))
                used += len(sep) + len(clipped)
            truncated = truncated or was_clipped

    chosen_blocks.append(sec_pointer[0:1] + (pointer_text,))
    content = sep.join(body for _, body in chosen_blocks)
    if len(content) > cap:
        content, _ = _clip_to_budget(content, cap)
        truncated = True

    return {
        "handoff_id": handoff_id,
        "conv_key": clean_conv,
        "from_session_id": clean_sid,
        "generation_from": int(generation_from),
        "generation_to": int(generation_to),
        "carry_context": True,
        "content": content,
        "char_count": len(content),
        "truncated": truncated,
        "sections": [name for name, _ in chosen_blocks],
        "llm_calls": 0,
        "created_at": created_at,
    }
