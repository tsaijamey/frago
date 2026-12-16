"""Phase 1 Gate 1 本体公理自省测试（PM-RELEASE-20261216-SESSION-LEDGER-2）。"""

from __future__ import annotations

from typing import Any

import pytest

from frago.ontology import (
    RECONCILE_MAX_BATCH_SESSIONS,
    ActionContractError,
    OntologyIntrospector,
    build_reconcile_session_projections_contract,
    load_ontology_schema,
    ontological_action,
)


def test_backend_ontology_session_audit_fields_and_zero_browser_coupling() -> None:
    schema = load_ontology_schema()
    processes = schema["domain_classes"]["Occurrent.Process"]
    session_cls = next(c for c in processes if c["class_id"] == "AgentSessionProcess")
    assert "queue_rev" in session_cls["audit_fields"]
    assert "inbox_rev" in session_cls["audit_fields"]

    # 后端本体严格不含纯客户端同步态 SessionProjectionSyncState
    quality_states = schema["domain_classes"]["Continuant.DependentContinuant.QualityState"]
    assert all(c["class_id"] != "SessionProjectionSyncState" for c in quality_states)

    # reconcile_session_projections 已声明且为严格只读契约
    contracts = {c["action_id"]: c for c in schema["kinetic_action_contracts"]}
    assert "reconcile_session_projections" in contracts
    rec = contracts["reconcile_session_projections"]
    assert rec["contract"]["side_effects"] == {"mutates": [], "emits": []}


def test_reconcile_session_projections_contract_preconditions_and_isolation() -> None:
    insp = OntologyIntrospector()
    contract = build_reconcile_session_projections_contract(insp)

    payload_box: dict[str, Any] = {}

    @ontological_action(contract)
    def _run_reconcile(
        *,
        client_boot_id: str | None,
        watermarks: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return payload_box["out"]

    # 1. 空列表拒绝
    payload_box["out"] = {"server_boot_id": "boot-1", "server_time_ms": 1, "results": {}}
    with pytest.raises(ActionContractError):
        _run_reconcile(client_boot_id="boot-1", watermarks=[])

    # 2. 超 30 条拒绝
    too_many = [
        {"session_id": f"s-{i}", "queue_rev": 0}
        for i in range(RECONCILE_MAX_BATCH_SESSIONS + 1)
    ]
    with pytest.raises(ActionContractError):
        _run_reconcile(client_boot_id="boot-1", watermarks=too_many)

    # 3. 重复 session_id 或负数水标拒绝
    with pytest.raises(ActionContractError):
        _run_reconcile(
            client_boot_id="boot-1",
            watermarks=[{"session_id": "s-1"}, {"session_id": "s-1"}],
        )
    with pytest.raises(ActionContractError):
        _run_reconcile(
            client_boot_id="boot-1",
            watermarks=[{"session_id": "s-1", "queue_rev": -1}],
        )

    # 4. 正常执行通过
    payload_box["out"] = {
        "server_boot_id": "boot-1",
        "server_time_ms": 1700000000000,
        "results": {"s-1": {"unchanged": True}},
    }
    out = _run_reconcile(
        client_boot_id="boot-1",
        watermarks=[{"session_id": "s-1", "record_max_seq": 5, "queue_rev": 2, "inbox_rev": 0}],
    )
    assert out["results"]["s-1"]["unchanged"] is True

    # 5. 后置门禁：若 queue 切片意外混入异步回调报文必须拦截报错
    payload_box["out"] = {
        "server_boot_id": "boot-1",
        "server_time_ms": 1700000000000,
        "results": {
            "s-1": {
                "queue": {
                    "items": [
                        {"id": "q-1", "text": "<frago-async-callback>leak</frago-async-callback>"}
                    ]
                }
            }
        },
    }
    with pytest.raises(ActionContractError):
        _run_reconcile(
            client_boot_id="boot-1",
            watermarks=[{"session_id": "s-1", "queue_rev": 0}],
        )
