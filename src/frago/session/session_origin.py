"""会话的出身：这场是人自己开的，还是 frago 派出去干活的 worker，以及谁派的。

左栏清单里本机有两千多场会话，其中一千五百场是 frago 起的 worker。它们与人自己开的
会话混在同一列里，一眼看过去分不出哪一场是自己刚才在谈的——这个模块负责把这件事判出来，
判据有三条，从确定到推断：

1. **起 worker 那一刻记下的账**（``LAUNCH_LEDGER``）。``frago agent`` 每派一次活就写一条，
   里面既有子会话的编号，也有派活的那场会话的编号。这一条是往后新起的会话的正路，
   父子关系是当场记的，不是事后猜的。

2. **旧会话记录里派活留下的痕迹**（``PARENT_SCAN_CACHE``）。主 agent 是在自己的会话里敲的
   ``frago agent``，那几条命令与它们的回显原样躺在主会话的记录文件里。所以第 1 条上线之前
   的那些旧会话，父子关系仍能从记录里捞回来。这一趟要扫整个会话库，故按天缓存——它只服务
   历史，新起的会话走第 1 条。

   **派活有两条路，两条都要认。** 一次性那条（``frago agent <任务>``）在回显里报出新会话的
   编号；常驻那条（``frago agent start --name w1``，再 ``frago agent send w1``）只回一个名字，
   编号是从**名字**推出来的。只认前者的代价是实测出来的：某场调研会话先用一次性路径起了 7 个
   worker 全部启动失败，随后改用常驻路径起了 14 个并全部跑完——只认回显的话，那 14 场一个都
   挂不上，界面上看起来就是"这场只派过一个 worker"，与人的记忆正相反。

   常驻会话的名字是全局的（谁都可以叫 ``w1``），所以同一个名字可能被好几场主会话用过。
   这种时候认**最近活动的那一场**：那正是它当前的主人，也是人打开清单时期待看到的关系。

3. **会话编号的形状**。frago 起 worker 时不让 claude 自己分配编号，而是拿 frago 那一侧的
   编号经一个固定命名空间派生，派生出来的是第 5 版 UUID；人在终端敲 ``claude``、或在页面上
   新建会话，拿到的都是第 4 版。本机实测 1507 : 627，且第 5 版的那一批没有一场带 slug
   （slug 只发给 claude 自己分配编号的会话）。这一条认不出"谁派的活"，只认得出"这不是人开的"。

三条的关系是补充而非替代：第 3 条覆盖面最广但只答一半问题，第 1、2 条答得全但各有各的
覆盖边界。**认不出来一律当人开的**——把一场人自己谈了半天的会话折进 worker 堆里，比多显示
几场 worker 糟得多。

编号形状这一条只对 Claude Code 成立。codex 与 opencode 的会话编号是它们自己分配、frago
事后认领的，形状上与人开的会话没有区别，所以那两家只认第 1、2 条记下的账。

## 关系种类

第 1 条那本账起初只记「谁派了谁」，后来升级成一本通用的**会话关系账**：每条多记一项
``kind``，说明子会话是怎么从父会话里出来的（spec 20260928-webui-session-branch）。

- ``dispatch`` **派活**：``frago agent`` 派出去的 worker。子会话算 worker。
- ``branch`` **分支**：人在会话页圈一段原文、起一场新会话去处理旁支问题。那一场是人亲自
  在谈的，子会话**算人开的**——它等你时照样该挂进「等你」，只是在左栏折到原会话下面。
  分支另记从主线哪段原文分出去（``anchor``）、人写的那句话（``note``）与收口状态
  （``closed_at`` / ``closed_by``）。
- ``handoff`` **交接**：留位，只在读取侧认得，眼下没有写入方。

**老账照读。** 升级之前写下的记录没有 ``kind``，一律当 ``dispatch``——那时账上只有派活
这一种。读不懂的单条（种类不认得、编号不是字符串）跳过，NEVER 让整份清单取不出来。
第 2 条扫描出来的关系一律算派活，判据不变。

左栏折叠要的父会话由 ``dispatch`` 与 ``branch`` 两种一起给出；出身只有 ``dispatch``
的子会话算 worker。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

from frago.ontology.runtime import normalize_session_origin
from frago.session import coreagent_store
from frago.session.claude_sessions import CLAUDE_PROJECTS_DIR
from frago.session.store import SessionOntologyRecord, get_default_session_store

logger = logging.getLogger(__name__)

__all__ = [
    "LAUNCH_LEDGER",
    "PARENT_SCAN_CACHE",
    "OriginIndex",
    "RelationKind",
    "SessionOrigin",
    "SessionRelation",
    "clear_cache",
    "close_relation",
    "find_relation",
    "is_worker_shape",
    "load_origin_index",
    "parent_from_env",
    "record_attributed_dispatch",
    "record_dispatch",
    "record_launch",
    "record_relation",
]

# 出身三档：人自己开的、frago 派出去的 worker、以及定时排程（schedule）。
# 判不出来仍一律落到 ``human``，理由见模块开头。
SessionOrigin = Literal["human", "worker", "schedule"]

# 子会话是怎么从父会话里出来的。见模块开头「关系种类」。
RelationKind = Literal["dispatch", "branch", "handoff", "clone"]
RELATION_KINDS: tuple[str, ...] = ("dispatch", "branch", "handoff", "clone")

# 收口的两种来路：分支会话里「带回主线」，或主线那段原文上手动标记。
CloseBy = Literal["bring-back", "manual"]
CLOSE_BY: tuple[str, ...] = ("bring-back", "manual")

# 与会话索引同一个落点：它们服务的是同一张页面，清缓存时人找一个地方就够了。
CACHE_DIR = Path.home() / ".frago" / "workbench"

# 起 worker 那一刻写的账。
LAUNCH_LEDGER = CACHE_DIR / "agent-launches.json"
_DEFAULT_LAUNCH_LEDGER = LAUNCH_LEDGER

# 从旧会话记录里捞回来的父子关系。
PARENT_SCAN_CACHE = CACHE_DIR / "agent-parent-scan.json"

# 账本留多少条。一条一百来字节，四千条不到半兆；再老的会话早被 claude 滚删了，
# 留着也对不上任何一个会话文件。
LEDGER_LIMIT = 4000

# 整库全扫多久重来一次。一趟是在整个会话库上跑一次 ripgrep（本机 5.2 GB、2.2 秒）。
SCAN_MAX_AGE_S = 24 * 3600

# 两次全扫之间，多久补一次增量。**关系不能落后太多**：人一直在用，会话一直在新建，
# 一天才认一次等于清单上那几行关系永远是昨天的。
#
# 增量只扫「上次扫过之后动过的那几个会话文件」——通常是个位数，耗时毫秒级，所以这个间隔
# 可以定得很短。全扫仍然留着：它管的是那些从来没被扫到过的老会话，那部分不会自己变。
SCAN_REFRESH_S = 180

# 增量那一趟最多扫多少个文件；超过就直接全扫。文件多到一定程度时，逐个传路径给 ripgrep
# 反而比让它自己遍历整个目录更慢，命令行长度也顶不住。
INCREMENTAL_FILE_CAP = 300

# 增量取「动过的文件」时往回多看一点：扫描本身要花时间，正好卡在这段时间里写入的文件
# 会两头落空。多看一分钟，宁可重扫几个也不漏。
INCREMENTAL_OVERLAP_S = 60

# 同一个进程里，索引最多这么久不重读。左栏每 15 秒取一次清单，每次都去读两个文件、
# 判一遍两千个编号是白烧；而派活是人主动做的事，晚半分钟认出来没有任何影响。
MEMO_TTL_S = 30

# claude 派生编号的版本位。UUID 的第 15 个十六进制位就是版本号。
_WORKER_UUID_VERSION = 5

# 派活在主会话记录里留下的两种痕迹。两条都只捕获**frago 那一侧的编号**，换算成目标
# agent 那边的真实编号是同一个动作（见 ``_derive_claude_session_id``）。
#
#   ① 一次性派活的回显：``frago agent <任务>`` 起会话后往 stderr 打这一句。
#   ② 内核派活的回显：``frago agent`` 走内核后端时打的是这一句。它与 ① 的区别在编号：
#      内核会话编号是 frago 现发的（``core_`` 前缀），**落盘的就是它**，认回来直接是清单上
#      那一行的编号，不需要再换算。只认 ① 的话，主会话派出去的内核 worker 一个都挂不上——
#      它们正是换了默认内核之后新增的那一大批。
#
# **只认回显行，不认命令行。** 从前还认两条命令行——``frago agent start … --name w1`` 与
# ``frago agent send|peek|stop w1``，理由是常驻会话起会话那一步常写成 shell 循环
# （``--name $n``），名字在变量里抓不到（2026-09-28 实测：某场会话一次性路径起的 7 个
# worker 全失败，改用常驻路径起的 14 个全跑完，只认回显的话那 14 场一个都挂不上）。
#
# 代价是真的，但命令行**可以被人原样引用**：一场会话读别人的记录、翻书、把排查用的命令抄进
# 回复，那些字面量就跟着落进它自己的记录，下一趟扫描把引用当成了"这场会话驱动过 w1"。
# 2026-10-15 实测：我自己的记录里引用了一句 ``frago agent send w1``，常驻会话 w1（编号由
# 名字派生而来）连同 w3 / w9 / mywork 一起被认成我的子会话。**宁可少认几场常驻会话，也不要
# 凭空多出几对父子**——少认的那几场是安静地少，认错是界面上多出一组根本不存在的关系。
#
# 想把这 14 场那样的常驻会话认回来，正路是让 ``frago agent start`` 也打一句 ① 那样的回显
# （它现在只把编号原样打在一行里，形状与任何一行普通输出没有区别），而不是回来认命令行。
_LAUNCH_ECHO = re.compile(r"tmux driver: agent=([a-zA-Z0-9_-]+) session=([0-9a-fA-F-]{36})")
_KERNEL_ECHO = re.compile(r"kernel driver: session=(core_[0-9a-fA-F]{32})")

# 一趟 ripgrep 同时找这两种回显，命中的整段再在 Python 侧分别解析。
_SCAN_PATTERNS = (_LAUNCH_ECHO.pattern, _KERNEL_ECHO.pattern)


def _now() -> float:
    return time.time()


def _read_json(path: Path) -> object | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _write_json(path: Path, payload: object) -> bool:
    """原子写，返回写上没有。写不进去不抛——记账失败最多让一场会话认不出出身，NEVER
    让它把派活打死。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.debug("could not write %s", path, exc_info=True)
        return False
    return True


# ── 判据三：编号形状 ────────────────────────────────────────────────────────


def is_worker_shape(session_id: str) -> bool:
    """这个编号是不是 frago 派生出来的（第 5 版 UUID）。

    形状不合法一律返回 False：opencode 的 ``ses_`` 前缀编号、以及任何不是 UUID 的东西
    都从这里安静地走掉，NEVER 抛异常——判出身失败不该让整份清单取不出来。
    """
    try:
        return uuid.UUID(session_id).version == _WORKER_UUID_VERSION
    except (ValueError, AttributeError, TypeError):
        return False


# ── 判据一：起 worker 那一刻记下的账 ────────────────────────────────────────


# 账本是「读—改—原子替换」。两层锁缺一不可：
# - ``_ledger_lock``（进程内）管同一个进程里的多线程（``flock`` 绑在各自打开的
#   文件描述符上，同进程两个线程各 open 一次会各拿各的锁，谁也不等谁）。
# - 旁挂 ``agent-launches.json.lock`` 上的 ``flock``（跨进程）管同时跑起来的多个
#   ``frago agent`` 命令行进程与服务端进程。锁挂在旁挂文件而非账本本体上，因为
#   ``_write_json`` 用 ``replace`` 换掉了账本的 inode，锁本体会让排队等旧 inode
#   的进程醒来读到旧内容并把前一个进程刚写好的记录冲掉。
_ledger_lock = threading.Lock()


def _ledger_lock_path() -> Path:
    """每次按当前 ``LAUNCH_LEDGER`` 现取旁挂锁路径，单测改指 ``LAUNCH_LEDGER`` 时跟着进临时目录。"""
    return LAUNCH_LEDGER.with_name(LAUNCH_LEDGER.name + ".lock")


@contextlib.contextmanager
def _locked_ledger() -> Iterator[None]:
    """跨线程 + 跨进程串行持有账本的读—改—写临界区（跨平台支持 Unix fcntl 与 Windows msvcrt）。"""
    with _ledger_lock:
        lock_path = _ledger_lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import msvcrt

            fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                yield
            finally:
                with contextlib.suppress(OSError):
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                os.close(fd)
        else:
            fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                if fcntl is not None:
                    with contextlib.suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)


def _ledger_entries() -> list[Any]:
    raw = _read_json(LAUNCH_LEDGER)
    return raw if isinstance(raw, list) else []


def record_relation(
    *,
    kind: RelationKind,
    child_session_id: str,
    parent_session_id: str | None,
    agent_type: str,
    cwd: str,
    prompt_head: str = "",
    anchor: dict[str, Any] | None = None,
    note: str | None = None,
    employee_id: str | None = None,
    clone_depth: int | None = None,
    label: str | None = None,
) -> bool:
    """往关系账里记一条，返回记上没有。

    ``anchor`` / ``note`` 只有分支才带，收口的两项记账时一律为空（分支刚起，还开着）。
    ``parent_session_id`` 取不到就留空，**NEVER 为了让父子关系好看而编一个出来**：编错的
    父亲会把一场会话折到一场跟它毫无关系的会话下面。

    整个函数吞掉一切异常：记账是给界面用的，派活、起分支本身不该因为它失败。
    """
    global _memo
    if kind not in RELATION_KINDS:
        return False
    if parent_session_id and child_session_id == parent_session_id:
        logger.warning(
            "Refusing self-referential relation (%s): child==parent==%s",
            kind,
            child_session_id,
        )
        return False
    # 派活一律算 worker，**与认不认得出父亲无关**。服务端的常驻会话、定时任务派出去的活
    # 本来就没有上级会话可指，但它们绝不是人自己开的那一场。这里若按「有父亲才算 worker」，
    # 同一场会话在老账本里算 worker、在本体存储里却算人开的，两处口径互斥。
    norm_origin = normalize_session_origin("worker" if kind == "dispatch" else "terminal")
    entry: dict[str, Any] = {
        "child": child_session_id,
        "parent": parent_session_id or None,
        "kind": kind,
        "origin": norm_origin,
        "agent_type": agent_type,
        "cwd": cwd,
        # 第一句话开头留一句，排查时能认出这条账对应的是哪一次。
        "prompt_head": (prompt_head or "").strip()[:120],
        "at": int(_now()),
    }
    if kind == "branch":
        entry.update({"anchor": anchor, "note": note or "", "closed_at": None, "closed_by": None})
    elif kind == "clone":
        entry["is_worker"] = False
        entry["clone_depth"] = max(1, int(clone_depth or 1))
        if employee_id and str(employee_id).strip():
            entry["employee_id"] = str(employee_id).strip()
        if label and str(label).strip():
            entry["label"] = str(label).strip()
    elif employee_id and str(employee_id).strip():
        entry["employee_id"] = str(employee_id).strip()
    written = False
    try:
        with _locked_ledger():
            entries = _ledger_entries()
            entries.append(entry)
            written = _write_json(LAUNCH_LEDGER, entries[-LEDGER_LIMIT:])
        # 锁已经放掉再动本体存储，与 :func:`close_relation` 一个做法。
        #
        # **这两步绝不能套在一起。** 两个存储各有各的锁（这里是 ``agent-launches.json.lock``，
        # 本体存储是 ``session-ontology-store.json.lock``），而本体存储落盘时会**整份覆写**
        # 老账本。若在本函数持有老账本锁期间去写本体存储，就存在这样一个窗口：本进程按旧
        # 内容读入 entries，另一个进程趁这一刻把老账本整份覆写，本进程再拿手上的旧内容覆盖
        # 回去——对方刚写好的关系凭空消失，且不报错。分开持锁之后，最坏结果只是两边短暂不
        # 一致，下一次任一方落盘就会收敛，不会丢记录。
        with contextlib.suppress(Exception):
            store = get_default_session_store()
            store.upsert_relation(SessionOntologyRecord.from_dict(entry))
    except Exception:  # noqa: BLE001 — 记账失败最多让左栏认不出这层关系
        logger.debug("could not record relation for %s", child_session_id, exc_info=True)
        return False
    # 刚记的这条要让下一次取清单就看得见，NEVER 让它在进程内那份索引里再躺半分钟。
    _memo = None
    return written


def record_launch(
    *,
    child_session_id: str,
    parent_session_id: str | None,
    agent_type: str,
    cwd: str,
    prompt_head: str = "",
) -> None:
    """记一笔"这场会话是谁派出去的"（种类为派活），父会话编号由调用方给出。

    ``parent_session_id`` 为空就只记这场是 worker，不记谁派的——服务端的常驻会话、
    定时任务派出去的活都属于这种，它们本来就没有一个"上级会话"可指。

    调用方拿不准父是谁时用 :func:`record_dispatch`，它自己去环境里认。
    """
    record_relation(
        kind="dispatch",
        child_session_id=child_session_id,
        parent_session_id=parent_session_id,
        agent_type=agent_type,
        cwd=cwd,
        prompt_head=prompt_head,
    )


def parent_from_env() -> str | None:
    """派这次活的是哪一场会话。认不出来返回 None。

    派活命令是在主 agent 自己的会话里敲的，它自己的会话编号就在环境里
    （``FRAGO_SESSION_ID`` / ``CLAUDE_CODE_SESSION_ID``）。**只认环境里明说的那个**：
    兜底那条按「当前目录最近写入的记录」推断的路，同一个目录下开着两场会话时会挑错——
    把 worker 挂到一场毫无关系的会话下面，比不挂糟得多。
    """
    with contextlib.suppress(Exception):
        from frago.session.self_id import resolve_self

        me = resolve_self()
        if me is not None and me.certain:
            return me.session_id
    return None


def record_dispatch(
    child_session_id: str,
    *,
    agent_type: str,
    cwd: str,
    prompt_head: str = "",
) -> bool:
    """记一笔派活：这场会话是 frago 派出去的；谁派的从环境里认。

    **认不出父亲也记。** 只记「这是 worker」、不记谁派的，它至少能进「认不出出处的
    worker」那一区，不会混进人自己开的会话里。这与「认不出父子关系就别记」不是一回事：
    后者说的是 NEVER 编一个父亲出来，不是说连「它是 worker」也一并丢掉。

    吞掉一切异常：记账是给界面用的，起会话本身不该因为它失败。
    """
    return record_relation(
        kind="dispatch",
        child_session_id=child_session_id,
        parent_session_id=parent_from_env(),
        agent_type=agent_type,
        cwd=cwd,
        prompt_head=prompt_head,
    )


def _load_handle_bindings() -> dict[str, str]:
    """一次性读取三家认领型内核的『启动把手 → 真实会话编号』映射表。"""
    mapping: dict[str, str] = {}
    with contextlib.suppress(Exception):
        from frago.session import agy_store, codex_store, opencode_store

        for store, field in (
            (agy_store, "agy_conversation_id"),
            (codex_store, "codex_session_id"),
            (opencode_store, "opencode_session_id"),
        ):
            with contextlib.suppress(Exception):
                for raw_handle, entry in store._load_bindings().items():
                    if not isinstance(entry, dict):
                        continue
                    bound = entry.get(field)
                    if (
                        isinstance(bound, str)
                        and bound.strip()
                        and bound.strip() != raw_handle
                    ):
                        mapping[raw_handle] = bound.strip()
    return mapping


def _bound_session_id_for_handle(
    handle: str,
    *,
    bindings_cache: dict[str, str] | None = None,
) -> str | None:
    """若 handle 是三家认领型内核已绑定的临时启动把手，返回其绑定的真实会话编号。"""
    cleaned = (handle or "").strip()
    if not cleaned:
        return None
    if bindings_cache is not None and cleaned in bindings_cache:
        return bindings_cache[cleaned]
    with contextlib.suppress(Exception):
        from frago.session.self_id import _resolve_bound_session_id

        bound, bound_agent = _resolve_bound_session_id(cleaned)
        if bound and bound_agent is not None and bound != cleaned:
            return bound
    return None


def record_attributed_dispatch(
    child_session_id: str,
    *,
    agent_type: str,
    cwd: str,
    prompt_head: str = "",
    handle: str | None = None,
    origin: SessionOrigin | None = None,
) -> bool:
    """记一笔派活——**只在非网页人类会话、且认得出派它的那场会话时**。

    与 :func:`record_dispatch` 的区别只有一处：认不出父亲时记不记。那一位是给**命令行**用
    的——``frago agent <任务>`` 敲下去本身就是派活，父亲认不出来只说明"不知道是谁派的"，这
    一场仍然是被人派出去的，该进「认不出出处的 worker」那一区。

    这一位是给**三家 CLI 的驱动**用的。页面新建会话（``origin == "human"`` 或把手带
    ``webui-`` 前缀）在入口处就已经确定是人类亲自开的会话，直接跳过、绝不去进程环境里
    猜父会话——否则一旦服务端进程环境残留了某场旧会话的编号，人在网页上新建的会话就会被
    误记成那场旧会话派出的 worker。只有命令行派活路径才继续从环境里认父亲。

    当 ``handle``（如异步派发预生成的临时启动把手）在账本里已有预记账时，优先把该把手记下
    的真实 ``parent``（及 ``prompt_head``）过户到认领出的 ``child_session_id`` 上，且绝不把
    临时启动把手自身当作父会话。
    """
    if origin == "human" or (handle or "").startswith("webui-"):
        return False
    clean_handle = (handle or "").strip()
    parent: str | None = None
    has_prerecorded_dispatch = False
    if clean_handle and clean_handle != child_session_id:
        pre = find_relation(clean_handle)
        if pre is not None and pre.get("kind") == "dispatch":
            pre_parent = pre.get("parent")
            if pre_parent and str(pre_parent) == child_session_id:
                # 认领出的会话编号恰好就是启动把手的派发调用方自身：属于误认领，
                # 绝不能继续把调用方（通常是人类主会话）写成无父 worker。
                logger.warning(
                    "Refusing attributed dispatch: claimed child %s equals prerecorded parent of handle %s",
                    child_session_id,
                    clean_handle,
                )
                return False
            has_prerecorded_dispatch = True
            if pre_parent and pre_parent not in (child_session_id, clean_handle):
                parent = str(pre_parent)
            if not prompt_head and pre.get("prompt_head"):
                prompt_head = str(pre["prompt_head"])

    if parent is None:
        env_parent = parent_from_env()
        if env_parent and env_parent not in (child_session_id, clean_handle):
            # 若环境里读到的是绑定到本会话自身的临时启动把手（如 watcher 注入的 FRAGO_SESSION_ID=<handle>），
            # 绝不认把手自己当父亲，而是尝试从该把手的预记账里继承真实父会话。
            if _bound_session_id_for_handle(env_parent) == child_session_id:
                env_pre = find_relation(env_parent)
                if env_pre is not None and env_pre.get("kind") == "dispatch":
                    env_pre_parent = env_pre.get("parent")
                    if env_pre_parent and str(env_pre_parent) == child_session_id:
                        logger.warning(
                            "Refusing attributed dispatch: claimed child %s equals prerecorded parent of env handle %s",
                            child_session_id,
                            env_parent,
                        )
                        return False
                    has_prerecorded_dispatch = True
                    if env_pre_parent and env_pre_parent not in (child_session_id, env_parent):
                        parent = str(env_pre_parent)
                    if not prompt_head and env_pre.get("prompt_head"):
                        prompt_head = str(env_pre["prompt_head"])
            else:
                parent = env_parent

    if parent is None and not has_prerecorded_dispatch:
        return False

    existing = find_relation(child_session_id)
    trimmed_head = (prompt_head or "").strip()[:120]
    if (
        existing is not None
        and existing.get("kind") == "dispatch"
        and existing.get("parent") == parent
        and (bool(existing.get("prompt_head")) or not trimmed_head)
    ):
        return True

    return record_relation(
        kind="dispatch",
        child_session_id=child_session_id,
        parent_session_id=parent,
        agent_type=agent_type,
        cwd=cwd,
        prompt_head=prompt_head,
    )


def _parse_entry(item: Any) -> dict[str, Any] | None:
    """一条账读成统一的样子；读不懂返回 None，由调用方跳过。

    缺 ``kind`` 的是升级之前的老记录，一律当派活。
    """
    if not isinstance(item, dict):
        return None
    child = item.get("child")
    if not isinstance(child, str) or not child.strip():
        return None
    kind = item.get("kind", "dispatch")
    if kind is None:
        kind = "dispatch"
    if kind not in RELATION_KINDS:
        return None
    parent = item.get("parent")
    if parent is not None and not isinstance(parent, str):
        return None
    closed_at = item.get("closed_at")
    return {
        **item,
        "child": child.strip(),
        "parent": (parent or "").strip() or None,
        "kind": kind,
        "closed_at": closed_at if isinstance(closed_at, int) else None,
    }


@dataclass(frozen=True)
class SessionRelation:
    """一场会话作为子会话的那层关系：种类与收口没有。会话清单原样带给页面。"""

    kind: RelationKind
    closed: bool = False


def _entry_parent_ts(entry: dict[str, Any]) -> float:
    """提取一条关系账记录中父归属字段的有效写入时刻（Unix 秒）。"""
    for key in ("parent_updated_at", "at"):
        raw = entry.get(key)
        if isinstance(raw, int | float) and raw > 0:
            return float(raw)
    return 0.0


def _creates_parent_cycle(
    parents: dict[str, str],
    child: str,
    candidate_parent: str,
) -> bool:
    """检查将 ``child`` 挂到 ``candidate_parent`` 下是否会构成父子环。"""
    if not child or not candidate_parent:
        return False
    if candidate_parent == child:
        return True
    cur: str | None = candidate_parent
    visited: set[str] = {child}
    for _ in range(64):
        if not cur:
            return False
        if cur in visited:
            return True
        visited.add(cur)
        cur = parents.get(cur)
    return True


def _ledger_pairs() -> tuple[
    dict[str, str],
    set[str],
    dict[str, SessionRelation],
    dict[str, float],
    dict[str, str],
]:
    """账本里的 (子会话 → 父会话)、"确定是 worker"的那批编号、每场子会话的关系、
    父归属更新时刻，以及启动把手绑定映射。

    同一场子会话记过好几条时，以后记的为准。
    """
    parents: dict[str, str] = {}
    workers: set[str] = set()
    relations: dict[str, SessionRelation] = {}
    parent_ts: dict[str, float] = {}
    handle_bindings = _load_handle_bindings()
    for item in _ledger_entries():
        entry = _parse_entry(item)
        if entry is None:
            continue
        child = entry["child"]
        kind = entry["kind"]
        rel = SessionRelation(kind=kind, closed=entry["closed_at"] is not None)
        relations[child] = rel
        if kind == "dispatch":
            workers.add(child)
        bound_child = handle_bindings.get(child)
        if bound_child and bound_child != child:
            relations.setdefault(bound_child, rel)
            if kind == "dispatch":
                workers.add(bound_child)
        if kind not in ("dispatch", "branch", "handoff", "clone"):
            continue
        parent = entry["parent"]
        if parent and handle_bindings.get(parent) == child:
            # parent 实际上是 child 自己的临时启动把手，绝不能认作父亲；
            # 若账本先前已为该把手记过真实父会话，则继承那一位真实父会话。
            parent = parents.get(parent)
        # 自己不能是自己的父亲：真出现了就是记账时把编号取错了，认下来会让那一行
        # 在清单里既是主干又是它自己的子项。
        if parent and parent != child and not _creates_parent_cycle(parents, child, parent):
            ts = _entry_parent_ts(entry)
            parents[child] = parent
            if ts > 0:
                parent_ts[child] = max(parent_ts.get(child, 0.0), ts)
            if (
                bound_child
                and parent != bound_child
                and bound_child not in parents
                and not _creates_parent_cycle(parents, bound_child, parent)
            ):
                parents[bound_child] = parent
                if ts > 0:
                    parent_ts.setdefault(bound_child, ts)
    return parents, workers, relations, parent_ts, handle_bindings


def find_relation(child_session_id: str) -> dict[str, Any] | None:
    """关系账里这场子会话最后记的那一条（读成统一的样子）。没有就是 None。"""
    found: dict[str, Any] | None = None
    for item in _ledger_entries():
        entry = _parse_entry(item)
        if entry is not None and entry["child"] == child_session_id:
            found = entry
    return found


def close_relation(
    *, child_session_id: str, parent_session_id: str, closed_by: CloseBy
) -> dict[str, Any] | None:
    """把一条分支记为已收口，返回改完的那一条；账上没有这条分支返回 None。

    已经收口过的不再改写时刻与来路：第一次收口才是事实，后来的重复点击不该把它冲掉。
    写入走整份原子替换，别的记录原样留着——老记录里多出来、这里不认得的字段也一并保留。

    **两处都要落。** 收口原先只写老账本，本体存储停在收口之前；之后随便哪一场会话落盘，
    老账本都会被按本体存储那一份整份重写回去，已收口的分支重新变实，看起来像人点的那一下
    根本没生效。所以老账本写完之后，同一份收口状态也要写进本体存储。

    与记账不同，这里写不进去要抛 ``OSError``：收口是人点出来的动作，没记上必须告诉他，
    NEVER 让页面以为收了口、刷新之后虚线又回来。
    """
    global _memo
    # 这两个名字不要跟参数同名：函数体里的 `x: T = None` 会重新绑定参数本身，
    # 后面读到的就是 None，而收口那一刻明明传了值进来。
    settled_at: int | None = None
    settled_by: str | None = None
    with _locked_ledger():
        entries = _ledger_entries()
        hit: int | None = None
        for i, item in enumerate(entries):
            entry = _parse_entry(item)
            if (
                entry is not None
                and entry["kind"] == "branch"
                and entry["child"] == child_session_id
                and entry["parent"] == parent_session_id
            ):
                hit = i
        if hit is None:
            return None
        item = entries[hit]
        if item.get("closed_at") is None:
            item["closed_at"] = int(_now())
            item["closed_by"] = closed_by
            if not _write_json(LAUNCH_LEDGER, entries):
                raise OSError(f"关系账写不进去：{LAUNCH_LEDGER}")
        # 取账本上此刻的事实，而不是本次传进来的那两个值：重复点击时以第一次为准。
        settled_at = int(item["closed_at"])
        settled_by = str(item.get("closed_by") or closed_by)
    # 锁已经放掉再动本体存储：两个存储各有各的锁，嵌套持有只会让「谁等谁」变得说不清。
    _sync_branch_close_to_store(
        child_session_id=child_session_id, closed_at=settled_at, closed_by=settled_by
    )
    _memo = None
    return _parse_entry(item)


def _sync_branch_close_to_store(
    *, child_session_id: str, closed_at: int, closed_by: str
) -> None:
    """把收口状态也写进本体存储。本体里没有这条记录、或存储不可用，就安静地不做。

    与 :func:`record_relation` 同步那一步同样容错：这一步只是让两处一致，失败不该把
    「收口」这个动作本身判成没做成——人点的那一下已经落进老账本，页面按老账本读得到。
    """
    with contextlib.suppress(Exception):
        store = get_default_session_store()
        close_branch = getattr(store, "close_branch", None)
        if close_branch is not None:
            close_branch(child_session_id, closed_at=closed_at, closed_by=closed_by)


# ── 判据二：从旧会话记录里捞父子关系 ────────────────────────────────────────


def _run_rg(args: list[str]) -> str | None:
    """跑一趟 ripgrep，返回标准输出；跑不成返回 None。

    与内容检索那边的同名助手是同一段管道代码，不是同一条判据——那边决定"搜什么词"，
    这边决定"认哪一句回显"，各自的判据都留在各自模块里。
    """
    if shutil.which("rg") is None:
        return None
    try:
        proc = subprocess.run(  # noqa: S603 - 参数全部由本模块构造
            ["rg", *args],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("ripgrep invocation failed", exc_info=True)
        return None
    # 一条都没命中时 ripgrep 返回 1，那不是失败。
    if proc.returncode not in (0, 1):
        logger.debug("ripgrep exited %s: %s", proc.returncode, proc.stderr[:400])
        return None
    return proc.stdout


def _derive_claude_session_id(frago_session_id: str) -> str | None:
    """frago 那一侧的编号 → claude 那一侧的真实编号。

    派生规则只有一处，在 claude 那家的 driver 里（``_launch`` 起会话时用的就是它）。
    这里延迟导入而不是自己再算一遍：命名空间抄第二份的话，哪天 driver 改了规则，
    界面上的父子关系会安静地全部对不上，而两边各自看都是对的。
    """
    try:
        from frago.agent_driver.drivers.claude import claude_session_uuid

        return claude_session_uuid(frago_session_id)
    except Exception:  # noqa: BLE001 — 派生不出来只是少认几场，NEVER 让清单取不出来
        logger.debug("could not derive claude session id", exc_info=True)
        return None


def _could_have_dispatched(
    parent: str, child: str, mtimes: dict[str, float], births: dict[str, float]
) -> bool:
    """这场主会话有可能派过这场子会话吗。

    **引用文本不算证据。** 回显本身也会被人引用：一场会话读别人的记录、把排查结果贴进回复，
    那句回显就跟着落进引用者的记录里，下一趟扫描把引用者当成了派活的人。区分它们看时序——
    主会话的记录文件在它开场那一刻就建好了，而它派出去的会话只能在那之后开始。引用者不一样：
    引用者的记录**建得比那场子会话还晚**。子会话最后动过的时刻早于引用者记录建好的时刻，
    这句回显就不可能是引用者写的，只能是从别人那儿抄来的。

    判不了就放行：拿不到文件的创建时刻（不是每个文件系统都记）时不做这一道。少认几场是
    安静地少，认错是界面上多出一组根本不存在的关系。
    """
    born = births.get(parent)
    last_write = mtimes.get(child)
    if not born or last_write is None:
        return True
    return last_write >= born


def _scan_launch_echoes(roots: list[Path], *, only: list[Path] | None = None) -> dict[str, str]:
    """扫会话库，把派活留下的父子关系捞出来：{子会话编号: 派活的会话编号}。

    ``roots`` 是**主会话可能落在的几个根**（Claude Code 与 CoreAgent 各一处），不是子会话
    的落点：痕迹留在派活那场会话的记录里，那场是哪一家就落在哪一处。

    痕迹里拿到的是 frago 那一侧的编号（三家 CLI 的再派生一次，内核的现发编号原样就是它）。
    派生不出来的就不认，NEVER 拿一个对不上任何会话的编号硬用：认下来等于凭空多出一行点不开
    的卡片。

    **回显被引用过时，归时刻最贴近的那一场。** 同一句回显常常不止一场会话的记录里有——真的
    那场，加上读过别人记录、把它抄进回复的那几场。判据是「哪一场主会话的活动时刻离这场
    worker 最近」，NEVER 取「最近活动的那一场」——后者会把一个九月八号干完活的 worker 判给
    今天某场只是碰巧引用了同一句回显的会话。回显比子会话的最后活动还晚的那些，在解析那一
    步就被时序判据剔掉了（见 :func:`_echo_is_not_after`）。
    """
    roots = [r for r in roots if r.is_dir()]
    if not roots:
        return {}
    if only is not None and not only:
        return {}
    # 一趟就够：内容检索那边要分两趟，是因为它的词在语料里命中上百万处、要行号会炸；
    # 派活这几句在整个会话库里只有几千处，一趟带正则直接取出来，秒级。
    args = ["-o", "--no-heading", "--with-filename"]
    for pattern in _SCAN_PATTERNS:
        args += ["-e", pattern]
    if only is None:
        args += ["--glob", "*.jsonl", *[str(r) for r in roots]]
    else:
        # 增量：只把这几个文件交给它。``--with-filename`` 不能省——只给一个文件时
        # ripgrep 默认不打文件名，而文件名正是"这条痕迹出自哪场主会话"。
        args += [str(p) for p in only]
    out = _run_rg(args)
    if not out:
        return {}

    # 会话最后活动的时刻，与记录文件建好的时刻。一次扫盘全取回来，免得每判一次冲突就去翻
    # 一遍目录。**要在解析命中行之前拿到**：时序那道判据拿它们跟候选主会话比。
    mtimes: dict[str, float] = {}
    births: dict[str, float] = {}
    for root in roots:
        for path in root.glob("*/*.jsonl"):
            try:
                stat = path.stat()
            except OSError:
                continue
            mtimes[path.stem] = stat.st_mtime
            # 不是每个文件系统都记创建时刻，拿不到就留 0——那道判据会自己放行。
            born = getattr(stat, "st_birthtime", 0.0)
            if born:
                births[path.stem] = born

    # 每场 worker 先把所有可能的主会话都收下来，等下再决胜。
    candidates: dict[str, set[str]] = {}
    for line in out.splitlines():
        head, sep, rest = line.partition(".jsonl:")
        if not sep:
            continue
        parent = head.rsplit("/", 1)[-1]
        echo = _LAUNCH_ECHO.search(rest)
        kernel = _KERNEL_ECHO.search(rest)
        if echo is not None:
            child = _derive_claude_session_id(echo.group(2))
        elif kernel is not None:
            # 内核编号落盘的就是它本身，不需要像三家 CLI 那样再派生一次。
            child = kernel.group(1)
        else:
            continue
        if child is None or child == parent:
            continue
        if not _could_have_dispatched(parent, child, mtimes, births):
            continue
        candidates.setdefault(child, set()).add(parent)

    pairs: dict[str, str] = {}
    for child, parents in candidates.items():
        if len(parents) == 1:
            pairs[child] = next(iter(parents))
            continue
        child_at = mtimes.get(child)
        if child_at is None:
            # 这场 worker 的记录已经不在了，谁也验证不了，取最近活动的那个主会话收场。
            pairs[child] = max(parents, key=lambda p: mtimes.get(p, 0.0))
            continue
        pairs[child] = min(parents, key=lambda p: abs(mtimes.get(p, 0.0) - child_at))
    return pairs


def _coreagent_scan_root() -> Path | None:
    """CoreAgent 会话记录的根；取不到返回 None。

    取不到只是少扫一处，NEVER 让判出身失败把整份清单带下去。
    """
    try:
        return coreagent_store.sessions_root()
    except Exception:  # noqa: BLE001
        logger.debug("could not resolve coreagent sessions root", exc_info=True)
        return None


def _scan_roots(claude_root: Path) -> list[Path]:
    """一趟扫描要看哪几个根。

    两处：Claude Code 那批会话，与 CoreAgent 自己那批。派活的痕迹留在**主会话**的记录里，
    而主会话可能是任何一家——人自己开的 Claude Code 会话，或者 CoreAgent 那场常驻会话。
    只看一处的话，另一处派出去的 worker 一个都挂不上。两处根相同时只留一个。
    """
    roots = [claude_root]
    core = _coreagent_scan_root()
    if core is not None and core != claude_root:
        roots.append(core)
    return roots


def _changed_since(roots: list[Path], since: float) -> list[Path] | None:
    """``since`` 之后动过的会话文件。多到一定程度就返回 None，让调用方改走全扫。"""
    changed: list[Path] = []
    for root in roots:
        for path in root.glob("*/*.jsonl"):
            try:
                if path.stat().st_mtime >= since:
                    changed.append(path)
            except OSError:
                continue
            if len(changed) > INCREMENTAL_FILE_CAP:
                return None
    return changed


def _scanned_pairs(projects_root: Path, *, now: float) -> dict[str, str]:
    """缓存过的那份扫描结果，按需刷新。

    三档，代价差着两个量级：
    - 缓存还新鲜（``SCAN_REFRESH_S`` 以内）：直接用，零开销。
    - 稍旧：**增量**——只扫上次扫过之后动过的那几个会话文件，把新认到的并进去。人一直在
      用、会话一直在新建，关系不能落后太多；而这一趟通常只有个位数的文件，毫秒级。
    - 很旧（``SCAN_MAX_AGE_S`` 以外）或从来没扫过：整库全扫一趟。它管的是那些从没被扫到
      的老会话——那部分不会自己变，所以按天来就够。

    ``projects_root`` 是 Claude Code 那一侧的根；CoreAgent 那一侧由 :func:`_scan_roots`
    补上——主会话是哪一家，痕迹就落在哪一家的记录里。
    """
    roots = _scan_roots(projects_root)
    raw = _read_json(PARENT_SCAN_CACHE)
    cached: dict[str, str] = {}
    at: float | None = None
    if isinstance(raw, dict):
        pairs = raw.get("pairs")
        stamp = raw.get("at")
        if isinstance(stamp, int | float) and isinstance(pairs, dict):
            at = float(stamp)
            cached = {str(k): str(v) for k, v in pairs.items()}

    if at is not None and now - at < SCAN_REFRESH_S:
        return cached

    if at is not None and now - at < SCAN_MAX_AGE_S:
        changed = _changed_since(roots, at - INCREMENTAL_OVERLAP_S)
        if changed is not None:
            fresh = _scan_launch_echoes(roots, only=changed) if changed else {}
            # **增量只补，不推翻。** 这一趟只扫了动过的那几个文件，候选集是残缺的：同一句
            # 回显在整库里可能有好几场会话都有（真的那场 + 引用它的那几场），只扫一个文件时
            # 它就"只剩一个候选"，决胜那一步等于没跑。让残档盖住全扫的结果，等于每三分钟拿
            # 最近在写的那场会话去覆盖一遍正确值。
            #
            # 2026-10-15 实测：我这场一直在写，于是每趟增量都把"我"这个残缺候选写进去，把
            # 4 场我引用过其回显的旧会话（连同 4 场引用了名字的常驻会话）全挂到了我名下。
            # 认错的靠下一趟全扫纠正——全扫那趟是整个替换，不合并。
            merged = {**fresh, **cached}
            _write_json(PARENT_SCAN_CACHE, {"at": int(now), "pairs": merged})
            return merged

    pairs = _scan_launch_echoes(roots)
    _write_json(PARENT_SCAN_CACHE, {"at": int(now), "pairs": pairs})
    return pairs


# ── 合并成一份索引 ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class OriginIndex:
    """一份判完的出身索引。清单每取一次用同一份，免得同一批卡片按两份数据判。"""

    parents: dict[str, str]
    """子会话编号 → 派活的那场会话的编号。只收认得出父亲的那些。"""

    workers: frozenset[str]
    """账本里明确记过的 worker（种类为派活）。编号形状认不出的那两家（codex/opencode）全靠它。"""

    relations: dict[str, SessionRelation] = field(default_factory=dict)
    """子会话编号 → 它作为子会话的种类与收口状态。账本里的按各自种类，扫描认出的一律算派活。"""

    schedules: frozenset[str] = field(default_factory=frozenset)
    """本体存储中显式登记为 ``origin='schedule'`` 的定时排程会话编号集合。"""

    def parent_of(self, session_id: str) -> str | None:
        return self.parents.get(session_id)

    def relation_of(self, session_id: str) -> SessionRelation | None:
        return self.relations.get(session_id)

    def origin_of(self, session_id: str) -> SessionOrigin:
        """这场会话是谁开的。

        账上记为派活的是 worker；本体存储登记为 ``schedule`` 的是定时排程；
        记为分支的是人开的——它是人亲自在谈的一场，只是从别的会话里分出来。
        其余再看扫描有没有认出它被派过、编号形状像不像派生的，都不命中就是人开的。
        """
        if session_id in self.workers:
            return "worker"
        if session_id in self.schedules:
            return "schedule"
        relation = self.relations.get(session_id)
        if relation is not None and relation.kind in ("branch", "handoff", "clone"):
            return "human"
        if session_id in self.parents:
            return "worker"
        return "worker" if is_worker_shape(session_id) else "human"

    def is_worker(self, session_id: str) -> bool:
        """这场会话是否判定为 worker。"""
        return self.origin_of(session_id) == "worker"


def _ledger_stamp() -> tuple[float, int] | None:
    """账本文件此刻的「改动指纹」：最后写入时刻与大小。文件不在就返回 None。

    读一次 stat 是微秒级的事，拿它换掉「30 秒内读到旧索引」这个代价很值：账本不只由本模块
    在写，本体存储那边也会把关系回写进同一份文件。只按时间判断缓存新不新的话，别人刚写进去
    的关系要在本进程里躺到缓存过期才看得见。
    """
    try:
        stat = LAUNCH_LEDGER.stat()
    except OSError:
        return None
    return (stat.st_mtime, stat.st_size)


def _store_schedule_ids() -> frozenset[str]:
    """从会话本体存储中提取已登记为 ``origin='schedule'`` 的会话编号集合。"""
    with contextlib.suppress(Exception):
        store = get_default_session_store()
        return frozenset(
            rec.session_id
            for rec in store.list_all()
            if rec.session_id and rec.origin == "schedule" and not rec.is_worker
        )
    return frozenset()


def _async_dispatch_root() -> Path | None:
    """异步派发权威账本目录（``<FRAGO_HOME>/sessions/async_dispatches``）。

    纯只读（不自动建目录）；单测把 ``LAUNCH_LEDGER`` 重定向到临时目录但未隔离
    ``FRAGO_HOME`` 时返回 None，避免测试进程回读宿主机真实派发账本造成结果漂移。
    """
    with contextlib.suppress(Exception):
        from frago.session import async_dispatch

        dispatch_dir = async_dispatch.frago_home() / "sessions" / "async_dispatches"
        default_dispatch_dir = Path.home() / ".frago" / "sessions" / "async_dispatches"
        if (
            os.environ.get("PYTEST_CURRENT_TEST")
            and Path(LAUNCH_LEDGER) != _DEFAULT_LAUNCH_LEDGER
            and dispatch_dir == default_dispatch_dir
        ):
            return None
        return dispatch_dir if dispatch_dir.is_dir() else None
    return None


def _async_dispatch_stamp(dispatch_dir: Path | None) -> tuple[int, int] | None:
    """异步派发目录的改动指纹（mtime_ns + 条目数）。

    ``async_dispatch`` 写作业文件一律走 ``atomic_write_text``（临时文件 + ``os.replace``），
    每次新增或更新派发记录都会刷新父目录的 ``st_mtime_ns``。
    """
    if dispatch_dir is None:
        return None
    try:
        st = dispatch_dir.stat()
        count = sum(1 for _ in dispatch_dir.glob("*.json"))
    except OSError:
        return None
    return (st.st_mtime_ns, count)


_dispatch_memo: tuple[Path, tuple[int, int] | None, dict[str, tuple[str, int]]] | None = None


def _dispatch_pairs(
    dispatch_dir: Path | None,
    dispatch_stamp: tuple[int, int] | None,
) -> dict[str, tuple[str, int]]:
    """读取并按目录指纹缓存异步派发权威账本里的 ``target_session_id -> (caller_session_id, created_ts)``。"""
    global _dispatch_memo
    if dispatch_dir is None or dispatch_stamp is None:
        return {}
    if (
        _dispatch_memo is not None
        and _dispatch_memo[0] == dispatch_dir
        and _dispatch_memo[1] == dispatch_stamp
    ):
        return _dispatch_memo[2]
    with contextlib.suppress(Exception):
        from frago.session import async_dispatch

        pairs = async_dispatch.latest_dispatch_parents_by_target(dispatch_dir)
        _dispatch_memo = (dispatch_dir, dispatch_stamp, pairs)
        return pairs
    return {}


def _bindings_stamp() -> tuple[tuple[int, int] | None, ...]:
    """三家认领型内核启动把手绑定表的文件指纹，认领落盘即刻使进程内出身缓存失效。"""
    stamps: list[tuple[int, int] | None] = []
    with contextlib.suppress(Exception):
        from frago.session import agy_store, codex_store, opencode_store

        for path_fn in (
            getattr(agy_store, "_bindings_path", None),
            getattr(codex_store, "_bindings_path", None),
            getattr(opencode_store, "_bindings_path", None),
        ):
            sig: tuple[int, int] | None = None
            if callable(path_fn):
                with contextlib.suppress(OSError):
                    st = Path(path_fn()).stat()
                    sig = (st.st_mtime_ns, st.st_size)
            stamps.append(sig)
    return tuple(stamps)


def _index_stamp(
    dispatch_dir: Path | None = None,
    dispatch_stamp: tuple[int, int] | None = None,
) -> tuple[
    tuple[float, int] | None,
    tuple[int, int, int] | None,
    tuple[int, int] | None,
    tuple[tuple[int, int] | None, ...],
]:
    """合并关系账本、会话本体存储、异步派发账本与认领绑定表的文件指纹，任一改动均立即刷新内存缓存。"""
    store_sig = None
    with contextlib.suppress(Exception):
        store = get_default_session_store()
        store_sig = store._file_sig(store.store_path)
    if dispatch_stamp is None and dispatch_dir is not None:
        dispatch_stamp = _async_dispatch_stamp(dispatch_dir)
    return (_ledger_stamp(), store_sig, dispatch_stamp, _bindings_stamp())


_memo: tuple[
    float,
    OriginIndex,
    tuple[
        tuple[float, int] | None,
        tuple[int, int, int] | None,
        tuple[int, int] | None,
        tuple[tuple[int, int] | None, ...],
    ],
] | None = None


def load_origin_index(
    *,
    projects_root: Path | None = None,
    now: float | None = None,
    use_memo: bool = True,
) -> OriginIndex:
    """取出身索引。同一进程内 :data:`MEMO_TTL_S` 秒内复用上一份。

    复用的前提是账本没被人动过：本体存储回写、命令行另起一个进程记账、异步派发新建或续接，
    都会改到对应文件。只看「离上次读够不够近」的话，那些刚写进去的关系要等到缓存过期才看得见。
    """
    global _memo
    clock = _now() if now is None else now
    dispatch_dir = _async_dispatch_root()
    dispatch_stamp = _async_dispatch_stamp(dispatch_dir)
    stamp = _index_stamp(dispatch_dir, dispatch_stamp)
    if (
        use_memo
        and _memo is not None
        and clock - _memo[0] < MEMO_TTL_S
        and _memo[2] == stamp
    ):
        return _memo[1]

    parents, workers, relations, parent_ts, handle_bindings = _ledger_pairs()
    schedules = _store_schedule_ids()
    # 账本记的是当场看见的事实，扫描是事后从记录里捞的；两边都说了话时以账本为准。
    scanned = _scanned_pairs(projects_root or CLAUDE_PROJECTS_DIR, now=clock)
    merged = dict(scanned)
    merged.update(parents)
    # 扫描认出的关系一律算派活（判据只认派活留下的痕迹）。
    merged_relations = {child: SessionRelation(kind="dispatch") for child in scanned}
    merged_relations.update(relations)
    merged_workers = set(workers)

    # 权威异步派发账本回溯与对账：
    # 1. 补全关系账本中缺失 parent 的异步 worker（如历史漏记或启动握手前中断）；
    # 2. 对被新调用方 --resume 续接过的 dispatch worker，若权威派发时刻不早于关系账本的
    #    parent_updated_at，则以最新派发调用方为准（绝不覆盖人工 branch/handoff，且禁止成环）。
    dispatch_pairs = _dispatch_pairs(dispatch_dir, dispatch_stamp)
    for raw_child, (raw_caller, dispatch_ts) in dispatch_pairs.items():
        caller = raw_caller
        if handle_bindings.get(caller) == raw_child:
            caller = merged.get(caller) or ""
        if not caller:
            continue
        targets = [raw_child]
        bound_child = handle_bindings.get(raw_child)
        if bound_child and bound_child != raw_child:
            targets.append(bound_child)
        for target in targets:
            existing_rel = merged_relations.get(target)
            if existing_rel is not None and existing_rel.kind in ("branch", "handoff"):
                continue
            merged_workers.add(target)
            if existing_rel is None:
                merged_relations[target] = SessionRelation(kind="dispatch")
            if caller == target:
                continue
            current_parent = merged.get(target)
            if current_parent == caller:
                continue
            should_adopt = current_parent is None or (
                dispatch_ts >= parent_ts.get(target, 0.0)
            )
            if should_adopt and not _creates_parent_cycle(merged, target, caller):
                merged[target] = caller

    index = OriginIndex(
        parents=merged,
        workers=frozenset(merged_workers),
        relations=merged_relations,
        schedules=schedules,
    )
    if use_memo:
        _memo = (clock, index, stamp)
    return index


def clear_cache() -> None:
    """把扫描缓存与进程内那份都丢掉。改了判据、或者要立刻重扫时用。

    **账本不动。** 那是记下来的事实，不是算出来的结果，删掉就再也捞不回来了。
    """
    global _memo, _dispatch_memo
    _memo = None
    _dispatch_memo = None
    with contextlib.suppress(OSError):
        PARENT_SCAN_CACHE.unlink()
