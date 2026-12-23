"""WP-1 Ontology Kernel Performance, Overlay Fix, Harness/FastQuery Contracts, and Gate 1/3 Guardrails.

Covers M1/M2 mandatory acceptance gates:
1. `import frago.ontology` fresh-subprocess cold start < 50 ms P50 (5 independent processes).
2. `OntologyGraph` 600-node transitive closure query < 10 ms (adjacency index + single early-stop BFS).
3. `merge_user_ontology_overlay()` cleanly merges both `dict` and `list` `defined_classes` without crashing or dropping data.
4. `build_probe_harness_lifecycle_contract` and `build_reclaim_harness_contract` enforce Gate 3 guardrails.
5. Fast-query contracts (`search_knowledge_domains`, `pack_knowledge_evidence`, `recall_multilayer_fast_query`) are built from `frago.json` with zero tautological invariants.
6. Gate 1 & Gate 3 architectural guards:
   - `src/frago/ontology/*.py`: 0 reverse imports from business modules (only stdlib & `frago.ontology.*`).
   - `src/frago/session/store.py`: 0 reverse imports from `frago.employee`, `frago.server`, or `frago.cli`.
   - `frago.json`: all 32 contracts carry valid `lifecycle_status` (27 `active`, 5 `planned`), all 27 `active` contracts have builder functions in `ontology/runtime.py`, all repo `current_code_locations` files and `#symbol` references resolve, and `validate_schema_integrity() == []`.
   - Zero hardcoded developer machine paths (`/home/yammi`, `/Users/frago/Repos/frago`) in `ontology/README.md` and `employee/service.py`.
"""

from __future__ import annotations

import ast
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from frago.ontology import (
    VALID_CONTRACT_LIFECYCLE_STATUSES,
    ActionContractError,
    InvariantViolationError,
    OntologyGraph,
    OntologyIntrospector,
    PreconditionViolationError,
    Resource,
    Role,
    build_pack_knowledge_evidence_contract,
    build_probe_harness_lifecycle_contract,
    build_recall_multilayer_fast_query_contract,
    build_reclaim_harness_contract,
    build_search_knowledge_domains_contract,
    clear_ontology_schema_cache,
    evaluate_harness_lifecycle_state,
    get_default_introspector,
    load_ontology_schema,
    merge_user_ontology_overlay,
    ontological_action,
)
from frago.ontology import runtime as ontology_runtime

REPO_ROOT = Path(__file__).resolve().parents[3]


class TestOntologyPerformanceGates:
    """M2 performance gates: cold start < 50 ms P50 and 600-node graph traversal < 10 ms."""

    def test_import_frago_ontology_cold_start_under_50ms_p50(self) -> None:
        samples_ms: list[float] = []
        for _ in range(5):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import time; t0=time.perf_counter(); import frago.ontology; "
                    "print((time.perf_counter()-t0)*1000)",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            samples_ms.append(float(proc.stdout.strip()))
        p50 = statistics.median(samples_ms)
        assert p50 < 50.0, f"import frago.ontology cold start too slow: P50={p50:.2f}ms samples={samples_ms}"

    def test_ontology_graph_600_node_transitive_query_under_10ms(self) -> None:
        g = OntologyGraph()
        nodes = [Resource(uid=f"mod:{i}", resource_kind="RecipeModule") for i in range(600)]
        for i in range(599):
            g.link(nodes[i], "depends_on_module", nodes[i + 1])

        t0 = time.perf_counter()
        reachable = g.query_targets("mod:0", "depends_on_module")
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert len(reachable) == 599
        assert elapsed_ms < 10.0, f"600-node transitive query took {elapsed_ms:.2f} ms (> 10 ms)"

        # Cycle detection still works with single early-stop BFS
        from frago.ontology import AlgebraicAxiomViolationError

        with pytest.raises(AlgebraicAxiomViolationError):
            g.link(nodes[599], "depends_on_module", nodes[0])

    def test_schema_and_introspector_caching(self) -> None:
        clear_ontology_schema_cache()
        s1 = load_ontology_schema()
        s2 = load_ontology_schema()
        assert s1 is s2

        insp1 = get_default_introspector()
        insp2 = get_default_introspector()
        assert insp1 is insp2
        # Creating quality states reuses cached registry without recompiling 97 classes
        qs1 = insp1.create_quality_state(
            "SessionOriginState", bearer_id="session:s1", context_id="ctx:1", value="web"
        )
        qs2 = insp1.create_quality_state(
            "SessionOriginState", bearer_id="session:s2", context_id="ctx:2", value="terminal"
        )
        assert qs1.value == "web"
        assert qs2.value == "terminal"


class TestOverlayDefinedClassesFix:
    """Fix for merge_user_ontology_overlay defined_classes handling (both list and dict)."""

    def test_merge_overlay_with_list_defined_classes_preserves_and_merges(self) -> None:
        base = load_ontology_schema(include_user_overlay=False)
        base_count = len(base["defined_classes"])

        merged = merge_user_ontology_overlay(
            base,
            {
                "defined_classes": [
                    {
                        "class_id": "TrustedOwnerRequest",
                        "equivalent_to": {"intersection_of": ["CallerZoneRole", "custom_override"]},
                        "description": "Overridden owner class",
                    },
                    {
                        "class_id": "CustomAuditedWorkflow",
                        "equivalent_to": {"intersection_of": ["RecipeModule", "audited"]},
                        "description": "Custom defined class from list overlay",
                    },
                ]
            },
            source_label="userdir:list-test.json",
        )
        assert isinstance(merged["defined_classes"], list)
        assert len(merged["defined_classes"]) == base_count + 1
        by_id = {item["class_id"]: item for item in merged["defined_classes"]}
        assert by_id["TrustedOwnerRequest"]["description"] == "Overridden owner class"
        assert by_id["TrustedOwnerRequest"]["source"] == "userdir:list-test.json"
        assert by_id["CustomAuditedWorkflow"]["source"] == "userdir:list-test.json"

    def test_merge_overlay_with_dict_defined_classes_converts_without_type_error(self) -> None:
        base = load_ontology_schema(include_user_overlay=False)
        base_count = len(base["defined_classes"])

        merged = merge_user_ontology_overlay(
            base,
            {
                "defined_classes": {
                    "DictStyleDefinedClass": {
                        "equivalent_to": {"intersection_of": ["AgentKernel", "verified"]},
                        "description": "Legacy dict overlay style",
                    }
                }
            },
            source_label="userdir:dict-test.json",
        )
        assert isinstance(merged["defined_classes"], list)
        assert len(merged["defined_classes"]) == base_count + 1
        by_id = {item["class_id"]: item for item in merged["defined_classes"]}
        assert "DictStyleDefinedClass" in by_id
        assert by_id["DictStyleDefinedClass"]["source"] == "userdir:dict-test.json"


class TestHarnessLifecycleAndFastQueryContracts:
    """Gate 3 unit tests for newly built Harness lifecycle contracts & unified fast-query contracts."""

    def test_probe_harness_lifecycle_contract_and_state_classifier(self) -> None:
        assert evaluate_harness_lifecycle_state(is_alive=False, is_protected=False, idle_age=0.0, threshold=600.0) == "terminated"
        assert evaluate_harness_lifecycle_state(is_alive=True, is_protected=True, idle_age=999.0, threshold=600.0) == "protected"
        assert evaluate_harness_lifecycle_state(is_alive=True, is_protected=False, idle_age=None, threshold=600.0) == "active"
        assert evaluate_harness_lifecycle_state(is_alive=True, is_protected=False, idle_age=120.0, threshold=600.0) == "cooling"
        assert evaluate_harness_lifecycle_state(is_alive=True, is_protected=False, idle_age=600.0, threshold=600.0) == "evictable"

        contract = build_probe_harness_lifecycle_contract()
        assert contract.norm_id == "probe_harness_lifecycle"

        @ontological_action(contract)
        def _probe(
            initiator: Role,  # noqa: ARG001
            target: Resource,  # noqa: ARG001
            *,
            harness_id: str,
            session_id: str,
            now_ts: float,  # noqa: ARG001
            forced_state: str = "cooling",
        ) -> dict[str, Any]:
            return {"harness_id": harness_id, "session_id": session_id, "state": forced_state}

        pa = Role(bearer_id="kernel:coreagent", context_id="sys", dependent_type="PrimarySchedulerRole")
        harness = Resource(uid="harness:tmux:h1", resource_kind="AgentHarness")
        res = _probe(pa, harness, harness_id="frago-agent-1", session_id="s1", now_ts=1798000000.0)
        assert res["state"] == "cooling"

        with pytest.raises(PreconditionViolationError):
            _probe(pa, harness, harness_id="", session_id="s1", now_ts=1798000000.0)
        with pytest.raises(ActionContractError):
            _probe(pa, harness, harness_id="frago-agent-1", session_id="s1", now_ts=1798000000.0, forced_state="invalid_state")

    def test_reclaim_harness_contract_blocks_protected_and_borrowed_kill(self) -> None:
        contract = build_reclaim_harness_contract()
        assert contract.norm_id == "reclaim_harness"

        @ontological_action(contract)
        def _reclaim(
            initiator: Role,  # noqa: ARG001
            target: Resource,  # noqa: ARG001
            *,
            harness_id: str,
            session_id: str,
            strategy: str,
            is_protected: bool = False,  # noqa: ARG001
            is_borrowed: bool = False,  # noqa: ARG001
            kill_server: bool = False,  # noqa: ARG001
        ) -> dict[str, Any]:
            return {"harness": harness_id, "session_id": session_id, "ok": True, "via": strategy}

        pa = Role(bearer_id="kernel:coreagent", context_id="sys", dependent_type="PrimarySchedulerRole")
        harness = Resource(uid="harness:tmux:h2", resource_kind="AgentHarness")

        ok = _reclaim(pa, harness, harness_id="frago-agent-2", session_id="s2", strategy="pool_evict")
        assert ok["ok"] is True

        # Protected harness MUST be refused
        with pytest.raises(PreconditionViolationError):
            _reclaim(pa, harness, harness_id="frago-agent-2", session_id="s2", strategy="named_kill", is_protected=True)

        # Borrowed harness MUST NOT use named_kill
        with pytest.raises(InvariantViolationError):
            _reclaim(pa, harness, harness_id="frago-agent-2", session_id="s2", strategy="named_kill", is_borrowed=True)

        # Borrowed harness with borrowed_quit is allowed
        ok_borrowed = _reclaim(
            pa, harness, harness_id="frago-agent-2", session_id="s2", strategy="borrowed_quit", is_borrowed=True
        )
        assert ok_borrowed["ok"] is True

        # kill-server is globally forbidden
        with pytest.raises(InvariantViolationError):
            _reclaim(pa, harness, harness_id="frago-agent-2", session_id="s2", strategy="named_kill", kill_server=True)

    def test_fast_query_contracts_come_from_frago_json_with_no_tautologies(self) -> None:
        c_search = build_search_knowledge_domains_contract()
        c_pack = build_pack_knowledge_evidence_contract()
        c_recall = build_recall_multilayer_fast_query_contract()

        assert c_search.norm_id == "search_knowledge_domains"
        assert c_pack.norm_id == "pack_knowledge_evidence"
        assert c_recall.norm_id == "recall_multilayer_fast_query"
        assert c_search.invariants == ()
        assert c_recall.invariants == ()
        # pack_knowledge_evidence keeps its real non-tautological truncation disclosure invariant
        assert len(c_pack.invariants) == 1
        assert not c_pack.invariants[0].predicate({"result": {"excluded_docs": 2, "truncated_notice": ""}})
        assert c_pack.invariants[0].predicate({"result": {"excluded_docs": 2, "truncated_notice": "truncated"}})


class TestGate1AndGate3ArchitecturalGuardrails:
    """Static and runtime architectural guardrails for Gate 1, Gate 3, isolation, and path hygiene."""

    def test_ontology_package_zero_reverse_imports(self) -> None:
        ont_dir = REPO_ROOT / "src" / "frago" / "ontology"
        violations: list[str] = []
        for py_file in sorted(ont_dir.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("frago.") and not alias.name.startswith("frago.ontology"):
                            violations.append(f"{py_file.name}:{node.lineno} import {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    mod = node.module or ""
                    if mod.startswith("frago.") and not mod.startswith("frago.ontology"):
                        violations.append(f"{py_file.name}:{node.lineno} from {mod}")
        assert violations == []

    def test_session_store_zero_reverse_imports_to_employee_server_cli(self) -> None:
        store_file = REPO_ROOT / "src" / "frago" / "session" / "store.py"
        tree = ast.parse(store_file.read_text(encoding="utf-8"), filename=str(store_file))
        violations: list[str] = []
        forbidden_prefixes = ("frago.employee", "frago.server", "frago.cli")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(forbidden_prefixes):
                        violations.append(f"store.py:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                mod = node.module or ""
                if mod.startswith(forbidden_prefixes):
                    violations.append(f"store.py:{node.lineno} from {mod}")
        assert violations == []

    def test_frago_json_contracts_lifecycle_status_builders_and_code_locations(self) -> None:
        insp = get_default_introspector()
        assert insp.validate_schema_integrity() == []

        contracts = insp.schema["kinetic_action_contracts"]
        assert len(contracts) == 32
        active_ids: set[str] = set()
        planned_ids: set[str] = set()
        for c in contracts:
            status = c.get("lifecycle_status")
            assert status in VALID_CONTRACT_LIFECYCLE_STATUSES, f"Invalid status on {c['action_id']}"
            if status == "active":
                active_ids.add(c["action_id"])
            else:
                planned_ids.add(c["action_id"])

        assert planned_ids == {
            "execute_recipe_mode",
            "drive_agent_turn",
            "execute_state_mutating_operation",
            "reply_to_inbound_channel",
            "control_desktop_stage",
        }
        assert len(active_ids) == 27

        # Every active contract MUST have a builder function in frago.ontology.runtime
        missing_builders = []
        for aid in sorted(active_ids):
            builder_name = f"build_{aid}_contract"
            if not callable(getattr(ontology_runtime, builder_name, None)):
                missing_builders.append(f"{aid} (expected runtime.{builder_name})")
        assert missing_builders == [], f"Active contracts missing runtime builders: {missing_builders}"

        # Invalid lifecycle_status must be rejected by validate_schema_integrity()
        bad_schema = json.loads((REPO_ROOT / "src" / "frago" / "ontology" / "frago.json").read_text(encoding="utf-8"))
        bad_schema["kinetic_action_contracts"][0]["lifecycle_status"] = "deprecated_invalid"
        bad_errs = OntologyIntrospector(bad_schema).validate_schema_integrity()
        assert any("lifecycle_status" in e for e in bad_errs)

        # Every repo-relative current_code_locations file & #symbol MUST resolve
        missing_locs: list[str] = []
        for clist in insp.schema["domain_classes"].values():
            for cls_def in clist:
                cid = cls_def["class_id"]
                for loc in cls_def.get("current_code_locations", []):
                    if loc.startswith(("~", "/")):
                        continue
                    path_part, _, sym = loc.partition("#")
                    target = REPO_ROOT / path_part
                    if not target.exists():
                        missing_locs.append(f"{cid}: missing file {loc}")
                        continue
                    if sym and target.suffix == ".py":
                        tree = ast.parse(target.read_text(encoding="utf-8"))
                        names: set[str] = set()
                        for n in ast.walk(tree):
                            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                                names.add(n.name)
                            elif isinstance(n, ast.Assign):
                                for t in n.targets:
                                    if isinstance(t, ast.Name):
                                        names.add(t.id)
                            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                                names.add(n.target.id)
                        base_sym = sym.split(".")[0]
                        if base_sym not in names:
                            missing_locs.append(f"{cid}: missing symbol {loc}")
        assert missing_locs == []

    def test_no_hardcoded_developer_paths_in_ontology_readme_and_employee_service(self) -> None:
        readme_text = (REPO_ROOT / "src" / "frago" / "ontology" / "README.md").read_text(encoding="utf-8")
        emp_text = (REPO_ROOT / "src" / "frago" / "employee" / "service.py").read_text(encoding="utf-8")
        assert "/home/yammi" not in readme_text
        assert "/Users/frago/Repos/frago" not in emp_text
        # Iron rule preserved
        assert "uv run frago server restart" in emp_text
        assert "uv tool install" in emp_text
