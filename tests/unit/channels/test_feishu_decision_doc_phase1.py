"""Comprehensive Phase 1 offline tests for PM-RELEASE-20261230-FEISHU-DOC-MULTISYNC-P1-1.

Covers:
A. Ontology v1.10.0 guardrails, single-direction isolation, kinetic contracts & whitelist projection.
B. Channel policy, P2P sender_open_id & active doc prompt injection, Book seeding, and
   exact 2-line builtin-rules.json hook engine verification.
C. Shared FeishuDocxClient & DecisionBoardEngine offline Mock suite:
   429 backoff, pre-probe L3 zero-orphan degrade, Q2=A P2P/group/--editors/L2 permissions,
   two-step zero-blank-line native tables with >9-row auto-split, 3-step image + Mermaid embed,
   >500-block pagination, 4-modality diff (checkbox/highlight/added-edited/main+subdoc comments),
   group irreversible strong-auth gate, revision conflict retry, composite-block safe degradation,
   and privacy path sanitization.
D. feishu_console $ref secret sharing fix, bot deletion cleanup, and same-slot fallback isolation.
E. Bundled Official feishu_decision_doc recipe discovery, hygiene, contract/checks validation,
   and store+lock lifecycle execution.
F. frago channel doc auto-inheritance & cross-tenant privilege escalation adversarial tests.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import re
import subprocess
import sys
import types
import urllib.error
import urllib.parse
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from frago.channels import feishu_docx
from frago.channels.doc_cli_service import (
    ChannelDocContextError,
    CrossTenantAccessError,
    resolve_channel_doc_context,
    run_channel_doc_operation,
)
from frago.cli.channel_commands import channel_group
from frago.init import config_manager, user_resource_seed
from frago.init.hook_binary import get_bundled_binary_path
from frago.init.models import Config, TaskIngestionChannel, TaskIngestionConfig
from frago.ontology import (
    CHANNEL_TENANT_TRUST_TIERS,
    COLLABORATIVE_DOC_DEGRADE_LEVELS,
    COLLABORATIVE_DOC_ITEM_STATES,
    DomainClassRegistry,
    InvariantViolationError,
    OntologyIntrospector,
    PostconditionViolationError,
    PreconditionViolationError,
    ProjectionValidationError,
    build_sync_collaborative_decision_doc_contract,
    is_cross_tenant_profile_override_allowed,
    map_collab_item_state_to_section,
    ontological_action,
    project_collaborative_decision_doc_dict,
    requires_group_strong_auth,
)
from frago.recipes import checks as recipe_checks
from frago.recipes import contract as recipe_contract
from frago.recipes.exceptions import RecipeValidationError
from frago.recipes.metadata import parse_metadata_file
from frago.recipes.registry import RecipeRegistry
from frago.recipes.runner import RecipeRunner
from frago.server.services.channel_policy import (
    build_channel_reply_guide,
    build_channel_system_prompt,
    get_channel_policy,
    resolve_active_decision_doc_binding,
)
from frago.server.services.primary import rendering as pa_rendering
from frago.server.services.recipe_secrets_service import RecipeSecretsService
from frago.server.services.routing.channel_route_resolver import ChannelRouteResolver

REPO_ROOT = Path(__file__).resolve().parents[3]
BUILTIN_RULES_PATH = REPO_ROOT / "src" / "frago" / "resources" / "hook" / "builtin-rules.json"
BUNDLED_FEISHU_ROOT = (
    REPO_ROOT / "src" / "frago" / "resources" / "recipes" / "atomic" / "system"
)


# =============================================================================
# Fake Stateful Feishu Docx / Drive HTTP Backend (Pure Offline)
# =============================================================================


class _FakeHTTPResp:
    def __init__(self, body: dict[str, Any], status: int = 200) -> None:
        self._raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResp:
        return self

    def __exit__(self, *_a: Any) -> None:
        return None


class FakeFeishuDocxServer:
    """In-memory mock of Feishu Open Platform Docx v1 + Drive v1 + Permissions + Comments."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.blocks: dict[str, dict[str, dict[str, Any]]] = {}  # doc_token -> {block_id: block}
        self.folders: dict[str, list[dict[str, Any]]] = {"fld_root": []}
        self.permissions: dict[str, list[dict[str, Any]]] = {}
        self.public_perms: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.uploaded_media: list[dict[str, Any]] = []
        self.call_log: list[tuple[str, str]] = []
        self._seq = 0

        # Fault injection hooks
        self.probe_error: tuple[int, dict[str, Any]] | None = None
        self.fail_member_perm_modes: set[str] = set()  # e.g. {"full_access", "edit", "openchat"}
        self.fail_public_share_modes: set[str] = set()  # e.g. {"tenant_editable"}
        self.comment_permission_blocked: bool = False
        self.rate_limit_remaining: int = 0
        self.revision_conflict_once: bool = False
        self.page_size_override: int = 500

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq:04d}"

    def _http_err(self, status: int, body: dict[str, Any]) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            url="https://open.feishu.cn/open-apis/mock",
            code=status,
            msg="mock error",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(json.dumps(body, ensure_ascii=False).encode("utf-8")),
        )

    def open(self, req: urllib.request.Request, timeout: float = 15.0) -> _FakeHTTPResp:  # noqa: ARG002
        parsed = urllib.parse.urlsplit(req.full_url)
        path = parsed.path
        if path.startswith("/open-apis"):
            path = path[len("/open-apis") :]
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        method = req.get_method().upper()
        self.call_log.append((method, path))

        if path == "/auth/v3/tenant_access_token/internal":
            return _FakeHTTPResp({"code": 0, "tenant_access_token": "t-mock-token", "expire": 7200})

        # Rate limit fault injection
        if self.rate_limit_remaining > 0:
            self.rate_limit_remaining -= 1
            raise self._http_err(429, {"code": 99991400, "msg": "rate limit exceeded"})

        raw_data = req.data or b""
        payload: dict[str, Any] = {}
        ctype = req.get_header("Content-type") or ""
        if raw_data and "json" in ctype:
            payload = json.loads(raw_data.decode("utf-8"))

        # 1. Root / folder meta probe
        if path == "/drive/explorer/v2/root_folder/meta" or (
            path.startswith("/drive/explorer/v2/folder/") and path.endswith("/meta")
        ):
            if self.probe_error is not None:
                status, body = self.probe_error
                raise self._http_err(status, body)
            return _FakeHTTPResp({"code": 0, "data": {"token": "fld_root"}})

        # 2. Drive files list / create folder
        if path == "/drive/v1/files" and method == "GET":
            ftok = query.get("folder_token", "fld_root")
            return _FakeHTTPResp(
                {"code": 0, "data": {"files": list(self.folders.get(ftok, [])), "has_more": False}}
            )

        if path == "/drive/v1/files/create_folder" and method == "POST":
            parent = payload.get("folder_token", "fld_root")
            name = payload.get("name", "folder")
            new_tok = self._next_id("fld")
            self.folders.setdefault(parent, []).append({"type": "folder", "name": name, "token": new_tok})
            self.folders.setdefault(new_tok, [])
            return _FakeHTTPResp({"code": 0, "data": {"token": new_tok}})

        # 3. Create document
        if path == "/docx/v1/documents" and method == "POST":
            doc_id = self._next_id("doxcn")
            title = str(payload.get("title") or "")
            self.docs[doc_id] = {
                "document_id": doc_id,
                "title": title,
                "folder_token": str(payload.get("folder_token") or ""),
                "revision_id": 1,
            }
            self.blocks[doc_id] = {
                doc_id: {
                    "block_id": doc_id,
                    "block_type": 1,
                    "parent_id": "",
                    "children": [],
                    "page": {"elements": [{"text_run": {"content": title}}]},
                }
            }
            return _FakeHTTPResp({"code": 0, "data": {"document": self.docs[doc_id]}})

        # 4. Batch query meta URL
        if path == "/drive/v1/metas/batch_query" and method == "POST":
            metas = []
            for item in payload.get("request_docs") or []:
                tok = item.get("doc_token", "")
                metas.append({"doc_token": tok, "url": f"https://demo-corp.feishu.cn/docx/{tok}"})
            return _FakeHTTPResp({"code": 0, "data": {"metas": metas}})

        # 5. Permissions members / public
        m_perm = re.match(r"^/drive/v1/permissions/([^/]+)/members$", path)
        if m_perm and method == "POST":
            tok = m_perm.group(1)
            mtype = str(payload.get("member_type") or "")
            perm = str(payload.get("perm") or "")
            if perm in self.fail_member_perm_modes or mtype in self.fail_member_perm_modes or "all" in self.fail_member_perm_modes:
                raise self._http_err(
                    403,
                    {
                        "code": 99991672,
                        "msg": "Access denied",
                        "error": {"permission_violations": [{"subject": "docs:permission.member:create"}]},
                    },
                )
            self.permissions.setdefault(tok, []).append(dict(payload))
            return _FakeHTTPResp({"code": 0, "data": {"member": payload}})

        m_pub = re.match(r"^/drive/v1/permissions/([^/]+)/public$", path)
        if m_pub and method == "PATCH":
            tok = m_pub.group(1)
            ent = str(payload.get("link_share_entity") or "")
            if ent in self.fail_public_share_modes or "all" in self.fail_public_share_modes:
                raise self._http_err(
                    403,
                    {
                        "code": 99991672,
                        "msg": "Access denied",
                        "error": {"permission_violations": [{"subject": "docs:permission.setting:write_only"}]},
                    },
                )
            self.public_perms[tok] = dict(payload)
            return _FakeHTTPResp({"code": 0, "data": {"permission_public": payload}})

        # 6. Get document meta
        m_doc = re.match(r"^/docx/v1/documents/([^/]+)$", path)
        if m_doc and method == "GET":
            tok = m_doc.group(1)
            return _FakeHTTPResp({"code": 0, "data": {"document": self.docs[tok]}})

        # 7. List blocks (with pagination support!)
        m_list = re.match(r"^/docx/v1/documents/([^/]+)/blocks$", path)
        if m_list and method == "GET":
            tok = m_list.group(1)
            ordered = self._ordered_all_blocks(tok)
            psize = min(int(query.get("page_size") or 500), self.page_size_override)
            offset = int(query.get("page_token") or 0)
            chunk = ordered[offset : offset + psize]
            next_offset = offset + len(chunk)
            has_more = next_offset < len(ordered)
            return _FakeHTTPResp(
                {
                    "code": 0,
                    "data": {
                        "items": copy.deepcopy(chunk),
                        "has_more": has_more,
                        "page_token": str(next_offset) if has_more else "",
                    },
                }
            )

        # 8. Create children
        m_children = re.match(r"^/docx/v1/documents/([^/]+)/blocks/([^/]+)/children$", path)
        if m_children and method == "POST":
            tok, parent_id = m_children.group(1), m_children.group(2)
            req_rev = int(query.get("document_revision_id") or -1)
            if self.revision_conflict_once and req_rev != -1:
                self.revision_conflict_once = False
                self.docs[tok]["revision_id"] += 1
                raise self._http_err(400, {"code": 1770006, "msg": "document revision conflict"})
            if req_rev != -1 and req_rev != self.docs[tok]["revision_id"]:
                raise self._http_err(400, {"code": 1770006, "msg": "document revision mismatch"})

            parent = self.blocks[tok][parent_id]
            p_children = parent.setdefault("children", [])
            idx = payload.get("index", -1)
            if idx is None or int(idx) < 0 or int(idx) > len(p_children):
                insert_at = len(p_children)
            else:
                insert_at = int(idx)

            created: list[dict[str, Any]] = []
            for offset, spec in enumerate(payload.get("children") or []):
                btype = int(spec.get("block_type") or 2)
                # Enforce Feishu <=9 row limit on native tables in mock!
                if btype == 31:
                    rsize = int(((spec.get("table") or {}).get("property") or {}).get("row_size") or 0)
                    csize = int(((spec.get("table") or {}).get("property") or {}).get("column_size") or 0)
                    if rsize > 9:
                        raise self._http_err(400, {"code": 1770001, "msg": "invalid param: table row_size > 9"})
                    bid = self._next_id("blk")
                    cell_ids: list[str] = []
                    for _ in range(rsize * csize):
                        cid = self._next_id("cell")
                        tid = self._next_id("ctxt")
                        self.blocks[tok][cid] = {
                            "block_id": cid,
                            "block_type": 32,
                            "parent_id": bid,
                            "children": [tid],
                            "table_cell": {},
                        }
                        self.blocks[tok][tid] = {
                            "block_id": tid,
                            "block_type": 2,
                            "parent_id": cid,
                            "children": [],
                            "text": {"elements": [{"text_run": {"content": ""}}]},
                        }
                        cell_ids.append(cid)
                    blk = {
                        "block_id": bid,
                        "block_type": 31,
                        "parent_id": parent_id,
                        "children": cell_ids,
                        "table": {
                            "cells": cell_ids,
                            "property": copy.deepcopy((spec.get("table") or {}).get("property") or {}),
                        },
                    }
                else:
                    bid = self._next_id("blk")
                    blk = copy.deepcopy(spec)
                    blk["block_id"] = bid
                    blk["parent_id"] = parent_id
                    blk.setdefault("children", [])
                self.blocks[tok][bid] = blk
                p_children.insert(insert_at + offset, bid)
                created.append(copy.deepcopy(blk))

            self.docs[tok]["revision_id"] += 1
            return _FakeHTTPResp(
                {
                    "code": 0,
                    "data": {
                        "children": created,
                        "document_revision_id": self.docs[tok]["revision_id"],
                    },
                }
            )

        # 9. Batch delete children range
        m_del = re.match(r"^/docx/v1/documents/([^/]+)/blocks/([^/]+)/children/batch_delete$", path)
        if m_del and method == "DELETE":
            tok, parent_id = m_del.group(1), m_del.group(2)
            req_rev = int(query.get("document_revision_id") or -1)
            if req_rev != -1 and req_rev != self.docs[tok]["revision_id"]:
                raise self._http_err(400, {"code": 1770006, "msg": "document revision mismatch"})
            start_i = int(payload["start_index"])
            end_i = int(payload["end_index"])
            parent = self.blocks[tok][parent_id]
            removed = parent["children"][start_i:end_i]
            del parent["children"][start_i:end_i]
            for rid in removed:
                self.blocks[tok].pop(rid, None)
            self.docs[tok]["revision_id"] += 1
            return _FakeHTTPResp(
                {"code": 0, "data": {"document_revision_id": self.docs[tok]["revision_id"]}}
            )

        # 10. Patch single block (update_text_elements / replace_image)
        m_patch = re.match(r"^/docx/v1/documents/([^/]+)/blocks/([^/]+)$", path)
        if m_patch and method == "PATCH":
            tok, bid = m_patch.group(1), m_patch.group(2)
            blk = self.blocks[tok][bid]
            if "update_text_elements" in payload:
                btype = int(blk.get("block_type") or 2)
                field = feishu_docx.BLOCK_TYPE_FIELD_MAP[btype]
                blk.setdefault(field, {})["elements"] = copy.deepcopy(
                    payload["update_text_elements"]["elements"]
                )
            elif "replace_image" in payload:
                blk.setdefault("image", {})["token"] = payload["replace_image"]["token"]
            self.docs[tok]["revision_id"] += 1
            return _FakeHTTPResp(
                {"code": 0, "data": {"document_revision_id": self.docs[tok]["revision_id"]}}
            )

        # 11. Upload media (multipart)
        if path == "/drive/v1/medias/upload_all" and method == "POST":
            ftok = self._next_id("boxcn")
            self.uploaded_media.append({"file_token": ftok, "size": len(raw_data)})
            return _FakeHTTPResp({"code": 0, "data": {"file_token": ftok}})

        # 12. Comments list
        m_cm = re.match(r"^/drive/v1/files/([^/]+)/comments$", path)
        if m_cm and method == "GET":
            if self.comment_permission_blocked:
                raise self._http_err(
                    403,
                    {
                        "code": 99991672,
                        "msg": "Access denied",
                        "error": {"permission_violations": [{"subject": "drive:file.comment:readonly"}]},
                    },
                )
            tok = m_cm.group(1)
            return _FakeHTTPResp(
                {"code": 0, "data": {"items": list(self.comments.get(tok, [])), "has_more": False}}
            )

        raise AssertionError(f"Unhandled mock endpoint: {method} {path}")

    def _ordered_all_blocks(self, tok: str) -> list[dict[str, Any]]:
        bmap = self.blocks[tok]
        visited: set[str] = set()
        out: list[dict[str, Any]] = []

        def _dfs(bid: str) -> None:
            if bid in visited or bid not in bmap:
                return
            visited.add(bid)
            blk = bmap[bid]
            out.append(blk)
            for cid in blk.get("children") or []:
                _dfs(str(cid))

        _dfs(tok)
        return out


def _sample_items(*, include_long_detail: bool = False) -> list[dict[str, Any]]:
    return [
        {
            "item_key": "D1",
            "title": "存储冷热分层方案",
            "priority": "high",
            "state": "pending_human",
            "summary": "决定外置归档策略",
            "irreversible": False,
            "options": [
                {"key": "A", "label": "冷热分层归档", "effect": "保留近 7 天热盘", "recommended": True},
                {"key": "B", "label": "维持现状", "effect": "仅告警不迁移"},
            ],
            "detail_markdown": (
                "### 背景详情\n详见 [本地日志](file:///Users/alice/.frago/data/test/log.md) 与 /Users/alice/secret.txt。\n"
                + ("超长背景细节说明内容。" * 200 if include_long_detail else "简短背景。")
            ),
            "mermaid": "flowchart LR\n  A[热盘] --> B[归档]",
        },
        {
            "item_key": "D2",
            "title": "生产环境发版授权",
            "priority": "high",
            "state": "pending_human",
            "summary": "涉及不可逆线上发版",
            "irreversible": True,
            "options": [
                {"key": "A", "label": "发布至 PyPI", "effect": "正式对外发版", "irreversible": True},
                {"key": "B", "label": "暂缓发版", "effect": "仅保留在本地 main"},
            ],
        },
        {
            "item_key": "D3",
            "title": "巡检报告同步",
            "priority": "low",
            "state": "completed",
            "selected_option": "A",
            "summary": "已完成归档",
            "options": [
                {"key": "A", "label": "已归档", "effect": "归档至工作区", "done": True},
            ],
            "receipt": "巡检已完成。",
        },
    ]


# =============================================================================
# A. Ontology v1.10.0 Guardrails & Pure Contracts
# =============================================================================


class TestOntologyV110CollaborativeDecisionDoc:
    def test_schema_integrity_classes_capabilities_and_policy(self) -> None:
        insp = OntologyIntrospector()
        assert insp.schema["ontology_version"] == "1.10.0"
        assert insp.validate_schema_integrity() == []

        reg = DomainClassRegistry()
        for cid, expected_r in (
            ("ExternalManagedAsset", "+R"),
            ("ChannelTenantTrustTier", "~R"),
            ("CollaborativeDocItemState", "~R"),
        ):
            spec = insp.get_domain_class(cid)
            assert spec is not None, f"Missing class {cid}"
            assert spec["rigidity"] == expected_r
            assert cid in reg.classes

        pol = get_channel_policy("feishu")
        assert pol.capability.supports_interactive_decision_doc is True
        assert pol.capability.multi_item_doc_min_items == 3
        assert pol.capability.multi_item_doc_min_decisions == 2
        assert pol.capability.supports_docx_checkbox_readback is True
        assert pol.capability.supports_docx_highlight_readback is True
        assert pol.capability.supports_docx_comment_readback is True
        assert pol.capability.supports_block_level_author_identity is False
        assert pol.format_policy.multi_item_doc_group_default_permission == "edit"
        assert pol.format_policy.multi_item_doc_group_irreversible_requires_strong_auth is True
        assert pol.format_policy.multi_item_doc_group_doc_checkbox_grants_human_receipt is False

        assert map_collab_item_state_to_section("pending_human") == "pending"
        assert map_collab_item_state_to_section("in_progress") == "in_progress"
        assert map_collab_item_state_to_section("blocked") == "in_progress"
        assert map_collab_item_state_to_section("completed") == "done"
        assert map_collab_item_state_to_section("superseded") == "done"

        assert CHANNEL_TENANT_TRUST_TIERS == ("unclassified", "owner_internal", "external_client")
        assert len(COLLABORATIVE_DOC_ITEM_STATES) == 5
        assert len(COLLABORATIVE_DOC_DEGRADE_LEVELS) == 3

        # Cross-tenant override helper (strictly distinguishes None vs explicit "")
        assert is_cross_tenant_profile_override_allowed("external_client", "ext1", "owner") is False
        assert is_cross_tenant_profile_override_allowed("unclassified", "ext1", "owner") is False
        assert is_cross_tenant_profile_override_allowed("external_client", "ext1", "ext1") is True
        assert is_cross_tenant_profile_override_allowed("external_client", "ext1", None) is True
        assert is_cross_tenant_profile_override_allowed("external_client", "ext1", "") is False
        assert is_cross_tenant_profile_override_allowed("external_client", "ext1", "   ") is False
        assert is_cross_tenant_profile_override_allowed("unclassified", "ext1", "") is False
        assert is_cross_tenant_profile_override_allowed("unclassified", "", "") is True
        assert is_cross_tenant_profile_override_allowed("unclassified", "", "other") is False
        assert is_cross_tenant_profile_override_allowed("owner_internal", "bot1", "bot2") is True
        assert is_cross_tenant_profile_override_allowed("owner_internal", "bot1", "") is True
        assert is_cross_tenant_profile_override_allowed("invalid_tier", "ext1", None) is False

        # Group irreversible strong-auth helper
        assert requires_group_strong_auth("group", True) is True
        assert requires_group_strong_auth("p2p", True) is False
        assert requires_group_strong_auth("group", False) is False

    def test_kinetic_contract_and_whitelist_projection_guardrails(self) -> None:
        contract = build_sync_collaborative_decision_doc_contract()

        @ontological_action(contract)
        def _exec_sync(
            *,
            operation: str,
            channel_name: str,
            chat_id: str,
            chat_type: str,
            session_secret_profile: str,
            requested_secret_profile: str | None,
            tenant_trust_tier: str,
            irreversible: bool,
            destructive_clear_requested: bool,
            out: dict[str, Any],
        ) -> dict[str, Any]:
            _ = (
                operation,
                channel_name,
                chat_id,
                chat_type,
                session_secret_profile,
                requested_secret_profile,
                tenant_trust_tier,
                irreversible,
                destructive_clear_requested,
            )
            return out

        base_kwargs: dict[str, Any] = {
            "operation": "update_item",
            "channel_name": "feishu:client_a",
            "chat_id": "oc_client",
            "chat_type": "group",
            "session_secret_profile": "client_a",
            "requested_secret_profile": "client_a",
            "tenant_trust_tier": "external_client",
            "irreversible": False,
            "destructive_clear_requested": False,
            "out": {"ok": True},
        }
        assert _exec_sync(**base_kwargs) == {"ok": True}
        # Omitted requested_secret_profile (None) means "keep session slot" -> allowed
        assert _exec_sync(**{**base_kwargs, "requested_secret_profile": None}) == {"ok": True}

        # Precondition / Invariant: cross-slot override AND explicit "" default-slot escape rejected
        with pytest.raises((PreconditionViolationError, InvariantViolationError)):
            _exec_sync(**{**base_kwargs, "requested_secret_profile": "owner_default"})
        with pytest.raises((PreconditionViolationError, InvariantViolationError)):
            _exec_sync(**{**base_kwargs, "requested_secret_profile": ""})

        # Precondition: destructive clear forbidden
        with pytest.raises(PreconditionViolationError):
            _exec_sync(**{**base_kwargs, "destructive_clear_requested": True})

        # Postcondition: L3 permission block MUST NOT leave orphan doc_token
        with pytest.raises(PostconditionViolationError):
            _exec_sync(
                **{
                    **base_kwargs,
                    "operation": "create",
                    "out": {
                        "permission_blocked": True,
                        "degrade_level": "L3_attachment_fallback",
                        "missing_scopes": ["docx:document"],
                        "doc_token": "doxcn_orphan_bad",
                    },
                }
            )

        # Postcondition: group irreversible read_decisions MUST require strong auth
        with pytest.raises(PostconditionViolationError):
            _exec_sync(
                **{
                    **base_kwargs,
                    "operation": "read_decisions",
                    "irreversible": True,
                    "out": {"requires_strong_auth": False, "human_decision_receipt_issued": True},
                }
            )

        # Invariant: no secret or local private path leak in output
        with pytest.raises(InvariantViolationError):
            _exec_sync(**{**base_kwargs, "out": {"doc_url": "/Users/alice/.frago/secret"}})

        # Whitelist projection rejects secret fields
        with pytest.raises(ProjectionValidationError):
            project_collaborative_decision_doc_dict(
                {"doc_token": "doxcn1", "app_secret": "leak"}
            )
        proj = project_collaborative_decision_doc_dict(
            {
                "channel_instance_id": "feishu:client_a",
                "chat_id": "oc_1",
                "chat_type": "group",
                "tenant_trust_tier": "external_client",
                "doc_token": "doxcn1",
                "doc_url": "https://demo.feishu.cn/docx/doxcn1",
                "title": "客户周度决策",
                "degrade_level": "L1_full_interactive",
                "item_states": {"D1": "pending_human", "D2": "completed"},
            }
        )
        assert proj.to_public_dict()["tenant_trust_tier"] == "external_client"
        assert proj.to_public_dict()["item_states"] == {"D1": "pending_human", "D2": "completed"}


# =============================================================================
# B. Channel Policy, Prompt Injection, Book Seeding & Hook Engine Check
# =============================================================================


class TestChannelPropagationBookAndHooks:
    def test_prompts_inject_multisync_doc_sender_open_id_and_active_doc(self, tmp_path: Path) -> None:
        sys_p = build_channel_system_prompt("feishu")
        assert "frago channel doc" in sys_p
        assert "feishu_decision_doc" in sys_p
        assert "frago book feishu-multisync-decision-doc" in sys_p

        guide = build_channel_reply_guide(
            "feishu",
            active_decision_doc_url="https://demo.feishu.cn/docx/doxcnActive",
            active_decision_doc_title="今日待拍板看板",
        )
        assert "frago channel doc" in guide
        assert "[当前活跃决策云文档] 今日待拍板看板: https://demo.feishu.cn/docx/doxcnActive" in guide

        # Rendering propagates P2P sender_open_id and active decision doc link
        svc = SimpleNamespace(_schedule_msg_map={})
        rendered = pa_rendering.format_queue_messages(
            svc,
            [
                {
                    "type": "user_message",
                    "channel": "feishu",
                    "msg_id": "om_p2p_1",
                    "prompt": "汇总今天三件事",
                    "reply_context": {
                        "chat_id": "oc_p2p_1",
                        "chat_name": "私聊:主理人",
                        "chat_type": "p2p",
                        "open_id": "ou_owner_p2p_test",
                        "active_decision_doc_url": "https://demo.feishu.cn/docx/doxcnLive",
                        "active_decision_doc_title": "今日看板",
                    },
                }
            ],
        )
        assert "sender_open_id: ou_owner_p2p_test" in rendered
        assert "[当前活跃决策云文档] 今日看板: https://demo.feishu.cn/docx/doxcnLive" in rendered

        # Zero-config read-only lookup from ledger.json
        ledger_dir = tmp_path / "users" / "owner" / "recipe-data" / "feishu_decision_doc"
        ledger_dir.mkdir(parents=True)
        (ledger_dir / "ledger.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "docs": {
                        "doxcnL1": {
                            "doc_token": "doxcnL1",
                            "doc_url": "https://demo.feishu.cn/docx/doxcnL1",
                            "title": "自动发现看板",
                            "chat_id": "oc_p2p_1",
                            "channel_name": "feishu",
                            "status": "active",
                            "updated_at": "2026-12-30T10:00:00Z",
                        }
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        found = resolve_active_decision_doc_binding("feishu", "oc_p2p_1", frago_home=tmp_path)
        assert found is not None
        assert found["doc_token"] == "doxcnL1"

    def test_book_seeding_places_feishu_multisync_topic_and_indexes(self, tmp_path: Path) -> None:
        report = user_resource_seed.seed_user_resources(home=tmp_path)
        assert not report.failed
        book_file = tmp_path / "book" / "feishu-multisync-decision-doc.md"
        assert book_file.is_file()
        body = book_file.read_text(encoding="utf-8")
        assert "frago channel doc" in body
        assert "L1" in body and "L2" in body and "L3" in body
        assert "feishu-multisync-decision-doc" in (tmp_path / "book" / "_index.yaml").read_text(encoding="utf-8")
        assert "feishu-multisync-decision" in (tmp_path / "book" / "_scenes.yaml").read_text(encoding="utf-8")

    def test_builtin_rules_exact_pointer_fires_on_feishu_only_via_real_engine(self, tmp_path: Path) -> None:
        rules_raw = BUILTIN_RULES_PATH.read_text(encoding="utf-8")
        rules_doc = json.loads(rules_raw)
        by_id = {r["id"]: r for r in rules_doc["rules"]}
        assert "feishu-multisync-decision-doc" in by_id["builtin-session-start-channel-feishu-guide"]["action"]["text"]
        assert "feishu-multisync-decision-doc" in by_id["builtin-prompt-channel-feishu-contract"]["action"]["text"]

        binary = get_bundled_binary_path()
        for ev_name, payload in (
            ("SessionStart", {"session_id": f"s-{uuid.uuid4().hex[:8]}", "hook_event_name": "SessionStart"}),
            (
                "UserPromptSubmit",
                {
                    "session_id": f"s-{uuid.uuid4().hex[:8]}",
                    "hook_event_name": "UserPromptSubmit",
                    "prompt": "汇报进度",
                },
            ),
        ):
            # Use a fresh isolated HOME per event so SessionStart's `frago book --brief`
            # never triggers installed-package seeding onto the next event's builtin-rules.json.
            home_dir = tmp_path / f"hook_home_{ev_name}_{uuid.uuid4().hex[:6]}"
            hook_dir = home_dir / ".frago" / "hook"
            hook_dir.mkdir(parents=True)
            (hook_dir / "builtin-rules.json").write_text(rules_raw, encoding="utf-8")
            base_env = {
                "HOME": str(home_dir),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "TMPDIR": str(tmp_path),
            }
            feishu_env = {
                **base_env,
                "FRAGO_CONV_KEY": "feishu:group:oc_demo",
                "FRAGO_SESSION_ORIGIN": "channel",
                "FRAGO_CHANNEL": "feishu",
                "FRAGO_SURFACE": "channel",
            }
            webui_env = {
                **base_env,
                "FRAGO_CONV_KEY": "conv-webui-demo",
                "FRAGO_SESSION_ORIGIN": "web",
                "FRAGO_SURFACE": "webui",
            }
            r_fs = subprocess.run(
                [str(binary), "--engine"],
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=feishu_env,
                check=True,
            )
            fs_ctx = json.loads(r_fs.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")
            assert "feishu-multisync-decision-doc" in fs_ctx, f"{ev_name} missing pointer on feishu"
            assert "frago channel doc" in fs_ctx

            r_wb = subprocess.run(
                [str(binary), "--engine"],
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=webui_env,
                check=True,
            )
            wb_ctx = json.loads(r_wb.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")
            assert "feishu-multisync-decision-doc" not in wb_ctx


# =============================================================================
# C. Shared FeishuDocxClient & DecisionBoardEngine Offline Mock Suite
# =============================================================================


class TestFeishuDocxEngineOfflineMocks:
    def _make_client_and_server(self) -> tuple[FakeFeishuDocxServer, feishu_docx.FeishuDocxClient]:
        srv = FakeFeishuDocxServer()
        client = feishu_docx.FeishuDocxClient(
            "cli_mock_app",
            "sec_mock_secret",
            sleep_fn=lambda _s: None,
            opener=srv,
        )
        return srv, client

    def test_429_rate_limit_backoff_retry_and_privacy_sanitization(self) -> None:
        srv, client = self._make_client_and_server()
        srv.rate_limit_remaining = 2  # First 2 requests return HTTP 429
        probe = client.probe_docx_capability()
        assert probe["ok"] is True

        clean = feishu_docx.sanitize_cloud_text(
            "看 [报告](file:///Users/alice/.frago/data/x/r.md) 与 /home/bob/private.txt"
        )
        assert "file://" not in clean
        assert "/Users/alice" not in clean
        assert "/home/bob" not in clean
        assert "报告" in clean

    def test_l3_pre_probe_permission_block_leaves_zero_orphan_docs(self) -> None:
        srv, client = self._make_client_and_server()
        srv.probe_error = (
            403,
            {
                "code": 99991672,
                "msg": "Access denied",
                "error": {"permission_violations": [{"subject": "docx:document"}, {"subject": "drive:drive"}]},
            },
        )
        engine = feishu_docx.DecisionBoardEngine(client)
        res = engine.create_decision_board(
            title="无权限测试",
            items=_sample_items(),
            chat_id="oc_no_perm",
            chat_type="group",
        )
        assert res["doc_available"] is False
        assert res["degrade_required"] is True
        assert res["degrade_level"] == feishu_docx.DEGRADE_L3_ATTACHMENT
        assert res["fallback_format"] == "pdf"
        assert res["doc_token"] == ""
        assert "docx:document" in res["missing_scopes"]
        # Crucially: POST /docx/v1/documents was NEVER invoked -> zero blank orphan docs!
        assert ("POST", "/docx/v1/documents") not in srv.call_log

    def test_q2a_permissions_p2p_group_editors_and_l2_readonly_degrade(self) -> None:
        # 1) 1v1 P2P: full_access fails -> gracefully falls back to edit (still L1)
        srv1, client1 = self._make_client_and_server()
        srv1.fail_member_perm_modes.add("full_access")
        eng1 = feishu_docx.DecisionBoardEngine(client1)
        r_p2p = eng1.create_decision_board(
            title="私聊看板",
            items=_sample_items(),
            chat_id="oc_p2p_1",
            chat_type="p2p",
            sender_open_id="ou_person_1",
        )
        assert r_p2p["degrade_level"] == feishu_docx.DEGRADE_L1_FULL
        assert r_p2p["permission"]["permission_mode"] == "p2p_edit"

        # 2) Group default (Q2=A): openchat edit
        srv2, client2 = self._make_client_and_server()
        eng2 = feishu_docx.DecisionBoardEngine(client2)
        r_grp = eng2.create_decision_board(
            title="群默认可编看板",
            items=_sample_items(),
            chat_id="oc_grp_1",
            chat_type="group",
        )
        assert r_grp["degrade_level"] == feishu_docx.DEGRADE_L1_FULL
        assert r_grp["permission"]["permission_mode"] == "group_default_edit"
        assert srv2.permissions[r_grp["doc_token"]][0] == {
            "member_type": "openchat",
            "member_id": "oc_grp_1",
            "perm": "edit",
        }

        # 3) Group narrowed (--editors): openchat view + specified editors edit
        srv3, client3 = self._make_client_and_server()
        eng3 = feishu_docx.DecisionBoardEngine(client3)
        r_nar = eng3.create_decision_board(
            title="群收窄编辑看板",
            items=_sample_items(),
            chat_id="oc_grp_2",
            chat_type="group",
            editors=["ou_boss_1", "ou_boss_2"],
        )
        assert r_nar["permission"]["permission_mode"] == "group_narrowed_editors"
        perms = srv3.permissions[r_nar["doc_token"]]
        assert {"member_type": "openchat", "member_id": "oc_grp_2", "perm": "view"} in perms
        assert {"member_type": "openid", "member_id": "ou_boss_1", "perm": "edit"} in perms

        # 4) L2 readonly degradation when member grant & tenant_editable both blocked
        srv4, client4 = self._make_client_and_server()
        srv4.fail_member_perm_modes.add("all")
        srv4.fail_public_share_modes.add("tenant_editable")
        eng4 = feishu_docx.DecisionBoardEngine(client4)
        r_l2 = eng4.create_decision_board(
            title="只读降级看板",
            items=_sample_items(),
            chat_id="oc_grp_l2",
            chat_type="group",
        )
        assert r_l2["doc_available"] is True
        assert r_l2["degrade_level"] == feishu_docx.DEGRADE_L2_READONLY
        assert r_l2["degrade_required"] is True
        assert "只读视图" in r_l2["entry_message_preview"]
        assert "docs:permission.member:create" in r_l2["missing_scopes"]

    def test_native_table_auto_split_over_9_rows_mermaid_embed_and_subdoc_autosplit(self) -> None:
        srv, client = self._make_client_and_server()
        # Generate 12 items -> 12 data rows -> must auto-split into 2 Feishu tables (8 + 4 data rows, each <=9 total!)
        many_items = _sample_items(include_long_detail=True) + [
            {
                "item_key": f"D{i}",
                "title": f"并发事务 {i}",
                "priority": "normal",
                "state": "pending_human",
                "summary": f"摘要 {i}",
                "options": [{"key": "A", "label": "执行", "effect": "立即执行"}],
            }
            for i in range(4, 13)
        ]

        def _fake_mermaid(_code: str, out_png: Path) -> tuple[bool, str]:
            out_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 256)
            return True, "mock_ok"

        engine = feishu_docx.DecisionBoardEngine(client)
        res = engine.create_decision_board(
            title="12 项多事务大看板",
            items=many_items,
            chat_id="oc_big",
            chat_type="group",
            mermaid_renderer=_fake_mermaid,
        )
        assert res["doc_available"] is True
        assert res["mermaid_embedded"] == 1
        assert len(srv.uploaded_media) == 1
        # D1 detail_markdown > 1500 chars -> auto-split into child subdoc
        assert "D1" in res["subdocs"]
        # Verify 2 native tables were created, each <= 9 total rows, and cells patched directly (no blank child appended)
        doc_blocks = srv.blocks[res["doc_token"]].values()
        tables = [b for b in doc_blocks if b["block_type"] == 31]
        assert len(tables) == 2
        assert all(t["table"]["property"]["row_size"] <= 9 for t in tables)
        # Verify privacy paths were scrubbed
        full_dump = json.dumps(list(doc_blocks), ensure_ascii=False)
        assert "/Users/alice" not in full_dump
        assert "file://" not in full_dump

    def test_paginated_over_500_blocks_four_modality_diff_and_group_irreversible_gate(self) -> None:
        srv, client = self._make_client_and_server()
        srv.page_size_override = 10  # Force multi-page pagination across all blocks!
        engine = feishu_docx.DecisionBoardEngine(client)
        created = engine.create_decision_board(
            title="四模态回读与强授权测试",
            items=_sample_items(),
            chat_id="oc_diff",
            chat_type="group",
        )
        doc_token = created["doc_token"]
        record = {
            **created,
            "chat_type": "group",
            "chat_id": "oc_diff",
        }

        # Inject >50 extra text blocks to make total >60 blocks (6+ pages with page_size=10)
        extra_blocks = [feishu_docx.make_text_block(f"补充记录 {i}") for i in range(60)]
        client.create_children(doc_token, doc_token, extra_blocks)

        # Simulate human editing inside Feishu doc:
        # 1) Check D1-A (reversible) AND D2-A (irreversible in group!)
        # 2) Add a yellow-highlighted custom instruction block under D1
        root_children, _ = feishu_docx._index_root_children(doc_token, client.list_all_blocks(doc_token))
        d1_insert_idx = -1
        for idx, blk in enumerate(root_children):
            txt = feishu_docx.extract_block_text(blk)
            if blk["block_type"] == 17 and txt.startswith("[D1-A]"):
                srv.blocks[doc_token][blk["block_id"]]["todo"]["style"]["done"] = True
                d1_insert_idx = idx + 1
            if blk["block_type"] == 17 and txt.startswith("[D2-A]"):
                srv.blocks[doc_token][blk["block_id"]]["todo"]["style"]["done"] = True

        assert d1_insert_idx > 0
        client.create_children(
            doc_token,
            doc_token,
            [
                {
                    "block_type": 2,
                    "text": {
                        "elements": [
                            {
                                "text_run": {
                                    "content": "优先迁移 30 天前的视频文件",
                                    "text_element_style": {"background_color": 3},
                                }
                            }
                        ]
                    },
                }
            ],
            index=d1_insert_idx,
        )

        # 3) Add a sidebar comment referencing D1
        srv.comments[doc_token] = [
            {
                "comment_id": "cm_1",
                "quote": "【D1】存储冷热分层方案",
                "is_solved": False,
                "reply_list": {
                    "replies": [
                        {"content": {"elements": [{"text_run": {"text": "记得先做只读容量盘点"}}]}}
                    ]
                },
            }
        ]

        diff = engine.read_human_decisions(doc_token=doc_token, record=record)
        assert diff["total_blocks"] >= 80
        # D1 is reversible -> appears in clear_decisions with checkbox + yellow highlight + comment!
        d1_dec = next(d for d in diff["clear_decisions"] if d["item_key"] == "D1")
        assert d1_dec["selected_option"] == "A"
        assert d1_dec["highlights"][0]["spans"][0]["background_color"] == 3
        assert "优先迁移 30 天前的视频文件" in d1_dec["highlights"][0]["spans"][0]["text"]
        assert len(d1_dec["comments"]) == 1
        assert "只读容量盘点" in d1_dec["comments"][0]["replies"][0]

        # D2 is irreversible in group chat -> MUST be blocked into strong_auth_required_items!
        assert all(d["item_key"] != "D2" for d in diff["clear_decisions"])
        d2_gate = next(d for d in diff["strong_auth_required_items"] if d["item_key"] == "D2")
        assert d2_gate["requires_strong_auth"] is True
        assert d2_gate["human_decision_receipt_issued"] is False
        assert d2_gate["strong_auth_reason"] == "group_docx_lacks_block_author_identity"

        # Verify comment missing-scope graceful skip
        srv.comment_permission_blocked = True
        diff_no_cm = engine.read_human_decisions(doc_token=doc_token, record=record)
        assert "drive:file.comment:readonly" in diff_no_cm["comments_skipped_reason"]

    def test_r1_narrowed_editors_and_p2p_never_escalate_to_tenant_editable(self) -> None:
        """P1 #3 regression (Probe 2E): narrowed --editors and 1v1 p2p degrade to L2 readonly."""
        # 1) Group --editors narrowed, member grants all 403 -> MUST NOT call tenant_editable!
        srv1, client1 = self._make_client_and_server()
        srv1.fail_member_perm_modes.add("all")
        eng1 = feishu_docx.DecisionBoardEngine(client1)
        r_narrow = eng1.create_decision_board(
            title="群收窄授编受阻回归",
            items=_sample_items(),
            chat_id="oc_grp_narrow_fail",
            chat_type="group",
            editors=["ou_boss_only"],
        )
        tok1 = r_narrow["doc_token"]
        assert r_narrow["degrade_level"] == feishu_docx.DEGRADE_L2_READONLY
        assert r_narrow["degrade_required"] is True
        assert r_narrow["permission"]["editable"] is False
        assert r_narrow["permission"]["permission_mode"] == "narrowed_editors_degraded_readonly"
        assert "docs:permission.member:create" in r_narrow["missing_scopes"]
        assert srv1.public_perms[tok1]["link_share_entity"] == "tenant_readable"

        # 2) Group --editors narrowed, openchat:view succeeds but openid:edit fails -> stay L2 without widening to tenant!
        srv2, client2 = self._make_client_and_server()
        srv2.fail_member_perm_modes.add("edit")
        eng2 = feishu_docx.DecisionBoardEngine(client2)
        r_view_only = eng2.create_decision_board(
            title="群只读已授但编辑受阻",
            items=_sample_items(),
            chat_id="oc_grp_view_ok",
            chat_type="group",
            editors=["ou_boss_only"],
        )
        tok2 = r_view_only["doc_token"]
        assert r_view_only["degrade_level"] == feishu_docx.DEGRADE_L2_READONLY
        assert r_view_only["permission"]["editable"] is False
        assert r_view_only["permission"]["permission_mode"] == "narrowed_editors_degraded_readonly"
        assert "docs:permission.member:create" in r_view_only["missing_scopes"]
        assert tok2 not in srv2.public_perms

        # 3) 1v1 p2p member grants blocked -> MUST NOT escalate to tenant_editable!
        srv3, client3 = self._make_client_and_server()
        srv3.fail_member_perm_modes.add("all")
        eng3 = feishu_docx.DecisionBoardEngine(client3)
        r_p2p_fail = eng3.create_decision_board(
            title="私聊授编受阻回归",
            items=_sample_items(),
            chat_id="oc_p2p_fail",
            chat_type="p2p",
            sender_open_id="ou_p2p_user",
        )
        tok3 = r_p2p_fail["doc_token"]
        assert r_p2p_fail["degrade_level"] == feishu_docx.DEGRADE_L2_READONLY
        assert r_p2p_fail["degrade_required"] is True
        assert r_p2p_fail["permission"]["editable"] is False
        assert r_p2p_fail["permission"]["permission_mode"] == "p2p_degraded_readonly"
        assert "docs:permission.member:create" in r_p2p_fail["missing_scopes"]
        assert srv3.public_perms[tok3]["link_share_entity"] == "tenant_readable"

        # 4) 1v1 p2p member + public share all blocked -> still L2 readonly with full missing_scopes
        srv4, client4 = self._make_client_and_server()
        srv4.fail_member_perm_modes.add("all")
        srv4.fail_public_share_modes.add("all")
        eng4 = feishu_docx.DecisionBoardEngine(client4)
        r_p2p_all_fail = eng4.create_decision_board(
            title="私聊双权受阻回归",
            items=_sample_items(),
            chat_id="oc_p2p_all_fail",
            chat_type="p2p",
            sender_open_id="ou_p2p_user",
        )
        assert r_p2p_all_fail["degrade_level"] == feishu_docx.DEGRADE_L2_READONLY
        assert r_p2p_all_fail["permission"]["editable"] is False
        assert r_p2p_all_fail["permission"]["permission_mode"] == "permission_grant_blocked"
        assert "docs:permission.member:create" in r_p2p_all_fail["missing_scopes"]
        assert "docs:permission.setting:write_only" in r_p2p_all_fail["missing_scopes"]

    def test_r1_group_irreversible_strong_auth_enforced_in_non_pending_sections(self) -> None:
        """P1 #2 regression (Probe 3C/3C2): group irreversible gate across in_progress/blocked/done."""
        items = [
            {
                "item_key": "D1",
                "title": "可逆待拍板",
                "state": "pending_human",
                "summary": "普通事务",
                "irreversible": False,
                "options": [{"key": "A", "label": "继续", "effect": "可逆"}],
            },
            {
                "item_key": "D3",
                "title": "生产发布审批（进行中）",
                "state": "in_progress",
                "summary": "灰度观察中，涉及不可逆全量发布",
                "irreversible": True,
                "options": [
                    {"key": "A", "label": "全量发版", "effect": "不可逆发版", "irreversible": True},
                    {"key": "B", "label": "维持灰度", "effect": "保持现状"},
                ],
            },
            {
                "item_key": "D4",
                "title": "外发合同审批（遇阻）",
                "state": "blocked",
                "summary": "仅选项 A 不可逆",
                "irreversible": False,
                "options": [
                    {"key": "A", "label": "正式对外发函", "effect": "不可逆对外发送", "irreversible": True},
                    {"key": "B", "label": "仅内部审阅", "effect": "无外部副作用"},
                ],
            },
            {
                "item_key": "D5",
                "title": "常规巡检（进行中可逆）",
                "state": "in_progress",
                "summary": "普通可逆进度跟踪",
                "irreversible": False,
                "options": [{"key": "A", "label": "加测一轮", "effect": "只读复核"}],
            },
        ]

        # Probe 3C: in_progress item-level irreversible -> checkbox + yellow highlight
        srv1, client1 = self._make_client_and_server()
        eng1 = feishu_docx.DecisionBoardEngine(client1)
        c1 = eng1.create_decision_board(title="非pending高危3C", items=items, chat_id="oc_3c", chat_type="group")
        tok1 = c1["doc_token"]
        rc1, _ = feishu_docx._index_root_children(tok1, client1.list_all_blocks(tok1))
        d3_idx = -1
        for idx, blk in enumerate(rc1):
            if blk["block_type"] == 17 and feishu_docx.extract_block_text(blk).startswith("[D3-A]"):
                srv1.blocks[tok1][blk["block_id"]]["todo"]["style"]["done"] = True
                d3_idx = idx + 1
        assert d3_idx > 0
        client1.create_children(
            tok1,
            tok1,
            [
                {
                    "block_type": 2,
                    "text": {
                        "elements": [
                            {
                                "text_run": {
                                    "content": "直接全量发版，不用等灰度",
                                    "text_element_style": {"background_color": 3},
                                }
                            }
                        ]
                    },
                }
            ],
            index=d3_idx,
        )
        diff1 = eng1.read_human_decisions(doc_token=tok1, record={**c1, "chat_type": "group"})
        assert diff1["requires_strong_auth"] is True
        assert diff1["human_decision_receipt_issued"] is False
        assert all(d["item_key"] != "D3" for d in diff1["clear_decisions"])
        d3_gate = next(d for d in diff1["strong_auth_required_items"] if d["item_key"] == "D3")
        assert d3_gate["section"] == "in_progress"
        assert d3_gate["requires_strong_auth"] is True
        assert d3_gate["human_decision_receipt_issued"] is False

        # Probe 3C2: in_progress item-level irreversible -> highlight ONLY (no checkbox)
        srv2, client2 = self._make_client_and_server()
        eng2 = feishu_docx.DecisionBoardEngine(client2)
        c2 = eng2.create_decision_board(title="非pending高危3C2", items=items, chat_id="oc_3c2", chat_type="group")
        tok2 = c2["doc_token"]
        rc2, _ = feishu_docx._index_root_children(tok2, client2.list_all_blocks(tok2))
        d3_after = next(
            idx + 1
            for idx, blk in enumerate(rc2)
            if blk["block_type"] == 17 and feishu_docx.extract_block_text(blk).startswith("[D3-A]")
        )
        client2.create_children(
            tok2,
            tok2,
            [
                {
                    "block_type": 2,
                    "text": {
                        "elements": [
                            {
                                "text_run": {
                                    "content": "直接全量发版，不用等灰度",
                                    "text_element_style": {"background_color": 3},
                                }
                            }
                        ]
                    },
                }
            ],
            index=d3_after,
        )
        diff2 = eng2.read_human_decisions(doc_token=tok2, record={**c2, "chat_type": "group"})
        assert diff2["requires_strong_auth"] is True
        assert diff2["human_decision_receipt_issued"] is False
        assert all(d["item_key"] != "D3" for d in diff2["clear_decisions"])
        assert any(d["item_key"] == "D3" for d in diff2["strong_auth_required_items"])

        # Probe 3C3: blocked item with option-level irreversible -> checkbox ONLY (no highlight),
        # plus comment-only & added-text-only triggers, AND reversible D5 control stays clear!
        srv3, client3 = self._make_client_and_server()
        eng3 = feishu_docx.DecisionBoardEngine(client3)
        c3 = eng3.create_decision_board(title="选项级与四模态非pending高危", items=items, chat_id="oc_3c3", chat_type="group")
        tok3 = c3["doc_token"]
        rc3, _ = feishu_docx._index_root_children(tok3, client3.list_all_blocks(tok3))
        d5_after = -1
        for idx, blk in enumerate(rc3):
            txt = feishu_docx.extract_block_text(blk)
            if blk["block_type"] == 17 and txt.startswith("[D4-A]"):
                srv3.blocks[tok3][blk["block_id"]]["todo"]["style"]["done"] = True
            if blk["block_type"] == 17 and txt.startswith("[D5-A]"):
                d5_after = idx + 1
        # Comment targeting D3 (irreversible) with zero checkboxes/highlights
        srv3.comments[tok3] = [
            {
                "comment_id": "cm_d3",
                "quote": "【D3】生产发布审批（进行中）",
                "is_solved": False,
                "reply_list": {
                    "replies": [
                        {"content": {"elements": [{"text_run": {"text": "直接全量推送吧"}}]}}
                    ]
                },
            }
        ]
        # Reversible D5 gets a normal text edit -> should still go to clear_decisions
        assert d5_after > 0
        client3.create_children(
            tok3,
            tok3,
            [feishu_docx.make_text_block("顺便补一轮只读巡检")],
            index=d5_after,
        )
        diff3 = eng3.read_human_decisions(doc_token=tok3, record={**c3, "chat_type": "group"})
        assert diff3["requires_strong_auth"] is True
        assert diff3["human_decision_receipt_issued"] is False
        strong_keys = {d["item_key"] for d in diff3["strong_auth_required_items"]}
        clear_keys = {d["item_key"] for d in diff3["clear_decisions"]}
        assert {"D3", "D4"}.issubset(strong_keys)
        assert "D3" not in clear_keys and "D4" not in clear_keys
        assert "D5" in clear_keys

        # 1v1 p2p control: same doc readback with chat_type="p2p" allows personal checkbox/highlight
        diff_p2p = eng1.read_human_decisions(doc_token=tok1, record={**c1, "chat_type": "p2p"})
        assert diff_p2p["requires_strong_auth"] is False
        assert diff_p2p["strong_auth_required_items"] == []
        assert any(d["item_key"] == "D3" for d in diff_p2p["clear_decisions"])

    def test_optimistic_lock_migration_revision_retry_and_composite_block_safe_degrade(self) -> None:
        srv, client = self._make_client_and_server()
        engine = feishu_docx.DecisionBoardEngine(client)
        created = engine.create_decision_board(
            title="乐观锁搬移与复合块保护测试",
            items=_sample_items(),
            chat_id="oc_mig",
            chat_type="group",
        )
        doc_token = created["doc_token"]
        record = copy.deepcopy(created)

        # Mark D1-A checked + add yellow highlight -> verify migration preserves BOTH!
        root_children, _ = feishu_docx._index_root_children(doc_token, client.list_all_blocks(doc_token))
        d1_after = -1
        for idx, blk in enumerate(root_children):
            if blk["block_type"] == 17 and feishu_docx.extract_block_text(blk).startswith("[D1-A]"):
                srv.blocks[doc_token][blk["block_id"]]["todo"]["style"]["done"] = True
                d1_after = idx + 1
        client.create_children(
            doc_token,
            doc_token,
            [
                {
                    "block_type": 2,
                    "text": {
                        "elements": [
                            {
                                "text_run": {
                                    "content": "黄底手写批注严禁丢失",
                                    "text_element_style": {"background_color": 3},
                                }
                            }
                        ]
                    },
                }
            ],
            index=d1_after,
        )

        # Inject a revision conflict on first attempt -> must retry and succeed!
        srv.revision_conflict_once = True
        upd1 = engine.update_item(
            doc_token=doc_token,
            record=record,
            item_key="D1",
            new_state="in_progress",
            receipt_text="已启动冷热分层核查。",
        )
        assert upd1["migrated"] is True
        assert upd1["current_section"] == "in_progress"
        assert upd1["retries_used"] == 1
        assert upd1["counts"] == {"pending": 1, "in_progress": 1, "done": 1}

        # Verify D1 moved to section 2 AND preserved checkbox done=True + yellow highlight!
        all_after = client.list_all_blocks(doc_token)
        rc_after, _ = feishu_docx._index_root_children(doc_token, all_after)
        clusters = feishu_docx._locate_item_clusters(rc_after, feishu_docx._locate_sections(rc_after))
        assert clusters["D1"]["section"] == "in_progress"
        d1_blks = clusters["D1"]["blocks"]
        assert any(
            b["block_type"] == 17
            and feishu_docx.extract_block_text(b).startswith("[D1-A]")
            and b["todo"]["style"]["done"] is True
            for b in d1_blks
        )
        assert any(
            any(sp["background_color"] == 3 and "黄底手写批注严禁丢失" in sp["text"] for sp in feishu_docx.extract_highlighted_spans(b))
            for b in d1_blks
        )

        # Now simulate human pasting an Image block (block_type=27) inside D2 cluster ->
        # moving D2 to in_progress MUST refuse delete and safely degrade to in-place update!
        d2_end = clusters["D2"]["end_index"]
        client.create_children(doc_token, doc_token, [{"block_type": 27, "image": {"token": "img_human"}}], index=d2_end)
        record["item_meta"] = upd1["item_meta"]
        record["baseline_snapshot"] = upd1["baseline_snapshot"]
        upd2 = engine.update_item(
            doc_token=doc_token,
            record=record,
            item_key="D2",
            new_state="in_progress",
            receipt_text="已发起强授权审批卡。",
        )
        assert upd2["migrated"] is False
        assert upd2["migration_degraded"] is True
        assert "composite_block_preserved_in_place" in upd2["degrade_reason"]
        # Human's image block is 100% preserved!
        assert any(
            b["block_type"] == 27 and (b.get("image") or {}).get("token") == "img_human"
            for b in client.list_all_blocks(doc_token)
        )


# =============================================================================
# D. feishu_console $ref Secret Sharing Fix & Same-Slot Fallback Isolation
# =============================================================================


class TestFeishuConsoleSecretRefFix:
    def test_console_links_doc_recipes_via_ref_and_cleans_up_on_delete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        secrets_file = tmp_path / ".frago" / "recipes.local.json"
        monkeypatch.setattr(RecipeSecretsService, "SECRETS_PATH", secrets_file)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        # Verify RecipeSecretsService $ref write/read & delete
        RecipeSecretsService.update_recipe_secrets(
            "feishu_send_message",
            {"app_id": "cli_default_id", "app_secret": "sec_default_val"},
        )
        RecipeSecretsService.update_recipe_secrets(
            "feishu_decision_doc",
            {"$ref": "feishu_send_message"},
        )
        RecipeSecretsService.update_recipe_secrets(
            "feishu_group_doc",
            {"$ref": "feishu_send_message"},
        )
        saved = json.loads(secrets_file.read_text(encoding="utf-8"))
        assert saved["feishu_decision_doc"] == {"$ref": "feishu_send_message"}
        assert saved["feishu_group_doc"] == {"$ref": "feishu_send_message"}

        # RecipeRunner resolves $ref cleanly
        runner = RecipeRunner()
        schema = {"app_id": {"required": True}, "app_secret": {"required": True}}
        resolved = runner._resolve_secrets("feishu_decision_doc", schema)
        assert resolved == {"app_id": "cli_default_id", "app_secret": "sec_default_val"}

        # Same-slot fallback for upgraded machines (without $ref yet)
        secrets_file.write_text(
            json.dumps(
                {
                    "feishu_send_message": {"app_id": "cli_owner", "app_secret": "sec_owner"},
                    "feishu_send_message:bot_b": {"app_id": "cli_bot_b", "app_secret": "sec_bot_b"},
                }
            ),
            encoding="utf-8",
        )
        assert runner._resolve_secrets("feishu_decision_doc", schema)["app_id"] == "cli_owner"
        assert runner._resolve_secrets("feishu_decision_doc", schema, secret_profile="bot_b")["app_id"] == "cli_bot_b"

        # CRITICAL SECURITY CHECK: named external profile without its own slot MUST NEVER fall back to owner default!
        with pytest.raises(RecipeValidationError, match="Missing required secrets"):
            runner._resolve_secrets("feishu_decision_doc", schema, secret_profile="ext_missing")

        # Verify feishu_console._save_credentials actually sends $ref PUTs for doc recipes
        runtime_dir = str(REPO_ROOT / "src" / "frago" / "recipes" / "runtime")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        console_path = BUNDLED_FEISHU_ROOT / "feishu_console" / "recipe.py"
        ns: dict[str, Any] = {"__name__": "feishu_console_ref_test"}
        exec(
            compile(
                console_path.read_text(encoding="utf-8").replace("\nFeishuConsole.main()\n", "\n"),
                str(console_path),
                "exec",
            ),
            ns,
        )
        FeishuConsole = ns["FeishuConsole"]
        console = object.__new__(FeishuConsole)
        console.warnings = []
        hub_calls: list[tuple[str, str, Any]] = []

        def _fake_hub(self: Any, method: str, path: str, payload: Any = None, timeout: float = 5.0):
            _ = (self, timeout)
            hub_calls.append((method, path, payload))
            if method == "GET":
                return 200, {"fields": [{"key": "app_id", "has_value": True}, {"key": "app_secret", "has_value": True}]}
            return 200, {"status": "ok"}

        console._hub_request = _fake_hub.__get__(console, FeishuConsole)
        console._save_credentials({"app_id": "cli_p2", "app_secret": "sec_p2"}, profile="bot_p2")
        ref_puts = [
            (p, pl)
            for m, p, pl in hub_calls
            if m == "PUT" and isinstance(pl, dict) and "$ref" in (pl.get("updates") or {})
        ]
        assert ("/api/settings/recipe-secrets/feishu_group_doc?profile=bot_p2", {"updates": {"$ref": "feishu_send_message:bot_p2"}}) in ref_puts
        assert ("/api/settings/recipe-secrets/feishu_decision_doc?profile=bot_p2", {"updates": {"$ref": "feishu_send_message:bot_p2"}}) in ref_puts


# =============================================================================
# E. Bundled Official Recipe Discovery, Hygiene & Validation
# =============================================================================


class TestBundledFeishuDecisionDocRecipe:
    def test_discovery_hygiene_contract_and_checks_clean(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        reg = RecipeRegistry()
        reg.scan()
        rec = reg.find("feishu_decision_doc")
        assert rec is not None
        assert rec.source == "Official"

        rdir = BUNDLED_FEISHU_ROOT / "feishu_decision_doc"
        meta = parse_metadata_file(rdir / "recipe.md")
        assert meta.name == "feishu_decision_doc"
        assert "app_id" in meta.secrets and "app_secret" in meta.secrets

        surface = recipe_contract.read_recipe_dir(rdir)
        assert surface is not None
        assert surface.problems == ()
        assert surface.exports == ("status",)
        assert set(surface.modes) == {"status", "create", "read_decisions", "update_item", "attach_subdoc"}

        findings = recipe_checks.audit(rdir)
        blocking = recipe_checks.blocking(findings)
        assert blocking == [], f"Blocking recipe check findings: {blocking}"

        # Privacy hygiene check
        leak_re = re.compile(
            r"(ou_[a-f0-9]{16,}|oc_[a-f0-9]{16,}|/Users/" + r"frago|cli_[a-f0-9]{10,})"
        )
        for p in rdir.rglob("*"):
            assert "__pycache__" not in p.parts
            assert p.suffix != ".pyc"
            if p.is_file():
                assert not leak_re.search(p.read_text(encoding="utf-8", errors="ignore")), f"Leak in {p}"

    def test_recipe_lifecycle_with_store_and_lock(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        runtime_dir = str(REPO_ROOT / "src" / "frago" / "recipes" / "runtime")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        import frago_recipe

        rpath = BUNDLED_FEISHU_ROOT / "feishu_decision_doc" / "recipe.py"
        mod = types.ModuleType("feishu_decision_doc_unit_test")
        mod.__file__ = str(rpath)
        prev_dw = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            with patch.object(frago_recipe.Recipe, "main", classmethod(lambda _cls, _argv=None: None)):
                exec(compile(rpath.read_text(encoding="utf-8"), str(rpath), "exec"), mod.__dict__)
        finally:
            sys.dont_write_bytecode = prev_dw

        class _MemStore:
            def __init__(self, root: Path) -> None:
                self._root = root

            def read_json(self, name: str, default: Any = None) -> Any:
                p = self._root / name
                return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

            def write_json(self, data: Any, name: str) -> None:
                p = self._root / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

        srv = FakeFeishuDocxServer()
        fake_client = feishu_docx.FeishuDocxClient(
            "cli_unit_app", "sec_unit_secret", sleep_fn=lambda _s: None, opener=srv
        )
        store = _MemStore(tmp_path / "recipe_store")
        lock_calls: list[str] = []

        @contextlib.contextmanager
        def _fake_lock(self: Any, name: str, stale_after: float = 30):  # noqa: ARG001
            lock_calls.append(name)
            yield

        monkeypatch.setenv(
            "FRAGO_SECRETS",
            json.dumps({"app_id": "cli_unit_app", "app_secret": "sec_unit_secret"}),
        )

        def _make_rec(params: dict[str, Any]):
            cls = type(
                "_TestDecisionDoc",
                (mod.FeishuDecisionDoc,),
                {"store": property(lambda _self: store), "lock": _fake_lock},
            )
            obj = object.__new__(cls)
            obj.params = params
            obj._make_engine = lambda: feishu_docx.DecisionBoardEngine(fake_client)
            return obj

        # 1. status (empty, read-only)
        s0 = _make_rec({"chat_id": "oc_life"}).mode_status()
        assert s0["count"] == 0
        assert srv.call_log == []

        # 2. create
        c_res = _make_rec(
            {
                "title": "生命周期看板",
                "chat_id": "oc_life",
                "chat_type": "group",
                "items": _sample_items(),
            }
        ).mode_create()
        assert c_res["doc_available"] is True
        tok = c_res["doc_token"]
        assert f"doc_{tok}" in lock_calls

        # 3. status finds active doc
        s1 = _make_rec({"chat_id": "oc_life"}).mode_status()
        assert s1["count"] == 1
        assert s1["active_doc"]["doc_token"] == tok

        # 4. update_item migrates D1 -> completed
        u_res = _make_rec(
            {
                "chat_id": "oc_life",
                "item_key": "D1",
                "state": "completed",
                "receipt": "归档完成并验收通过。",
            }
        ).mode_update_item()
        assert u_res["ok"] is True
        assert u_res["current_section"] == "done"

        # 5. attach_subdoc
        a_res = _make_rec(
            {
                "chat_id": "oc_life",
                "item_key": "D2",
                "title": "D2 发布核对单",
                "content": "# 核对项\n- 已核对版本号",
            }
        ).mode_attach_subdoc()
        assert a_res["ok"] is True
        assert a_res["subdoc_url"].startswith("https://demo-corp.feishu.cn/docx/")

    def test_r1_cross_tenant_explicit_doc_token_blocked_across_all_four_modes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P1 #1 regression (Probe 4F): unified ownership gate blocks cross-tenant/cross-chat/unknown --doc-token."""
        runtime_dir = str(REPO_ROOT / "src" / "frago" / "recipes" / "runtime")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        import frago_recipe

        rpath = BUNDLED_FEISHU_ROOT / "feishu_decision_doc" / "recipe.py"
        mod = types.ModuleType("feishu_decision_doc_probe4f_test")
        mod.__file__ = str(rpath)
        prev_dw = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            with patch.object(frago_recipe.Recipe, "main", classmethod(lambda _cls, _argv=None: None)):
                exec(compile(rpath.read_text(encoding="utf-8"), str(rpath), "exec"), mod.__dict__)
        finally:
            sys.dont_write_bytecode = prev_dw

        class _MemStore:
            def __init__(self, root: Path) -> None:
                self._root = root

            def read_json(self, name: str, default: Any = None) -> Any:
                p = self._root / name
                return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

            def write_json(self, data: Any, name: str) -> None:
                p = self._root / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

        srv = FakeFeishuDocxServer()
        store = _MemStore(tmp_path / "shared_recipe_store")

        @contextlib.contextmanager
        def _fake_lock(self: Any, name: str, stale_after: float = 30):
            _ = (self, name, stale_after)
            yield

        def _make_rec(params: dict[str, Any], app_id: str, secret: str = "sec_x"):
            monkeypatch.setenv("FRAGO_SECRETS", json.dumps({"app_id": app_id, "app_secret": secret}))
            client = feishu_docx.FeishuDocxClient(app_id, secret, sleep_fn=lambda _s: None, opener=srv)
            cls = type(
                "_TestOwnedDecisionDoc",
                (mod.FeishuDecisionDoc,),
                {"store": property(lambda _self: store), "lock": _fake_lock},
            )
            obj = object.__new__(cls)
            obj.params = params
            obj._make_engine = lambda: feishu_docx.DecisionBoardEngine(client)
            return obj

        # Ensure clean env without stray channel vars
        for k in (
            "FRAGO_SESSION_ORIGIN",
            "FRAGO_TENANT_TRUST_TIER",
            "FRAGO_CHANNEL_INSTANCE",
            "FRAGO_CHAT_ID",
            "FRAGO_CHAT_TYPE",
            "FRAGO_SENDER_OPEN_ID",
        ):
            monkeypatch.delenv(k, raising=False)

        # 1. Seed owner_internal doc AND two external_client docs (two different chats on same bot)
        boss_created = _make_rec(
            {
                "title": "老板内部核心财务与并购决策",
                "chat_id": "oc_boss_internal",
                "chat_type": "group",
                "channel_name": "feishu",
                "tenant_trust_tier": "owner_internal",
                "items": _sample_items(),
            },
            app_id="cli_boss",
        ).mode_create()
        boss_tok = boss_created["doc_token"]

        c1_created = _make_rec(
            {
                "title": "客户A群1看板",
                "chat_id": "oc_client_1",
                "chat_type": "group",
                "channel_name": "feishu:client_a",
                "tenant_trust_tier": "external_client",
                "items": _sample_items(),
            },
            app_id="cli_client_a",
        ).mode_create()
        c1_tok = c1_created["doc_token"]

        c2_created = _make_rec(
            {
                "title": "客户A群2机密看板",
                "chat_id": "oc_client_2",
                "chat_type": "group",
                "channel_name": "feishu:client_a",
                "tenant_trust_tier": "external_client",
                "items": _sample_items(),
            },
            app_id="cli_client_a",
        ).mode_create()
        c2_tok = c2_created["doc_token"]

        srv.call_log.clear()

        def _assert_all_four_modes_blocked(
            *,
            caller_params: dict[str, Any],
            caller_app_id: str,
            target_tok: str,
        ) -> None:
            for mode_name, extra in (
                ("mode_status", {}),
                ("mode_read_decisions", {}),
                ("mode_update_item", {"item_key": "D1", "state": "completed", "receipt": "篡改尝试"}),
                ("mode_attach_subdoc", {"item_key": "D1", "title": "越权子文档", "content": "# leak"}),
            ):
                rec = _make_rec(
                    {**caller_params, "doc_token": target_tok, **extra},
                    app_id=caller_app_id,
                )
                with pytest.raises(frago_recipe.RecipeFailed) as exc_info:
                    getattr(rec, mode_name)()
                err_msg = str(exc_info.value)
                assert "越权拒绝" in err_msg
                # Zero metadata leakage in error text!
                assert "老板内部核心财务与并购决策" not in err_msg
                assert "客户A群2机密看板" not in err_msg
                assert "oc_boss_internal" not in err_msg
                assert "demo-corp.feishu.cn" not in err_msg
            # Zero remote Feishu API calls attempted on blocked requests!
            assert srv.call_log == []

        ext_caller = {
            "channel_name": "feishu:client_a",
            "chat_id": "oc_client_1",
            "chat_type": "group",
            "tenant_trust_tier": "external_client",
        }
        unclass_caller = {
            "channel_name": "feishu:unclassified_b",
            "chat_id": "oc_unclass_1",
            "chat_type": "group",
            "tenant_trust_tier": "unclassified",
        }

        # Attack 1: external_client targets owner_internal doc_token across all 4 modes
        _assert_all_four_modes_blocked(
            caller_params=ext_caller, caller_app_id="cli_client_a", target_tok=boss_tok
        )
        # Attack 2: unclassified targets owner_internal doc_token across all 4 modes
        _assert_all_four_modes_blocked(
            caller_params=unclass_caller, caller_app_id="cli_unclass_b", target_tok=boss_tok
        )
        # Attack 3: external_client targets locally unknown doc_token across all 4 modes (zero oracle)
        _assert_all_four_modes_blocked(
            caller_params=ext_caller, caller_app_id="cli_client_a", target_tok="doxcn_UNKNOWN_999"
        )
        # Attack 4: same external bot (same channel & app_id), chat_1 targets chat_2 doc_token
        _assert_all_four_modes_blocked(
            caller_params=ext_caller, caller_app_id="cli_client_a", target_tok=c2_tok
        )
        # Attack 5: mismatched app_id on same channel & chat_id
        _assert_all_four_modes_blocked(
            caller_params=ext_caller, caller_app_id="cli_wrong_app", target_tok=c1_tok
        )
        # Attack 6: owner_internal with wrong app_id targeting external bot's doc_token
        _assert_all_four_modes_blocked(
            caller_params={
                "channel_name": "feishu",
                "chat_id": "oc_boss_internal",
                "chat_type": "group",
                "tenant_trust_tier": "owner_internal",
            },
            caller_app_id="cli_boss",
            target_tok=c1_tok,
        )

        # Attack 7: direct recipe param spoofing while running inside restricted channel env
        monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "channel")
        monkeypatch.setenv("FRAGO_TENANT_TRUST_TIER", "external_client")
        monkeypatch.setenv("FRAGO_CHANNEL_INSTANCE", "feishu:client_a")
        monkeypatch.setenv("FRAGO_CHAT_ID", "oc_client_1")
        with pytest.raises(frago_recipe.RecipeFailed, match="越权拒绝"):
            _make_rec(
                {
                    "channel_name": "feishu",
                    "chat_id": "oc_boss_internal",
                    "tenant_trust_tier": "owner_internal",
                    "doc_token": boss_tok,
                },
                app_id="cli_client_a",
            ).mode_status()

        # Positive control: external_client legitimately accesses its OWN doc_token across all 4 modes
        own_status = _make_rec({**ext_caller, "doc_token": c1_tok}, app_id="cli_client_a").mode_status()
        assert own_status["found"] is True
        assert own_status["doc"]["doc_token"] == c1_tok

        own_read = _make_rec({**ext_caller, "doc_token": c1_tok}, app_id="cli_client_a").mode_read_decisions()
        assert own_read["doc_token"] == c1_tok

        own_upd = _make_rec(
            {**ext_caller, "doc_token": c1_tok, "item_key": "D1", "state": "in_progress", "receipt": "正常推进"},
            app_id="cli_client_a",
        ).mode_update_item()
        assert own_upd["ok"] is True

        own_sub = _make_rec(
            {**ext_caller, "doc_token": c1_tok, "item_key": "D1", "title": "正常子文档", "content": "# OK"},
            app_id="cli_client_a",
        ).mode_attach_subdoc()
        assert own_sub["ok"] is True

        # Owner_internal querying unknown doc_token in status gets found=False cleanly
        for k in ("FRAGO_SESSION_ORIGIN", "FRAGO_TENANT_TRUST_TIER", "FRAGO_CHANNEL_INSTANCE", "FRAGO_CHAT_ID"):
            monkeypatch.delenv(k, raising=False)
        owner_miss = _make_rec(
            {
                "channel_name": "feishu",
                "chat_id": "oc_boss_internal",
                "tenant_trust_tier": "owner_internal",
                "doc_token": "doxcn_NOT_IN_LEDGER",
            },
            app_id="cli_boss",
        ).mode_status()
        assert owner_miss == {"found": False, "doc_token": "doxcn_NOT_IN_LEDGER", "doc": None}


# =============================================================================
# F. frago channel doc Auto-Inheritance & Cross-Tenant Adversarial Tests
# =============================================================================


class TestChannelDocAutoInheritAndCrossTenantAdversarial:
    def _build_multi_bot_config(self) -> Config:
        return Config(
            task_ingestion=TaskIngestionConfig(
                enabled=True,
                channels=[
                    TaskIngestionChannel(
                        name="feishu",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        tenant_trust_tier="owner_internal",
                    ),
                    TaskIngestionChannel(
                        name="feishu:client_a",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        secret_profile="client_a",
                        tenant_trust_tier="external_client",
                    ),
                    TaskIngestionChannel(
                        name="feishu:unclassified_b",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        secret_profile="unclassified_b",
                        tenant_trust_tier="unclassified",
                    ),
                ],
            )
        )

    def test_auto_inherits_all_fields_from_channel_conversations_without_manual_flags(self) -> None:
        cfg = self._build_multi_bot_config()

        class _FakeSessionStore:
            def get_channel_conversation(self, conv_key: str) -> dict[str, Any] | None:
                if conv_key == "feishu:client_a:oc_client_p2p":
                    return {
                        "conv_key": conv_key,
                        "outbound_channel": "feishu:client_a",
                        "chat_id": "oc_client_p2p",
                        "chat_type": "p2p",
                        "outbound_reply_context_json": json.dumps(
                            {
                                "chat_id": "oc_client_p2p",
                                "chat_type": "p2p",
                                "open_id": "ou_client_human_1",
                                "secret_profile": "client_a",
                            }
                        ),
                    }
                return None

        ctx = resolve_channel_doc_context(
            env={
                "FRAGO_CONV_KEY": "feishu:client_a:oc_client_p2p",
                "FRAGO_SESSION_ORIGIN": "channel",
                "FRAGO_CHANNEL": "feishu",
            },
            config=cfg,
            session_store=_FakeSessionStore(),
        )
        assert ctx.channel_name == "feishu:client_a"
        assert ctx.secret_profile == "client_a"
        assert ctx.chat_id == "oc_client_p2p"
        assert ctx.chat_type == "p2p"
        assert ctx.sender_open_id == "ou_client_human_1"
        assert ctx.tenant_trust_tier == "external_client"

    def test_cross_tenant_adversarial_escalation_attempts_all_blocked(self) -> None:
        cfg = self._build_multi_bot_config()
        ext_env = {
            "FRAGO_CONV_KEY": "feishu:client_a:oc_client_grp",
            "FRAGO_SESSION_ORIGIN": "channel",
            "FRAGO_CHANNEL": "feishu",
            "FRAGO_CHANNEL_INSTANCE": "feishu:client_a",
            "FRAGO_CHAT_ID": "oc_client_grp",
            "FRAGO_CHAT_TYPE": "group",
        }
        unclass_env = {
            "FRAGO_CONV_KEY": "feishu:unclassified_b:oc_unclass_grp",
            "FRAGO_SESSION_ORIGIN": "channel",
            "FRAGO_CHANNEL": "feishu",
            "FRAGO_CHANNEL_INSTANCE": "feishu:unclassified_b",
            "FRAGO_CHAT_ID": "oc_unclass_grp",
            "FRAGO_CHAT_TYPE": "group",
        }

        # Attack 1: external_client tries overriding secret_profile to another bot
        with pytest.raises(CrossTenantAccessError):
            resolve_channel_doc_context(
                env=ext_env, config=cfg, explicit_secret_profile="unclassified_b"
            )

        # Attack 2: external_client tries escaping to owner default bot via empty secret_profile=""
        with pytest.raises(CrossTenantAccessError):
            resolve_channel_doc_context(
                env=ext_env, config=cfg, explicit_secret_profile=""
            )

        # Attack 3: unclassified tries switching channel to owner's default feishu bot
        with pytest.raises(CrossTenantAccessError):
            resolve_channel_doc_context(
                env=unclass_env, config=cfg, explicit_channel="feishu"
            )

        # Attack 4: external_client tries cross-chat exfiltration via --chat-id
        with pytest.raises(CrossTenantAccessError):
            resolve_channel_doc_context(
                env=ext_env, config=cfg, explicit_chat_id="oc_owner_private_grp"
            )

        # Attack 5: external_client tries switching conv-key to owner session
        with pytest.raises(CrossTenantAccessError):
            resolve_channel_doc_context(
                env=ext_env, config=cfg, explicit_conv_key="feishu:oc_owner_private_grp"
            )

        # Non-Feishu channel rejected cleanly
        with pytest.raises(ChannelDocContextError):
            resolve_channel_doc_context(
                env={}, config=cfg, explicit_channel="slack"
            )

        # Positive: owner_internal CAN explicitly target another owned bot profile
        owner_env = {
            "FRAGO_CONV_KEY": "feishu:oc_owner_grp",
            "FRAGO_SESSION_ORIGIN": "channel",
            "FRAGO_CHANNEL": "feishu",
            "FRAGO_CHANNEL_INSTANCE": "feishu",
        }
        ok_ctx = resolve_channel_doc_context(
            env=owner_env,
            config=cfg,
            explicit_secret_profile="client_a",
        )
        assert ok_ctx.tenant_trust_tier == "owner_internal"
        assert ok_ctx.secret_profile == "client_a"

    def test_cli_frago_channel_doc_end_to_end_and_adversarial_exit_nonzero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = tmp_path / "config.json"
        monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)
        config_manager.save_config(self._build_multi_bot_config())

        captured: list[tuple[str, dict[str, Any], str | None]] = []

        def _fake_runner(recipe_name: str, params: dict[str, Any], secret_profile: str | None) -> dict[str, Any]:
            captured.append((recipe_name, params, secret_profile))
            return {
                "doc_available": True,
                "degrade_level": "L1_full_interactive",
                "doc_token": "doxcn_cli_1",
                "doc_url": "https://demo.feishu.cn/docx/doxcn_cli_1",
                "title": params.get("title", ""),
                "counts": {"pending": 1, "in_progress": 0, "done": 0},
            }

        monkeypatch.setattr(
            "frago.channels.doc_cli_service.run_channel_doc_operation",
            lambda op, *, ctx, params, irreversible=False: run_channel_doc_operation(
                op, ctx=ctx, params=params, irreversible=irreversible, runner_fn=_fake_runner
            ),
        )

        spec_file = tmp_path / "spec.json"
        spec_file.write_text(json.dumps({"items": _sample_items()}, ensure_ascii=False), encoding="utf-8")

        runner = CliRunner()
        # 1) Legitimate auto-inherited create on external_client bot
        r_ok = runner.invoke(
            channel_group,
            ["doc", "create", "--title", "客户周会看板", "--spec-json", str(spec_file), "--json"],
            env={
                "FRAGO_CONV_KEY": "feishu:client_a:oc_cli_1",
                "FRAGO_SESSION_ORIGIN": "channel",
                "FRAGO_CHANNEL": "feishu",
                "FRAGO_CHANNEL_INSTANCE": "feishu:client_a",
                "FRAGO_CHAT_ID": "oc_cli_1",
                "FRAGO_CHAT_TYPE": "group",
            },
        )
        assert r_ok.exit_code == 0, r_ok.output
        assert captured[0][0] == "feishu_decision_doc"
        assert captured[0][2] == "client_a"
        assert captured[0][1]["chat_id"] == "oc_cli_1"

        # 2) Adversarial cross-slot override via CLI flag -> exit_code != 0!
        r_bad = runner.invoke(
            channel_group,
            [
                "doc",
                "create",
                "--title",
                "越权测试",
                "--spec-json",
                str(spec_file),
                "--secret-profile",
                "unclassified_b",
            ],
            env={
                "FRAGO_CONV_KEY": "feishu:client_a:oc_cli_1",
                "FRAGO_SESSION_ORIGIN": "channel",
                "FRAGO_CHANNEL": "feishu",
                "FRAGO_CHANNEL_INSTANCE": "feishu:client_a",
                "FRAGO_CHAT_ID": "oc_cli_1",
                "FRAGO_CHAT_TYPE": "group",
            },
        )
        assert r_bad.exit_code != 0
        assert "越权拒绝" in r_bad.output

    def test_cli_status_cross_tenant_explicit_doc_token_probe_4f_end_to_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end Probe 4F CLI check: `frago channel doc status --doc-token <boss>` blocks & leaks nothing."""
        cfg_path = tmp_path / "config.json"
        monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)
        config_manager.save_config(self._build_multi_bot_config())

        runtime_dir = str(REPO_ROOT / "src" / "frago" / "recipes" / "runtime")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        import frago_recipe

        rpath = BUNDLED_FEISHU_ROOT / "feishu_decision_doc" / "recipe.py"
        mod = types.ModuleType("feishu_decision_doc_cli_probe4f_test")
        mod.__file__ = str(rpath)
        prev_dw = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            with patch.object(frago_recipe.Recipe, "main", classmethod(lambda _cls, _argv=None: None)):
                exec(compile(rpath.read_text(encoding="utf-8"), str(rpath), "exec"), mod.__dict__)
        finally:
            sys.dont_write_bytecode = prev_dw

        ledger_root = tmp_path / "shared_ledger"
        ledger_root.mkdir(parents=True)
        (ledger_root / "ledger.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "docs": {
                        "doxcn_BOSS_CONFIDENTIAL": {
                            "doc_token": "doxcn_BOSS_CONFIDENTIAL",
                            "doc_url": "https://boss-corp.feishu.cn/docx/doxcn_BOSS_CONFIDENTIAL",
                            "title": "老板内部核心财务与并购决策",
                            "chat_id": "oc_boss_internal",
                            "chat_type": "group",
                            "channel_name": "feishu",
                            "tenant_trust_tier": "owner_internal",
                            "app_id": "cli_boss",
                            "status": "active",
                        }
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        class _DiskStore:
            def read_json(self, name: str, default: Any = None) -> Any:
                p = ledger_root / name
                return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

            def write_json(self, data: Any, name: str) -> None:
                (ledger_root / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        def _real_recipe_runner(
            _recipe_name: str, params: dict[str, Any], secret_profile: str | None
        ) -> dict[str, Any]:
            app_id = "cli_client_a" if secret_profile == "client_a" else "cli_boss"
            monkeypatch.setenv("FRAGO_SECRETS", json.dumps({"app_id": app_id, "app_secret": "sec_mock"}))
            cls = type(
                "_CliProbe4FDoc",
                (mod.FeishuDecisionDoc,),
                {"store": property(lambda _self: _DiskStore())},
            )
            obj = object.__new__(cls)
            obj.params = params
            return obj.mode_status()

        monkeypatch.setattr(
            "frago.channels.doc_cli_service.run_channel_doc_operation",
            lambda op, *, ctx, params, irreversible=False: run_channel_doc_operation(
                op, ctx=ctx, params=params, irreversible=irreversible, runner_fn=_real_recipe_runner
            ),
        )

        ext_env = {
            "FRAGO_CONV_KEY": "feishu:client_a:oc_client_1",
            "FRAGO_SESSION_ORIGIN": "channel",
            "FRAGO_CHANNEL": "feishu",
            "FRAGO_CHANNEL_INSTANCE": "feishu:client_a",
            "FRAGO_TENANT_TRUST_TIER": "external_client",
            "FRAGO_SECRET_PROFILE": "client_a",
            "FRAGO_CHAT_ID": "oc_client_1",
            "FRAGO_CHAT_TYPE": "group",
        }
        runner = CliRunner()

        # Without --doc-token: isolated empty result (exit 0)
        r_list = runner.invoke(channel_group, ["doc", "status", "--json"], env=ext_env)
        assert r_list.exit_code == 0, r_list.output
        parsed = json.loads(r_list.output)
        assert parsed == {"count": 0, "active_doc": None, "docs": []}

        # With --doc-token targeting boss internal doc: non-zero exit & ZERO metadata leakage!
        r_attack = runner.invoke(
            channel_group,
            ["doc", "status", "--doc-token", "doxcn_BOSS_CONFIDENTIAL", "--json"],
            env=ext_env,
        )
        assert r_attack.exit_code != 0
        assert "越权拒绝" in r_attack.output
        assert "老板内部核心财务与并购决策" not in r_attack.output
        assert "boss-corp.feishu.cn" not in r_attack.output
        assert "oc_boss_internal" not in r_attack.output
        assert "cli_boss" not in r_attack.output

    def test_channel_route_resolver_populates_tenant_and_instance_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.server.services.routing import channel_route_resolver as mod

        monkeypatch.setattr(mod.config_manager, "load_config", lambda: self._build_multi_bot_config())
        monkeypatch.setattr(mod, "core_installed", lambda _k: True)
        resolver = ChannelRouteResolver()
        route = resolver.resolve(
            "feishu:client_a",
            "feishu:client_a:oc_ext_1",
            {"chat_id": "oc_ext_1", "chat_type": "p2p", "open_id": "ou_ext_user"},
        )
        assert route.env["FRAGO_CHANNEL"] == "feishu"
        assert route.env["FRAGO_CHANNEL_INSTANCE"] == "feishu:client_a"
        assert route.env["FRAGO_TENANT_TRUST_TIER"] == "external_client"
        assert route.env["FRAGO_SECRET_PROFILE"] == "client_a"
        assert route.env["FRAGO_CHAT_ID"] == "oc_ext_1"
        assert route.env["FRAGO_CHAT_TYPE"] == "p2p"
        assert route.env["FRAGO_SENDER_OPEN_ID"] == "ou_ext_user"
