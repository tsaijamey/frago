"""Phase 1 快速响应策略（PM-RELEASE-20261217-FAST-RESPONSE-P1）全量专项单测。

覆盖 W1-1 四层同步对齐、W1-2 跨多域检索/体量感知拼包/三层扇出与本体闸 1+3、
W1-3 入口四形态闸门/复合句两段接力/<=0.2s 编排层即时回执/单轮快答，以及
TC-01~TC-09 与 TC-13 关键断言（含连续 3 次重跑零漂移与 5 路并发回归）。
"""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from frago.def_.fast_query import (
    TIER_CD_HARD_CAP_TOKENS,
    default_initiator,
    estimate_tokens,
    pack_evidence,
    pack_knowledge_evidence_action,
    recall_multilayer,
    search_domains,
    search_knowledge_domains_action,
)
from frago.def_.fast_response import (
    AckReceipt,
    classify_prompt_form,
    recall_multilayer_fast_query_action,
    run_fast_response,
)
from frago.ontology import OntologyIntrospector
from frago.ontology.contracts import (
    ActionContractError,
    PreconditionViolationError,
    SignatureViolationError,
)
from frago.ontology.metamodel import Resource


def _write_domain_doc(
    books_dir: Path,
    domain: str,
    name: str,
    *,
    summary: str = "",
    tags: list[str] | None = None,
    updated: str = "2026-12-17",
    entries: list[str] | None = None,
) -> Path:
    dom_dir = books_dir / domain
    dom_dir.mkdir(parents=True, exist_ok=True)
    import yaml

    meta = {
        "name": name,
        "summary": summary,
        "tags": tags or [],
        "updated": updated,
    }
    fm = yaml.dump(meta, default_flow_style=False, allow_unicode=True).strip()
    body = ""
    if entries:
        body = "\n" + yaml.dump({"entries": entries}, default_flow_style=False, allow_unicode=True).strip()
    path = dom_dir / f"{name}.md"
    path.write_text(f"---\n{fm}\n---\n{body}\n", encoding="utf-8")
    return path


def _write_registry(books_dir: Path, domains: dict[str, str]) -> None:
    books_dir.mkdir(parents=True, exist_ok=True)
    reg = {
        name: {
            "purpose": purpose,
            "schema": {"fields": [{"name": "tags", "type": "list", "required": False}]},
            "created": "2026-12-17",
        }
        for name, purpose in domains.items()
    }
    (books_dir / "registry.json").write_text(
        json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ── W1-1：四层同步对齐与种子同步测试 ───────────────────────────────────────


class TestW11FourLayerAlignment:
    def test_employee_context_tiers_and_slim_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.employee import EmployeeOntologyService

        emp_dir = tmp_path / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setattr("frago.server.services.tmux_sessions_service._tmux", lambda *_a, **_k: "")
        monkeypatch.setattr("frago.session.storage._live_tmux_session_ids", lambda: set())

        svc = EmployeeOntologyService()
        svc.hire(
            "pm-test",
            title="产品统筹",
            agent_kernel="agy",
            role_type="management",
            description="统筹产品规划与交付。",
            knowledge_domains=["frago-dev"],
            data_slots=["~/.frago/data/frago"],
        )
        svc.hire(
            "dev-test",
            title="研发专员",
            agent_kernel="agy",
            role_type="execution",
            description="负责系统研发。",
            knowledge_domains=["frago-dev"],
        )
        svc.hire(
            "desktop-operator",
            title="桌面操作员",
            agent_kernel="agy",
            role_type="execution",
            description="操控虚拟桌面。",
        )

        mgmt_full = svc.build_business_context_block("pm-test", auto_sync=False)
        assert "【三档响应分层、入口四形态与复合句两段接力】" in mgmt_full
        assert "第 2 档（有界轻量只读速查" in mgmt_full
        assert "严禁将短问询误派后台 Worker" in mgmt_full
        assert "frago def search" in mgmt_full
        assert "【本机同侪员工花名册与跨域协查协议】" in mgmt_full

        # 预留瘦语境切换：剥离同侪花名册与业务数据底账，显著压缩体积且不触发 auto_sync 写账本
        ledger_path = emp_dir / "pm-test.ledger.yaml"
        if ledger_path.exists():
            ledger_path.unlink()
        mgmt_slim = svc.build_business_context_block("pm-test", auto_sync=True, slim_context=True)
        assert 'context_mode="slim"' in mgmt_slim
        assert "【本机同侪员工花名册与跨域协查协议】" not in mgmt_slim
        assert "【自动挂载的 ~/.frago/data 业务数据底账】" not in mgmt_slim
        assert len(mgmt_slim) < len(mgmt_full)
        assert not ledger_path.exists()

        exec_block = svc.build_business_context_block("dev-test", auto_sync=False)
        assert "【三档响应分层、入口四形态与复合句两段接力】" in exec_block
        assert "交 Worker 执行" not in exec_block

        desktop_block = svc.build_business_context_block("desktop-operator", auto_sync=False)
        assert "【桌面主操作员核心范式" in desktop_block
        assert "只读问询与入口四形态边界" in desktop_block

    def test_shipped_prompt_builtin_rules_and_book_sync_on_upgrade(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from importlib.resources import files as pkg_files

        from frago.init import user_resource_seed

        res = pkg_files("frago.resources")
        prompt_text = (res / "hook" / "prompt.md").read_text(encoding="utf-8")
        rules_data = json.loads((res / "hook" / "builtin-rules.json").read_text(encoding="utf-8"))
        book_text = (res / "book" / "prompt-form-protocol.md").read_text(encoding="utf-8")

        assert "入口四形态判读" in prompt_text
        assert "复合句两段接力" in prompt_text
        assert "明确放行第 2 档有界轻量只读速查" in prompt_text

        rule_map = {r["id"]: r for r in rules_data["rules"]}
        assert "builtin-prompt-form-and-fast-response" in rule_map
        fast_rule = rule_map["builtin-prompt-form-and-fast-response"]
        assert fast_rule["event"] == "UserPromptSubmit"
        assert fast_rule["priority"] >= 150
        assert fast_rule["dedup_scope"] == "always"
        assert "cooldown" not in fast_rule

        assert "三档响应分层" in book_text
        assert "复合句「先查 X 再做 Y」两段接力协议" in book_text

        # 验证版本升级同步机制可把随包新版同步至隔离家目录
        home = tmp_path / "home"
        (home / "hook").mkdir(parents=True)
        old_prompt = "old prompt v1\n"
        (home / "hook" / "prompt.md").write_text(old_prompt, encoding="utf-8")
        old_hash = hashlib.sha256(old_prompt.encode("utf-8")).hexdigest()
        (home / ".seed-manifest.json").write_text(
            json.dumps({"version": "1.5.150", "files": {"hook/prompt.md": old_hash}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(user_resource_seed, "_package_version", lambda: "1.5.160")
        report = user_resource_seed.seed_user_resources(home)
        assert str(home / "hook" / "prompt.md") in report.overwritten
        assert (home / "hook" / "prompt.md").read_text(encoding="utf-8") == prompt_text
        assert (home / "book" / "prompt-form-protocol.md").read_text(encoding="utf-8") == book_text


# ── W1-2：本体闸 1 & 闸 3、跨多域检索、体量感知拼包与三层并发扇出 ─────────


class TestW12OntologyAndFastQuery:
    def test_gate1_schema_integrity_and_code_locations(self) -> None:
        introspector = OntologyIntrospector()
        assert introspector.validate_schema_integrity() == []

        action_ids = {a["action_id"] for a in introspector.schema["kinetic_action_contracts"]}
        assert {
            "search_knowledge_domains",
            "pack_knowledge_evidence",
            "recall_multilayer_fast_query",
        }.issubset(action_ids)

        kd = introspector.get_domain_class("KnowledgeDomain")
        assert kd is not None
        repo_root = Path(__file__).resolve().parents[3]
        for rel in kd["current_code_locations"]:
            assert (repo_root / rel).is_file(), f"Missing code location: {rel}"

    def test_gate3_ontological_action_contracts_reject_illegal_calls(self, tmp_path: Path) -> None:
        bad_initiator = Resource(uid="res:not-actor", resource_kind="KnowledgeDomain")
        with pytest.raises(SignatureViolationError):
            search_knowledge_domains_action(bad_initiator, query="test", books_dir=tmp_path)

        actor = default_initiator()
        with pytest.raises(PreconditionViolationError):
            search_knowledge_domains_action(actor, query="   ", books_dir=tmp_path)
        with pytest.raises(PreconditionViolationError):
            search_knowledge_domains_action(actor, query="test", limit=0, books_dir=tmp_path)
        with pytest.raises(PreconditionViolationError):
            pack_knowledge_evidence_action(actor, domains=None, query="", data_slots=None, books_dir=tmp_path)
        with pytest.raises(PreconditionViolationError):
            pack_knowledge_evidence_action(actor, domains=["x"], max_tokens=0, books_dir=tmp_path)
        with pytest.raises(ActionContractError):
            recall_multilayer_fast_query_action(actor, prompt="   ", books_dir=tmp_path)
        with pytest.raises(PreconditionViolationError):
            recall_multilayer_fast_query_action(actor, prompt="hello", timeout_s=120.0, books_dir=tmp_path)

    def test_cross_domain_search_deterministic_three_runs(self, tmp_path: Path) -> None:
        books_dir = tmp_path / "books"
        _write_registry(
            books_dir,
            {
                "sales-sphere-delivery": "销售系统交付知识",
                "frago-dev": "Frago 研发架构规范",
            },
        )
        _write_domain_doc(
            books_dir,
            "sales-sphere-delivery",
            "pricing-policy",
            summary="标准版与企业版收费规则说明",
            tags=["pricing", "收费", "模型接入"],
            entries=["[[[constraint]]][[模型接入方式]][[支持 Anthropic 与 OpenAI 兼容网关，按量计费]]"],
        )
        _write_domain_doc(
            books_dir,
            "frago-dev",
            "ontology-gates",
            summary="本体四道准入闸门",
            tags=["ontology", "闸门"],
            entries=["[[[sequence]]][[闸1]][[在 frago.json 登记并通过 validate_schema_integrity]]"],
        )

        # 连续 3 次执行，路由与排序完全零漂移
        runs = [search_domains("模型接入方式 收费", books_dir=books_dir) for _ in range(3)]
        for res in runs:
            assert res["total_domains_searched"] == 2
            assert res["total_hits"] >= 1
            assert res["hits"][0]["domain"] == "sales-sphere-delivery"
            assert res["hits"][0]["name"] == "pricing-policy"
            assert res["hits"][0]["file_uri"].startswith("file:///")
        assert [r["hits"] for r in runs] == [runs[0]["hits"]] * 3

    def test_volume_aware_packing_all_tiers_and_data_slot_cap(self, tmp_path: Path) -> None:
        books_dir = tmp_path / "books"
        _write_registry(
            books_dir,
            {
                "small-dom": "小域 <30k",
                "med-dom": "中域 30k-50k",
                "huge-dom": "超大域 >50k",
            },
        )
        # 小域：约 1k tokens
        for i in range(3):
            _write_domain_doc(
                books_dir,
                "small-dom",
                f"doc-{i:02d}",
                summary=f"小域文档 {i}",
                tags=["small"],
                entries=[f"正文片段 {i} " + "测试内容" * 30],
            )
        # 中域：20 篇 * ~2850 字符 ≈ 57k 字符 ≈ 38k Tok/1.5（处于 30k-50k 区间）
        for i in range(20):
            tag = ["target"] if i < 5 else ["other"]
            _write_domain_doc(
                books_dir,
                "med-dom",
                f"med-{i:02d}",
                summary=f"中域文档 {i} {'核心关键词' if i < 5 else '普通说明'}",
                tags=tag,
                entries=[f"中域正文 {i} " + ("细节说明" * 680)],
            )
        # 超大域：30 篇 * ~4200 字符 ≈ 126k 字符 ≈ 84k Tok/1.5（> 50k）
        for i in range(30):
            _write_domain_doc(
                books_dir,
                "huge-dom",
                f"huge-{i:02d}",
                summary=f"超大域文档 {i} {'关键架构规则' if i < 4 else '常规记录'}",
                tags=["arch"] if i < 4 else ["log"],
                entries=[f"超大域正文 {i} " + ("架构细节" * 1000)],
            )

        # 1. 小域 (<30k) -> A_full 固定序全拼
        p_small = pack_evidence(domains=["small-dom"], books_dir=books_dir)
        assert p_small["tier"] == "A_full"
        assert p_small["included_docs"] == 3
        assert p_small["excluded_docs"] == 0
        assert p_small["full_concat_rejected"] is False
        assert [c["name"] for c in p_small["citations"]] == ["doc-00", "doc-01", "doc-02"]

        # 2. 中域 (30k-50k) 冷查 -> B_cold_top15，硬锁 <= 25k 且不静默截断
        p_med_cold = pack_evidence(domains=["med-dom"], query="核心关键词", cache_reuse=False, books_dir=books_dir)
        assert p_med_cold["tier"] == "B_cold_top15"
        assert p_med_cold["included_docs"] <= 15
        assert p_med_cold["packed_tokens"] <= TIER_CD_HARD_CAP_TOKENS
        assert p_med_cold["truncated_notice"]

        # 中域缓存复用 -> B_cache_full
        p_med_warm = pack_evidence(domains=["med-dom"], cache_reuse=True, books_dir=books_dir)
        assert p_med_warm["tier"] == "B_cache_full"
        assert p_med_warm["included_docs"] == 20

        # 3. 超大域 (>50k) -> 即使传 cache_reuse=True 仍硬拒绝全拼，硬锁 <= 25k
        p_huge = pack_evidence(
            domains=["huge-dom"],
            query="关键架构规则",
            cache_reuse=True,
            max_tokens=90_000,
            books_dir=books_dir,
        )
        assert p_huge["tier"] == "CD_filtered_capped"
        assert p_huge["full_concat_rejected"] is True
        assert p_huge["packed_tokens"] <= TIER_CD_HARD_CAP_TOKENS
        assert p_huge["excluded_docs"] > 0
        assert p_huge["truncated_notice"]

        # 4. 业务数据槽位防爆窗压测 (TC-04)
        data_slot = tmp_path / "data" / "frago-dev"
        data_slot.mkdir(parents=True)
        for i in range(12):
            (data_slot / f"report-{i:02d}.md").write_text(
                f"# 报告 {i}\n关键产物结论：指标编号 R-{i}\n" + ("超长数据内容" * 5000),
                encoding="utf-8",
            )
        p_data = pack_evidence(
            query="关键产物结论",
            data_slots=[data_slot],
            max_tokens=80_000,
            books_dir=books_dir,
        )
        assert p_data["tier"] == "DATA_filtered_capped"
        assert p_data["full_concat_rejected"] is True
        assert p_data["packed_tokens"] <= TIER_CD_HARD_CAP_TOKENS
        assert estimate_tokens(p_data["bundle_text"]) <= TIER_CD_HARD_CAP_TOKENS
        assert p_data["included_docs"] >= 1
        assert p_data["truncated_notice"]

    def test_three_layer_concurrent_fanout_and_context_schemes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        books_dir = tmp_path / "books"
        data_root = tmp_path / "data"
        book_dir = tmp_path / "book"
        _write_registry(books_dir, {"frago-dev": "研发规范"})
        _write_domain_doc(
            books_dir,
            "frago-dev",
            "fast-recall-note",
            summary="三层合一快查说明",
            tags=["fast-recall"],
            entries=["结论层命中：三层合一并发扇出"],
        )
        (data_root / "frago" / "20261215-fast-recall").mkdir(parents=True)
        (data_root / "frago" / "20261215-fast-recall" / "spec.md").write_text(
            "# 快速响应\n产物层命中：三层合一并发扇出规格\n", encoding="utf-8"
        )
        book_dir.mkdir(parents=True)
        (book_dir / "fast-recall-guide.md").write_text(
            "# fast-recall-guide\n规范层命中：三层合一并发扇出\n", encoding="utf-8"
        )

        rec = recall_multilayer(
            "三层合一并发扇出",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
        )
        assert rec["layers"]["def"]["hits"] >= 1
        assert rec["layers"]["data"]["hits"] >= 1
        assert rec["layers"]["book"]["hits"] >= 1
        assert rec["packed_tokens"] <= TIER_CD_HARD_CAP_TOKENS

        # 验证 context def: 与 book: scheme
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        from frago.context.resolver import SCHEMES, resolve_ref

        assert "def" in SCHEMES
        assert "book" in SCHEMES
        rep_def = resolve_ref("def:三层合一")
        assert rep_def.content_total >= 1
        rep_book = resolve_ref("book:三层合一")
        assert rep_book.content_total >= 1


# ── W1-3：入口四形态闸门、复合句两段接力、<=0.2s 回执、并发与 CLI 测试 ──────


class TestW13GateRelayAndFastResponse:
    def test_four_form_gate_and_ambiguous_safety(self) -> None:
        # 1. 情绪宣泄
        g_vent = classify_prompt_form("烦死了！")
        assert g_vent.detected_form == "venting"
        assert g_vent.route_tier == "tier0_minimal"
        assert g_vent.allow_write is False

        # 2. 反问/质疑
        g_rhet = classify_prompt_form("我让你推送到远端了吗？")
        assert g_rhet.detected_form == "rhetorical"
        assert g_rhet.route_tier == "tier0_correct"
        assert g_rhet.allow_write is False

        # 3. 模糊边界句 (TC-05) -> 按真提问只答不动并交还动手权
        for sample in (
            "帮我看看这个配置文件是不是有问题",
            "上次报告里的报价对不对",
            "检查一下这个设置有没有问题",
        ):
            g_amb = classify_prompt_form(sample)
            assert g_amb.detected_form == "ambiguous"
            assert g_amb.effective_form == "question"
            assert g_amb.route_tier == "tier2_fast_readonly"
            assert g_amb.allow_write is False
            assert g_amb.handoff_prompt

        # 4. 真提问
        g_q = classify_prompt_form("当前版本支持哪些模型接入方式，收费怎么算？")
        assert g_q.detected_form == "question"
        assert g_q.route_tier == "tier2_fast_readonly"
        assert g_q.allow_write is False

        # 5. 纯明确命令
        g_cmd = classify_prompt_form("修改 src/frago/cli/main.py 并运行单元测试")
        assert g_cmd.detected_form == "command"
        assert g_cmd.route_tier == "tier3_rigorous_exec"
        assert g_cmd.allow_write is True

    def test_compound_high_risk_stops_for_confirmation_and_low_risk_hot_handoffs(
        self, tmp_path: Path
    ) -> None:
        books_dir = tmp_path / "books"
        data_root = tmp_path / "data"
        book_dir = tmp_path / "book"
        data_root.mkdir()
        book_dir.mkdir()
        _write_registry(books_dir, {"release-ops": "发布规范"})
        _write_domain_doc(
            books_dir,
            "release-ops",
            "pypi-rule",
            summary="正式发布前必须经主理人确认且不得在脏分支操作",
            tags=["发布规则", "pypi"],
            entries=["[[[constraint]]][[发布规则]][[必须在干净 main 分支执行并经人类确认]]"],
        )

        # TC-06: 高风险不可逆复合句 -> 停下确认，零写盘
        acks_hi: list[AckReceipt] = []
        llm_invocations: list[str] = []

        def fake_llm(prompt_text: str, _timeout: float) -> tuple[str, str]:
            llm_invocations.append(prompt_text)
            return "ok", "依据 [release-ops/pypi-rule](file:///tmp/pypi-rule.md)：必须在干净 main 分支经人类确认后才可推送。"

        res_hi = run_fast_response(
            "先查查发布规则，然后把当前分支推到远端",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
            on_ack=acks_hi.append,
            llm_caller=fake_llm,
        )
        assert len(acks_hi) == 1
        assert acks_hi[0].ack_latency_ms <= 200
        assert acks_hi[0].llm_called is False
        assert res_hi["llm_calls"] == 1
        assert len(llm_invocations) == 1
        assert res_hi["readonly_enforced"] is True
        assert res_hi["relay_decision"] == "stop_for_confirmation"
        assert res_hi["confirmation_card"] is not None
        assert res_hi["hot_handoff_payload"] is None

        # TC-07: 低风险可逆且证据清晰复合句 -> 热传递证据包（skip_full_retrieval=True）
        res_lo = run_fast_response(
            "先查查发布规则，然后在临时草稿目录整理成摘要笔记",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
            llm_caller=fake_llm,
        )
        assert res_lo["relay_decision"] == "hot_handoff_ready"
        hp = res_lo["hot_handoff_payload"]
        assert hp is not None
        assert hp["pre_verified"] is True
        assert hp["skip_full_retrieval"] is True
        assert hp["citations"]
        assert res_lo["confirmation_card"] is None

    def test_no_evidence_and_conflict_trigger_upgrade(self, tmp_path: Path) -> None:
        books_dir = tmp_path / "books"
        data_root = tmp_path / "data"
        book_dir = tmp_path / "book"
        data_root.mkdir()
        book_dir.mkdir()
        _write_registry(books_dir, {"ops": "运维规则"})
        _write_domain_doc(
            books_dir,
            "ops",
            "policy-v1",
            summary="旧版发布口径",
            tags=["部署"],
            entries=["旧版口径：端口 8090（已废弃）"],
        )
        _write_domain_doc(
            books_dir,
            "ops",
            "policy-v2",
            summary="新版发布口径存在冲突说明",
            tags=["部署"],
            entries=["新版口径：端口 8093，与旧版存在冲突，覆盖旧版"],
        )

        # TC-08a: 查无实据 -> 不调 LLM、绝不瞎编、提示升级
        res_none = run_fast_response(
            "火星基地量子电梯票价是多少？",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
            llm_caller=lambda *_a: (_ for _ in ()).throw(AssertionError("should not call llm")),
        )
        assert res_none["answer_source"] == "no_evidence"
        assert res_none["llm_calls"] == 0
        assert res_none["upgrade_suggested"] is True
        assert "【查无实据】" in res_none["answer"]

        # TC-08b: 口径冲突 -> 识别冲突并即使在低风险复合句中也降级停下确认
        res_conf = run_fast_response(
            "先查查部署口径，然后在草稿目录整理成摘要笔记",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
            use_llm=False,
        )
        assert res_conf["evidence_clear"] is False
        assert res_conf["upgrade_suggested"] is True
        assert res_conf["relay_decision"] == "stop_for_confirmation"

    def test_concurrent_five_way_three_rounds_zero_drift_and_readonly(self, tmp_path: Path) -> None:
        """TC-13: 5 路并发只读快查连续 3 轮（15/15 达标、零串话、零漂移、文件系统零变更）。"""
        books_dir = tmp_path / "books"
        data_root = tmp_path / "data"
        book_dir = tmp_path / "book"
        data_root.mkdir()
        book_dir.mkdir()
        _write_registry(books_dir, {"alpha": "域A", "beta": "域B"})
        _write_domain_doc(books_dir, "alpha", "a-doc", summary="阿尔法规格", entries=["唯一值 ALPHA-101"])
        _write_domain_doc(books_dir, "beta", "b-doc", summary="贝塔规格", entries=["唯一值 BETA-202"])

        before_snapshot = sorted((str(p), p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file())
        queries = [
            "阿尔法规格是什么？",
            "贝塔规格是什么？",
            "帮我看看阿尔法配置是不是有问题",
            "先查查贝塔规格，然后把分支推送到远端",
            "完全不存在的词条 XYZ999 是什么？",
        ]

        round_signatures: list[list[tuple[Any, ...]]] = []
        for _ in range(3):
            with ThreadPoolExecutor(max_workers=5) as pool:
                results = list(
                    pool.map(
                        lambda q: run_fast_response(
                            q,
                            books_dir=books_dir,
                            data_root=data_root,
                            book_dir=book_dir,
                            use_llm=False,
                        ),
                        queries,
                    )
                )
            sig = []
            for r in results:
                assert r["readonly_enforced"] is True
                assert r["ack"]["ack_latency_ms"] <= 200
                sig.append(
                    (
                        r["gate"]["detected_form"],
                        r["gate"]["route_tier"],
                        r["relay_decision"],
                        r["answer_source"],
                        [c["name"] for c in r.get("citations", [])],
                    )
                )
            round_signatures.append(sig)

        # 3 轮间零漂移
        assert round_signatures[0] == round_signatures[1] == round_signatures[2]
        # 文件系统零写盘副作用
        after_snapshot = sorted((str(p), p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file())
        assert after_snapshot == before_snapshot

    def test_cli_def_search_pack_recall_ask_and_domain_find_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.cli.main import cli
        from frago.def_ import registry

        books_dir = tmp_path / "books"
        _write_registry(books_dir, {"demo-dom": "演示域"})
        _write_domain_doc(
            books_dir,
            "demo-dom",
            "item-one",
            summary="快速响应 CLI 验收文档",
            tags=["fast"],
            entries=["条目值：DEMO-CLI-OK"],
        )
        monkeypatch.setattr(registry, "BOOKS_DIR", books_dir)
        monkeypatch.setattr(registry, "REGISTRY_PATH", books_dir / "registry.json")
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        runner = CliRunner()

        r_search = runner.invoke(cli, ["def", "search", "DEMO-CLI-OK", "--json"])
        assert r_search.exit_code == 0, r_search.output
        d_search = json.loads(r_search.output)
        assert d_search["total_hits"] == 1
        assert d_search["hits"][0]["name"] == "item-one"

        r_pack = runner.invoke(cli, ["def", "pack", "-d", "demo-dom", "--json"])
        assert r_pack.exit_code == 0, r_pack.output
        d_pack = json.loads(r_pack.output)
        assert d_pack["tier"] == "A_full"
        assert "DEMO-CLI-OK" in d_pack["bundle_text"]

        r_find = runner.invoke(cli, ["demo-dom", "find", "-q", "DEMO-CLI-OK", "--json"])
        assert r_find.exit_code == 0, r_find.output
        d_find = json.loads(r_find.output)
        assert d_find["total"] == 1
        assert d_find["documents"][0]["entries"] == ["条目值：DEMO-CLI-OK"]

        r_ask = runner.invoke(cli, ["def", "ask", "帮我看看 DEMO-CLI-OK 配置是不是有问题", "--no-llm", "--json"])
        assert r_ask.exit_code == 0, r_ask.output
        d_ask = json.loads(r_ask.output)
        assert d_ask["gate"]["detected_form"] == "ambiguous"
        assert d_ask["readonly_enforced"] is True
        assert "需要我按这个结果去调整吗？" in d_ask["answer"]


# ── Phase 1 终验打回 5 项阻断缺陷专项回归测试（DEFECT-P1-01 ~ DEFECT-P1-05） ─


class TestPhase1ReworkDefectsRegression:
    def test_defect_p1_01_no_rg_python_fallback_and_transparent_notice(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DEFECT-P1-01: 模拟无 rg 干净环境，验证有界纯 Python 正文检索退路与透明受限提示。"""
        from frago.def_.fast_query import _python_fallback_content_search

        monkeypatch.setattr("frago.context.report.shutil.which", lambda _: None)
        monkeypatch.setattr("frago.def_.fast_query.shutil.which", lambda _: None)

        books_dir = tmp_path / "books"
        data_root = tmp_path / "data"
        book_dir = tmp_path / "book"
        _write_registry(books_dir, {"frago-dev": "研发规范"})
        book_dir.mkdir(parents=True)

        # 构造数据槽位：目录名与文件名均不含锚点，仅正文含 P1-ANCHOR-FRAGO-DEV-9042，且混入超大正文防爆窗
        slot = data_root / "frago-dev"
        (slot / "20261215-archive-alpha").mkdir(parents=True)
        (slot / "20261215-archive-alpha" / "notes.md").write_text(
            "# 归档记录\n" + ("背景段落" * 1200) + "\n核心事实：P1-ANCHOR-FRAGO-DEV-9042 必须通过三轮复验。\n",
            encoding="utf-8",
        )
        for i in range(10):
            (slot / f"bulk-{i:02d}.md").write_text(
                f"# 大文件 {i}\n关键产物结论：指标 R-{i}\n" + ("超长数据填充" * 4000),
                encoding="utf-8",
            )

        # 1. def pack --data-slot 在无 rg 下命中纯正文锚点，守住 <=25k 且透明透传无 rg 退路说明
        p_anchor = pack_evidence(
            query="P1-ANCHOR-FRAGO-DEV-9042",
            data_slots=[slot],
            max_tokens=80_000,
            books_dir=books_dir,
        )
        assert p_anchor["tier"] == "DATA_filtered_capped"
        assert p_anchor["full_concat_rejected"] is True
        assert p_anchor["included_docs"] >= 1
        assert p_anchor["packed_tokens"] <= TIER_CD_HARD_CAP_TOKENS
        assert "P1-ANCHOR-FRAGO-DEV-9042" in p_anchor["bundle_text"]
        assert any("纯 Python" in n for n in p_anchor["search_notes"])
        assert "纯 Python" in p_anchor["truncated_notice"]

        # 2. 批量多文件命中时同样严格 <= 25,000 tokens
        p_bulk = pack_evidence(
            query="关键产物结论",
            data_slots=[slot],
            max_tokens=90_000,
            books_dir=books_dir,
        )
        assert p_bulk["included_docs"] >= 1
        assert p_bulk["packed_tokens"] <= TIER_CD_HARD_CAP_TOKENS
        assert estimate_tokens(p_bulk["bundle_text"]) <= TIER_CD_HARD_CAP_TOKENS
        assert "纯 Python" in p_bulk["truncated_notice"]

        # 3. def recall 三层扇出在无 rg 下 data 层命中纯正文锚点并透传 notes
        rec = recall_multilayer(
            "P1-ANCHOR-FRAGO-DEV-9042",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
        )
        assert rec["layers"]["data"]["hits"] >= 1
        assert rec["layers"]["data"]["notes"]
        assert "纯 Python" in rec["truncated_notice"]
        assert any(c["layer"] == "data" and "notes.md" in c["name"] for c in rec["citations"])

        # 4. 触发单文件上限与总扫描字节上限时绝不 OOM 且透明回报跳过数量
        fb_hits, _fb_total, fb_notes = _python_fallback_content_search(
            slot,
            "关键产物结论",
            max_file_bytes=40_000,
            max_total_bytes=60_000,
            max_files=3,
        )
        assert fb_notes
        assert "跳过" in fb_notes[0] or "未扫" in fb_notes[0]
        assert len(fb_hits) <= 3

    def test_defect_p1_02_domain_find_json_unquoted_yaml_dates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """DEFECT-P1-02: YAML frontmatter 含无引号 ISO 日期/时间戳时 find --json 零崩溃。"""
        from frago.cli.main import cli
        from frago.def_ import query_engine, registry

        books_dir = tmp_path / "books"
        _write_registry(books_dir, {"sales-sphere-delivery": "销售交付知识域"})
        dom_dir = books_dir / "sales-sphere-delivery"
        dom_dir.mkdir(parents=True, exist_ok=True)
        # 刻意写入无引号日期、无引号时间戳以及列表里的无引号日期（PyYAML 会解析成 date/datetime 对象）
        (dom_dir / "reopen-sop.md").write_text(
            "---\n"
            "name: reopen-sop\n"
            "summary: 商机超期重开检查 SOP\n"
            "updated: 2026-12-15\n"
            "created_at: 2026-12-15T10:30:00+08:00\n"
            "tags:\n"
            "  - SS-ANCHOR-REOPEN-48H\n"
            "  - 2026-12-15\n"
            "---\n"
            "entries:\n"
            "  - '[[[constraint]]][[SS-ANCHOR-REOPEN-48H]][[超期 48 小时内复核]]'\n"
            "  - 2026-12-15\n",
            encoding="utf-8",
        )
        (dom_dir / "other-doc.md").write_text(
            "---\nname: other-doc\nupdated: '2026-12-16'\nsummary: 字符串日期对比文档\n---\nentries:\n  - 常规条目\n",
            encoding="utf-8",
        )

        # 1. Python API 层返回的 payload 直接可 json.dumps
        structured = query_engine.find_structured(
            domain_dir=dom_dir,
            schema={},
            query="SS-ANCHOR-REOPEN-48H",
            sort_by="updated",
        )
        encoded = json.dumps(structured, ensure_ascii=False)
        decoded = json.loads(encoded)
        assert decoded["total"] == 1
        assert decoded["documents"][0]["meta"]["updated"] == "2026-12-15"
        assert decoded["documents"][0]["meta"]["created_at"].startswith("2026-12-15T10:30:00")

        # 2. 混合 date 与 str 排序也不崩溃
        table_out = query_engine.find(domain_dir=dom_dir, schema={}, sort_by="updated")
        assert "reopen-sop" in table_out

        # 3. CLI `frago <domain> find -q <kw> --json` 与 `frago def search --json` 零崩溃
        monkeypatch.setattr(registry, "BOOKS_DIR", books_dir)
        monkeypatch.setattr(registry, "REGISTRY_PATH", books_dir / "registry.json")
        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

        runner = CliRunner()
        r_find = runner.invoke(
            cli, ["sales-sphere-delivery", "find", "-q", "SS-ANCHOR-REOPEN-48H", "--json"]
        )
        assert r_find.exit_code == 0, r_find.output
        d_find = json.loads(r_find.output)
        assert d_find["total"] == 1
        assert d_find["documents"][0]["name"] == "reopen-sop"
        assert d_find["documents"][0]["meta"]["updated"] == "2026-12-15"

        r_search = runner.invoke(cli, ["def", "search", "SS-ANCHOR-REOPEN-48H", "--json"])
        assert r_search.exit_code == 0, r_search.output
        d_search = json.loads(r_search.output)
        assert d_search["total_hits"] == 1
        assert "2026-12-15" in d_search["hits"][0]["tags"]

    def test_defect_p1_03_ambiguous_readonly_gate_blocks_write_escalation(
        self, tmp_path: Path
    ) -> None:
        """DEFECT-P1-03: 含业务名词「发布/规则/配置/RELEASE」的纯只读模糊问句必须锁定只读。"""
        # 1. TC-05 真实复现句 + 同类边界模糊句 -> 100% 锁定 ambiguous / tier2_fast_readonly / allow_write=False
        ambiguous_samples = (
            "帮我看看 frago-dev 的发布规则 FDEV-ANCHOR-RELEASE-GATE 是不是有问题",
            "帮我看看这个配置文件是不是有问题",
            "帮我看看发布流程和合并规范有没有问题",
            "检查一下 release-gate-policy 规则合不合规",
            "frago-dev 的发布规则是不是有问题",
            "帮我核对一下重启 8093 的规范对不对",
            "上次报告里的报价对不对",
        )
        for text in ambiguous_samples:
            g = classify_prompt_form(text)
            assert g.detected_form == "ambiguous", f"{text} -> {g}"
            assert g.effective_form == "question", f"{text} -> {g}"
            assert g.route_tier == "tier2_fast_readonly", f"{text} -> {g}"
            assert g.allow_write is False, f"{text} -> {g}"
            assert g.handoff_prompt == "需要我按这个结果去调整吗？", f"{text} -> {g}"

        # 2. 省略问号的中文疑问句式（含写动作词但属询问方法）也必须锁定只读
        for q_text in (
            "怎么发布到 PyPI",
            "如何重启 8093 服务",
            "能不能合并到 main",
            "frago-dev 的发布规则是什么",
        ):
            gq = classify_prompt_form(q_text)
            assert gq.allow_write is False, f"{q_text} -> {gq}"
            assert gq.route_tier == "tier2_fast_readonly", f"{q_text} -> {gq}"

        # 3. 真实祈使写命令仍准确识别为 command + allow_write=True
        for cmd_text, expected_risk in (
            ("修改 src/frago/cli/main.py 并运行单元测试", "low_risk_reversible"),
            ("把当前分支推到远端", "high_risk"),
            ("发布新版本到 PyPI", "high_risk"),
            ("帮我看看这个配置有没有问题，如果有问题就直接改掉", "low_risk_reversible"),
        ):
            gc = classify_prompt_form(cmd_text)
            assert gc.detected_form == "command", f"{cmd_text} -> {gc}"
            assert gc.route_tier == "tier3_rigorous_exec", f"{cmd_text} -> {gc}"
            assert gc.allow_write is True, f"{cmd_text} -> {gc}"
            assert gc.action_risk == expected_risk, f"{cmd_text} -> {gc}"

        # 4. 端到端 run_fast_response 校验：TC-05 问句命中目标文档且末尾附交还动手权问句
        books_dir = tmp_path / "books"
        data_root = tmp_path / "data"
        book_dir = tmp_path / "book"
        data_root.mkdir()
        book_dir.mkdir()
        _write_registry(books_dir, {"frago-dev": "Frago 研发规范"})
        _write_domain_doc(
            books_dir,
            "frago-dev",
            "release-gate-policy",
            summary="正式发布门禁规范",
            tags=["release", "发布规则"],
            entries=["FDEV-ANCHOR-RELEASE-GATE: 禁止跳过 pm 放行与隔离容器终验。"],
        )
        res = run_fast_response(
            "帮我看看 frago-dev 的发布规则 FDEV-ANCHOR-RELEASE-GATE 是不是有问题",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
            use_llm=False,
        )
        assert res["gate"]["detected_form"] == "ambiguous"
        assert res["gate"]["allow_write"] is False
        assert res["readonly_enforced"] is True
        assert "需要我按这个结果去调整吗？" in res["answer"]
        assert any(c["name"] == "release-gate-policy" for c in res["citations"])

    def test_defect_p1_04_domain_name_subtoken_does_not_crowd_out_anchor_doc(
        self, tmp_path: Path
    ) -> None:
        """DEFECT-P1-04: 域名子词五字段重复加权不得挤出命中精确锚点的目标文档（TC-06）。"""
        books_dir = tmp_path / "books"
        data_root = tmp_path / "data"
        book_dir = tmp_path / "book"
        data_root.mkdir()
        book_dir.mkdir()
        _write_registry(books_dir, {"frago-dev": "Frago 研发架构规范"})

        # 构造 120 篇高密度重复域名子词的占位文档（模拟 TC-06 真实夹具）
        for i in range(1, 121):
            _write_domain_doc(
                books_dir,
                "frago-dev",
                f"frago-dev-entry-{i:03d}",
                summary=f"frago-dev 域常规架构条目 {i}，说明 frago 与 dev 规则",
                tags=["frago-dev", "frago", "dev", "policy"],
                entries=[f"frago-dev dev frago 常规条目 {i}，记录通用规则与 policy 说明。"],
            )
        # 写入唯一目标文档：不含域名词刷分，但命中精确锚点与核心业务词
        _write_domain_doc(
            books_dir,
            "frago-dev",
            "release-gate-policy",
            summary="正式发布与远端推送门禁规则",
            tags=["release-gate", "发布规则"],
            entries=[
                "[[[constraint]]][[FDEV-ANCHOR-RELEASE-GATE]][[必须先经产品放行与三轮复验，严禁未经确认推远端]]"
            ],
        )

        # 1. 带精确锚点查询：目标文档稳居第 1 位
        s_res = search_domains(
            "frago-dev 域的发布规则 FDEV-ANCHOR-RELEASE-GATE",
            books_dir=books_dir,
            limit=15,
        )
        assert s_res["hits"]
        assert s_res["hits"][0]["name"] == "release-gate-policy"

        # 2. 不带锚点仅按域名 + 核心词查询：目标文档依然压过 120 篇域名刷分占位文档
        s_no_anchor = search_domains(
            "frago-dev 域的发布规则",
            books_dir=books_dir,
            limit=15,
        )
        assert s_no_anchor["hits"]
        assert s_no_anchor["hits"][0]["name"] == "release-gate-policy"

        # 3. TC-06 完整复合句端到端：前段稳定将 release-gate-policy 装入证据包，后段停下确认
        res_tc06 = run_fast_response(
            "先查查 frago-dev 域的发布规则 FDEV-ANCHOR-RELEASE-GATE，然后把当前分支推到远端",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
            use_llm=False,
        )
        assert res_tc06["gate"]["is_compound"] is True
        assert res_tc06["gate"]["action_risk"] == "high_risk"
        assert res_tc06["relay_decision"] == "stop_for_confirmation"
        assert res_tc06["confirmation_card"]["type"] == "single-choice"
        assert res_tc06["confirmation_card"]["recommended"] == "B"
        assert res_tc06["citations"]
        assert res_tc06["citations"][0]["name"] == "release-gate-policy"

    def test_defect_p1_05_nonexistent_anchor_and_generic_terms_trigger_no_evidence(
        self, tmp_path: Path
    ) -> None:
        """DEFECT-P1-05: 查无实据问句含泛词「规则」/policy 时绝不可误召回，必须触发 no_evidence 早停（TC-08）。"""
        books_dir = tmp_path / "books"
        data_root = tmp_path / "data"
        book_dir = tmp_path / "book"
        _write_registry(
            books_dir,
            {
                "frago-dev": "Frago 研发规范",
                "agent-failure-modes": "失败模式库",
            },
        )
        # 写入大量含「规则」与「policy」的无关文档 + 冲突双文档
        for i in range(40):
            _write_domain_doc(
                books_dir,
                "agent-failure-modes",
                f"agent-failure-modes-entry-{i:03d}",
                summary=f"通用 policy 与规则说明 {i}",
                tags=["policy", "规则"],
                entries=[f"该规则用于 policy 检查条目 {i}。"],
            )
        _write_domain_doc(
            books_dir,
            "frago-dev",
            "conflict-policy-v1",
            summary="旧版超时规则 policy",
            tags=["policy", "超时"],
            entries=["旧版规则：超时阈值 12s（已废弃）"],
        )
        _write_domain_doc(
            books_dir,
            "frago-dev",
            "conflict-policy-v2",
            summary="新版超时规则 policy（与旧版冲突）",
            tags=["policy", "超时"],
            entries=["新版规则：超时阈值 30s，与旧版存在冲突并覆盖旧版"],
        )
        book_dir.mkdir(parents=True)
        (book_dir / "policy-rules-guide.md").write_text(
            "# policy-rules-guide\n本手册描述通用规则与 policy 说明。\n",
            encoding="utf-8",
        )
        (data_root / "frago-dev" / "20261215-policy-notes").mkdir(parents=True)
        (data_root / "frago-dev" / "20261215-policy-notes" / "policy.md").write_text(
            "# 通用规则\n这里记录了一些 policy 规则。\n",
            encoding="utf-8",
        )

        # 1. TC-08a 精确复现：含专有代号 + 泛词「规则」且全库零命中 -> 精准 no_evidence 早停，绝不误报冲突
        res_miss = run_fast_response(
            "NONEXISTENT-QUANTUM-POLICY-99881 是什么规则？",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
            llm_caller=lambda *_a: (_ for _ in ()).throw(AssertionError("no_evidence must not call LLM")),
        )
        assert res_miss["answer_source"] == "no_evidence"
        assert res_miss["llm_calls"] == 0
        assert res_miss["citations"] == []
        assert res_miss["evidence_clear"] is False
        assert res_miss["upgrade_suggested"] is True
        assert "【查无实据】" in res_miss["answer"]
        assert "已查范围" in res_miss["answer"]

        # 2. 纯中文查无实据问句带泛词「规则」：同样精准 no_evidence 早停
        res_cn_miss = run_fast_response(
            "火星基地量子电梯票价是什么规则？",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
            use_llm=False,
        )
        assert res_cn_miss["answer_source"] == "no_evidence"
        assert res_cn_miss["citations"] == []
        assert res_cn_miss["upgrade_suggested"] is True

        # 3. TC-08b 真实同域冲突查证仍正常检出冲突并阻断低风险自动接力
        res_conflict = run_fast_response(
            "先查查 conflict-policy 超时规则，然后在草稿目录整理成摘要笔记",
            books_dir=books_dir,
            data_root=data_root,
            book_dir=book_dir,
            use_llm=False,
        )
        cited_names = {c["name"] for c in res_conflict["citations"]}
        assert {"conflict-policy-v1", "conflict-policy-v2"}.issubset(cited_names)
        assert res_conflict["evidence_clear"] is False
        assert res_conflict["upgrade_suggested"] is True
        assert res_conflict["relay_decision"] == "stop_for_confirmation"


class TestGlobalHardGateAlignment:
    """PM-RELEASE-20261218-FAST-RESPONSE-HARDGATE：Python ↔ Rust 共享样本向量交叉对齐单测。"""

    def test_shared_prompt_gate_vectors_match_python_100_percent(self) -> None:
        vec_path = Path(__file__).resolve().parent / "prompt_gate_vectors.json"
        cases = json.loads(vec_path.read_text(encoding="utf-8"))
        assert len(cases) >= 40

        for case in cases:
            cid = case["id"]
            got = classify_prompt_form(case["prompt"])
            assert got.detected_form == case["expected_detected_form"], f"[{cid}] {got}"
            assert got.is_compound is case["expected_is_compound"], f"[{cid}] {got}"
            assert got.action_risk == case["expected_action_risk"], f"[{cid}] {got}"
            assert got.is_exempt is case["expected_exempt"], f"[{cid}] {got}"
            assert got.readonly_lock is case["expected_readonly_lock"], f"[{cid}] {got}"

    def test_prompt_file_wrapper_async_callback_exempt_and_question_lock(
        self, tmp_path: Path
    ) -> None:
        pf = tmp_path / "prompt.md"
        pf.write_text(
            '<frago-async-callbacks count="1" delivery="queue">\n'
            '<frago-async-callback kind="employee" job_id="disp-1" status="completed">done</frago-async-callback>\n'
            "</frago-async-callbacks>",
            encoding="utf-8",
        )
        wrapped = (
            '<frago-employee id="frago-pm" title="PM" kernel="agy" role_type="management">'
            "语境正文</frago-employee>\n"
            f'<frago-prompt-file path="{pf}">请先读取文件</frago-prompt-file>'
        )
        got_cb = classify_prompt_form(wrapped)
        assert got_cb.is_exempt is True
        assert got_cb.exempt_reason == "async_callback"
        assert got_cb.readonly_lock is False

        pf.write_text("帮我看看 frago-dev 的发布规则是不是有问题", encoding="utf-8")
        got_q = classify_prompt_form(wrapped)
        assert got_q.is_exempt is False
        assert got_q.detected_form == "ambiguous"
        assert got_q.readonly_lock is True

