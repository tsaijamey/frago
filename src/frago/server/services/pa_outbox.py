"""Conv outbox —— 以 conv_key 为键的「待交付制品箱」（spec 20260627 Phase 8）。

新 PA 架构「自然说话、pane 文本直接变 reply」丢了旧 JSON 协议 ``reply.files`` 的
文件交付能力：agent 产出一个文件，正文里只能写一句路径文字，用户收不到真附件。
本模块补回这条能力，做成 agent 通用原语——任何 agent 会话（PA、worker）产出文件时
经 ``frago agent attach`` 把制品登记进**自己所属 conv** 的 outbox，交付层在转发 pane
文本前 drain 该 conv 的 outbox，文本作正文、文件作附件一起送达。

落盘 ``~/.frago/outbox/<sanitized conv_key>.jsonl``：
- 每行一条 JSON 记录 ``{"kind": "file"|"image"|"dir", "path": "<abs>", "conv_key": ...}``。
- attach 追加（append），交付层 drain（读取并清空），与「投递按 conv 来源回投」对齐。
- 以 conv_key 为键，跨进程（attach 是独立 CLI 进程，交付层在 server 进程）共享。

NEVER 截断数据；落盘位置可经 ``FRAGO_OUTBOX_DIR`` 覆盖（测试用）。
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any

# 当成图片附件投递的扩展名（飞书 notify_recipe 区分 image / file 两种 msg_type）。
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def outbox_dir() -> Path:
    """outbox 根目录。可经 ``FRAGO_OUTBOX_DIR`` 覆盖（测试 / 隔离用）。"""
    override = os.environ.get("FRAGO_OUTBOX_DIR")
    base = Path(override) if override else Path.home() / ".frago" / "outbox"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _sanitize(conv_key: str) -> str:
    """conv_key（形如 ``feishu:oc_xxx``）→ 合法文件名。

    与 tmux_name 同套规则：非 ``[A-Za-z0-9_-]`` 一律替换为 ``_``。同一 conv_key
    稳定映射到同一文件名，跨进程定位一致。
    """
    return "".join(c if (c.isalnum() or c in "_-") else "_" for c in conv_key)


def _outbox_path(conv_key: str) -> Path:
    return outbox_dir() / f"{_sanitize(conv_key)}.jsonl"


def _scoped_outbox_path(conv_key: str, session_id: str) -> Path:
    return outbox_dir() / f"{_sanitize(conv_key)}__sid_{_sanitize(session_id)}.jsonl"


def _append_records(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("a", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _drain_file(
    path: Path,
    *,
    expected_conv_key: str,
    expected_session_id: str | None = None,
    require_unscoped: bool = False,
) -> list[dict[str, Any]]:
    """原子摘取指定 outbox 文件并按 ``(conv_key, session_id)`` 精确过滤归还非本键记录。"""
    if not path.exists():
        return []
    draining = path.with_name(f".{path.name}.drain.{os.getpid()}.{time.monotonic_ns()}")
    try:
        os.replace(path, draining)
    except FileNotFoundError:
        return []

    matched: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    try:
        for line in draining.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rec_conv = rec.get("conv_key")
            rec_sid = (str(rec.get("session_id") or "").strip()) or None
            if rec_conv is not None and str(rec_conv) != expected_conv_key:
                unmatched.append(rec)
                continue
            if require_unscoped and rec_sid is not None:
                unmatched.append(rec)
                continue
            if expected_session_id is not None and rec_sid != expected_session_id:
                unmatched.append(rec)
                continue
            matched.append(rec)
    finally:
        draining.unlink(missing_ok=True)
    if unmatched:
        _append_records(path, unmatched)
    return matched


def _peek_file(
    path: Path,
    *,
    expected_conv_key: str | None = None,
    expected_session_id: str | None = None,
) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        with contextlib.suppress(json.JSONDecodeError):
            rec = json.loads(line)
            if not isinstance(rec, dict):
                continue
            if expected_conv_key is not None and rec.get("conv_key") != expected_conv_key:
                continue
            if expected_session_id is not None:
                rec_sid = (str(rec.get("session_id") or "").strip()) or None
                if rec_sid != expected_session_id:
                    continue
            out.append(rec)
    return out


def classify(path: str) -> str:
    """把一个路径归类成 outbox 记录的 ``kind``：dir / image / file。"""
    p = Path(path).expanduser()
    if p.is_dir():
        return "dir"
    if p.suffix.lower() in _IMAGE_EXTS:
        return "image"
    return "file"


def append(
    conv_key: str,
    *,
    files: list[str] | None = None,
    dirs: list[str] | None = None,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    """把文件/目录登记进该 ``(conv_key, session_id)`` 的 outbox（追加）。返回本次登记记录列表。

    路径统一展开 ``~`` 并经由受控附件安全门禁校验（敏感黑名单、软链接逃逸、
    控制字符注入、非常规文件拦截），最终以规范化真实路径落盘——attach 在 worker
    的 cwd 里跑，交付层在 server 进程 drain，相对路径会失锚。文件按扩展名分
    image / file，目录记 dir。未传 ``session_id`` 时写入旧版单键文件，供当前活跃代认领。
    """
    from frago.recipes.attachment_security import (
        AttachmentSecurityError,
        validate_controlled_file_path,
    )

    if (conv_key or "").strip() == "__fallback__":
        raise AttachmentSecurityError(
            "兜底会话 (__fallback__) 禁止挂载跨群业务附件",
            path="",
            code="FALLBACK_ATTACHMENT_BLOCKED",
        )

    clean_sid = (session_id or "").strip() or None
    records: list[dict[str, Any]] = []
    for raw in files or []:
        real_path = validate_controlled_file_path(raw, allow_dir=False)
        abspath = str(real_path)
        rec: dict[str, Any] = {"kind": classify(abspath), "path": abspath, "conv_key": conv_key}
        if clean_sid:
            rec["session_id"] = clean_sid
        records.append(rec)
    for raw in dirs or []:
        real_dir = validate_controlled_file_path(raw, allow_dir=True)
        if not real_dir.is_dir():
            raise AttachmentSecurityError(
                f"--dirs 参数必须是目录：{raw}",
                path=raw,
                code="NOT_A_DIRECTORY",
            )
        rec = {"kind": "dir", "path": str(real_dir), "conv_key": conv_key}
        if clean_sid:
            rec["session_id"] = clean_sid
        records.append(rec)
    if not records:
        return []
    path = _scoped_outbox_path(conv_key, clean_sid) if clean_sid else _outbox_path(conv_key)
    _append_records(path, records)
    return records


def drain(
    conv_key: str,
    *,
    session_id: str | None = None,
    active_session_id: str | None = None,
    include_legacy: bool | None = None,
) -> list[dict[str, Any]]:
    """读取并清空指定 ``(conv_key, session_id)`` 的 outbox。无则返回空列表。

    双键围栏规则：
    - 传入 ``session_id`` 时，仅认领该代专属附件，绝不串取其他代文件；
    - 未传 ``session_id`` 的旧记录（legacy 单键文件）仅在调用方属于当前活跃代
      （``active_session_id is None`` 或 ``active_session_id == session_id``）时才认领；
    - 旧调用 ``drain(conv_key)`` 未传 ``session_id`` 时仅认领 legacy 文件（若同时显式
      给出 ``active_session_id`` 则连带认领该活跃代专属文件），绝不盲取其他代文件。
    """
    clean_sid = (session_id or "").strip() or None
    clean_active = (active_session_id or "").strip() or None
    records: list[dict[str, Any]] = []

    if clean_sid is not None:
        records.extend(
            _drain_file(
                _scoped_outbox_path(conv_key, clean_sid),
                expected_conv_key=conv_key,
                expected_session_id=clean_sid,
            )
        )
        allow_legacy = (
            include_legacy
            if include_legacy is not None
            else (clean_active is None or clean_active == clean_sid)
        )
        if allow_legacy:
            records.extend(
                _drain_file(
                    _outbox_path(conv_key),
                    expected_conv_key=conv_key,
                    require_unscoped=True,
                )
            )
        return records

    allow_legacy = include_legacy if include_legacy is not None else True
    if allow_legacy:
        records.extend(
            _drain_file(
                _outbox_path(conv_key),
                expected_conv_key=conv_key,
                require_unscoped=True,
            )
        )
    if clean_active is not None:
        records.extend(
            _drain_file(
                _scoped_outbox_path(conv_key, clean_active),
                expected_conv_key=conv_key,
                expected_session_id=clean_active,
            )
        )
    return records


def peek(conv_key: str, *, session_id: str | None = None) -> list[dict[str, Any]]:
    """只读该 ``(conv_key, session_id)`` 的 outbox（不清空）。测试 / 观测用。"""
    clean_sid = (session_id or "").strip() or None
    if clean_sid is not None:
        return _peek_file(
            _scoped_outbox_path(conv_key, clean_sid),
            expected_conv_key=conv_key,
            expected_session_id=clean_sid,
        )
    return _peek_file(_outbox_path(conv_key), expected_conv_key=conv_key)


def has_pending(
    conv_key: str,
    *,
    session_id: str | None = None,
    active_session_id: str | None = None,
    include_legacy: bool | None = None,
) -> bool:
    """只读探测指定 ``(conv_key, session_id)`` 是否仍有待投递真实附件（不清空）。

    与 :func:`drain` 保持完全一致的双键围栏语义，防止回合内已通过 ``frago reply``
    发完正文且将终答留空时，``watcher`` / ``delivery`` 误判空回而吞掉 outbox 附件。
    """
    clean_conv = str(conv_key or "").strip()
    if not clean_conv or clean_conv == "__fallback__":
        return False
    clean_sid = (session_id or "").strip() or None
    clean_active = (active_session_id or "").strip() or None

    if clean_sid is not None:
        if _peek_file(
            _scoped_outbox_path(clean_conv, clean_sid),
            expected_conv_key=clean_conv,
            expected_session_id=clean_sid,
        ):
            return True
        allow_legacy = (
            include_legacy
            if include_legacy is not None
            else (clean_active is None or clean_active == clean_sid)
        )
        if allow_legacy:
            legacy_recs = _peek_file(_outbox_path(clean_conv), expected_conv_key=clean_conv)
            if any(not str(r.get("session_id") or "").strip() for r in legacy_recs):
                return True
        return False

    allow_legacy = include_legacy if include_legacy is not None else True
    if allow_legacy:
        legacy_recs = _peek_file(_outbox_path(clean_conv), expected_conv_key=clean_conv)
        if any(not str(r.get("session_id") or "").strip() for r in legacy_recs):
            return True
    if clean_active is not None:
        if _peek_file(
            _scoped_outbox_path(clean_conv, clean_active),
            expected_conv_key=clean_conv,
            expected_session_id=clean_active,
        ):
            return True
    return False
