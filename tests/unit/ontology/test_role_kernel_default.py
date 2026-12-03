"""机器级「默认内核」本体的三道闸单测：纯投影决策、投影器、受控写入契约。

这一层回答的是同一个问题在六处被各写一遍的那个：「这一次该起哪一家内核？」
所以用例的重心在**矩阵完整性**——主会话入口 P1/P2/P3 与 Worker 入口 W1/W2/W3
的每一种组合都要有一条用例钉住，次序错了必须有用例红。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frago.ontology.contracts import PreconditionViolationError
from frago.ontology.introspection import OntologyIntrospector
from frago.ontology.metamodel import Actor
from frago.ontology.projectors import (
    REASON_DEFAULT_NO_CONNECTION,
    REASON_DEFAULT_NOT_INSTALLED,
    RESOLUTION_BUILTIN_FALLBACK,
    RESOLUTION_EMPLOYEE_PINNED,
    RESOLUTION_EXPLICIT,
    RESOLUTION_MAIN_DEFAULT,
    RESOLUTION_WORKER_DEFAULT,
    normalize_kernel_mode,
    normalize_role_id,
    normalize_worker_default,
    project_machine_runtime_config_dict,
    project_role_kernel_decision,
)
from frago.ontology.registry import DEFAULT_DOMAIN_REGISTRY
from frago.ontology.relations import OntologyGraph
from frago.ontology.runtime import (
    FOLLOW_MAIN_SENTINEL,
    KERNEL_NO_CONNECTION,
    KERNEL_NOT_INSTALLED,
    KERNEL_READY,
    KERNEL_UNKNOWN,
    ROLE_MAIN,
    ROLE_WORKER,
    RoleKernelDefaultRuntime,
    build_set_role_agent_kernel_contract,
)

# ============================================================
# 1. 归一化：缺字段的历史数据怎么解
# ============================================================


class TestNormalization:
    def test_unknown_role_falls_back_to_main_instead_of_raising(self) -> None:
        # 启动路径上被调，一次拼错的角色名不该让一场会话起不来。
        assert normalize_role_id("WORKER") == ROLE_WORKER
        assert normalize_role_id(" main ") == ROLE_MAIN
        assert normalize_role_id("boss") == ROLE_MAIN
        assert normalize_role_id(None) == ROLE_MAIN

    def test_missing_kernel_mode_reads_as_follow_main(self) -> None:
        # 本机 26 份历史员工文件全部没有这个字段。按 pinned 解会让当年随手填的值
        # 暗中顶掉用户在设置里的显式选择。
        assert normalize_kernel_mode(None) == "follow_main"
        assert normalize_kernel_mode("") == "follow_main"
        assert normalize_kernel_mode("PINNED") == "pinned"
        assert normalize_kernel_mode("follow_main") == "follow_main"

    def test_worker_slot_blank_and_sentinel_both_mean_follow(self) -> None:
        assert normalize_worker_default(None) is None
        assert normalize_worker_default("") is None
        assert normalize_worker_default(FOLLOW_MAIN_SENTINEL) is None
        assert normalize_worker_default("codex") == "codex"


# ============================================================
# 2. 主会话与员工入口：P1 > P2 > P3
# ============================================================


class TestMainRolePriority:
    def test_p1_explicit_beats_everything(self) -> None:
        d = project_role_kernel_decision(
            role=ROLE_MAIN,
            explicit_kernel="opencode",
            main_agent_kernel="claude",
            employee_kernel="agy",
            employee_kernel_mode="pinned",
        )
        assert d.resolved_kernel == "opencode"
        assert d.resolution_source == RESOLUTION_EXPLICIT

    def test_p2_pinned_employee_beats_the_global_default(self) -> None:
        d = project_role_kernel_decision(
            role=ROLE_MAIN,
            main_agent_kernel="claude",
            employee_kernel="agy",
            employee_kernel_mode="pinned",
        )
        assert d.resolved_kernel == "agy"
        assert d.resolution_source == RESOLUTION_EMPLOYEE_PINNED

    def test_p3_global_default_when_the_post_follows_main(self) -> None:
        d = project_role_kernel_decision(
            role=ROLE_MAIN,
            main_agent_kernel="claude",
            employee_kernel="agy",
            employee_kernel_mode="follow_main",
        )
        assert d.resolved_kernel == "claude"
        assert d.resolution_source == RESOLUTION_MAIN_DEFAULT

    def test_legacy_post_without_kernel_mode_follows_the_global_default(self) -> None:
        # 历史员工文件没有 kernel_mode：它当年填的 agent_kernel 不许顶掉全局默认。
        d = project_role_kernel_decision(
            role=ROLE_MAIN,
            main_agent_kernel="codex",
            employee_kernel="agy",
            employee_kernel_mode=None,
        )
        assert d.resolved_kernel == "codex"
        assert d.resolution_source == RESOLUTION_MAIN_DEFAULT

    def test_no_global_default_at_all_falls_to_the_built_in_kernel(self) -> None:
        d = project_role_kernel_decision(role=ROLE_MAIN)
        assert d.resolved_kernel == "coreagent"
        assert d.resolution_source == RESOLUTION_BUILTIN_FALLBACK

    def test_explicit_kernel_is_never_blocked_by_availability(self) -> None:
        # 人点名要跑在某一家上，那是他的选择。这一层只把可用性原样带出去。
        d = project_role_kernel_decision(
            role=ROLE_MAIN,
            explicit_kernel="agy",
            main_agent_kernel="claude",
            availability={"agy": KERNEL_NOT_INSTALLED},
        )
        assert d.resolved_kernel == "agy"
        assert d.blocked is False
        assert d.availability == KERNEL_NOT_INSTALLED


# ============================================================
# 3. Worker 入口：W1 > W2 > W3
# ============================================================


class TestWorkerRolePriority:
    def test_w1_explicit_beats_both_slots(self) -> None:
        d = project_role_kernel_decision(
            role=ROLE_WORKER,
            explicit_kernel="agy",
            main_agent_kernel="claude",
            worker_agent_kernel="codex",
        )
        assert d.resolved_kernel == "agy"
        assert d.resolution_source == RESOLUTION_EXPLICIT

    def test_w2_worker_slot_wins_over_the_main_default(self) -> None:
        d = project_role_kernel_decision(
            role=ROLE_WORKER,
            main_agent_kernel="claude",
            worker_agent_kernel="codex",
        )
        assert d.resolved_kernel == "codex"
        assert d.resolution_source == RESOLUTION_WORKER_DEFAULT

    @pytest.mark.parametrize("blank", [None, "", FOLLOW_MAIN_SENTINEL])
    def test_w3_follows_the_main_default_when_the_slot_is_unset(self, blank) -> None:
        d = project_role_kernel_decision(
            role=ROLE_WORKER,
            main_agent_kernel="claude",
            worker_agent_kernel=blank,
        )
        assert d.resolved_kernel == "claude"
        assert d.resolution_source == RESOLUTION_MAIN_DEFAULT
        assert d.note is not None

    def test_worker_never_reads_an_employee_post(self) -> None:
        # 员工岗位专配只在主会话那一侧有意义：Worker 派活不认员工岗位。
        d = project_role_kernel_decision(
            role=ROLE_WORKER,
            main_agent_kernel="claude",
            employee_kernel="agy",
            employee_kernel_mode="pinned",
        )
        assert d.resolved_kernel == "claude"
        assert d.resolution_source == RESOLUTION_MAIN_DEFAULT


# ============================================================
# 4. 失效默认：拦下，但绝不换核
# ============================================================


class TestUnavailableDefault:
    def test_missing_default_is_blocked_and_not_swapped(self) -> None:
        d = project_role_kernel_decision(
            role=ROLE_MAIN,
            main_agent_kernel="agy",
            availability={"agy": KERNEL_NOT_INSTALLED, "coreagent": KERNEL_READY},
        )
        # 选中的仍是那个不可用的内核 —— 拦下的意思就是「不许换」。
        assert d.resolved_kernel == "agy"
        assert d.blocked is True
        assert d.block_reason == REASON_DEFAULT_NOT_INSTALLED

    def test_default_without_a_connection_is_blocked_with_its_own_reason(self) -> None:
        d = project_role_kernel_decision(
            role=ROLE_MAIN,
            main_agent_kernel="coreagent",
            availability={"coreagent": KERNEL_NO_CONNECTION},
        )
        assert d.blocked is True
        assert d.block_reason == REASON_DEFAULT_NO_CONNECTION

    def test_unjudgeable_availability_is_allowed_through(self) -> None:
        # 判不出时的取舍：拦下来的代价是一台配好的机器用不了，放行的代价只是启动
        # 那一刻报错。两害相权取其轻。
        d = project_role_kernel_decision(role=ROLE_MAIN, main_agent_kernel="claude")
        assert d.availability == KERNEL_UNKNOWN
        assert d.blocked is False

    def test_a_blocked_worker_slot_does_not_silently_fall_back_to_main(self) -> None:
        d = project_role_kernel_decision(
            role=ROLE_WORKER,
            main_agent_kernel="claude",
            worker_agent_kernel="codex",
            availability={"codex": KERNEL_NOT_INSTALLED, "claude": KERNEL_READY},
        )
        assert d.resolved_kernel == "codex"
        assert d.blocked is True

    def test_pinned_employee_kernel_is_blocked_when_it_vanished(self) -> None:
        d = project_role_kernel_decision(
            role=ROLE_MAIN,
            main_agent_kernel="claude",
            employee_kernel="agy",
            employee_kernel_mode="pinned",
            availability={"agy": KERNEL_NOT_INSTALLED, "claude": KERNEL_READY},
        )
        assert d.resolved_kernel == "agy"
        assert d.blocked is True
        assert d.resolution_source == RESOLUTION_EMPLOYEE_PINNED


# ============================================================
# 5. 机器运行配置投影器（+R 机器身份 / ~R 角色绑定）
# ============================================================


class TestMachineRuntimeConfigProjection:
    def test_legacy_agent_core_is_read_as_the_main_default(self) -> None:
        p = project_machine_runtime_config_dict({"agent_core": "codex"})
        assert p.main_default.dependent_type == "MachineKernelDefaultRole"
        assert p.main_default.bearer_id == "kernel:codex"
        assert p.follows_main is True

    def test_worker_slot_unset_creates_no_second_role_node(self) -> None:
        # 「跟随」不是一个会各自漂移的副本，所以不建节点。
        p = project_machine_runtime_config_dict(
            {"main_agent_kernel": "agy", "worker_agent_kernel": FOLLOW_MAIN_SENTINEL}
        )
        assert p.worker_default is None
        assert p.follows_main is True

    def test_worker_slot_set_creates_its_own_role_node(self) -> None:
        p = project_machine_runtime_config_dict(
            {"main_agent_kernel": "agy", "worker_agent_kernel": "claude"}
        )
        assert p.worker_default is not None
        assert p.worker_default.bearer_id == "kernel:claude"
        assert p.follows_main is False

    def test_main_agent_kernel_wins_over_the_legacy_alias(self) -> None:
        p = project_machine_runtime_config_dict(
            {"main_agent_kernel": "opencode", "agent_core": "claude"}
        )
        assert p.main_default.bearer_id == "kernel:opencode"

    def test_unknown_kernel_is_refused_at_projection_time(self) -> None:
        from frago.ontology.projectors import ProjectionValidationError

        with pytest.raises(ProjectionValidationError):
            project_machine_runtime_config_dict({"main_agent_kernel": "not-a-kernel"})
        with pytest.raises(ProjectionValidationError):
            project_machine_runtime_config_dict(
                {"main_agent_kernel": "claude", "worker_agent_kernel": "not-a-kernel"}
            )


# ============================================================
# 6. 受控写入契约（Gate 3）
# ============================================================


class TestSetRoleAgentKernelContract:
    def test_frago_json_registers_the_action(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        schema = json.loads(
            (repo_root / "src" / "frago" / "ontology" / "frago.json").read_text(
                encoding="utf-8"
            )
        )
        action = next(
            (
                a
                for a in schema["kinetic_action_contracts"]
                if a["action_id"] == "set_role_agent_kernel"
            ),
            None,
        )
        assert action is not None
        assert action["signature"]["target_range"] == "MachineKernelDefaultRole"
        for ring in ("parameters", "signature", "contract"):
            assert ring in action
        for clause in ("preconditions", "postconditions", "invariants", "side_effects"):
            assert clause in action["contract"]

    def test_schema_integrity_still_holds(self) -> None:
        assert OntologyIntrospector().validate_schema_integrity() == []

    @pytest.fixture
    def runtime(self) -> RoleKernelDefaultRuntime:
        return RoleKernelDefaultRuntime(
            graph=OntologyGraph(),
            registry=DEFAULT_DOMAIN_REGISTRY,
            contract=build_set_role_agent_kernel_contract(),
        )

    @pytest.fixture
    def owner(self) -> Actor:
        return Actor(uid="human:owner", actor_kind="HumanPrincipal")

    def test_writes_through_the_contract(
        self, runtime: RoleKernelDefaultRuntime, owner: Actor
    ) -> None:
        applied: list[tuple[str, str]] = []
        result = runtime.set_role_kernel(
            owner,
            role_id=ROLE_MAIN,
            agent_kernel_id="claude",
            available_kernels={"claude": KERNEL_READY},
            apply=lambda role, kernel: applied.append((role, kernel)),
        )
        assert result["status"] == "ok"
        assert applied == [(ROLE_MAIN, "claude")]

    def test_worker_may_follow_main(
        self, runtime: RoleKernelDefaultRuntime, owner: Actor
    ) -> None:
        result = runtime.set_role_kernel(
            owner,
            role_id=ROLE_WORKER,
            agent_kernel_id=FOLLOW_MAIN_SENTINEL,
            available_kernels={},
            apply=lambda _role, _kernel: None,
        )
        assert result["agent_kernel_id"] == FOLLOW_MAIN_SENTINEL

    def test_main_may_not_follow_itself(
        self, runtime: RoleKernelDefaultRuntime, owner: Actor
    ) -> None:
        with pytest.raises(PreconditionViolationError):
            runtime.set_role_kernel(
                owner,
                role_id=ROLE_MAIN,
                agent_kernel_id=FOLLOW_MAIN_SENTINEL,
                available_kernels={},
                apply=lambda _role, _kernel: None,
            )

    def test_unknown_role_is_refused(
        self, runtime: RoleKernelDefaultRuntime, owner: Actor
    ) -> None:
        with pytest.raises(PreconditionViolationError):
            runtime.set_role_kernel(
                owner,
                role_id="boss",
                agent_kernel_id="claude",
                available_kernels={"claude": KERNEL_READY},
                apply=lambda _role, _kernel: None,
            )

    def test_unknown_kernel_is_refused(
        self, runtime: RoleKernelDefaultRuntime, owner: Actor
    ) -> None:
        with pytest.raises(PreconditionViolationError):
            runtime.set_role_kernel(
                owner,
                role_id=ROLE_MAIN,
                agent_kernel_id="ghost",
                available_kernels={},
                apply=lambda _role, _kernel: None,
            )

    def test_uninstalled_kernel_is_refused_at_write_time(
        self, runtime: RoleKernelDefaultRuntime, owner: Actor
    ) -> None:
        # 把一个跑不起来的默认写进去，故障会推迟到下一次开会话才暴露，且看不出根因。
        with pytest.raises(PreconditionViolationError):
            runtime.set_role_kernel(
                owner,
                role_id=ROLE_MAIN,
                agent_kernel_id="agy",
                available_kernels={"agy": KERNEL_NOT_INSTALLED},
                apply=lambda _role, _kernel: None,
            )

    def test_kernel_without_a_connection_is_refused_at_write_time(
        self, runtime: RoleKernelDefaultRuntime, owner: Actor
    ) -> None:
        with pytest.raises(PreconditionViolationError):
            runtime.set_role_kernel(
                owner,
                role_id=ROLE_MAIN,
                agent_kernel_id="coreagent",
                available_kernels={"coreagent": KERNEL_NO_CONNECTION},
                apply=lambda _role, _kernel: None,
            )

    def test_unjudgeable_availability_is_allowed_at_write_time(
        self, runtime: RoleKernelDefaultRuntime, owner: Actor
    ) -> None:
        result = runtime.set_role_kernel(
            owner,
            role_id=ROLE_MAIN,
            agent_kernel_id="claude",
            available_kernels={},
            apply=lambda _role, _kernel: None,
        )
        assert result["availability"] == KERNEL_UNKNOWN
