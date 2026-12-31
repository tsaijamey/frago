"""Unit tests for Host Resource Boundary ontology gates (Gates 1, 2, 3)."""

from __future__ import annotations

import pytest

from frago.ontology import (
    DISPATCH_RUN_ACTIVE_STATES,
    DISPATCH_RUN_STATES,
    HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS,
    HOST_RESOURCE_PRESSURE_STATES,
    ActionContractError,
    FivePillarShadowProjector,
    HostResourcePressureLevel,
    OntologyIntrospector,
    PreconditionViolationError,
    ProjectionValidationError,
    Role,
    build_admit_or_queue_dispatch_contract,
    build_dequeue_dispatch_run_contract,
    build_reclaim_harness_contract,
    build_sleep_idle_managed_browser_contract,
    compute_l0_concurrency_limit,
    compute_l1_p2_concurrency_limit,
    derive_dispatch_run_state,
    ontological_action,
    project_dispatch_run_dict,
    project_host_resource_boundary,
    resolve_idle_reclaim_cooling_secs,
)
from frago.ontology.registry import get_default_domain_registry


class TestGate1SchemaAndPolicyAxioms:
    def test_gate1_schema_integrity_and_new_classes(self) -> None:
        insp = OntologyIntrospector()
        assert insp.validate_schema_integrity() == []

        policy = insp.get_domain_class("HostResourceBoundaryPolicy")
        assert policy is not None
        assert policy["rigidity"] == "+R"
        assert policy["defaults"]["soft_memory_ratio"] == 0.6
        assert policy["defaults"]["cft_l2_idle_sleep_secs"] == 180.0
        assert policy["defaults"]["host_swap_warning_ratio"] == 0.8
        assert policy["defaults"]["host_free_warning_ratio"] == 0.2

        pressure = insp.get_domain_class("HostResourcePressureState")
        assert pressure is not None
        assert pressure["rigidity"] == "~R"
        assert pressure["bearer_type"] == "MachineRuntimeConfig"
        assert pressure["allowed_values"] == [
            "L0_normal",
            "L1_warning",
            "L2_throttle",
            "L3_critical",
        ]

        dispatch_state = insp.get_domain_class("DispatchRunState")
        assert dispatch_state is not None
        assert "queued" in dispatch_state["allowed_values"]
        assert "queued" in dispatch_state["active_awaiting_callback_states"]
        assert "queued" in DISPATCH_RUN_STATES
        assert "queued" in DISPATCH_RUN_ACTIVE_STATES

        contracts = {c["action_id"] for c in insp.schema["kinetic_action_contracts"]}
        assert {
            "admit_or_queue_dispatch",
            "dequeue_dispatch_run",
            "sleep_idle_managed_browser",
            "reclaim_harness",
        } <= contracts

    def test_adaptive_concurrency_and_cooling_policy_formulas(self) -> None:
        assert compute_l0_concurrency_limit(8.0) == 3
        assert compute_l0_concurrency_limit(12.0) == 3
        assert compute_l0_concurrency_limit(16.0) == 4
        assert compute_l0_concurrency_limit(24.0) == 6
        assert compute_l0_concurrency_limit(32.0) == 8
        assert compute_l1_p2_concurrency_limit(16.0) == 2
        assert compute_l1_p2_concurrency_limit(8.0) == 1

        assert HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS["soft_memory_ratio"] == 0.6
        assert set(HOST_RESOURCE_PRESSURE_STATES) == {s.value for s in HostResourcePressureLevel}

        assert resolve_idle_reclaim_cooling_secs("L0_normal", is_worker=False) == (1800.0, 120.0)
        assert resolve_idle_reclaim_cooling_secs("L0_normal", is_worker=True) == (300.0, 120.0)
        assert resolve_idle_reclaim_cooling_secs("L1_warning", is_worker=False) == (300.0, 60.0)
        assert resolve_idle_reclaim_cooling_secs("L1_warning", is_worker=True) == (60.0, 60.0)
        assert resolve_idle_reclaim_cooling_secs("L2_throttle", is_worker=False) == (30.0, 30.0)
        assert resolve_idle_reclaim_cooling_secs("L3_critical", is_worker=False) == (15.0, 15.0)


class TestGate2ZeroIntrusionShadowProjection:
    def test_project_host_resource_boundary_and_five_pillar_facade(self) -> None:
        facade = FivePillarShadowProjector()
        proj = facade.project_host_resource_boundary(
            {
                "machine_id": "macbook-16g",
                "pressure_state": "L2_throttle",
                "self_memory_bytes": int(10.0 * (1024**3)),
                "total_memory_bytes": int(16.0 * (1024**3)),
                "host_free_ratio": 0.18,
                "host_swap_used_ratio": 0.85,
                "host_pressure_warning": True,
                "managed_cft_bytes": int(2.5 * (1024**3)),
            },
            queued_job_ids=["disp-q1", "disp-q2"],
            browser_group_ids=["cft-main"],
            daemon_ids=["feishu-pool"],
        )
        assert proj.l0_concurrency_limit == 4
        assert proj.queued_dispatch_count == 2
        assert proj.pressure_node.value == "L2_throttle"
        assert proj.machine.ontological_id() == "machine:macbook-16g"

        # MachineRuntimeConfig (+R) exhibits HostResourcePressureState (~R)
        states = facade.graph.query_targets("machine:macbook-16g", "exhibits_state")
        assert len(states) == 1
        assert states[0].value == "L2_throttle"

        # Queued DispatchRunProcess exhibits queued state and is governed_by HostResourceBoundaryPolicy
        q_states = facade.graph.query_targets("dispatch:disp-q1", "exhibits_state")
        assert len(q_states) == 1 and q_states[0].value == "queued"
        policies = facade.graph.query_targets("dispatch:disp-q1", "governed_by")
        assert any(p.ontological_id() == proj.policy.ontological_id() for p in policies)

        # DispatchRunState projection maps status='queued' -> 'queued' (awaiting_callback=True)
        dproj = facade.project_dispatch_run(
            {
                "job_id": "disp-q1",
                "caller_session_id": "sess-parent",
                "target_session_id": "sess-child",
                "kind": "worker",
                "mode": "new",
                "status": "queued",
                "expects_callback": True,
            }
        )
        assert dproj.state == "queued"
        assert dproj.awaiting_callback is True
        assert derive_dispatch_run_state({"status": "queued", "expects_callback": True}) == "queued"

    def test_project_host_resource_boundary_rejects_invalid_pressure_state(self) -> None:
        with pytest.raises(ProjectionValidationError, match="HostResourcePressureState"):
            project_host_resource_boundary({"pressure_state": "L9_bogus"})

        raw = {
            "job_id": "disp-q2",
            "caller_session_id": "s1",
            "target_session_id": "s2",
            "status": "queued",
            "env_list": ["ANTHROPIC_API_KEY=secret"],
        }
        pub = project_dispatch_run_dict(raw).to_public_dict()
        assert pub["state"] == "queued"
        assert "env_list" not in pub


class TestGate3OntologicalActionGuardrails:
    def _scheduler_role(self) -> Role:
        reg = get_default_domain_registry()
        role = reg.create(
            "PrimarySchedulerRole",
            bearer_id="system:resource-boundary",
            context_id="global:resource-boundary",
            role_kind="primary_scheduler",
        )
        assert isinstance(role, Role)
        return role

    def test_admit_or_queue_dispatch_blocks_p0_p1_queueing(self) -> None:
        reg = get_default_domain_registry()
        contract = build_admit_or_queue_dispatch_contract()
        target = reg.create("DispatchRunProcess", process_uid="dispatch:test-1")

        @ontological_action(contract)
        def _decide(
            *,
            initiator: object,
            target: object,
            priority: str,
            pressure_state: str,
            active_background_count: int,
            concurrency_limit: int,
            reuses_idle_resident: bool,
            force_queue: bool = False,
            return_decision: str = "admit",
        ) -> dict[str, str]:
            _ = (
                initiator,
                target,
                priority,
                pressure_state,
                active_background_count,
                concurrency_limit,
                reuses_idle_resident,
                force_queue,
            )
            return {"decision": return_decision, "reason": "test"}

        # Legal: P0 / P1 admitted even at L3_critical
        res_p0 = _decide(
            initiator=self._scheduler_role(),
            target=target,
            priority="P0",
            pressure_state="L3_critical",
            active_background_count=10,
            concurrency_limit=4,
            reuses_idle_resident=False,
            return_decision="admit",
        )
        assert res_p0["decision"] == "admit"

        # Illegal: attempting to queue P0 or P1 raises ActionContractError
        for exempt_p in ("P0", "P1"):
            with pytest.raises(ActionContractError):
                _decide(
                    initiator=self._scheduler_role(),
                    target=target,
                    priority=exempt_p,
                    pressure_state="L3_critical",
                    active_background_count=10,
                    concurrency_limit=4,
                    reuses_idle_resident=False,
                    return_decision="queue",
                )
            with pytest.raises(ActionContractError):
                _decide(
                    initiator=self._scheduler_role(),
                    target=target,
                    priority=exempt_p,
                    pressure_state="L2_throttle",
                    active_background_count=10,
                    concurrency_limit=4,
                    reuses_idle_resident=False,
                    force_queue=True,
                    return_decision="admit",
                )

    def test_dequeue_dispatch_run_forbids_l3_and_non_empty_l2(self) -> None:
        reg = get_default_domain_registry()
        contract = build_dequeue_dispatch_run_contract()
        target = reg.create("DispatchRunProcess", process_uid="dispatch:q-1")

        @ontological_action(contract)
        def _dequeue(
            *,
            initiator: object,
            target: object,
            job_id: str,
            priority: str,
            prior_state: str,
            pressure_state: str,
            active_background_count: int,
        ) -> dict[str, str]:
            _ = (initiator, target, job_id, priority, prior_state, pressure_state, active_background_count)
            return {"state": "running", "job_id": job_id}

        # L3 forbidden
        with pytest.raises(ActionContractError):
            _dequeue(
                initiator=self._scheduler_role(),
                target=target,
                job_id="disp-1",
                priority="P2",
                prior_state="queued",
                pressure_state="L3_critical",
                active_background_count=0,
            )

        # L2 with active_background_count > 0 forbidden
        with pytest.raises(ActionContractError):
            _dequeue(
                initiator=self._scheduler_role(),
                target=target,
                job_id="disp-1",
                priority="P2",
                prior_state="queued",
                pressure_state="L2_throttle",
                active_background_count=1,
            )

        # L2 anti-starvation serial floor (active == 0) allowed
        ok = _dequeue(
            initiator=self._scheduler_role(),
            target=target,
            job_id="disp-1",
            priority="P2",
            prior_state="queued",
            pressure_state="L2_throttle",
            active_background_count=0,
        )
        assert ok["state"] == "running"

    def test_sleep_idle_managed_browser_forbids_daily_browser_and_active_calls(self) -> None:
        reg = get_default_domain_registry()
        contract = build_sleep_idle_managed_browser_contract()
        target = reg.create("BrowserTabGroup", uid="browser:cft")

        @ontological_action(contract)
        def _sleep(
            *,
            initiator: object,
            target: object,
            profile_dir: str,
            is_managed_cft: bool,
            pressure_state: str,
            idle_secs: float,
            active_call_count: int,
        ) -> dict[str, bool]:
            _ = (initiator, target, profile_dir, is_managed_cft, pressure_state, idle_secs, active_call_count)
            return {"slept": True}

        # Illegal: user daily Chrome (is_managed_cft=False)
        with pytest.raises(ActionContractError):
            _sleep(
                initiator=self._scheduler_role(),
                target=target,
                profile_dir="/Users/u/Library/Application Support/Google/Chrome",
                is_managed_cft=False,
                pressure_state="L3_critical",
                idle_secs=600.0,
                active_call_count=0,
            )

        # Illegal: in-flight calls > 0
        with pytest.raises(ActionContractError):
            _sleep(
                initiator=self._scheduler_role(),
                target=target,
                profile_dir="/Users/u/.frago/profiles/cft/extension",
                is_managed_cft=True,
                pressure_state="L3_critical",
                idle_secs=600.0,
                active_call_count=1,
            )

        # Illegal: L2 idle < 180s
        with pytest.raises(ActionContractError):
            _sleep(
                initiator=self._scheduler_role(),
                target=target,
                profile_dir="/Users/u/.frago/profiles/cft/extension",
                is_managed_cft=True,
                pressure_state="L2_throttle",
                idle_secs=120.0,
                active_call_count=0,
            )

        # Legal: managed CfT at L2 idle >= 180s
        res = _sleep(
            initiator=self._scheduler_role(),
            target=target,
            profile_dir="/Users/u/.frago/profiles/cft/extension",
            is_managed_cft=True,
            pressure_state="L2_throttle",
            idle_secs=185.0,
            active_call_count=0,
        )
        assert res["slept"] is True

    def test_reclaim_harness_forbids_busy_and_protected(self) -> None:
        reg = get_default_domain_registry()
        contract = build_reclaim_harness_contract()
        target = reg.create("AgentHarness", uid="harness:frago-agent-busy")

        @ontological_action(contract)
        def _reclaim(
            *,
            initiator: object,
            target: object,
            harness_id: str,
            session_id: str,
            strategy: str,
            is_protected: bool = False,
            is_busy: bool = False,
            lifecycle_state: str = "evictable",
        ) -> dict[str, bool]:
            _ = (initiator, target, harness_id, session_id, strategy, is_protected, is_busy, lifecycle_state)
            return {"ok": True}

        with pytest.raises(ActionContractError):
            _reclaim(
                initiator=self._scheduler_role(),
                target=target,
                harness_id="frago-agent-busy",
                session_id="sess-1",
                strategy="named_kill",
                is_busy=True,
            )

        with pytest.raises(ActionContractError):
            _reclaim(
                initiator=self._scheduler_role(),
                target=target,
                harness_id="frago-agent-busy",
                session_id="sess-1",
                strategy="named_kill",
                is_protected=True,
                lifecycle_state="protected",
            )
