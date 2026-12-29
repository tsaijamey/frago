"""Unit tests for phys_footprint memory meter, process-lineage truncation, and L0-L3 hysteresis."""

from __future__ import annotations

import sys
from pathlib import Path

from frago.resource_boundary.memory_meter import (
    HostMemorySnapshot,
    ProcessRecord,
    classify_process_snapshot,
    sample_host_memory,
)
from frago.resource_boundary.pressure_monitor import (
    HostPressureStateMachine,
    HostResourceMonitorService,
    read_persisted_pressure_state,
)
from frago.session.store import SessionOntologyStore

GIB = 1024**3
MIB = 1024**2


def _make_snap(
    *,
    self_ratio: float,
    total_gib: float = 16.0,
    free_ratio: float = 0.40,
    swap_used_ratio: float = 0.10,
    macos_pressure: int = 1,
    ts: float = 1000.0,
) -> HostMemorySnapshot:
    total = int(total_gib * GIB)
    swap_total = int(8 * GIB)
    return HostMemorySnapshot(
        sampled_at=ts,
        platform_name="darwin",
        memory_metric="phys_footprint",
        total_memory_bytes=total,
        soft_limit_ratio=0.60,
        frago_self_bytes=int(total * self_ratio),
        external_driven_bytes=0,
        host_available_bytes=int(total * free_ratio),
        host_swap_total_bytes=swap_total,
        host_swap_used_bytes=int(swap_total * swap_used_ratio),
        macos_pressure_level=macos_pressure,
    )


class TestMemoryMeterLineageAttribution:
    def test_lineage_includes_frago_and_cft_while_truncating_external_subtrees_and_daily_chrome(
        self,
    ) -> None:
        cft_profile = "/Users/tester/.frago/profiles/cft/extension"
        cft_bin = "/Users/tester/.frago/tools/chrome-for-testing/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
        procs = [
            # 1. Frago server daemon
            ProcessRecord(
                pid=100,
                ppid=1,
                name="python3",
                cmdline=("python3", "-m", "frago.server.runner"),
                memory_bytes=500 * MIB,
            ),
            # 2. Extension daemon
            ProcessRecord(
                pid=110,
                ppid=1,
                name="python3",
                cmdline=("python3", "-m", "frago.cli.main", "extension", "daemon"),
                memory_bytes=40 * MIB,
            ),
            # 3. Legacy async_dispatch watcher
            ProcessRecord(
                pid=120,
                ppid=1,
                name="python3",
                cmdline=("python3", "-m", "frago.session.async_dispatch", "--job-file", "x.json"),
                memory_bytes=200 * MIB,
            ),
            # 4. Legacy Feishu stream (uv wrapper + python child)
            ProcessRecord(
                pid=130,
                ppid=1,
                name="uv",
                cmdline=("uv", "run", "/x/feishu_stream_messages/recipe.py"),
                memory_bytes=50 * MIB,
            ),
            ProcessRecord(
                pid=131,
                ppid=130,
                name="python3",
                cmdline=("python3", "/x/feishu_stream_messages/recipe.py"),
                memory_bytes=120 * MIB,
            ),
            # 5. Managed tmux harness -> zsh -> claude -> external build subtree (MUST BE TRUNCATED)
            ProcessRecord(
                pid=200,
                ppid=1,
                name="zsh",
                cmdline=("-zsh",),
                memory_bytes=10 * MIB,
            ),
            ProcessRecord(
                pid=201,
                ppid=200,
                name="claude",
                cmdline=("claude", "--resume", "abc"),
                memory_bytes=300 * MIB,
            ),
            # Command subshell launched by claude running cargo -> rustc (MUST BE EXCLUDED)
            ProcessRecord(
                pid=202,
                ppid=201,
                name="zsh",
                cmdline=("zsh", "-c", "cargo build --release"),
                memory_bytes=5 * MIB,
            ),
            ProcessRecord(
                pid=203,
                ppid=202,
                name="cargo",
                cmdline=("cargo", "build", "--release"),
                memory_bytes=400 * MIB,
            ),
            ProcessRecord(
                pid=204,
                ppid=203,
                name="rustc",
                cmdline=("rustc", "src/main.rs"),
                memory_bytes=2500 * MIB,
            ),
            # Direct external media tool launched under agent (ffmpeg) -> EXCLUDED
            ProcessRecord(
                pid=205,
                ppid=201,
                name="ffmpeg",
                cmdline=("ffmpeg", "-i", "in.mp4", "out.mp4"),
                memory_bytes=900 * MIB,
            ),
            # 6. Frago-managed Chrome for Testing + helper -> INCLUDED
            ProcessRecord(
                pid=300,
                ppid=1,
                name="Google Chrome for Testing",
                cmdline=(cft_bin, f"--user-data-dir={cft_profile}"),
                exe=cft_bin,
                memory_bytes=600 * MIB,
            ),
            ProcessRecord(
                pid=301,
                ppid=300,
                name="Google Chrome for Testing Helper (Renderer)",
                cmdline=(cft_bin, "--type=renderer"),
                exe=cft_bin,
                memory_bytes=800 * MIB,
            ),
            # 7. User's daily Google Chrome -> STRICTLY EXCLUDED
            ProcessRecord(
                pid=400,
                ppid=1,
                name="Google Chrome",
                cmdline=(
                    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                    "--user-data-dir=/Users/tester/Library/Application Support/Google/Chrome",
                ),
                memory_bytes=3000 * MIB,
            ),
            ProcessRecord(
                pid=401,
                ppid=400,
                name="Google Chrome Helper (Renderer)",
                cmdline=("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome Helper",),
                memory_bytes=2000 * MIB,
            ),
            # 8. Standalone OrbStack / Ollama -> EXCLUDED (tracked under external_driven)
            ProcessRecord(
                pid=500,
                ppid=1,
                name="OrbStack Helper",
                cmdline=("/Applications/OrbStack.app/Contents/MacOS/OrbStack Helper",),
                memory_bytes=4096 * MIB,
            ),
            ProcessRecord(
                pid=510,
                ppid=1,
                name="ollama",
                cmdline=("ollama", "serve"),
                memory_bytes=3500 * MIB,
            ),
        ]

        snap = classify_process_snapshot(
            procs,
            total_memory_bytes=16 * GIB,
            host_available_bytes=6 * GIB,
            host_swap_total_bytes=8 * GIB,
            host_swap_used_bytes=2 * GIB,
            tmux_harness_pids=[200],
            managed_cft_profile_dir="/Users/tester/.frago/profiles/cft",
            cft_tools_root="/Users/tester/.frago/tools/chrome-for-testing",
            platform_name="darwin",
        )

        # Expected Frago self = 500 + 40 + 200 + (50+120) + (10+300) + (600+800) = 2620 MiB
        assert snap.frago_self_bytes == 2620 * MIB
        assert snap.cft_browser_bytes == 1400 * MIB
        assert snap.cft_browser_pids == (300, 301)
        assert snap.l0_concurrency_limit == 4
        assert snap.soft_limit_bytes == int(16 * GIB * 0.60)

        # External driven MUST include cargo/rustc/zsh-c/ffmpeg/OrbStack/ollama = 5+400+2500+900+4096+3500 = 11401 MiB
        assert snap.external_driven_bytes == 11401 * MIB
        # User daily Chrome (pids 400, 401) MUST NOT appear in Frago self-memory
        all_self_pids = {
            pid for b in snap.frago_breakdown.values() for pid in b.pids
        }
        assert 400 not in all_self_pids
        assert 401 not in all_self_pids
        assert 203 not in all_self_pids
        assert 204 not in all_self_pids
        assert 205 not in all_self_pids
        assert 500 not in all_self_pids
        assert 510 not in all_self_pids

    def test_live_host_sample_on_current_machine(self) -> None:
        snap = sample_host_memory(include_tmux_discovery=False)
        assert snap.total_memory_bytes > 0
        assert snap.l0_concurrency_limit >= 3
        assert snap.soft_limit_ratio == 0.60
        if sys.platform == "darwin":
            assert snap.memory_metric == "phys_footprint"


class TestPressureStateMachineHysteresis:
    def test_escalation_requires_2_consecutive_samples_and_deescalation_requires_6_or_9(self) -> None:
        sm = HostPressureStateMachine()
        assert sm.state == "L0_normal"

        # Single L2 spike MUST NOT escalate (anti-oscillation)
        r1 = sm.step(_make_snap(self_ratio=0.65, ts=100))
        assert r1.pressure_state == "L0_normal"
        assert r1.escalation_streak == 1

        # Back to normal resets streak
        r2 = sm.step(_make_snap(self_ratio=0.40, ts=105))
        assert r2.pressure_state == "L0_normal"
        assert r2.escalation_streak == 0

        # 2 consecutive samples >= 60% -> escalate to L2_throttle
        sm.step(_make_snap(self_ratio=0.62, ts=110))
        r_l2 = sm.step(_make_snap(self_ratio=0.63, ts=115))
        assert r_l2.pressure_state == "L2_throttle"
        assert r_l2.changed is True

        # Hovering in deadband (0.55 is between 0.52 recovery line and 0.60) MUST NOT de-escalate
        for i in range(10):
            r = sm.step(_make_snap(self_ratio=0.55, ts=120 + i * 5))
            assert r.pressure_state == "L2_throttle"

        # 5 samples below 0.52 is NOT enough (need 6 = 30s)
        for i in range(5):
            r = sm.step(_make_snap(self_ratio=0.40, ts=200 + i * 5))
            assert r.pressure_state == "L2_throttle"
        # 6th consecutive sample below 0.52 (and < 0.45) de-escalates to L0_normal
        r_down = sm.step(_make_snap(self_ratio=0.40, ts=225))
        assert r_down.pressure_state == "L0_normal"
        assert r_down.changed is True

    def test_host_wide_pressure_promotes_to_l1_even_when_self_is_low(self) -> None:
        sm = HostPressureStateMachine()
        # Frago self is only 20%, but swap >= 80%
        sm.step(_make_snap(self_ratio=0.20, swap_used_ratio=0.82, ts=10))
        r2 = sm.step(_make_snap(self_ratio=0.20, swap_used_ratio=0.84, ts=15))
        assert r2.pressure_state == "L1_warning"

        # Also check free_ratio <= 20%
        sm2 = HostPressureStateMachine()
        sm2.step(_make_snap(self_ratio=0.15, free_ratio=0.18, swap_used_ratio=0.10, ts=10))
        r_free = sm2.step(_make_snap(self_ratio=0.15, free_ratio=0.19, swap_used_ratio=0.10, ts=15))
        assert r_free.pressure_state == "L1_warning"

        # Recovery from host-triggered L1 requires host normal + self < 45% for 6 consecutive samples
        for i in range(5):
            assert sm2.step(_make_snap(self_ratio=0.15, free_ratio=0.35, ts=20 + i * 5)).pressure_state == "L1_warning"
        assert sm2.step(_make_snap(self_ratio=0.15, free_ratio=0.35, ts=45)).pressure_state == "L0_normal"

    def test_l3_requires_9_recovery_samples_and_deduplicates_alert(self) -> None:
        sm = HostPressureStateMachine()
        sm.step(_make_snap(self_ratio=0.78, ts=100))
        r_enter = sm.step(_make_snap(self_ratio=0.80, ts=105))
        assert r_enter.pressure_state == "L3_critical"
        assert r_enter.should_emit_l3_alert is True

        # Staying in L3 MUST NOT emit duplicate alerts
        r_stay = sm.step(_make_snap(self_ratio=0.82, ts=110))
        assert r_stay.pressure_state == "L3_critical"
        assert r_stay.should_emit_l3_alert is False

        # 8 samples below 60% still holds L3 (need 9 = 45s)
        for i in range(8):
            r = sm.step(_make_snap(self_ratio=0.55, ts=115 + i * 5))
            assert r.pressure_state == "L3_critical"
        # 9th sample drops to L2_throttle (since 0.55 >= 0.52)
        r_9 = sm.step(_make_snap(self_ratio=0.55, ts=155))
        assert r_9.pressure_state == "L2_throttle"

    def test_monitor_service_persists_to_ontology_sqlite_without_sidecar(
        self, tmp_path: Path
    ) -> None:
        db_dir = tmp_path / "isolated_db"
        db_dir.mkdir(parents=True, exist_ok=True)
        store = SessionOntologyStore(db_dir / "session-ontology.db")
        alerts: list[str] = []
        snaps = iter(
            [
                _make_snap(self_ratio=0.65, ts=1000.0),
                _make_snap(self_ratio=0.66, ts=1005.0),
            ]
        )
        mon = HostResourceMonitorService(
            sample_interval_s=0.1,
            machine_id="test-host",
            sampler=lambda: next(snaps),
            store=store,
            alert_fn=alerts.append,
        )
        mon.sample_once_sync()
        res = mon.sample_once_sync()
        assert res.pressure_state == "L2_throttle"

        persisted = read_persisted_pressure_state(
            machine_id="test-host",
            max_age_s=0,
            store=store,
        )
        assert persisted is not None
        assert persisted["pressure_state"] == "L2_throttle"
        assert persisted["l0_concurrency_limit"] == 4
        # Zero sidecar files created in db_dir besides SQLite DB & WAL/SHM
        non_db = [
            p.name
            for p in db_dir.iterdir()
            if not p.name.startswith("session-ontology.db")
        ]
        assert non_db == []
        store.close()
