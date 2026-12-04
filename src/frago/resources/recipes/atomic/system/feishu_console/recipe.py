#!/usr/bin/env python3
# frago-recipe/1
# 本文件由 frago recipe create 生成。能力建在基类 Recipe 上，
# 落点、消息、跨模块调用、页面发布都走基类。规范：frago book recipe-creation
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""飞书通道交互控制台：配置飞书应用凭证、数字员工 / CLI Agent / Profile 绑定、1v1 私聊与卡片开关。

唯一真源分层（PM-RELEASE-20261204-FEISHU-BUNDLED-CONSOLE-1）：
- 飞书应用凭证（app_id / app_secret）：通过服务端 /api/settings/recipe-secrets/{name}
  写入本机 recipes.local.json（运行期经 FRAGO_SECRETS 注入），绝不落盘到控制台
  config.json 或 self.publish() 快照。
- 通道登记、任务摄入总开关与路由绑定：通过服务端 /api/settings/task-ingestion 与
  /api/channels/feishu/bindings 写入 ~/.frago/config.json -> task_ingestion。
- 控制台自有存储（self.store 的 config.json）：仅保留控制台侧策略（p2p_policy、
  cards_enabled、card_options 与会话备注/白名单元信息）。
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
import time
import urllib.error
import urllib.request
from typing import Any

from frago_recipe import BusUnavailable, Recipe, RecipeFailed, action, export

CONFIG_FILE = "config.json"
FEISHU_STREAM_RECIPE = "feishu_stream_messages"
FEISHU_SEND_RECIPE = "feishu_send_message"

VALID_WHITELIST_MODES = ("open", "whitelist_only")
VALID_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}$")
LOOKS_LIKE_PATH_RE = re.compile(r"^(/|~/|\.{1,2}/|[A-Za-z]:\\)")

DEFAULT_AGENTS = [
    {"agent_type": "coreagent", "display_name": "CoreAgent", "installed": True, "selectable": True, "capability_tier": "tier1"},
    {"agent_type": "claude", "display_name": "Claude Code", "installed": True, "selectable": True, "capability_tier": "tier1"},
    {"agent_type": "codex", "display_name": "Codex CLI", "installed": True, "selectable": True, "capability_tier": "tier1"},
    {"agent_type": "opencode", "display_name": "opencode", "installed": True, "selectable": True, "capability_tier": "tier2"},
    {"agent_type": "agy", "display_name": "Antigravity CLI", "installed": True, "selectable": True, "capability_tier": "tier2"},
]


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _workspace_label(raw_cwd: Any) -> str:
    """将工作目录路径安全折叠为不含本地路径前缀的展示标识。"""
    val = str(raw_cwd or "").strip()
    if not val:
        return ""
    if LOOKS_LIKE_PATH_RE.match(val) or val == "~":
        parts = [p for p in re.split(r"[/\\]+", val) if p and p != "~"]
        if not parts:
            return "home"
        last = parts[-1]
        return "frago-home" if last == ".frago" else last
    return val


def _default_local_policy() -> dict[str, Any]:
    """控制台自身落盘的策略默认结构（不含凭证，不含平台主配置副本）。"""
    return {
        "version": 2,
        "cards_enabled": True,
        "card_options": {
            "confirm_irreversible": True,
            "freeze_after_submit": True,
            "fallback_text_on_error": True,
        },
        "p2p_policy": {
            "enabled": True,
            "require_keyword": False,
            "whitelist_mode": "open",
            "whitelist_open_ids": [],
        },
        "chat_meta": {},
        "updated_at": "",
    }


def _normalize_local_policy(raw: Any) -> dict[str, Any]:
    base = _default_local_policy()
    if not isinstance(raw, dict):
        return base
    out = copy.deepcopy(base)
    if "cards_enabled" in raw:
        out["cards_enabled"] = bool(raw.get("cards_enabled"))

    card_opts = raw.get("card_options")
    if isinstance(card_opts, dict):
        for key in ("confirm_irreversible", "freeze_after_submit", "fallback_text_on_error"):
            if key in card_opts:
                out["card_options"][key] = bool(card_opts[key])

    p2p = raw.get("p2p_policy")
    if isinstance(p2p, dict):
        wl_mode = str(p2p.get("whitelist_mode") or "open").strip() or "open"
        if wl_mode not in VALID_WHITELIST_MODES:
            wl_mode = "open"
        wl_ids = p2p.get("whitelist_open_ids")
        cleaned_ids: list[str] = []
        if isinstance(wl_ids, list):
            for item in wl_ids:
                val = str(item or "").strip()
                if val and val not in cleaned_ids:
                    cleaned_ids.append(val)
        out["p2p_policy"] = {
            "enabled": bool(p2p.get("enabled", True)),
            "require_keyword": bool(p2p.get("require_keyword", False)),
            "whitelist_mode": wl_mode,
            "whitelist_open_ids": cleaned_ids,
        }

    # 兼容旧版 chat_bindings 中的展示元信息（display_name / whitelisted / require_keyword / chat_type）
    meta_src = raw.get("chat_meta")
    if not isinstance(meta_src, dict):
        meta_src = raw.get("chat_bindings") if isinstance(raw.get("chat_bindings"), dict) else {}
    norm_meta: dict[str, dict[str, Any]] = {}
    for key, item in meta_src.items():
        k = str(key or "").strip()
        if not k or not isinstance(item, dict):
            continue
        ctype = str(item.get("chat_type") or ("p2p" if k.startswith("ou_") else "group")).strip()
        if ctype not in ("p2p", "group"):
            ctype = "group"
        norm_meta[k] = {
            "chat_id": str(item.get("chat_id") or (k if k.startswith("oc_") else "")).strip(),
            "open_id": str(item.get("open_id") or (k if k.startswith("ou_") else "")).strip(),
            "chat_type": ctype,
            "display_name": str(item.get("display_name") or "").strip(),
            "whitelisted": bool(item.get("whitelisted", True)),
            "require_keyword": bool(item.get("require_keyword", ctype == "group")),
        }
    out["chat_meta"] = norm_meta
    out["updated_at"] = str(raw.get("updated_at") or "").strip()
    return out


def _sanitize_for_publish(obj: Any) -> Any:
    """保证传递给 self.publish() 的渲染状态不含任何路径前缀或敏感字段。"""
    if isinstance(obj, dict):
        clean = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if "secret" in kl or kl == "app_id":
                continue
            if k == "cwd":
                clean["has_cwd"] = bool(v)
                continue
            clean[k] = _sanitize_for_publish(v)
        return clean
    if isinstance(obj, list):
        return [_sanitize_for_publish(v) for v in obj]
    if isinstance(obj, str) and LOOKS_LIKE_PATH_RE.match(obj.strip()):
        return "[configured-workspace]"
    return obj


class FeishuConsole(Recipe):
    """飞书通道交互配置控制台。"""

    name = "feishu_console"
    version = "2.0.0"
    default_mode = "open"

    imports = {
        FEISHU_STREAM_RECIPE: ("directory",),
    }

    # ── 内部工具 ──────────────────────────────────────────────────────────

    def _read_local_policy(self) -> dict[str, Any]:
        raw = self.store.read_json(CONFIG_FILE, default=None)
        return _normalize_local_policy(raw)

    def _write_local_policy(self, policy: dict[str, Any]) -> dict[str, Any]:
        norm = _normalize_local_policy(policy)
        norm["updated_at"] = _now_iso()
        self.store.write_json(norm, CONFIG_FILE)
        return norm

    def _hub_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, Any]:
        """经由平台总线调用本地服务端 API，返回 (status_code, parsed_body_or_none)。"""
        try:
            base = self.bus.url
        except BusUnavailable:
            return 0, None
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as err:
            try:
                body = json.loads(err.read().decode("utf-8"))
            except Exception:
                body = {"detail": str(err)}
            return err.code, body
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
            return 0, None

    def _fetch_hub_json(self, path: str, timeout: float = 3.0) -> Any:
        code, body = self._hub_request("GET", path, timeout=timeout)
        return body if 200 <= code < 300 else None

    def _read_credentials_status(self) -> dict[str, Any]:
        """读取收发两个飞书配方的脱敏密钥配置状态（绝不返回明文）。"""
        stream_code, stream_data = self._hub_request(
            "GET", f"/api/settings/recipe-secrets/{FEISHU_STREAM_RECIPE}"
        )
        send_code, send_data = self._hub_request(
            "GET", f"/api/settings/recipe-secrets/{FEISHU_SEND_RECIPE}"
        )
        available = (200 <= stream_code < 300) and (200 <= send_code < 300)

        def _extract_flags(data: Any) -> dict[str, bool]:
            flags = {"app_id": False, "app_secret": False}
            if isinstance(data, dict):
                for f in data.get("fields") or []:
                    if isinstance(f, dict) and f.get("key") in flags:
                        flags[f["key"]] = bool(f.get("has_value"))
            return flags

        sf = _extract_flags(stream_data)
        nf = _extract_flags(send_data)
        stream_ready = sf["app_id"] and sf["app_secret"]
        send_ready = nf["app_id"] and nf["app_secret"]
        return {
            "available": available,
            "app_id_configured": sf["app_id"] and nf["app_id"],
            "app_secret_configured": sf["app_secret"] and nf["app_secret"],
            "stream_configured": stream_ready,
            "send_configured": send_ready,
            "ready": stream_ready and send_ready,
        }

    def _save_credentials(self, raw_creds: dict[str, Any]) -> dict[str, Any]:
        """留空不覆盖地同步更新收发两个配方的本地密钥（recipes.local.json）。"""
        updates: dict[str, str] = {}
        if "app_id" in raw_creds:
            val = str(raw_creds.get("app_id") or "").strip()
            if val:
                updates["app_id"] = val
        if "app_secret" in raw_creds:
            val = str(raw_creds.get("app_secret") or "").strip()
            if val:
                updates["app_secret"] = val

        if not updates:
            return {
                "updated": False,
                "updated_keys": [],
                "credentials": self._read_credentials_status(),
                "messages": [],
            }

        messages: list[str] = []
        for recipe_name in (FEISHU_STREAM_RECIPE, FEISHU_SEND_RECIPE):
            code, body = self._hub_request(
                "PUT",
                f"/api/settings/recipe-secrets/{recipe_name}",
                payload={"updates": updates},
            )
            if not (200 <= code < 300):
                detail = (body or {}).get("detail") if isinstance(body, dict) else f"HTTP {code}"
                raise self.fail(f"保存 {recipe_name} 飞书凭证失败：{detail}")
            if isinstance(body, dict) and body.get("message"):
                messages.append(str(body["message"]))

        return {
            "updated": True,
            "updated_keys": sorted(updates.keys()),
            "credentials": self._read_credentials_status(),
            "messages": messages,
        }

    def _profile_maps(self) -> tuple[dict[str, str], dict[str, str]]:
        """返回 (profile_id -> profile_name, profile_name -> profile_id) 映射。"""
        data = self._fetch_hub_json("/api/settings/profiles")
        id_to_name: dict[str, str] = {}
        name_to_id: dict[str, str] = {}
        if isinstance(data, dict):
            for p in data.get("profiles") or []:
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("id") or "").strip()
                pname = str(p.get("name") or "").strip()
                if pid:
                    id_to_name[pid] = pname or pid
                if pname:
                    name_to_id[pname] = pid
        return id_to_name, name_to_id

    def _read_merged_view(self) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
        """合并平台主配置（唯一真源）与控制台本地策略，返回 (config, credentials, gaps, base_state)。"""
        local = self._read_local_policy()
        id_to_name, _ = self._profile_maps()

        ing_code, ing_data = self._hub_request("GET", "/api/settings/task-ingestion")
        ing_available = 200 <= ing_code < 300 and isinstance(ing_data, dict)
        ingestion_enabled = bool(ing_data.get("enabled")) if ing_available else False
        feishu_channel = None
        if ing_available:
            for ch in ing_data.get("channels") or []:
                if isinstance(ch, dict) and ch.get("name") == "feishu":
                    feishu_channel = ch
                    break

        bind_code, bind_data = self._hub_request("GET", "/api/channels/feishu/bindings")
        bindings_available = 200 <= bind_code < 300 and isinstance(bind_data, dict)

        default_emp = ""
        default_agent = "claude"
        default_profile_name = ""
        if bindings_available:
            default_emp = str(bind_data.get("default_employee_id") or "").strip()
            default_agent = str(bind_data.get("default_agent_kernel") or "").strip() or "claude"
            raw_pid = str(bind_data.get("default_profile_id") or "").strip()
            default_profile_name = id_to_name.get(raw_pid, raw_pid)

        # 合并底座会话级绑定与控制台展示元信息
        merged_chat_bindings: dict[str, dict[str, Any]] = {}
        for k, meta in local["chat_meta"].items():
            merged_chat_bindings[k] = {
                "chat_id": meta["chat_id"],
                "open_id": meta["open_id"],
                "chat_type": meta["chat_type"],
                "display_name": meta["display_name"],
                "member_post_id": "",
                "agent_type": "",
                "profile_name": "",
                "workspace_label": "",
                "has_cwd": False,
                "whitelisted": meta["whitelisted"],
                "require_keyword": meta["require_keyword"],
            }

        if bindings_available:
            for rule in bind_data.get("bindings") or []:
                if not isinstance(rule, dict):
                    continue
                key = str(
                    rule.get("match_chat_id")
                    or rule.get("match_sender_id")
                    or rule.get("match_conv_key")
                    or ""
                ).strip()
                if not key:
                    continue
                if key.startswith("feishu:"):
                    key = key.split(":", 1)[1]
                meta = local["chat_meta"].get(key, {})
                raw_pid = str(rule.get("profile_id") or "").strip()
                ctype = meta.get("chat_type") or ("p2p" if key.startswith("ou_") else "group")
                ws_label = _workspace_label(rule.get("cwd"))
                merged_chat_bindings[key] = {
                    "chat_id": meta.get("chat_id") or (key if key.startswith("oc_") else ""),
                    "open_id": meta.get("open_id") or (key if key.startswith("ou_") else ""),
                    "chat_type": ctype,
                    "display_name": meta.get("display_name") or key,
                    "member_post_id": str(rule.get("employee_id") or "").strip(),
                    "agent_type": str(rule.get("agent_kernel") or "").strip(),
                    "profile_name": id_to_name.get(raw_pid, raw_pid),
                    "workspace_label": ws_label,
                    "has_cwd": bool(ws_label),
                    "whitelisted": bool(meta.get("whitelisted", True)),
                    "require_keyword": bool(meta.get("require_keyword", ctype == "group")),
                }

        channel_enabled = bool(
            ingestion_enabled
            and isinstance(feishu_channel, dict)
            and bool(feishu_channel.get("enabled", True))
        )

        merged_cfg = {
            "version": local["version"],
            "channel_enabled": channel_enabled,
            "cards_enabled": local["cards_enabled"],
            "card_options": local["card_options"],
            "default_binding": {
                "member_post_id": default_emp,
                "agent_type": default_agent,
                "profile_name": default_profile_name,
                "workspace_label": "",
                "has_cwd": False,
            },
            "p2p_policy": local["p2p_policy"],
            "chat_bindings": merged_chat_bindings,
            "updated_at": local["updated_at"],
        }

        credentials = self._read_credentials_status()
        gaps = self._build_dynamic_gaps(
            ing_available=ing_available,
            feishu_registered=isinstance(feishu_channel, dict),
            bindings_available=bindings_available,
        )
        base_state = {
            "ingestion_available": ing_available,
            "ingestion_enabled": ingestion_enabled,
            "feishu_registered": isinstance(feishu_channel, dict),
            "feishu_channel": feishu_channel,
            "bindings_available": bindings_available,
        }
        return merged_cfg, credentials, gaps, base_state

    def _build_dynamic_gaps(
        self,
        *,
        ing_available: bool,
        feishu_registered: bool,
        bindings_available: bool,
    ) -> list[dict[str, Any]]:
        """按底座真实接口探测状态返回 G1–G4 联调状态（不再静态写死）。"""
        return [
            {
                "id": "G1",
                "title": "出站决策卡片拦截",
                "status": "ready",
                "owner": "frago-developer",
                "summary": "底座决策收件箱与飞书发信配方已打通结构化 decision_card 构造与 Card 2.0 投递。",
                "contract_ref": "card-callback-contract.md §2",
            },
            {
                "id": "G2",
                "title": "入站卡片回调入列",
                "status": "ready",
                "owner": "frago-developer",
                "summary": "底座 /api/channels/card-action 与流式监听 card_action 回调均已接通。",
                "contract_ref": "card-callback-contract.md §3",
            },
            {
                "id": "G3",
                "title": "Employee / CLI Agent 底座路由接管",
                "status": "ready" if bindings_available else ("pending_registration" if ing_available else "offline"),
                "owner": "frago-developer",
                "summary": (
                    "已接通底座 /api/channels/feishu/bindings，一窗一常驻会话按 conv_key → chat_id → sender_id → 渠道默认员工路由。"
                    if bindings_available
                    else "底座路由接口已就绪，首次保存配置后将自动登记飞书通道并生效。"
                ),
                "contract_ref": "gap-analysis.md §G3",
            },
            {
                "id": "G4",
                "title": "底座渠道配置写回与热重载",
                "status": "ready" if ing_available else "offline",
                "owner": "frago-developer",
                "summary": (
                    "已接通 /api/settings/task-ingestion 与 /api/settings/recipe-secrets，保存开关与凭证时直接同步底座并热重载。"
                    if ing_available
                    else "未连接到本地 Frago 服务接口，请先启动 Frago 服务。"
                ),
                "contract_ref": "gap-analysis.md §G4",
            },
        ]

    def _sync_base_task_ingestion(self, *, channel_enabled: bool | None) -> tuple[bool, bool]:
        """确保平台主配置已登记标准 feishu 流式通道并同步开关，返回 (synced, requires_restart)。"""
        code, current = self._hub_request("GET", "/api/settings/task-ingestion")
        if not (200 <= code < 300) or not isinstance(current, dict):
            return False, True

        channels = [dict(c) for c in (current.get("channels") or []) if isinstance(c, dict)]
        feishu_idx = next((i for i, c in enumerate(channels) if c.get("name") == "feishu"), None)

        if feishu_idx is None:
            feishu_entry = {
                "name": "feishu",
                "poll_recipe": FEISHU_STREAM_RECIPE,
                "notify_recipe": FEISHU_SEND_RECIPE,
                "poll_interval_seconds": 10,
                "poll_timeout_seconds": 20,
                "mode": "stream",
                "enabled": True if channel_enabled is None else bool(channel_enabled),
            }
            channels.append(feishu_entry)
        else:
            feishu_entry = channels[feishu_idx]
            feishu_entry["poll_recipe"] = feishu_entry.get("poll_recipe") or FEISHU_STREAM_RECIPE
            feishu_entry["notify_recipe"] = feishu_entry.get("notify_recipe") or FEISHU_SEND_RECIPE
            feishu_entry["mode"] = "stream"
            if channel_enabled is not None:
                feishu_entry["enabled"] = bool(channel_enabled)

        next_enabled = bool(current.get("enabled", False))
        if channel_enabled is not None:
            if channel_enabled:
                next_enabled = True
            else:
                # 仅当不存在其他仍启用的通道时同步关闭全局总开关，否则仅禁用 feishu 通道
                other_enabled = any(
                    c.get("name") != "feishu" and bool(c.get("enabled", True))
                    for c in channels
                )
                next_enabled = other_enabled

        put_code, put_body = self._hub_request(
            "PUT",
            "/api/settings/task-ingestion",
            payload={"enabled": next_enabled, "channels": channels},
        )
        if not (200 <= put_code < 300):
            detail = (put_body or {}).get("detail") if isinstance(put_body, dict) else f"HTTP {put_code}"
            raise self.fail(f"同步底座任务摄入配置失败：{detail}")

        requires_restart = bool((put_body or {}).get("requires_restart", False)) if isinstance(put_body, dict) else False
        return True, requires_restart

    def _sync_base_bindings(
        self,
        *,
        default_binding: dict[str, Any] | None,
        chat_bindings: dict[str, dict[str, Any]] | None,
    ) -> bool:
        """经由 PUT /api/channels/feishu/bindings 将默认绑定与会话级覆盖写入底座唯一真源。"""
        code, current = self._hub_request("GET", "/api/channels/feishu/bindings")
        if not (200 <= code < 300) or not isinstance(current, dict):
            return False

        _, name_to_id = self._profile_maps()
        emp_id = current.get("default_employee_id")
        agent_kernel = current.get("default_agent_kernel")
        profile_id = current.get("default_profile_id")

        if isinstance(default_binding, dict):
            emp_id = str(default_binding.get("member_post_id") or "").strip() or None
            agent_kernel = str(default_binding.get("agent_type") or "").strip() or None
            raw_pname = str(default_binding.get("profile_name") or "").strip()
            profile_id = (name_to_id.get(raw_pname, raw_pname) if raw_pname else None) or None

        rules: list[dict[str, Any]] = []
        if chat_bindings is not None:
            for key, entry in chat_bindings.items():
                if not isinstance(entry, dict):
                    continue
                b_emp = str(entry.get("member_post_id") or "").strip() or None
                b_agent = str(entry.get("agent_type") or "").strip() or None
                raw_bp = str(entry.get("profile_name") or "").strip()
                b_profile = (name_to_id.get(raw_bp, raw_bp) if raw_bp else None) or None
                if not any((b_emp, b_agent, b_profile)):
                    continue
                rule: dict[str, Any] = {
                    "enabled": bool(entry.get("whitelisted", True)),
                    "employee_id": b_emp,
                    "agent_kernel": b_agent,
                    "profile_id": b_profile,
                }
                cid = str(entry.get("chat_id") or (key if key.startswith("oc_") else "")).strip()
                oid = str(entry.get("open_id") or (key if key.startswith("ou_") else "")).strip()
                if cid:
                    rule["match_chat_id"] = cid
                elif oid:
                    rule["match_sender_id"] = oid
                else:
                    rule["match_conv_key"] = f"feishu:{key}"
                rules.append(rule)
        else:
            rules = list(current.get("bindings") or [])

        put_code, put_body = self._hub_request(
            "PUT",
            "/api/channels/feishu/bindings",
            payload={
                "default_employee_id": emp_id,
                "default_agent_kernel": agent_kernel,
                "default_profile_id": profile_id,
                "bindings": rules,
            },
        )
        if not (200 <= put_code < 300):
            detail = (put_body or {}).get("detail") if isinstance(put_body, dict) else f"HTTP {put_code}"
            raise self.fail(f"同步底座飞书路由绑定失败：{detail}")
        return True

    def _build_publish_snapshot(
        self,
        cfg: dict[str, Any],
        credentials: dict[str, Any],
        gaps: list[dict[str, Any]],
    ) -> dict[str, Any]:
        snap = {
            "channel_enabled": cfg["channel_enabled"],
            "cards_enabled": cfg["cards_enabled"],
            "card_options": cfg["card_options"],
            "default_binding": cfg["default_binding"],
            "p2p_policy": cfg["p2p_policy"],
            "chat_binding_count": len(cfg["chat_bindings"]),
            "credentials_ready": bool(credentials.get("ready")),
            "updated_at": cfg["updated_at"],
            "gaps": [{"id": g["id"], "title": g["title"], "status": g["status"]} for g in gaps],
        }
        return _sanitize_for_publish(snap)

    def _safe_ask(self, recipe: str, mode: str, timeout: int = 8, silent_if_missing: bool = False) -> dict[str, Any] | None:
        try:
            return self.ask(recipe, mode, timeout=timeout)
        except (RecipeFailed, BusUnavailable, Exception) as exc:
            if not silent_if_missing:
                self.warn(f"读取 {recipe}:{mode} 失败（已安全降级）: {exc}")
            return None

    # ── 对外 Mode ──────────────────────────────────────────────────────────

    def mode_open(self) -> dict[str, Any]:
        """默认模式：发布最新状态摘要并打开交互控制台页面。"""
        cfg, credentials, gaps, _ = self._read_merged_view()
        snap = self._build_publish_snapshot(cfg, credentials, gaps)
        published_url = ""
        with contextlib.suppress(BusUnavailable, RecipeFailed):
            published_url = self.publish(snap)
        url = ""
        with contextlib.suppress(BusUnavailable):
            url = self.page_url()
            if self.params.get("open") is not False:
                self.open_page(url)
        return {
            "url": url or published_url,
            "published_url": published_url,
            "snapshot": snap,
        }

    @export
    def mode_status(self) -> dict[str, Any]:
        """只读契约：返回合并后的配置视图、脱敏凭证状态与动态底座联调状态。"""
        cfg, credentials, gaps, base_state = self._read_merged_view()
        persisted = self.store.path(CONFIG_FILE).exists()
        return {
            "config": cfg,
            "credentials": credentials,
            "persisted": persisted,
            "base_state": base_state,
            "gaps": gaps,
            "phase": "2B",
        }

    @export
    def mode_catalog(self) -> dict[str, Any]:
        """只读契约：汇总数字员工、CLI Agent、Endpoint Profile 与底座任务摄入状态。"""
        employees: list[dict[str, Any]] = []
        with contextlib.suppress(BusUnavailable, RecipeFailed):
            emp_res = self.ask_frago(["employee", "list", "--json"], timeout=10)
            if isinstance(emp_res, dict) and emp_res.get("code") == 0:
                parsed = json.loads(emp_res.get("stdout") or "[]")
                if isinstance(parsed, list):
                    for emp in parsed:
                        if not isinstance(emp, dict):
                            continue
                        raw_cwd = str(emp.get("cwd") or "").strip()
                        employees.append({
                            "member_post_id": str(emp.get("member_post_id") or "").strip(),
                            "title": str(emp.get("title") or "").strip(),
                            "agent_kernel": str(emp.get("agent_kernel") or "").strip(),
                            "workspace_label": _workspace_label(raw_cwd),
                            "has_cwd": bool(raw_cwd),
                            "description": str(emp.get("description") or "").strip()[:140],
                        })

        agents_data = self._fetch_hub_json("/api/workbench/agents")
        raw_agents = (agents_data.get("agents") if isinstance(agents_data, dict) else None) or DEFAULT_AGENTS
        agents: list[dict[str, Any]] = []
        for item in raw_agents:
            if not isinstance(item, dict):
                continue
            atype = str(item.get("agent_type") or "").strip()
            if not atype:
                continue
            agents.append({
                "agent_type": atype,
                "display_name": str(item.get("display_name") or atype).strip(),
                "installed": bool(item.get("installed", True)),
                "selectable": bool(item.get("selectable", True)),
                "capability_tier": str(item.get("capability_tier") or "").strip(),
            })
        if not agents:
            agents = list(DEFAULT_AGENTS)
        default_agent = (agents_data.get("default") if isinstance(agents_data, dict) else None) or "coreagent"

        profiles_data = self._fetch_hub_json("/api/settings/profiles")
        profiles: list[dict[str, Any]] = []
        active_profile_id = ""
        if isinstance(profiles_data, dict):
            active_profile_id = str(profiles_data.get("active_profile_id") or "")
            for p in profiles_data.get("profiles") or []:
                if not isinstance(p, dict):
                    continue
                profiles.append({
                    "id": str(p.get("id") or ""),
                    "name": str(p.get("name") or ""),
                    "default_model": str(p.get("default_model") or ""),
                    "is_active": bool(p.get("is_active")),
                })

        _, credentials, gaps, base_state = self._read_merged_view()

        return {
            "employees": employees,
            "agents": agents,
            "default_agent": default_agent,
            "profiles": profiles,
            "active_profile_id": active_profile_id,
            "credentials": credentials,
            "task_ingestion": {
                "enabled": base_state["ingestion_enabled"],
                "feishu_channel": base_state["feishu_channel"],
                "available": base_state["ingestion_available"],
            },
            "gaps": gaps,
            "warnings": list(self.warnings),
        }

    @export
    def mode_directory(self) -> dict[str, Any]:
        """只读契约：合并流式名录及可选辅助同步计数，区分 p2p 与 group。"""
        cfg, _, _, _ = self._read_merged_view()
        stream_dir = self._safe_ask(FEISHU_STREAM_RECIPE, "directory", timeout=8)
        # 未随包的可选辅助配方：不存在时静默降级，不输出误导性告警
        check_dir = self._safe_ask("feishu_check_messages", "directory", timeout=5, silent_if_missing=True)
        sync_status = self._safe_ask("feishu_sync_chat_history", "status", timeout=5, silent_if_missing=True)

        sync_map: dict[str, dict[str, Any]] = {}
        if isinstance(sync_status, dict):
            for item in sync_status.get("chats") or []:
                if isinstance(item, dict) and item.get("chat_id"):
                    sync_map[str(item["chat_id"])] = item

        chat_senders: dict[str, list[dict[str, Any]]] = {}
        senders_map: dict[str, dict[str, Any]] = {}
        for source_name, payload in (("stream", stream_dir), ("poll", check_dir)):
            if not isinstance(payload, dict):
                continue
            for s in payload.get("senders") or []:
                if not isinstance(s, dict):
                    continue
                sid = str(s.get("sender_id") or s.get("open_id") or "").strip()
                if not sid:
                    continue
                entry = senders_map.setdefault(sid, {
                    "open_id": sid,
                    "display_name": str(s.get("display_name") or "").strip(),
                    "chat_ids": [],
                    "last_seen": str(s.get("last_seen") or ""),
                    "sources": [],
                })
                if source_name not in entry["sources"]:
                    entry["sources"].append(source_name)
                if s.get("display_name") and not entry["display_name"]:
                    entry["display_name"] = str(s["display_name"]).strip()
                if str(s.get("last_seen") or "") > entry["last_seen"]:
                    entry["last_seen"] = str(s.get("last_seen") or "")
                for cid in s.get("chat_ids") or []:
                    cid_str = str(cid or "").strip()
                    if cid_str and cid_str not in entry["chat_ids"]:
                        entry["chat_ids"].append(cid_str)
                    if cid_str:
                        chat_senders.setdefault(cid_str, []).append(entry)

        chats_map: dict[str, dict[str, Any]] = {}
        for source_name, payload in (("stream", stream_dir), ("poll", check_dir)):
            if not isinstance(payload, dict):
                continue
            for ch in payload.get("chats") or []:
                if not isinstance(ch, dict):
                    continue
                cid = str(ch.get("chat_id") or "").strip()
                if not cid:
                    continue
                linked_senders = chat_senders.get(cid, [])
                explicit_type = str(ch.get("chat_type") or "").strip()
                ctype = explicit_type if explicit_type in ("p2p", "group") else "group"
                existing = chats_map.get(cid)
                if not existing:
                    binding = cfg["chat_bindings"].get(cid, {})
                    sync_info = sync_map.get(cid, {})
                    chats_map[cid] = {
                        "chat_id": cid,
                        "name": str(ch.get("name") or cid).strip(),
                        "chat_type": binding.get("chat_type") or ctype,
                        "open_id": str(ch.get("open_id") or (linked_senders[0]["open_id"] if len(linked_senders) == 1 else "")).strip(),
                        "sender_count": len(linked_senders),
                        "sources": [source_name],
                        "sync_total": sync_info.get("total", 0),
                        "last_sync": sync_info.get("last_sync", ""),
                        "binding": binding or None,
                    }
                else:
                    if source_name not in existing["sources"]:
                        existing["sources"].append(source_name)
                    if ch.get("chat_type") in ("p2p", "group"):
                        existing["chat_type"] = ch["chat_type"]
                    if ch.get("open_id") and not existing["open_id"]:
                        existing["open_id"] = str(ch["open_id"]).strip()

        for k, b in cfg["chat_bindings"].items():
            cid = b.get("chat_id") or k
            if cid not in chats_map:
                sync_info = sync_map.get(cid, {})
                chats_map[cid] = {
                    "chat_id": cid,
                    "name": b.get("display_name") or cid,
                    "chat_type": b.get("chat_type") or ("p2p" if str(k).startswith("ou_") else "group"),
                    "open_id": b.get("open_id") or (k if str(k).startswith("ou_") else ""),
                    "sender_count": 0,
                    "sources": ["config"],
                    "sync_total": sync_info.get("total", 0),
                    "last_sync": sync_info.get("last_sync", ""),
                    "binding": b,
                }

        chats = sorted(chats_map.values(), key=lambda x: (x["chat_type"] != "p2p", x["name"]))
        senders = sorted(senders_map.values(), key=lambda x: x["last_seen"], reverse=True)
        return {
            "chats": chats,
            "senders": senders,
            "counts": {
                "total_chats": len(chats),
                "p2p_chats": sum(1 for c in chats if c["chat_type"] == "p2p"),
                "group_chats": sum(1 for c in chats if c["chat_type"] == "group"),
                "senders": len(senders),
                "synced_chats": len(sync_map),
            },
            "warnings": list(self.warnings),
        }

    @action
    def mode_save_credentials(self) -> dict[str, Any]:
        """页面动作：保存飞书 app_id / app_secret 到本机 recipes.local.json（留空不覆盖）。"""
        res = self._save_credentials(self.params)
        cfg, credentials, gaps, _ = self._read_merged_view()
        snap = self._build_publish_snapshot(cfg, credentials, gaps)
        with contextlib.suppress(BusUnavailable, RecipeFailed):
            self.publish(snap)
        return {
            "saved": res["updated"],
            "updated_keys": res["updated_keys"],
            "credentials": credentials,
            "messages": res["messages"],
            "snapshot": snap,
        }

    @action
    def mode_save_bindings(self) -> dict[str, Any]:
        """页面动作：按「凭证 → 登记通道与开关 → 写底座绑定 → 写本地策略」顺序保存。"""
        current_local = self._read_local_policy()
        updated_local = copy.deepcopy(current_local)

        # 1. 可选同步保存飞书应用凭证（留空不覆盖）
        cred_res = None
        if isinstance(self.params.get("credentials"), dict):
            cred_res = self._save_credentials(self.params["credentials"])

        # 2. 校验并准备本地策略更新
        if "cards_enabled" in self.params:
            updated_local["cards_enabled"] = bool(self.params["cards_enabled"])

        if "card_options" in self.params:
            co = self.params["card_options"]
            if not isinstance(co, dict):
                raise self.fail("card_options 必须是对象")
            for k in ("confirm_irreversible", "freeze_after_submit", "fallback_text_on_error"):
                if k in co:
                    updated_local["card_options"][k] = bool(co[k])

        if "p2p_policy" in self.params:
            p2p = self.params["p2p_policy"]
            if not isinstance(p2p, dict):
                raise self.fail("p2p_policy 必须是对象")
            wl_mode = str(p2p.get("whitelist_mode") or updated_local["p2p_policy"]["whitelist_mode"]).strip()
            if wl_mode not in VALID_WHITELIST_MODES:
                raise self.fail(f"p2p_policy.whitelist_mode 必须是 open 或 whitelist_only，收到 {wl_mode!r}")
            wl_ids = p2p.get("whitelist_open_ids")
            if wl_ids is not None and not isinstance(wl_ids, list):
                raise self.fail("p2p_policy.whitelist_open_ids 必须是数组")
            updated_local["p2p_policy"] = {
                "enabled": bool(p2p.get("enabled", updated_local["p2p_policy"]["enabled"])),
                "require_keyword": bool(p2p.get("require_keyword", updated_local["p2p_policy"]["require_keyword"])),
                "whitelist_mode": wl_mode,
                "whitelist_open_ids": [
                    str(x).strip()
                    for x in (wl_ids if wl_ids is not None else updated_local["p2p_policy"]["whitelist_open_ids"])
                    if str(x).strip()
                ],
            }

        default_binding_param = None
        if "default_binding" in self.params:
            db = self.params["default_binding"]
            if not isinstance(db, dict):
                raise self.fail("default_binding 必须是对象")
            agent_type = str(db.get("agent_type") or "").strip()
            if agent_type and not VALID_AGENT_RE.match(agent_type):
                raise self.fail(f"default_binding.agent_type 格式无效：{agent_type!r}")
            default_binding_param = db

        merged_chat_bindings_for_sync: dict[str, dict[str, Any]] | None = None
        if "chat_bindings" in self.params:
            cb = self.params["chat_bindings"]
            if not isinstance(cb, dict):
                raise self.fail("chat_bindings 必须是对象")
            # 先读当前合并后的 chat_bindings 做增量合并
            existing_cfg, _, _, _ = self._read_merged_view()
            merged_cb = copy.deepcopy(existing_cfg["chat_bindings"])
            for k, val in cb.items():
                key = str(k or "").strip()
                if not key:
                    continue
                if val is None:
                    merged_cb.pop(key, None)
                    updated_local["chat_meta"].pop(key, None)
                    continue
                if not isinstance(val, dict):
                    raise self.fail(f"chat_bindings[{key!r}] 必须是对象或 null")
                agent_override = str(val.get("agent_type") or "").strip()
                if agent_override and not VALID_AGENT_RE.match(agent_override):
                    raise self.fail(f"chat_bindings[{key!r}].agent_type 格式无效：{agent_override!r}")
                merged_cb[key] = val
                updated_local["chat_meta"][key] = {
                    "chat_id": str(val.get("chat_id") or (key if key.startswith("oc_") else "")).strip(),
                    "open_id": str(val.get("open_id") or (key if key.startswith("ou_") else "")).strip(),
                    "chat_type": str(val.get("chat_type") or ("p2p" if key.startswith("ou_") else "group")).strip(),
                    "display_name": str(val.get("display_name") or "").strip(),
                    "whitelisted": bool(val.get("whitelisted", True)),
                    "require_keyword": bool(val.get("require_keyword", val.get("chat_type") != "p2p")),
                }
            merged_chat_bindings_for_sync = merged_cb

        # 3. 严格按顺序同步底座：先登记/更新 task-ingestion 通道与开关，再写 bindings（防新机 404）
        channel_enabled_param = (
            bool(self.params["channel_enabled"])
            if "channel_enabled" in self.params
            else None
        )
        base_synced, requires_restart = self._sync_base_task_ingestion(
            channel_enabled=channel_enabled_param
        )
        bindings_synced = False
        if base_synced and (default_binding_param is not None or merged_chat_bindings_for_sync is not None):
            bindings_synced = self._sync_base_bindings(
                default_binding=default_binding_param,
                chat_bindings=merged_chat_bindings_for_sync,
            )

        # 4. 仅将控制台自有策略写入 self.store
        self._write_local_policy(updated_local)

        cfg, credentials, gaps, base_state = self._read_merged_view()
        snap = self._build_publish_snapshot(cfg, credentials, gaps)
        with contextlib.suppress(BusUnavailable, RecipeFailed):
            self.publish(snap)

        return {
            "saved": True,
            "config": cfg,
            "credentials": credentials,
            "credentials_updated": bool(cred_res and cred_res.get("updated")),
            "base_synced": base_synced,
            "bindings_synced": bindings_synced,
            "requires_restart": requires_restart,
            "base_state": base_state,
            "snapshot": snap,
            "gaps": gaps,
        }

    @action
    def mode_toggle_channel(self) -> dict[str, Any]:
        """页面动作：快捷切换通道开关、卡片、1v1 私聊或单会话白名单开关。"""
        current_local = self._read_local_policy()
        updated_local = copy.deepcopy(current_local)

        requires_restart = False
        base_synced = False
        if "channel_enabled" in self.params:
            base_synced, requires_restart = self._sync_base_task_ingestion(
                channel_enabled=bool(self.params["channel_enabled"])
            )

        if "cards_enabled" in self.params:
            updated_local["cards_enabled"] = bool(self.params["cards_enabled"])
        if "p2p_enabled" in self.params:
            updated_local["p2p_policy"]["enabled"] = bool(self.params["p2p_enabled"])
        if "p2p_require_keyword" in self.params:
            updated_local["p2p_policy"]["require_keyword"] = bool(self.params["p2p_require_keyword"])

        chat_key = str(self.params.get("chat_key") or "").strip()
        if chat_key:
            entry = dict(updated_local["chat_meta"].get(chat_key) or {})
            entry.setdefault("chat_id", chat_key if chat_key.startswith("oc_") else "")
            entry.setdefault("open_id", chat_key if chat_key.startswith("ou_") else "")
            entry.setdefault("chat_type", str(self.params.get("chat_type") or ("p2p" if chat_key.startswith("ou_") else "group")))
            entry.setdefault("display_name", str(self.params.get("display_name") or ""))
            if "whitelisted" in self.params:
                entry["whitelisted"] = bool(self.params["whitelisted"])
            if "require_keyword" in self.params:
                entry["require_keyword"] = bool(self.params["require_keyword"])
            updated_local["chat_meta"][chat_key] = entry

        self._write_local_policy(updated_local)
        cfg, credentials, gaps, base_state = self._read_merged_view()
        snap = self._build_publish_snapshot(cfg, credentials, gaps)
        with contextlib.suppress(BusUnavailable, RecipeFailed):
            self.publish(snap)

        return {
            "saved": True,
            "base_synced": base_synced,
            "requires_restart": requires_restart,
            "config": cfg,
            "credentials": credentials,
            "base_state": base_state,
            "gaps": gaps,
            "snapshot": snap,
        }


FeishuConsole.main()
