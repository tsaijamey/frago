#!/usr/bin/env python3
# frago-recipe/1
# 本文件由 frago 官方随包交付。能力建在基类 Recipe 上，
# 落点、并发锁与凭证均走平台基类契约。规范：frago book must-recipe-data
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""飞书多事务同步与决策云文档官方配方（feishu_decision_doc v1.0.0）。

通过共享底座库 `feishu_docx` 实现：
- 建档前轻量只读权限探针（L3 零建空档降级）；
- 1v1 私聊恒授本人编辑勾选权，群聊默认全群可编辑勾选（支持 editors 收窄）；
- 倒金字塔三栏看板（一、待你拍板 / 二、进行中 / 三、已完成 + 总览表 + 详述与 Mermaid 插图）；
- 全量分页（>500 块）四模态人类输入差分回读 + 群聊不可逆高危强授权拦截标识；
- 跨平台 self.lock + document_revision_id 乐观锁无损回写与三栏自动流转。

凭证只走 FRAGO_SECRETS，台账与快照严格经 self.store 存于本配方落点。
"""

from __future__ import annotations

import copy
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from frago_recipe import Recipe, export

# 加载随包共享引擎（Runner 会将 src/frago/channels 置于 PYTHONPATH；兼容直接单测导入）
try:
    import feishu_docx  # type: ignore[import-not-found]
except ImportError:
    _here = Path(__file__).resolve()
    _fallback_channels = _here.parents[5] / "channels" if len(_here.parents) > 5 else None
    if _fallback_channels and _fallback_channels.is_dir() and str(_fallback_channels) not in sys.path:
        sys.path.insert(0, str(_fallback_channels))
    import feishu_docx  # type: ignore[import-not-found]

feishu_docx.enforce_feishu_no_proxy()

LEDGER_FILENAME = "ledger.json"


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _snapshot_filename(doc_token: str) -> str:
    safe = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in str(doc_token or ""))
    return f"doc_{safe}.json"


class FeishuDecisionDoc(Recipe):
    """飞书多事务同步与决策云文档管理器（status | create | read_decisions | update_item | attach_subdoc）。"""

    name = "feishu_decision_doc"
    version = "1.0.0"
    default_mode = "status"

    # ── 内部工具：凭证、台账与上下文解析 ────────────────────────────────────

    def _load_credentials(self) -> tuple[str, str]:
        raw = os.environ.get("FRAGO_SECRETS") or ""
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            data = {}
        app_id = str((data or {}).get("app_id") or "").strip()
        app_secret = str((data or {}).get("app_secret") or "").strip()
        if not app_id or not app_secret:
            raise self.fail(
                "缺少飞书应用凭证（app_id / app_secret）：请先通过 feishu_console 配置飞书机器人凭证。"
            )
        return app_id, app_secret

    def _peek_app_id(self) -> str:
        raw = os.environ.get("FRAGO_SECRETS") or ""
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            return ""
        return str((data or {}).get("app_id") or "").strip()

    def _make_engine(self) -> feishu_docx.DecisionBoardEngine:
        app_id, app_secret = self._load_credentials()
        client = feishu_docx.FeishuDocxClient(app_id, app_secret)
        return feishu_docx.DecisionBoardEngine(client)

    def _read_ledger(self) -> dict[str, Any]:
        raw = self.store.read_json(LEDGER_FILENAME, default=None)
        if not isinstance(raw, dict):
            return {"version": 1, "docs": {}}
        if not isinstance(raw.get("docs"), dict):
            raw["docs"] = {}
        return raw

    def _mutate_ledger(self, fn) -> dict[str, Any]:
        with self.lock("ledger", stale_after=30):
            latest = self._read_ledger()
            fn(latest)
            self.store.write_json(latest, LEDGER_FILENAME)
            return latest

    def _read_doc_record(self, doc_token: str) -> dict[str, Any] | None:
        rec = self.store.read_json(_snapshot_filename(doc_token), default=None)
        return rec if isinstance(rec, dict) else None

    def _write_doc_record(self, doc_token: str, record: dict[str, Any]) -> None:
        clean = copy.deepcopy(record)
        clean["updated_at"] = _now_iso()
        self.store.write_json(clean, _snapshot_filename(doc_token))

        summary_entry = {
            "doc_token": doc_token,
            "doc_url": str(clean.get("doc_url") or ""),
            "title": str(clean.get("title") or ""),
            "chat_id": str(clean.get("chat_id") or ""),
            "chat_type": str(clean.get("chat_type") or "group"),
            "sender_open_id": str(clean.get("sender_open_id") or ""),
            "channel_name": str(clean.get("channel_name") or "feishu"),
            "tenant_trust_tier": str(clean.get("tenant_trust_tier") or "unclassified"),
            "app_id": str(clean.get("app_id") or ""),
            "degrade_level": str(clean.get("degrade_level") or feishu_docx.DEGRADE_L1_FULL),
            "counts": dict(clean.get("counts") or {}),
            "status": str(clean.get("status") or "active"),
            "created_at": str(clean.get("created_at") or clean["updated_at"]),
            "updated_at": clean["updated_at"],
        }

        def _apply(ledger: dict[str, Any]) -> None:
            ledger.setdefault("docs", {})[doc_token] = summary_entry

        self._mutate_ledger(_apply)

    def _resolve_chat_context(self) -> dict[str, Any]:
        rc = self.params.get("reply_context")
        rc = rc if isinstance(rc, dict) else {}

        env_origin = str(os.environ.get("FRAGO_SESSION_ORIGIN") or "").strip().lower()
        env_tier = str(os.environ.get("FRAGO_TENANT_TRUST_TIER") or "").strip().lower()
        env_channel = str(os.environ.get("FRAGO_CHANNEL_INSTANCE") or "").strip()
        env_chat_id = str(os.environ.get("FRAGO_CHAT_ID") or "").strip()

        raw_chat_id = str(self.params.get("chat_id") or rc.get("chat_id") or "").strip()
        chat_id = raw_chat_id or env_chat_id
        chat_type = str(
            self.params.get("chat_type") or rc.get("chat_type") or os.environ.get("FRAGO_CHAT_TYPE") or "group"
        ).strip().lower()
        if chat_type not in ("p2p", "group"):
            chat_type = "group"
        sender_open_id = str(
            self.params.get("sender_open_id")
            or rc.get("open_id")
            or rc.get("sender_id")
            or os.environ.get("FRAGO_SENDER_OPEN_ID")
            or ""
        ).strip()
        raw_channel = str(self.params.get("channel_name") or rc.get("channel") or "").strip()
        channel_name = raw_channel or env_channel or "feishu"

        raw_tier = str(self.params.get("tenant_trust_tier") or "").strip().lower()
        valid_tiers = ("owner_internal", "external_client", "unclassified")
        norm_env_tier = env_tier if env_tier in valid_tiers else ""
        norm_raw_tier = raw_tier if raw_tier in valid_tiers else ""

        # Defense-in-depth: if the recipe subprocess runs inside an external/unclassified
        # channel session, forbid direct-param privilege escalation or cross-channel/chat spoofing.
        is_restricted_env = (
            norm_env_tier in ("external_client", "unclassified")
            or (env_origin == "channel" and norm_env_tier != "owner_internal" and bool(env_channel or env_chat_id))
        )
        if is_restricted_env:
            if norm_raw_tier == "owner_internal":
                raise self.fail(
                    "越权拒绝：外部租户或未分类通道会话严禁声明 owner_internal 权限。"
                )
            if env_channel and raw_channel and raw_channel != env_channel:
                raise self.fail(
                    f"越权拒绝：当前通道会话锁定 {env_channel!r}，严禁跨通道访问 {raw_channel!r}。"
                )
            if env_chat_id and raw_chat_id and raw_chat_id != env_chat_id:
                raise self.fail(
                    f"越权拒绝：当前通道会话锁定 {env_chat_id!r}，严禁跨会话访问 {raw_chat_id!r}。"
                )
            tenant_trust_tier = norm_env_tier or norm_raw_tier or "unclassified"
            if env_channel:
                channel_name = env_channel
            if env_chat_id:
                chat_id = env_chat_id
        else:
            tenant_trust_tier = norm_raw_tier or norm_env_tier or "unclassified"

        return {
            "chat_id": chat_id,
            "chat_type": chat_type,
            "sender_open_id": sender_open_id,
            "channel_name": channel_name,
            "tenant_trust_tier": tenant_trust_tier,
        }

    def _record_belongs_to_caller(
        self,
        rec: dict[str, Any],
        ctx: dict[str, Any],
        app_id: str,
        *,
        strict_owner_chat: bool = False,
    ) -> bool:
        """Unified ownership predicate enforcing channel, chat, app_id, and tenant isolation."""
        caller_tier = ctx["tenant_trust_tier"]
        caller_channel = ctx["channel_name"]
        caller_chat_id = ctx["chat_id"]
        caller_sender = ctx["sender_open_id"]
        caller_app_id = str(app_id or "").strip()

        rec_tier = str(rec.get("tenant_trust_tier") or "unclassified").strip().lower() or "unclassified"
        rec_channel = str(rec.get("channel_name") or "").strip()
        rec_chat_id = str(rec.get("chat_id") or "").strip()
        rec_sender = str(rec.get("sender_open_id") or "").strip()
        rec_app_id = str(rec.get("app_id") or "").strip()

        # Cross-app credential mismatch is always rejected regardless of trust tier.
        if caller_app_id and rec_app_id and rec_app_id != caller_app_id:
            return False

        if caller_tier != "owner_internal":
            if rec_tier == "owner_internal":
                return False
            if not rec_channel or rec_channel != caller_channel:
                return False
            if caller_app_id and rec_app_id != caller_app_id:
                return False
            if rec_chat_id or caller_chat_id:
                if not rec_chat_id or not caller_chat_id or rec_chat_id != caller_chat_id:
                    return False
            else:
                if not rec_sender or not caller_sender or rec_sender != caller_sender:
                    return False
            return True

        # owner_internal: still enforce channel match when both are present,
        # and chat_id match for implicit listing/resolution.
        if caller_channel and rec_channel and rec_channel != caller_channel:
            return False
        return not (strict_owner_chat and caller_chat_id and rec_chat_id != caller_chat_id)

    def _assert_doc_ownership(
        self,
        rec: dict[str, Any] | None,
        ctx: dict[str, Any],
        app_id: str,
        *,
        allow_missing_for_owner: bool = False,
    ) -> None:
        """Physically reject cross-tenant, cross-chat, cross-app, or unknown doc_token access."""
        caller_tier = ctx["tenant_trust_tier"]
        if not isinstance(rec, dict):
            if caller_tier != "owner_internal" or not allow_missing_for_owner:
                raise self.fail(
                    "越权拒绝：目标 doc_token 不属于当前飞书通道或会话。"
                )
            return
        if not self._record_belongs_to_caller(rec, ctx, app_id, strict_owner_chat=False):
            raise self.fail(
                "越权拒绝：目标 doc_token 不属于当前飞书通道或会话。"
            )

    def _resolve_doc_token(self, ctx: dict[str, Any], app_id: str) -> str:
        explicit = str(self.params.get("doc_token") or "").strip()
        if explicit:
            return explicit
        ledger = self._read_ledger()
        docs = ledger.get("docs") or {}
        best_tok = ""
        best_ts = ""
        for tok, rec in docs.items():
            if not isinstance(rec, dict):
                continue
            if str(rec.get("status") or "active") != "active":
                continue
            if not self._record_belongs_to_caller(rec, ctx, app_id, strict_owner_chat=True):
                continue
            ts = str(rec.get("updated_at") or rec.get("created_at") or "")
            if not best_tok or ts >= best_ts:
                best_tok = str(tok)
                best_ts = ts
        if not best_tok:
            raise self.fail(
                "未找到目标决策云文档：请传入 doc_token，或先在当前会话通过 create 创建决策云文档。"
            )
        return best_tok

    # ── status (@export 只读，零网络、零写盘) ─────────────────────────────────

    @export
    def mode_status(self) -> dict[str, Any]:
        """只读查询本配方账本中绑定或活跃的决策云文档，零网络、零写盘。"""
        ledger = self._read_ledger()
        docs = ledger.get("docs") or {}
        explicit_tok = str(self.params.get("doc_token") or "").strip()
        ctx = self._resolve_chat_context()
        app_id = self._peek_app_id()

        if explicit_tok:
            rec = docs.get(explicit_tok)
            if not isinstance(rec, dict):
                rec = self._read_doc_record(explicit_tok)
            self._assert_doc_ownership(
                rec,
                ctx,
                app_id,
                allow_missing_for_owner=True,
            )
            return {
                "found": isinstance(rec, dict),
                "doc_token": explicit_tok,
                "doc": rec if isinstance(rec, dict) else None,
            }

        matched: list[dict[str, Any]] = []
        for rec in docs.values():
            if not isinstance(rec, dict):
                continue
            if not self._record_belongs_to_caller(rec, ctx, app_id, strict_owner_chat=True):
                continue
            matched.append(rec)

        matched.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
        return {
            "count": len(matched),
            "active_doc": matched[0] if matched else None,
            "docs": matched,
        }

    # ── create ───────────────────────────────────────────────────────────────

    def mode_create(self) -> dict[str, Any]:
        """创建三栏倒金字塔决策云文档并持久化基线快照。"""
        ctx = self._resolve_chat_context()
        title = str(self.params.get("title") or "").strip() or "多事务信息同步与待拍板看板"
        items = self.params.get("items")
        if not isinstance(items, list) or not items:
            raise self.fail("参数不过关（1 处）：\n  items: create 必须提供非空事项列表")
        if not ctx["chat_id"] and not ctx["sender_open_id"]:
            raise self.fail("参数不过关（1 处）：\n  chat_id: 缺少目标会话 chat_id（或私聊 sender_open_id）")

        editors = self.params.get("editors")
        clean_editors = (
            [str(e).strip() for e in editors if str(e).strip()]
            if isinstance(editors, list)
            else None
        )
        overview_cols = self.params.get("overview_columns")
        clean_cols = (
            [str(c).strip() for c in overview_cols if str(c).strip()]
            if isinstance(overview_cols, list)
            else None
        )
        subdir = (
            f"p2p_{ctx['sender_open_id'][-8:]}"
            if ctx["chat_type"] == "p2p" and ctx["sender_open_id"]
            else (f"chat_{ctx['chat_id'][-8:]}" if ctx["chat_id"] else "default")
        )

        engine = self._make_engine()
        res = engine.create_decision_board(
            title=title,
            items=items,
            chat_id=ctx["chat_id"],
            chat_type=ctx["chat_type"],
            sender_open_id=ctx["sender_open_id"],
            editors=clean_editors,
            folder_token=str(self.params.get("folder_token") or "").strip(),
            subdir_name=subdir,
            summary_window=str(self.params.get("summary_window") or "").strip(),
            overview_columns=clean_cols,
        )

        if not res.get("doc_available"):
            return res

        doc_token = str(res["doc_token"])
        now = _now_iso()
        record = {
            "doc_token": doc_token,
            "doc_url": res["doc_url"],
            "folder_token": res.get("folder_token", ""),
            "title": res["title"],
            "summary_window": res.get("summary_window", ""),
            "callout_block_id": res.get("callout_block_id", ""),
            "callout_text_block_id": res.get("callout_text_block_id", ""),
            "chat_id": ctx["chat_id"],
            "chat_type": ctx["chat_type"],
            "sender_open_id": ctx["sender_open_id"],
            "editors": clean_editors or [],
            "channel_name": ctx["channel_name"],
            "tenant_trust_tier": ctx["tenant_trust_tier"],
            "app_id": self._peek_app_id(),
            "degrade_level": res["degrade_level"],
            "missing_scopes": res.get("missing_scopes") or [],
            "counts": res.get("counts") or {},
            "item_meta": res.get("item_meta") or {},
            "subdocs": res.get("subdocs") or {},
            "baseline_snapshot": res.get("baseline_snapshot") or {},
            "status": "active",
            "created_at": now,
            "updated_at": now,
        }
        with self.lock(f"doc_{doc_token}", stale_after=30):
            self._write_doc_record(doc_token, record)

        return {
            "doc_available": True,
            "permission_blocked": False,
            "degrade_required": bool(res.get("degrade_required", False)),
            "degrade_level": res["degrade_level"],
            "fallback_format": res.get("fallback_format", ""),
            "doc_token": doc_token,
            "doc_url": res["doc_url"],
            "folder_token": res.get("folder_token", ""),
            "title": res["title"],
            "counts": res.get("counts") or {},
            "permission": res.get("permission") or {},
            "missing_scopes": res.get("missing_scopes") or [],
            "subdocs": res.get("subdocs") or {},
            "mermaid_embedded": res.get("mermaid_embedded", 0),
            "entry_message_preview": res.get("entry_message_preview", ""),
        }

    # ── read_decisions ───────────────────────────────────────────────────────

    def mode_read_decisions(self) -> dict[str, Any]:
        """全量分页并差分回读人类勾选框、高亮批注、新增编辑与主/子文档评论。"""
        ctx = self._resolve_chat_context()
        app_id = self._peek_app_id()
        doc_token = self._resolve_doc_token(ctx, app_id)
        record = self._read_doc_record(doc_token)
        ownership_rec = record or (self._read_ledger().get("docs") or {}).get(doc_token)
        self._assert_doc_ownership(
            ownership_rec,
            ctx,
            app_id,
            allow_missing_for_owner=True,
        )
        if record is None:
            record = {
                "doc_token": doc_token,
                "chat_type": ctx["chat_type"],
                "item_meta": {},
                "subdocs": {},
                "baseline_snapshot": {},
            }
        include_comments = bool(self.params.get("include_comments", True))
        engine = self._make_engine()
        return engine.read_human_decisions(
            doc_token=doc_token,
            record=record,
            include_comments=include_comments,
        )

    # ── update_item ──────────────────────────────────────────────────────────

    def mode_update_item(self) -> dict[str, Any]:
        """加跨平台锁并按乐观锁无损反写执行回执、自动三栏流转。"""
        ctx = self._resolve_chat_context()
        app_id = self._peek_app_id()
        doc_token = self._resolve_doc_token(ctx, app_id)
        item_key = str(self.params.get("item_key") or "").strip()
        new_state = str(self.params.get("state") or "").strip().lower()
        receipt = str(self.params.get("receipt") or "").strip()

        missing = []
        if not item_key:
            missing.append("  item_key: 不能为空（如 D1）")
        if new_state not in feishu_docx.STATE_TO_SECTION:
            missing.append(
                f"  state: 须为 {list(feishu_docx.STATE_TO_SECTION)} 之一，收到 {new_state!r}"
            )
        if not receipt:
            missing.append("  receipt: 不能为空，需提供人话执行回执")
        if missing:
            raise self.fail(f"参数不过关（{len(missing)} 处）：\n" + "\n".join(missing))

        # Pre-flight ownership gate before initializing client or acquiring lock
        pre_rec = self._read_doc_record(doc_token) or (self._read_ledger().get("docs") or {}).get(doc_token)
        self._assert_doc_ownership(pre_rec, ctx, app_id, allow_missing_for_owner=True)

        engine = self._make_engine()
        with self.lock(f"doc_{doc_token}", stale_after=30):
            record = self._read_doc_record(doc_token)
            self._assert_doc_ownership(
                record or (self._read_ledger().get("docs") or {}).get(doc_token),
                ctx,
                app_id,
                allow_missing_for_owner=True,
            )
            if record is None:
                raise self.fail(f"本地台账未找到文档 {doc_token} 的基线记录，无法执行安全搬移。")
            res = engine.update_item(
                doc_token=doc_token,
                record=record,
                item_key=item_key,
                new_state=new_state,
                receipt_text=receipt,
            )
            record["counts"] = res["counts"]
            record["item_meta"] = res["item_meta"]
            record["baseline_snapshot"] = res["baseline_snapshot"]
            self._write_doc_record(doc_token, record)
            return {
                "ok": True,
                "doc_token": doc_token,
                "doc_url": record.get("doc_url", ""),
                "item_key": res["item_key"],
                "previous_section": res["previous_section"],
                "current_section": res["current_section"],
                "new_state": res["new_state"],
                "migrated": res["migrated"],
                "migration_degraded": res["migration_degraded"],
                "degrade_reason": res["degrade_reason"],
                "revision_id": res["revision_id"],
                "counts": res["counts"],
                "retries_used": res["retries_used"],
            }

    # ── attach_subdoc ────────────────────────────────────────────────────────

    def mode_attach_subdoc(self) -> dict[str, Any]:
        """在同受管目录新建专项子文档、继承协作者权限并回插主文档链接。"""
        ctx = self._resolve_chat_context()
        app_id = self._peek_app_id()
        doc_token = self._resolve_doc_token(ctx, app_id)
        item_key = str(self.params.get("item_key") or "").strip()
        title = str(self.params.get("title") or "").strip()
        content = str(self.params.get("content") or "").strip()

        missing = []
        if not item_key:
            missing.append("  item_key: 不能为空（如 D1）")
        if not title:
            missing.append("  title: 子文档标题不能为空")
        if not content:
            missing.append("  content: 子文档 Markdown 正文不能为空")
        if missing:
            raise self.fail(f"参数不过关（{len(missing)} 处）：\n" + "\n".join(missing))

        # Pre-flight ownership gate before initializing client or acquiring lock
        pre_rec = self._read_doc_record(doc_token) or (self._read_ledger().get("docs") or {}).get(doc_token)
        self._assert_doc_ownership(pre_rec, ctx, app_id, allow_missing_for_owner=True)

        engine = self._make_engine()
        with self.lock(f"doc_{doc_token}", stale_after=30):
            record = self._read_doc_record(doc_token)
            self._assert_doc_ownership(
                record or (self._read_ledger().get("docs") or {}).get(doc_token),
                ctx,
                app_id,
                allow_missing_for_owner=True,
            )
            if record is None:
                raise self.fail(f"本地台账未找到文档 {doc_token} 的记录。")
            res = engine.attach_subdoc(
                doc_token=doc_token,
                record=record,
                item_key=item_key,
                title=title,
                content_markdown=content,
            )
            record["subdocs"] = res["subdocs"]
            record["baseline_snapshot"] = res["baseline_snapshot"]
            self._write_doc_record(doc_token, record)
            return {
                "ok": True,
                "doc_token": doc_token,
                "item_key": item_key,
                "subdoc_token": res["subdoc_token"],
                "subdoc_url": res["subdoc_url"],
                "subdoc_title": res["subdoc_title"],
                "permission": res["permission"],
            }


FeishuDecisionDoc.main()
