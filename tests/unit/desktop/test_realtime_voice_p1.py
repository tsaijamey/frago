"""Phase 1 (P0) integration & unit tests for Frago Desktop Realtime Voice Command.

Covers PM-RELEASE-20261216-DESKTOP-REALTIME-VOICE-P1 acceptance criteria:
1. Tier 0 zero-key voice front-end (local offline STT + browser Web Speech fallback, never HTTP 400).
2. Fast warmup response (<1s, zero LLM round-trip) + Edge TTS failover to local/browser TTS.
3. Duplex echo suppression window + emergency-stop exemption + barge-in wiring.
4. Interruptible broker batches (POST /control/abort) with ALWAYS_OPS teardown & scene preservation +
   sub-150ms voice emergency stop / four-guard interrupt-send routing.
"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.desktop import voice
from frago.server.routes import workbench as workbench_routes
from frago.server.services import stage_orchestrator as so


# ── 1. Tier 0 零密钥语音前厅（绝不因无云端 Key 报 400） ────────────────────


def test_tier0_zero_key_falls_back_to_browser_stt_without_400(monkeypatch) -> None:
    """零配置新环境（无云端 Key 且无本机离线 STT）调 /transcribe 返回 HTTP 200 引导浏览器听写，不报 400。"""
    monkeypatch.setattr(
        so,
        "resolve_asr_connection",
        lambda: (_ for _ in ()).throw(ValueError("未配置 ASR")),
    )
    monkeypatch.setattr(
        so,
        "probe_local_stt_backend",
        lambda: {
            "available": False,
            "backend": "none",
            "binary": None,
            "model": so.DEFAULT_LOCAL_STT_MODEL,
            "model_cached": False,
            "cache_dir": str(so.ASR_CACHE_DIR),
        },
    )

    cap = so.probe_desktop_voice_capabilities()
    assert cap["active_tier"] == "tier0_local_or_browser"
    assert cap["stt_backend"] == "browser_speech"
    assert cap["browser_speech_fallback"] is True

    app = FastAPI()
    app.include_router(workbench_routes.router, prefix="/api")
    client = TestClient(app)

    cap_resp = client.get("/api/workbench/desktop-voice/capabilities")
    assert cap_resp.status_code == 200
    assert cap_resp.json()["active_tier"] == "tier0_local_or_browser"

    b64 = base64.b64encode(b"OggS" + b"\x11" * 256).decode("ascii")
    resp = client.post(
        "/api/workbench/desktop-voice/transcribe",
        json={"audio_base64": b64, "auto_send": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["dispatched"] is False
    assert body["fallback_to_browser_stt"] is True
    assert body["tier"] == "tier0_local_or_browser"
    assert body["reason"] == "no_server_stt_use_browser_speech"
    install_hint = body.get("install_hint") or ""
    assert "顶部语音菜单" not in install_hint
    assert "设置 → 常规" in install_hint
    assert "设置 → 桌面" in install_hint


def test_tier0_zero_key_uses_local_offline_stt_and_completes_e2e_loop(monkeypatch) -> None:
    """零密钥环境下有本地离线 STT 时，走通「收音 → 离线识别 → 派发桌面动作」端到端闭环。"""
    so.desktop_echo_window.clear()
    monkeypatch.setattr(
        so,
        "resolve_asr_connection",
        lambda: (_ for _ in ()).throw(ValueError("未配置 ASR")),
    )
    monkeypatch.setattr(
        so,
        "probe_local_stt_backend",
        lambda: {
            "available": True,
            "backend": "mlx_whisper",
            "binary": "/usr/local/bin/mlx_whisper",
            "model": "mlx-community/whisper-tiny",
            "model_cached": True,
            "cache_dir": str(so.ASR_CACHE_DIR),
        },
    )
    monkeypatch.setattr(
        so,
        "transcribe_audio_with_local_stt",
        lambda audio_bytes, **kw: {
            "text": "打开浏览器看看今日新闻",
            "raw_text": "打开浏览器看看今日新闻",
            "hallucination_filtered": False,
            "model": "mlx-community/whisper-tiny",
            "language": "zh",
            "tier": "tier0_local_or_browser",
            "stt_backend": "mlx_whisper",
        },
    )
    dispatched: list[str] = []
    monkeypatch.setattr(
        so,
        "dispatch_desktop_voice_command",
        lambda text, **kw: dispatched.append(text)
        or {
            "session_id": "core_local_e2e",
            "employee": "desktop-operator",
            "agent": "coreagent",
            "text": text,
            "status": "queued",
        },
    )
    monkeypatch.setattr(workbench_routes, "_ensure_watching", lambda sid: None)

    app = FastAPI()
    app.include_router(workbench_routes.router, prefix="/api")
    client = TestClient(app)

    b64 = base64.b64encode(b"RIFF" + b"\x02" * 256).decode("ascii")
    resp = client.post(
        "/api/workbench/desktop-voice/transcribe",
        json={"audio_base64": b64, "auto_send": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["dispatched"] is True
    assert body["text"] == "打开浏览器看看今日新闻"
    assert body["tier"] == "tier0_local_or_browser"
    assert body["stt_backend"] == "mlx_whisper"
    assert dispatched == ["打开浏览器看看今日新闻"]


# ── 2. 双工短窗回声过滤 + 急停意图 100% 豁免 ────────────────────────────────


def test_echo_suppression_window_blocks_self_loop_and_exempts_emergency_stop() -> None:
    """8 秒窗内精准拦截外放回声（全句/截断子串/高重合），过期放行，且急停词永不被拦。"""
    win = so.EchoSuppressionWindow(window_sec=8.0)
    t0 = 1000.0
    win.record_ai_speech("好的，我马上来看看浏览器里的页面进度。", now=t0)

    # 同句、截断子串、轻度口音偏差在 8s 内全部拦住
    assert win.is_likely_echo("好的，我马上来看看浏览器里的页面进度。", now=t0 + 1.5) is True
    assert win.is_likely_echo("我马上来看看浏览器里的页面", now=t0 + 2.0) is True
    assert win.is_likely_echo("好的我马上来看看浏览器里的页面进度", now=t0 + 3.0) is True

    # 全新用户指令不受影响
    assert win.is_likely_echo("帮我把终端滚动到最下面", now=t0 + 2.0) is False

    # 超过 8 秒窗口后自然过期
    assert win.is_likely_echo("好的，我马上来看看浏览器里的页面进度。", now=t0 + 9.0) is False

    # 急停指令 100% 豁免（即便刚播报过含“停下”的文本）
    win.record_ai_speech("如果你需要的话随时说停下", now=t0 + 10.0)
    assert win.is_likely_echo("停下", now=t0 + 10.5) is False
    assert win.is_likely_echo("停一下，改成查日志", now=t0 + 10.5) is False


def test_dispatch_filters_echo_and_does_not_feed_operator(monkeypatch) -> None:
    """外放回声命中 8 秒窗时，dispatch 返回 echo_filtered，绝不投喂 desktop-operator。"""
    so.desktop_echo_window.clear()
    so.desktop_echo_window.record_ai_speech("好的，我马上来看看。")

    called = []
    monkeypatch.setattr(so, "ensure_stage_up", lambda: called.append("stage_up"))

    res = so.dispatch_desktop_voice_command("好的，我马上来看看。", session_id="core_echo_1")
    assert res["status"] == "echo_filtered"
    assert res["dispatched"] is False
    assert called == []
    so.desktop_echo_window.clear()


# ── 3. 首句暖场零等待提速 + TTS 断流降级兜底 ──────────────────────────────────


def test_fast_warmup_skips_llm_and_records_echo_window(tmp_path, monkeypatch) -> None:
    """收到新语音 ASR 首句暖场零 LLM 往返、耗时 <200ms，并同步写入回声窗与 ambient 通道。"""
    from frago.init import config_manager

    so.desktop_echo_window.clear()
    monkeypatch.setattr(config_manager, "CONFIG_PATH", tmp_path / "config.json")
    config_manager.set_desktop_narration_mode("broadcast")
    monkeypatch.setattr(so, "is_stage_recording", lambda port=None, timeout=1.5: False)
    monkeypatch.setattr(
        "frago.session.record_reader.read_records",
        lambda sid, limit=100, tail=False, after=None: [],
    )

    llm_called: list[str] = []
    monkeypatch.setattr(
        so,
        "summarize_operator_for_speech",
        lambda *a, **kw: llm_called.append("llm") or "慢速LLM总结",
    )
    posted: list[dict] = []
    monkeypatch.setattr(
        "frago.desktop.registry.read_instance",
        lambda _id: {"status": "running", "port": 8770},
    )
    monkeypatch.setattr(
        "frago.desktop.aos.post",
        lambda rec, steps, timeout=8.0: posted.extend(steps) or {"ok": True, "results": [{"status": "ok"}]},
    )

    daemon = so.SpeechSummarizerDaemon("core_warmup_fast", cwd=str(tmp_path))
    daemon.notify_human_asr("帮我打开终端跑测试")
    t0 = time.monotonic()
    spoken = daemon.step_once()
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    assert spoken == "好的，我马上来看看。"
    assert elapsed_ms < 200.0
    assert llm_called == []
    assert len(posted) == 1
    assert posted[0]["channel"] == "ambient"
    assert posted[0]["interject"] is True
    assert posted[0]["fallback_tts"] is True
    assert so.desktop_echo_window.is_likely_echo("好的，我马上来看看。") is True
    so.desktop_echo_window.clear()


def test_voice_synthesize_with_fallback_uses_local_system_on_edge_failure(
    tmp_path, monkeypatch
) -> None:
    """Edge TTS 403/503 断流时，synthesize_with_fallback 自动切换本地系统 TTS 产出 MP3 并可被 audio_path 寻址。"""
    monkeypatch.setattr(voice, "CACHE_ROOT", tmp_path / "tts")

    async def _fail_edge(*a, **kw):
        raise voice.VoiceFailed("403 Forbidden")

    monkeypatch.setattr(voice, "synthesize", _fail_edge)
    monkeypatch.setattr(
        voice,
        "probe_local_tts_backend",
        lambda: {"available": True, "backend": "macos_say", "binary": "/usr/bin/say", "encoder": "/usr/bin/ffmpeg"},
    )
    monkeypatch.setattr(
        voice,
        "_run_local_system_tts_sync",
        lambda text, lang, probe: b"\xff\xfb\x90\x00" + b"\x00" * 600,
    )

    res = asyncio.run(voice.synthesize_with_fallback("系统降级测试"))
    assert res["engine"] == voice.LOCAL_FALLBACK_ENGINE
    assert res["fallback_used"] is True
    assert "403" in res["primary_error"]
    assert voice.audio_path(res["key"]) is not None


# ── 4. Broker 可中断批处理 /control/abort + 亚秒级急停与四守卫打断 ────────────


def test_broker_control_abort_stops_batch_under_150ms_and_preserves_teardown_and_scene(
    tmp_path, monkeypatch
) -> None:
    """运行中多步批处理被 POST /control/abort 中止：<150ms 退出等待、跳过后续步骤、执行 always 收尾、现场完好。"""
    from frago.desktop import broker
    from tests.unit.desktop.test_desktop import ExplodingNet, ExplodingSubprocess

    monkeypatch.setattr(broker, "subprocess", ExplodingSubprocess())
    monkeypatch.setattr(broker, "urllib", ExplodingNet())
    clips = tmp_path / "broker-clips"
    clips.mkdir()
    cfg = {
        "id": "default",
        "port": 18770,
        "desktop": {"w": 1920, "h": 1080},
        "browser": {"w": 1280, "h": 800},
        "term": {"cols": 100, "rows": 30},
        "start_url": "about:blank",
        "desktop_url": "http://127.0.0.1:8093/app/agent_os",
        "tmux_session": "test-not-a-real-session",
        "clips_dir": str(clips),
        "stage_port": 19222,
        "record_port": 19223,
        "fps": 30,
        "content_id": "test-content",
        "ui_version": 1,
        "actor_headless": True,
    }
    app = broker.build_app(cfg)
    ctrl_route = next(r for r in app.routes if getattr(r, "path", None) == "/control")
    abort_route = next(r for r in app.routes if getattr(r, "path", None) == "/control/abort")
    status_route = next(r for r in app.routes if getattr(r, "path", None) == "/status")

    async def _run_abort_flow():
        batch_task = asyncio.create_task(
            ctrl_route.endpoint(
                {
                    "steps": [
                        {"op": "sleep", "ms": 20},
                        {"op": "sleep", "ms": 5000},
                        {"op": "sleep", "ms": 3000},
                        {"op": "say", "text": "收尾清理仍需运行", "always": True},
                    ]
                }
            )
        )
        # 等待进入第 2 步长 sleep
        await asyncio.sleep(0.05)
        st_mid = await status_route.endpoint()
        assert st_mid["active_batch_id"] is not None

        t_abort_start = time.monotonic()
        abort_resp = await abort_route.endpoint(
            {"reason": "voice_emergency_stop", "stop_speech": True}
        )
        batch_resp = await batch_task
        abort_elapsed_ms = (time.monotonic() - t_abort_start) * 1000.0
        st_after = await status_route.endpoint()
        return (
            json.loads(abort_resp.body),
            json.loads(batch_resp.body),
            abort_elapsed_ms,
            st_after,
        )

    abort_body, res_body, abort_elapsed_ms, st_after = asyncio.run(_run_abort_flow())

    assert abort_body["ok"] is True
    assert abort_body["scene_preserved"] is True
    assert len(abort_body["aborted_batches"]) == 1
    assert abort_elapsed_ms < 150.0  # 远小于原 8000ms 剩余等待，实现 <150ms 即时中止

    assert res_body["aborted"] is True
    assert res_body["results"][0]["status"] == "ok"
    assert res_body["results"][1]["status"] == "aborted"
    assert res_body["results"][2]["status"] == "aborted"
    # always=True 收尾步骤在中止后仍执行并标注 teardown
    assert res_body["results"][3]["status"] == "ok"
    assert res_body["results"][3]["ran_as"] == "teardown"
    assert "say" in res_body["teardown_ran"]

    # 确认终端与浏览器窗口现场完好，绝未被 stage.reset 销毁
    assert st_after["windows_open"]["term"] is True
    assert st_after["windows_open"]["browser"] is True
    assert st_after["active_batch_id"] is None


def test_broker_ambient_say_falls_back_to_browser_tts_when_edge_and_local_fail(
    tmp_path, monkeypatch
) -> None:
    """ambient 通道遇到 Edge TTS 与本地编码器双断流时，自动降级为浏览器 speechSynthesis 不失声。"""
    from frago.desktop import broker
    from tests.unit.desktop.test_desktop import ExplodingNet, ExplodingSubprocess

    monkeypatch.setattr(broker, "subprocess", ExplodingSubprocess())
    monkeypatch.setattr(broker, "urllib", ExplodingNet())

    async def _fail_edge(*a, **kw):
        raise voice.VoiceFailed("503 Service Unavailable")

    async def _fail_local(*a, **kw):
        raise voice.VoiceFailed("no local encoder")

    monkeypatch.setattr(voice, "synthesize", _fail_edge)
    monkeypatch.setattr(voice, "synthesize_local_fallback", _fail_local)

    clips = tmp_path / "broker-clips"
    clips.mkdir()
    app = broker.build_app(
        {
            "id": "default",
            "port": 18771,
            "desktop": {"w": 1920, "h": 1080},
            "browser": {"w": 1280, "h": 800},
            "term": {"cols": 100, "rows": 30},
            "start_url": "about:blank",
            "desktop_url": "http://127.0.0.1:8093/app/agent_os",
            "tmux_session": "test-not-a-real-session",
            "clips_dir": str(clips),
            "stage_port": 19222,
            "record_port": 19223,
            "fps": 30,
            "content_id": "test-content",
            "ui_version": 1,
            "actor_headless": True,
        }
    )
    ctrl_route = next(r for r in app.routes if getattr(r, "path", None) == "/control")
    resp = asyncio.run(
        ctrl_route.endpoint(
            {
                "steps": [
                    {
                        "op": "say",
                        "text": "浏览器本地语音兜底测试",
                        "speak": True,
                        "channel": "ambient",
                    }
                ]
            }
        )
    )
    out = json.loads(resp.body)
    first = out["results"][0]
    assert first["status"] == "ok"
    assert first["spoken"] is True
    assert first["fallback"] == "browser_speech_synthesis"


def test_voice_emergency_stop_and_four_guard_interrupt_send(monkeypatch) -> None:
    """语音喊「停下」直通亚秒急停；喊「停一下，改成查日志」走四守卫 interrupt_and_restart_send。"""
    so.desktop_echo_window.clear()
    assert so.parse_desktop_voice_intent("停下") == {"kind": "abort", "follow_up": ""}
    assert so.parse_desktop_voice_intent("停一下，改成查日志") == {
        "kind": "interrupt",
        "follow_up": "改成查日志",
    }
    assert so.parse_desktop_voice_intent("帮我给页面加个停止按钮") == {
        "kind": "normal",
        "follow_up": "",
    }

    abort_calls: list[dict] = []
    monkeypatch.setattr(
        so,
        "abort_broker_batch",
        lambda **kw: abort_calls.append(kw) or {"ok": True, "aborted_batches": ["b1"], "speech_stopped": True},
    )

    # 1. 纯急停短语直通急停（<150ms），绝不排进慢队列
    t0 = time.monotonic()
    res_abort = so.dispatch_desktop_voice_command("停下", session_id="core_busy_1")
    assert (time.monotonic() - t0) * 1000.0 < 150.0
    assert res_abort["status"] == "aborted"
    assert res_abort["interrupt"]["scene_preserved"] is True
    assert len(abort_calls) == 1

    # 2. 急停 + 改向直通工作台四守卫 interrupt_and_restart_send
    four_guard_calls: list[dict] = []

    class _FakeOntoService:
        def interrupt_and_restart_send(self, **kw):
            four_guard_calls.append(kw)
            return {
                "mode": "interrupted_and_dispatched",
                "interrupted": True,
                "abort_epoch": 2,
                "preserved_queue_count": 1,
            }

    monkeypatch.setattr(
        "frago.session.service.get_default_session_service",
        lambda: _FakeOntoService(),
    )
    monkeypatch.setattr(
        "frago.server.services.session_send.build_session_send_runtime_hooks",
        lambda **kw: {"mock_hooks": True},
    )
    monkeypatch.setattr(so, "ensure_stage_up", lambda: None)
    monkeypatch.setattr(
        "frago.session.coreagent_store.session_exists",
        lambda sid: sid == "core_busy_1",
    )
    monkeypatch.setattr(
        so,
        "ensure_speech_summarizer",
        lambda sid, cwd=None: type("_D", (), {"notify_human_asr": lambda self, x: None})(),
    )

    res_intr = so.dispatch_desktop_voice_command(
        "停一下，改成查日志", session_id="core_busy_1"
    )
    assert res_intr["status"] == "interrupted_and_dispatched"
    assert res_intr["text"] == "改成查日志"
    assert len(four_guard_calls) == 1
    assert four_guard_calls[0]["session_id"] == "core_busy_1"
    assert four_guard_calls[0]["message"] == "改成查日志"


def test_frontend_assets_contain_echo_gating_barge_in_and_minimal_voice_ui() -> None:
    """静态契约验证：保留画布底层回声门控/休眠/barge-in 能力，前端界面严守五条极简红线。"""
    app_js = Path("src/frago/desktop/assets/app.js").read_text(encoding="utf-8")
    for token in (
        "VAD_CONTINUOUS_IDLE_SLEEP_MS",
        "isEchoGatingActive",
        "triggerLocalBargeIn",
        "human.barge_in",
        "human.abort",
        "playBrowserFallbackTts",
        "frago:desktop-voice-cmd",
        "fallback_to_browser_stt",
        "voiceExecuting",
    ):
        assert token in app_js, f"Missing {token} in app.js"
    # 用户可见提示中不暴露毫秒耗时、缓存路径或工程配置黑话
    for forbidden_js in (
        "showToast(res.install_hint",
        'elapsed_ms) + "ms"',
        "已急停",
        "已自动休眠待命",
        "浏览器在线听写当前不可达",
    ):
        assert forbidden_js not in app_js, f"Forbidden jargon in app.js: {forbidden_js}"

    desktop_tsx = Path("src/frago/client/src/components/desktop/DesktopPage.tsx").read_text(
        encoding="utf-8"
    )
    desktop_css = Path("src/frago/client/src/components/desktop/desktop.css").read_text(
        encoding="utf-8"
    )
    for token in (
        "desktop-header",
        "desktop-status-pill",
        "desktop-narration-mode",
        "desktop-reload-btn",
        "desktop-settings-btn",
        "desktop-voice-float",
        "desktop-voice-caption-bubble",
        "desktop-voice-stop",
        "interruptDesktopExecution",
        "showVoiceFloat",
    ):
        assert token in desktop_tsx, f"Missing {token} in DesktopPage.tsx"

    # 方案 A 极简终态：彻底删除二行工具栏、右侧抽屉、顶栏重复语音钮、消耗药丸、常驻解锁、旧称呼与工程黑话
    for forbidden_ui in (
        "desktop-voice-trigger",
        "desktop-settings-drawer",
        "desktop-compact-toolbar",
        "desktop-cost-meter",
        "desktop-drawer-toggle",
        "desktop-audio-unlock",
        "desktop-voice-command-bar",
        "dt-voice-cmd-bar",
        "desktop-voice-tier-chip",
        "dt-voice-tier-chip",
        "voiceTierBadge",
        "Tier 0",
        "Tier 1",
        "Tier 2",
        "ApiProfile",
        "AEC",
        "150ms",
        "导演",
        "消耗设置",
        "消耗明细",
        "后台链路",
        "Token",
        "LLM",
        "TTS",
    ):
        assert forbidden_ui not in desktop_tsx, f"Forbidden UI token in DesktopPage.tsx: {forbidden_ui}"
        assert forbidden_ui not in desktop_css, f"Forbidden CSS token in desktop.css: {forbidden_ui}"
