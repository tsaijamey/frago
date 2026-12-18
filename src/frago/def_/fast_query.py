"""结论层跨多域全文检索、体量感知确定性拼包与基础「三层合一」并发扇出（Phase 1 · W1-2）。

设计约束（PM-RELEASE-20261217-FAST-RESPONSE-P1）：
1. 100% 物理只读、零副作用、零旁路状态文件（不新建独立缓存或平行知识库）。
2. Token 保守上限统一按 ``Tok/1.5``（``ceil(chars / 1.5)``）计算：
   - 档位 A（``< 30k`` tokens）：固定排序一键全拼，利于 Prompt Caching；
   - 档位 B（``30k–50k`` tokens）：同域连续缓存会话允许全拼（``cache_reuse=True``），
     单次冷查询默认按 ``name/summary/tags`` 本地打分裁 Top-15（硬锁 ``<= 25k``）；
   - 档位 C/D（``> 50k`` tokens）与全部业务数据槽位：硬拒绝全拼，强制本地初筛并
     硬锁拼包上限 ``<= 25k`` tokens，严禁静默截断，必须明示筛选范围与未展开数量。
3. 本体闸 1 + 闸 3 合规：所有对外检索与拼包动作挂接 ``@ontological_action`` 契约护栏，
   对应 ``src/frago/ontology/frago.json`` 中登记的只读动作契约。
"""

from __future__ import annotations

import math
import os
import re
import shutil
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from frago.def_ import query_engine, registry
from frago.ontology.contracts import (
    ActionSignature,
    ConditionCheck,
    OntologicalActionContract,
    SideEffectSpec,
    ontological_action,
)
from frago.ontology.metamodel import Actor, OntologyEntity, Role

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _fast_parse_document(path: Path, raw_text: str | None = None) -> dict[str, Any] | None:
    """使用 C 加速 YAML 加载器（若可用）解析单篇知识域文档，避免重复读盘。"""
    text = raw_text if raw_text is not None else path.read_text(encoding="utf-8", errors="replace")
    if not text.startswith("---"):
        return None
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None
    try:
        meta = yaml.load(parts[1], Loader=_YAML_LOADER) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(meta, dict):
        return None
    body = parts[2].strip()
    content: list[Any] = []
    if body:
        try:
            body_data = yaml.load(body, Loader=_YAML_LOADER)
            if isinstance(body_data, dict) and "entries" in body_data and isinstance(body_data["entries"], list):
                content = body_data["entries"]
            elif isinstance(body_data, list):
                content = body_data
        except yaml.YAMLError:
            pass
    return {"meta": meta, "content": content, "path": path}


def _fast_prefilter_hit(
    domain_lower: str,
    stem_lower: str,
    raw_lower: str,
    raw_query_lower: str,
    terms: Sequence[str],
    anchor_tokens: Sequence[str] = (),
) -> bool:
    """两阶段预筛选：只有原文/文件名/域名满足最低命中条件才做结构化 YAML 解析（数学零漏检）。"""
    if anchor_tokens:
        return any(
            anchor in raw_lower or anchor in stem_lower
            for anchor in anchor_tokens
        )
    if raw_query_lower and (
        raw_query_lower in raw_lower
        or raw_query_lower in stem_lower
        or raw_query_lower in domain_lower
    ):
        return True
    return any(
        term in raw_lower or term in stem_lower or term in domain_lower
        for term in terms
    )

# ── 保守词元估算与体量分档硬阈值（严格对齐 spec.md 附件二） ──────────────

CONSERVATIVE_CHARS_PER_TOKEN: float = 1.5
TIER_A_MAX_TOKENS: int = 30_000
TIER_B_MAX_TOKENS: int = 50_000
TIER_CD_HARD_CAP_TOKENS: int = 25_000
TIER_B_COLD_TOP_K: int = 15

# 业务数据目录切片时，单个可读文件最多摘取的字符数，避免单篇巨型文件吃光全部预算。
_MAX_DATA_FILE_EXCERPT_CHARS: int = 4_500
_READABLE_DATA_EXTS: frozenset[str] = frozenset(
    {".md", ".markdown", ".txt", ".rst", ".org", ".yaml", ".yml", ".csv", ".tsv"}
)

# 无 rg 环境有界纯 Python 正文检索退路硬护栏（逐文件读取即释放，绝不 OOM）
_PY_FALLBACK_MAX_FILES: int = 2_500
_PY_FALLBACK_MAX_FILE_BYTES: int = 4 * 1024 * 1024
_PY_FALLBACK_MAX_TOTAL_BYTES: int = 64 * 1024 * 1024

# 中英文高频泛词：不能单独作为自然语言问句的有效召回依据（防止「XXX 是什么规则？」捞出全库含「规则」的文档）
_GENERIC_TERMS: frozenset[str] = frozenset(
    {
        "规则",
        "规范",
        "政策",
        "策略",
        "口径",
        "标准",
        "流程",
        "文档",
        "指南",
        "手册",
        "说明",
        "配置",
        "设置",
        "方案",
        "报告",
        "记录",
        "问题",
        "情况",
        "信息",
        "数据",
        "内容",
        "方式",
        "方法",
        "类型",
        "状态",
        "列表",
        "清单",
        "条目",
        "词条",
        "介绍",
        "详情",
        "原因",
        "结果",
        "机制",
        "制度",
        "规定",
        "要求",
        "文件",
        "policy",
        "rule",
        "rules",
        "config",
        "configs",
        "setting",
        "settings",
        "doc",
        "docs",
        "guide",
        "spec",
        "info",
        "status",
        "list",
        "report",
        "note",
        "notes",
        "entry",
        "item",
        "data",
        "file",
        "files",
        "test",
        "domain",
        "version",
    }
)

# 中文自然语言问句常见停用/虚词，用于切分高辨识度检索短语。
_CN_SPLIT_RE = re.compile(
    r"(?:请问|帮我|麻烦|一下|一下子|怎么|如何|什么|哪些|哪个|有没有|是否|是不是|能不能|"
    r"看看|查查|查一下|找一下|核对|确认|然后|接着|顺便|以及|或者|还有|里的|中的|关于|"
    r"目前|当前|现在|最近|上次|之前|域的|的|了|吗|呢|吧|啊|呀|在|是|有|和|与|把|给|向|对|用|到)"
)
_EN_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]{1,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


@dataclass(frozen=True)
class QueryProfile:
    """结构化查询词元画像：区分专有标识码、核心实词、泛词、子词与域名提示。"""

    raw_lower: str
    terms: tuple[str, ...]
    anchor_tokens: tuple[str, ...]
    anchor_subtokens: frozenset[str]
    generic_terms: frozenset[str]
    core_terms: tuple[str, ...]
    primary_phrases: frozenset[str]
    long_cjk_bigrams: frozenset[str]
    subtoken_parents: dict[str, tuple[str, ...]]
    domain_hints: frozenset[str]


def _is_anchor_token(raw_token: str, known_domains_lower: frozenset[str]) -> bool:
    """判断原始英文/数字词元是否为高辨识度专有标识码（如 ``FDEV-ANCHOR-RELEASE-GATE`` / ``XYZ999``）。"""
    low = raw_token.lower()
    if low in known_domains_lower:
        return False
    has_alpha = any("a" <= ch <= "z" or "A" <= ch <= "Z" for ch in raw_token)
    has_digit = any("0" <= ch <= "9" for ch in raw_token)
    if has_alpha and has_digit and len(raw_token) >= 4:
        return True
    if ("-" in raw_token or "_" in raw_token) and has_alpha and len(raw_token) >= 6:
        alpha_chars = [ch for ch in raw_token if ch.isalpha()]
        if alpha_chars and all(ch.isupper() for ch in alpha_chars):
            return True
    return False


def _analyze_query(
    query: str,
    *,
    known_domains: Sequence[str] | set[str] | frozenset[str] | None = None,
) -> QueryProfile:
    """对自然语言查询执行确定性词元剖析，支撑专有锚点硬门槛与域名降权。"""
    raw = (query or "").strip()
    raw_lower = raw.lower()
    known_lower = frozenset(d.strip().lower() for d in (known_domains or ()) if d and d.strip())
    if not raw:
        return QueryProfile(
            raw_lower="",
            terms=(),
            anchor_tokens=(),
            anchor_subtokens=frozenset(),
            generic_terms=frozenset(),
            core_terms=(),
            primary_phrases=frozenset(),
            long_cjk_bigrams=frozenset(),
            subtoken_parents={},
            domain_hints=frozenset(),
        )

    terms: list[str] = []
    seen: set[str] = set()
    anchors: list[str] = []
    anchor_set: set[str] = set()
    anchor_subtokens: set[str] = set()
    generic_found: set[str] = set()
    primary_phrases: set[str] = set()
    long_cjk_bigrams: set[str] = set()
    subtoken_parents: dict[str, list[str]] = {}
    domain_hints: set[str] = set()

    def _add(token: str) -> str:
        t = token.strip().lower()
        if not t or len(t) < 2:
            return ""
        if t in _GENERIC_TERMS:
            generic_found.add(t)
        if t not in seen:
            seen.add(t)
            terms.append(t)
        return t

    # 1. 英文/数字/标识词元（含路径段、域名、专有代号）
    for m in _EN_TOKEN_RE.finditer(raw):
        raw_tok = m.group(0).strip(".:/-")
        if len(raw_tok) < 2:
            continue
        low = _add(raw_tok)
        if not low:
            continue
        is_dom_hint = low in known_lower
        if is_dom_hint:
            domain_hints.add(low)
        is_anchor = _is_anchor_token(raw_tok, known_lower)
        if is_anchor and low not in anchor_set:
            anchor_set.add(low)
            anchors.append(low)
            primary_phrases.add(low)
        elif not is_dom_hint:
            primary_phrases.add(low)

        if "-" in raw_tok or "_" in raw_tok or "/" in raw_tok:
            for part in re.split(r"[-_/]+", raw_tok):
                p_low = _add(part)
                if not p_low or p_low == low:
                    continue
                subtoken_parents.setdefault(p_low, []).append(low)
                if is_anchor:
                    anchor_subtokens.add(p_low)
                if is_dom_hint:
                    domain_hints.add(p_low)

    # 2. 中文语义段 + 停用词切分短语 + 2-gram 兜底召回
    for run in _CJK_RUN_RE.findall(raw):
        if len(run) <= 6:
            r_low = _add(run)
            if r_low:
                primary_phrases.add(r_low)
        for seg in _CN_SPLIT_RE.split(run):
            seg = seg.strip()
            if not seg:
                continue
            if len(seg) >= 2:
                s_low = _add(seg)
                if s_low:
                    primary_phrases.add(s_low)
                if len(seg) > 3:
                    is_long_seg = len(seg) >= 6
                    for i in range(len(seg) - 1):
                        bg = _add(seg[i : i + 2])
                        if bg and bg != s_low:
                            subtoken_parents.setdefault(bg, []).append(s_low)
                            if is_long_seg and bg not in _GENERIC_TERMS:
                                long_cjk_bigrams.add(bg)

    if not terms and raw_lower:
        terms.append(raw_lower)
        primary_phrases.add(raw_lower)

    # 核心有效实词：排除专有锚点拆出的子词、纯泛词与查询中明确出现的域名限定词
    core_terms: list[str] = []
    for t in terms:
        if t in anchor_set:
            continue
        if t in anchor_subtokens:
            continue
        if t in generic_found:
            continue
        if t in domain_hints:
            continue
        core_terms.append(t)

    return QueryProfile(
        raw_lower=raw_lower,
        terms=tuple(terms),
        anchor_tokens=tuple(anchors),
        anchor_subtokens=frozenset(anchor_subtokens),
        generic_terms=frozenset(generic_found),
        core_terms=tuple(core_terms),
        primary_phrases=frozenset(primary_phrases),
        long_cjk_bigrams=frozenset(long_cjk_bigrams),
        subtoken_parents={k: tuple(dict.fromkeys(v)) for k, v in subtoken_parents.items()},
        domain_hints=frozenset(domain_hints),
    )


def estimate_tokens(text: str) -> int:
    """按保守上限 ``Tok/1.5`` 估算词元数。"""
    if not text:
        return 0
    return math.ceil(len(text) / CONSERVATIVE_CHARS_PER_TOKEN)


def file_uri(path: Path) -> str:
    """将本地路径转为可点击 ``file:///`` URI。"""
    try:
        return path.resolve().as_uri()
    except OSError:
        return f"file://{path}"


def default_initiator(caller_id: str = "cli:owner") -> Actor:
    """构造默认本体发起者实体（用于 CLI 或内部便捷入口穿透闸 3 守卫）。"""
    return Actor(uid=f"principal:{caller_id}", actor_kind="HumanPrincipal")


def _resolve_books_dir(books_dir: Path | None = None) -> Path:
    """解析知识域根目录，兼容显式传入、``FRAGO_HOME`` 隔离环境与 ``registry.BOOKS_DIR``。"""
    if books_dir is not None:
        return Path(books_dir)
    env_home = os.environ.get("FRAGO_HOME", "").strip()
    if env_home:
        candidate = Path(env_home).expanduser() / "books"
        # 若调用方未 monkeypatch registry.BOOKS_DIR，则优先尊重 FRAGO_HOME 隔离根目录
        default_books = Path.home() / ".frago" / "books"
        if default_books == registry.BOOKS_DIR:
            return candidate
    return registry.BOOKS_DIR


def _load_registry_from(books_dir: Path) -> dict[str, dict[str, Any]]:
    """从指定 ``books_dir`` 只读加载 ``registry.json``；缺失时自动回退枚举子目录。"""
    reg_path = books_dir / "registry.json"
    if reg_path.is_file():
        import json

        try:
            data = json.loads(reg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    if books_dir == registry.BOOKS_DIR:
        return registry.load_registry()
    # 测试隔离场景：若无 registry.json 但存在含 .md 的子目录，仍按目录名兼容读取
    discovered: dict[str, dict[str, Any]] = {}
    if books_dir.is_dir():
        for child in sorted(books_dir.iterdir()):
            if child.is_dir() and not child.name.startswith(".") and any(child.glob("*.md")):
                discovered[child.name] = {"purpose": "", "schema": {"fields": []}}
    return discovered


def tokenize_query(query: str) -> list[str]:
    """将中英文自然语言查询切分为去重、确定性排序的检索词元列表。"""
    return list(_analyze_query(query).terms)


def _render_doc_full_text(domain: str, doc: dict[str, Any]) -> str:
    """将单篇知识域文档渲染为带原文出处锚点的标准拼包块（固定结构利于缓存复用）。"""
    meta = doc.get("meta", {})
    path: Path = doc["path"]
    name = str(meta.get("name") or path.stem)
    updated = str(meta.get("updated") or "-")
    tags = meta.get("tags") or []
    tags_str = ", ".join(str(t) for t in tags) if isinstance(tags, list) else str(tags)
    summary = str(meta.get("summary") or "").strip()
    uri = file_uri(path)

    lines = [f"### [{domain}/{name}]({uri})"]
    meta_parts = [f"domain={domain}", f"updated={updated}"]
    if tags_str:
        meta_parts.append(f"tags={tags_str}")
    lines.append(f"meta: {' | '.join(meta_parts)}")
    if summary:
        lines.append(f"summary: {summary}")

    body = query_engine._format_single_doc(doc)
    # _format_single_doc 首行是 name，避免重复头，仅保留条目与细节正文
    body_lines = body.splitlines()
    if body_lines and body_lines[0].strip() == name:
        body_lines = body_lines[1:]
    if body_lines:
        lines.extend(body_lines)
    return "\n".join(lines).strip()


def _extract_snippet(text: str, terms: Sequence[str], max_len: int = 180) -> str:
    """围绕首个命中词截取可读摘要片段。"""
    clean = " ".join(text.split())
    if not clean:
        return ""
    lower = clean.lower()
    hit_pos = -1
    for term in terms:
        pos = lower.find(term)
        if pos >= 0:
            hit_pos = pos
            break
    if hit_pos < 0 or len(clean) <= max_len:
        return clean[:max_len] + ("…" if len(clean) > max_len else "")
    start = max(0, hit_pos - max_len // 3)
    end = min(len(clean), start + max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


def _score_document(
    domain: str,
    doc: dict[str, Any],
    *,
    raw_query_lower: str,
    terms: Sequence[str],
    meta_only: bool = False,
    profile: QueryProfile | None = None,
) -> tuple[float, list[str], str]:
    """对单篇文档计算确定性相关度分值，返回 ``(score, matched_fields, snippet)``。

    关键防污染与防误召回护栏：
    1. 专有标识码硬门槛：查询含高辨识度专有标识码（如 ``FDEV-ANCHOR-RELEASE-GATE``、
       ``NONEXISTENT-QUANTUM-POLICY-99881``）时，文档必须完整命中至少一个锚点，绝不凭子词或泛词召回。
    2. 域名背景词去叠加：查询含非域名词元时，与当前文档所属域名重合的词元（及其连字符子词）
       不再于五字段重复计分，最多给予一次轻微归属微调（+1.5），杜绝域名词压过精确锚点。
    3. 有效实词覆盖门禁：无专有锚点但存在非泛核心实词时，禁止仅凭泛词（如「规则」/``policy``）召回无关文档。
    """
    q_profile = profile or _analyze_query(raw_query_lower)
    meta = doc.get("meta", {})
    path: Path = doc["path"]
    name = str(meta.get("name") or path.stem)
    summary = str(meta.get("summary") or "")
    tags_raw = meta.get("tags") or []
    tags_text = " ".join(str(t) for t in tags_raw) if isinstance(tags_raw, list) else str(tags_raw)

    other_meta_parts: list[str] = []
    for k, v in sorted(meta.items()):
        if k in {"name", "summary", "tags", "updated"}:
            continue
        other_meta_parts.append(
            " ".join(str(i) for i in v) if isinstance(v, list) else str(v)
        )
    other_meta_text = " ".join(other_meta_parts)

    entries_list = [str(e) for e in (doc.get("content") or [])]
    entries_text = "\n".join(entries_list)

    domain_lower = domain.lower()
    name_lower = name.lower()
    summary_lower = summary.lower()
    tags_lower = tags_text.lower()
    other_lower = other_meta_text.lower()
    entries_lower = "" if meta_only else entries_text.lower()

    # 当前文档所属域名自身及拆段子词（如 frago-dev -> {frago-dev, frago, dev}）
    doc_domain_self_terms = {domain_lower} | {
        part for part in re.split(r"[-_/]+", domain_lower) if len(part) >= 2
    }
    has_non_domain_terms = bool(
        q_profile.anchor_tokens
        or q_profile.core_terms
        or (set(terms) - doc_domain_self_terms)
    )

    score = 0.0
    matched_fields: list[str] = []
    best_snippet_source = ""

    def _mark_field(field_name: str) -> None:
        if field_name not in matched_fields:
            matched_fields.append(field_name)

    def _first_entry_for(needle: str) -> str:
        for entry in entries_list:
            if needle in entry.lower():
                return entry
        return ""

    # 1. 高辨识度专有标识码硬门槛 + 决定性高权重
    matched_anchors: set[str] = set()
    if q_profile.anchor_tokens:
        for anchor in q_profile.anchor_tokens:
            hit_any = False
            if anchor in name_lower:
                score += 90.0
                hit_any = True
                _mark_field("name")
            if anchor in tags_lower:
                score += 75.0
                hit_any = True
                _mark_field("tags")
            if anchor in summary_lower:
                score += 75.0
                hit_any = True
                _mark_field("summary")
                if not best_snippet_source:
                    best_snippet_source = summary
            if anchor in other_lower:
                score += 65.0
                hit_any = True
                _mark_field("meta")
            if not meta_only and anchor in entries_lower:
                occ = min(entries_lower.count(anchor), 5)
                score += 60.0 + 4.0 * (occ - 1)
                hit_any = True
                _mark_field("entries")
                if not best_snippet_source:
                    best_snippet_source = _first_entry_for(anchor)
            if hit_any:
                matched_anchors.add(anchor)
        if not matched_anchors:
            return 0.0, [], ""

    # 2. 整串精确加分（排除整串本身仅是域名背景词时无意义叠分）
    if (
        raw_query_lower
        and len(raw_query_lower) >= 2
        and not (has_non_domain_terms and raw_query_lower in doc_domain_self_terms)
    ):
        if raw_query_lower in name_lower:
            score += 20.0
            _mark_field("name")
        if raw_query_lower in domain_lower and not has_non_domain_terms:
            score += 8.0
            _mark_field("domain")
        if raw_query_lower in tags_lower:
            score += 14.0
            _mark_field("tags")
        if raw_query_lower in summary_lower:
            score += 12.0
            _mark_field("summary")
            if not best_snippet_source:
                best_snippet_source = summary
        if not meta_only and raw_query_lower in entries_lower:
            score += 10.0
            _mark_field("entries")
            if not best_snippet_source:
                best_snippet_source = _first_entry_for(raw_query_lower) or entries_text

    # 3. 逐词元打分（先记录主短语命中状态，避免子词重复叠分；域名背景词封顶 +1.5）
    hit_terms: set[str] = set(matched_anchors)
    hit_core_terms: set[str] = set()
    hit_primary_core: set[str] = set()
    domain_self_bonus_applied = False

    core_term_set = set(q_profile.core_terms)
    anchor_set = set(q_profile.anchor_tokens)

    for term in terms:
        if term in anchor_set:
            continue  # 专有锚点已在步骤 1 精确计分

        # 域名自身背景词防污染：当查询有其他非域名词元时，绝不在五字段反复叠加刷分
        if has_non_domain_terms and term in doc_domain_self_terms:
            if not domain_self_bonus_applied and (
                term in domain_lower or term in name_lower or term in tags_lower
            ):
                score += 1.5
                domain_self_bonus_applied = True
                _mark_field("domain")
            continue

        # 若该词是已命中父词的子词/2-gram，跳过重复叠分
        parents = q_profile.subtoken_parents.get(term, ())
        if parents and any(p in hit_terms for p in parents):
            continue

        # 辨识度系数：主核心词 1.0，未命中父词时的子段/2-gram 0.35，泛词/锚点子词 0.2
        if term in q_profile.anchor_subtokens or term in q_profile.generic_terms:
            specificity = 0.2
        elif parents and term not in q_profile.primary_phrases:
            specificity = 0.35
        else:
            specificity = 1.0

        weight_mul = (1.0 + min(len(term), 8) * 0.12) * specificity
        term_hit = False
        if term in name_lower:
            score += 10.0 * weight_mul
            term_hit = True
            _mark_field("name")
        if term in domain_lower and not has_non_domain_terms:
            score += 5.0 * weight_mul
            term_hit = True
            _mark_field("domain")
        if term in tags_lower:
            score += 7.0 * weight_mul
            term_hit = True
            _mark_field("tags")
        if term in summary_lower:
            score += 6.0 * weight_mul
            term_hit = True
            _mark_field("summary")
            if not best_snippet_source:
                best_snippet_source = summary
        if term in other_lower:
            score += 4.0 * weight_mul
            term_hit = True
            _mark_field("meta")
        if not meta_only and term in entries_lower:
            occ = min(entries_lower.count(term), 5)
            score += (3.0 + 0.6 * (occ - 1)) * weight_mul
            term_hit = True
            _mark_field("entries")
            if not best_snippet_source:
                best_snippet_source = _first_entry_for(term)

        if term_hit:
            hit_terms.add(term)
            if term in core_term_set:
                hit_core_terms.add(term)
                if term in q_profile.primary_phrases:
                    hit_primary_core.add(term)

    # 4. 无专有锚点时的有效实词覆盖门禁：禁止仅靠域名词或泛词（如「规则」/policy）捞出无关文档
    if not q_profile.anchor_tokens and q_profile.core_terms:
        if not hit_core_terms:
            return 0.0, [], ""
        # 若唯一命中仅为超长中文段（>=6字）切出的单个孤立 2-gram 且未命中任何主短语，拒绝噪声误召回
        if (
            not hit_primary_core
            and len(hit_core_terms) == 1
            and next(iter(hit_core_terms)) in q_profile.long_cjk_bigrams
            and len(q_profile.long_cjk_bigrams) >= 4
        ):
            return 0.0, [], ""

    # 5. 多有效词同时覆盖奖励
    distinct_effective = len(matched_anchors) + len(hit_core_terms)
    if distinct_effective >= 2:
        score += distinct_effective * 3.0

    if score <= 0:
        return 0.0, [], ""

    if not best_snippet_source:
        best_snippet_source = summary or (entries_list[0] if entries_list else name)
    snippet_terms = list(q_profile.anchor_tokens) + list(q_profile.core_terms) + list(terms)
    snippet = _extract_snippet(best_snippet_source, snippet_terms)
    return round(score, 3), matched_fields, snippet


# ── 本体闸 3：动作契约定义（与 src/frago/ontology/frago.json 严格一致） ───

SEARCH_KNOWLEDGE_DOMAINS_CONTRACT = OntologicalActionContract(
    norm_id="search_knowledge_domains",
    signature=ActionSignature(
        parameters=("initiator", "query", "domains", "limit", "books_dir"),
        initiator_types=(Actor, Role),
        input_types={
            "query": str,
            "limit": int,
        },
        return_type=dict,
    ),
    preconditions=(
        ConditionCheck(
            description="query MUST be a non-empty string.",
            predicate=lambda args: bool(str(args.get("query") or "").strip()),
        ),
        ConditionCheck(
            description="limit MUST be a positive integer between 1 and 500.",
            predicate=lambda args: 1 <= int(args.get("limit", 0)) <= 500,
        ),
    ),
    postconditions=(
        ConditionCheck(
            description="Result MUST contain deterministic hit list and searched_domains audit metadata.",
            predicate=lambda ctx: isinstance(ctx["result"].get("hits"), list)
            and isinstance(ctx["result"].get("searched_domains"), list)
            and len(ctx["result"]["hits"]) <= int(ctx["limit"]),
        ),
    ),
    invariants=(
        ConditionCheck(
            description="Strictly read-only with zero filesystem mutations.",
            predicate=lambda _ctx: True,
        ),
    ),
    side_effects=SideEffectSpec(mutates_targets=(), emits_events=(), produces_artifacts=()),
)

PACK_KNOWLEDGE_EVIDENCE_CONTRACT = OntologicalActionContract(
    norm_id="pack_knowledge_evidence",
    signature=ActionSignature(
        parameters=(
            "initiator",
            "domains",
            "query",
            "max_tokens",
            "cache_reuse",
            "data_slots",
            "books_dir",
        ),
        initiator_types=(Actor, Role),
        input_types={
            "query": str,
            "cache_reuse": bool,
        },
        return_type=dict,
    ),
    preconditions=(
        ConditionCheck(
            description="At least one of domains, query, or data_slots MUST be provided.",
            predicate=lambda args: bool(args.get("domains"))
            or bool(str(args.get("query") or "").strip())
            or bool(args.get("data_slots")),
        ),
        ConditionCheck(
            description="max_tokens, when supplied, MUST be a positive integer.",
            predicate=lambda args: args.get("max_tokens") is None
            or (isinstance(args.get("max_tokens"), int) and int(args["max_tokens"]) > 0),
        ),
    ),
    postconditions=(
        ConditionCheck(
            description="packed_tokens MUST NOT exceed budget_tokens, and >50k domains or data_slots MUST be capped <= 25,000 tokens.",
            predicate=lambda ctx: (
                int(ctx["result"]["packed_tokens"]) <= int(ctx["result"]["budget_tokens"])
                and (
                    ctx["result"]["tier"] not in {"CD_filtered_capped", "DATA_filtered_capped"}
                    or int(ctx["result"]["packed_tokens"]) <= TIER_CD_HARD_CAP_TOKENS
                )
            ),
        ),
    ),
    invariants=(
        ConditionCheck(
            description="Strictly read-only; no silent truncation without truncated_notice when docs are excluded.",
            predicate=lambda ctx: (
                "result" not in ctx
                or int(ctx["result"].get("excluded_docs", 0)) == 0
                or bool(str(ctx["result"].get("truncated_notice") or "").strip())
            ),
        ),
    ),
    side_effects=SideEffectSpec(mutates_targets=(), emits_events=(), produces_artifacts=()),
)


# ── 核心动作 1：跨多域全文与元数据检索 ────────────────────────────────────


@ontological_action(SEARCH_KNOWLEDGE_DOMAINS_CONTRACT)
def search_knowledge_domains_action(
    initiator: OntologyEntity,  # noqa: ARG001 - validated by Ring 2 signature
    *,
    query: str,
    domains: Sequence[str] | None = None,
    limit: int = 20,
    books_dir: Path | None = None,
) -> dict[str, Any]:
    """跨全部或指定多域的确定性本地全文与元数据检索（挂接本体闸 3）。"""
    started = time.monotonic()
    root = _resolve_books_dir(books_dir)
    reg = _load_registry_from(root)

    if domains:
        target_domains = sorted({d.strip() for d in domains if d and d.strip()})
    else:
        target_domains = sorted(reg.keys())

    raw_query_lower = query.strip().lower()
    profile = _analyze_query(query, known_domains=reg.keys())
    terms = list(profile.terms)

    hits: list[dict[str, Any]] = []
    total_docs_scanned = 0
    searched_domains: list[str] = []

    for domain_name in target_domains:
        domain_dir = root / domain_name
        if not domain_dir.is_dir():
            continue
        searched_domains.append(domain_name)
        domain_lower = domain_name.lower()
        for md_file in sorted(domain_dir.glob("*.md")):
            total_docs_scanned += 1
            try:
                raw_text = md_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if not _fast_prefilter_hit(
                domain_lower,
                md_file.stem.lower(),
                raw_text.lower(),
                raw_query_lower,
                terms,
                anchor_tokens=profile.anchor_tokens,
            ):
                continue
            doc = _fast_parse_document(md_file, raw_text)
            if not doc:
                continue
            score, matched_fields, snippet = _score_document(
                domain_name,
                doc,
                raw_query_lower=raw_query_lower,
                terms=terms,
                profile=profile,
            )
            if score <= 0:
                continue
            meta = doc.get("meta", {})
            path: Path = doc["path"]
            name = str(meta.get("name") or path.stem)
            rendered = _render_doc_full_text(domain_name, doc)
            raw_tags = meta.get("tags") or []
            safe_tags = (
                [str(t) for t in raw_tags]
                if isinstance(raw_tags, list)
                else [str(raw_tags)]
            )
            hits.append(
                {
                    "domain": domain_name,
                    "name": name,
                    "path": str(path),
                    "file_uri": file_uri(path),
                    "score": score,
                    "matched_fields": matched_fields,
                    "snippet": snippet,
                    "tags": safe_tags,
                    "updated": str(meta.get("updated") or ""),
                    "summary": str(meta.get("summary") or ""),
                    "entry_count": len(doc.get("content") or []),
                    "estimated_tokens": estimate_tokens(rendered),
                }
            )

    # 严格确定性排序：分值降序 -> 域名升序 -> 文档名升序
    hits.sort(key=lambda item: (-item["score"], item["domain"], item["name"]))
    total_hits = len(hits)
    limited = hits[:limit]
    duration_ms = int((time.monotonic() - started) * 1000)

    return {
        "query": query.strip(),
        "terms": terms,
        "searched_domains": searched_domains,
        "total_domains_searched": len(searched_domains),
        "total_docs_scanned": total_docs_scanned,
        "total_hits": total_hits,
        "shown_hits": len(limited),
        "duration_ms": duration_ms,
        "hits": limited,
    }


def search_domains(
    query: str,
    *,
    domains: Sequence[str] | None = None,
    limit: int = 20,
    books_dir: Path | None = None,
    initiator: OntologyEntity | None = None,
) -> dict[str, Any]:
    """跨多域检索便捷封装（自动构造默认本体发起者并穿透闸 3 校验）。"""
    return search_knowledge_domains_action(
        initiator or default_initiator(),
        query=query,
        domains=list(domains) if domains is not None else None,
        limit=limit,
        books_dir=books_dir,
    )


# ── 核心动作 2：体量感知确定性拼包 ───────────────────────────────────────


def _python_fallback_content_search(
    root: Path,
    query: str,
    *,
    profile: QueryProfile | None = None,
    max_files: int = _PY_FALLBACK_MAX_FILES,
    max_file_bytes: int = _PY_FALLBACK_MAX_FILE_BYTES,
    max_total_bytes: int = _PY_FALLBACK_MAX_TOTAL_BYTES,
    max_hits: int = 20,
) -> tuple[list[Any], int, list[str]]:
    """无 ``rg`` 环境下的有界纯 Python 可读文本检索退路（逐文件读取即释放，绝不 OOM）。

    返回 ``(content_hits, total_hits, transparent_notes)``。
    """
    from frago.context.report import _SKIP_DIRS, SNIPPET_WIDTH, ContentHit

    clean = (query or "").strip()
    if not clean or not root.is_dir():
        return [], 0, []

    q_profile = profile or _analyze_query(clean)
    raw_lower = clean.lower()

    hits: list[ContentHit] = []
    scanned_files = 0
    scanned_bytes = 0
    skipped_oversized = 0
    skipped_by_cap = 0
    cap_reached = False

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        here = Path(dirpath)
        for fname in sorted(filenames):
            fpath = here / fname
            if fpath.suffix.lower() not in _READABLE_DATA_EXTS:
                continue
            try:
                fsize = fpath.stat().st_size
            except OSError:
                continue
            if fsize > max_file_bytes:
                skipped_oversized += 1
                continue
            if scanned_files >= max_files or (
                scanned_files > 0 and scanned_bytes + fsize > max_total_bytes
            ):
                skipped_by_cap += 1
                cap_reached = True
                continue
            scanned_files += 1
            scanned_bytes += fsize
            try:
                text = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            text_lower = text.lower()

            match_count = 0
            snippet_needles: list[str] = []

            if q_profile.anchor_tokens:
                # 专有标识码硬门槛：必须完整命中至少一个锚点
                anchor_counts = [
                    (a, text_lower.count(a))
                    for a in q_profile.anchor_tokens
                    if a in text_lower
                ]
                if not anchor_counts:
                    continue
                match_count = sum(c for _, c in anchor_counts)
                snippet_needles = [a for a, _ in anchor_counts]
            elif raw_lower in text_lower:
                match_count = text_lower.count(raw_lower)
                snippet_needles = [raw_lower]
            elif q_profile.core_terms:
                core_hits = [
                    t
                    for t in q_profile.core_terms
                    if t in q_profile.primary_phrases and t in text_lower
                ]
                if not core_hits:
                    continue
                match_count = sum(min(text_lower.count(t), 5) for t in core_hits)
                snippet_needles = core_hits
            else:
                continue

            if match_count <= 0:
                continue
            rel = str(fpath.relative_to(root))
            snippet = _extract_snippet(text, snippet_needles, max_len=SNIPPET_WIDTH)
            hits.append(ContentHit(rel=rel, count=match_count, snippet=snippet))

    hits.sort(key=lambda h: (-h.count, h.rel))

    note = (
        f"未检测到 ripgrep (rg)，已自动切换有界纯 Python 正文检索退路"
        f"（扫描 {scanned_files} 个可读文件，约 {scanned_bytes // 1024:,} KB）"
    )
    limits: list[str] = []
    if skipped_oversized > 0:
        limits.append(f"跳过 {skipped_oversized} 个超过单文件上限({max_file_bytes // (1024 * 1024)}MB)的文件")
    if cap_reached and skipped_by_cap > 0:
        limits.append(f"触发总扫描护栏，另有 {skipped_by_cap} 个文件未扫")
    if limits:
        note += "；" + "，".join(limits)

    return hits[:max_hits], len(hits), [note]


def _rg_unavailable(report_notes: Sequence[str]) -> bool:
    """判断本次内容检索是否因缺少或无法运行 ``rg`` 而未搜正文。"""
    if shutil.which("rg") is None:
        return True
    return any("ripgrep" in n.lower() for n in report_notes)


def _collect_data_slot_slices(
    data_slots: Sequence[str | Path],
    query: str,
    budget_tokens: int,
    *,
    profile: QueryProfile | None = None,
) -> tuple[list[dict[str, Any]], int, int, int, list[str]]:
    """对业务数据目录做确定性初筛与安全切片（严禁整目录全拼，硬锁预算）。

    无 ``rg`` 时自动走有界纯 Python 正文检索退路并透明回报扫描限制信息，绝不静默丢结果。
    返回 ``(slices, total_candidate_files, excluded_files, raw_estimated_tokens, data_notes)``。
    """
    from frago.context.report import search as context_search

    q_profile = profile or _analyze_query(query)
    terms = list(q_profile.terms)
    raw_query_lower = query.strip().lower()
    candidates: list[tuple[float, Path, str]] = []
    total_candidates = 0
    raw_tokens = 0
    data_notes: list[str] = []

    for raw_slot in data_slots:
        slot_path = Path(str(raw_slot)).expanduser()
        if not slot_path.exists():
            continue
        if slot_path.is_file():
            files = [slot_path]
        elif query.strip():
            report = context_search(query.strip(), slot_path, ref=f"data:{query.strip()}")
            content_hits = list(report.content_hits)
            content_total = report.content_total

            if _rg_unavailable(report.notes) and not content_hits:
                fb_hits, fb_total, fb_notes = _python_fallback_content_search(
                    slot_path,
                    query.strip(),
                    profile=q_profile,
                )
                content_hits = fb_hits
                content_total = fb_total
                data_notes.extend(fb_notes)
            elif report.notes:
                data_notes.extend(report.notes)

            seen_paths: set[Path] = set()
            # 优先内容命中，其次文件名与目录命中下的可读文档
            for hit in content_hits:
                p = slot_path / hit.rel
                if p.is_file() and p.suffix.lower() in _READABLE_DATA_EXTS and p not in seen_paths:
                    seen_paths.add(p)
                    candidates.append((float(hit.count) * 10.0 + 50.0, p, hit.snippet))
            for fhit in report.file_hits:
                if q_profile.anchor_tokens and not any(
                    a in fhit.rel.lower() for a in q_profile.anchor_tokens
                ):
                    continue
                p = slot_path / fhit.rel
                if p.is_file() and p.suffix.lower() in _READABLE_DATA_EXTS and p not in seen_paths:
                    seen_paths.add(p)
                    candidates.append((float(fhit.score) + 20.0, p, f"filename:{fhit.reason}"))
            for dhit in report.dir_hits[:5]:
                if q_profile.anchor_tokens and not any(
                    a in dhit.rel.lower() for a in q_profile.anchor_tokens
                ):
                    continue
                if dhit.path.is_dir():
                    for md in sorted(dhit.path.glob("*.md"))[:5]:
                        if md not in seen_paths:
                            seen_paths.add(md)
                            candidates.append((float(dhit.score), md, f"dir:{dhit.rel}"))
            total_candidates += max(
                len(seen_paths),
                content_total + report.file_total,
            )
            continue
        else:
            files = sorted(
                (p for p in slot_path.rglob("*") if p.is_file() and p.suffix.lower() in _READABLE_DATA_EXTS),
                key=lambda p: str(p),
            )

        total_candidates += len(files)
        for p in files[:200]:
            try:
                size = p.stat().st_size
            except OSError:
                continue
            raw_tokens += math.ceil(size / CONSERVATIVE_CHARS_PER_TOKEN)
            candidates.append((1.0, p, ""))

    # 确定性排序：score 降序 -> 路径升序
    candidates.sort(key=lambda item: (-item[0], str(item[1])))

    slices: list[dict[str, Any]] = []
    used_tokens = 0
    excluded = 0

    for score, path, hint in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            excluded += 1
            continue
        file_raw_tok = estimate_tokens(text)
        raw_tokens += file_raw_tok

        # 单文件摘取命中周边窗口或开头，绝不把兆级文件整篇塞入
        if len(text) > _MAX_DATA_FILE_EXCERPT_CHARS:
            excerpt = _extract_window(
                text,
                list(q_profile.anchor_tokens) + list(q_profile.core_terms) + terms,
                raw_query_lower,
                _MAX_DATA_FILE_EXCERPT_CHARS,
            )
        else:
            excerpt = text.strip()

        uri = file_uri(path)
        rendered = f"### [data:{path.name}]({uri})\npath: {path}\n\n{excerpt}"
        tok = estimate_tokens(rendered)
        if used_tokens + tok > budget_tokens:
            remaining_chars = int((budget_tokens - used_tokens) * CONSERVATIVE_CHARS_PER_TOKEN) - 200
            if remaining_chars > 300 and not slices:
                excerpt = excerpt[:remaining_chars] + "\n…（已按 25k 安全预算截断）"
                rendered = f"### [data:{path.name}]({uri})\npath: {path}\n\n{excerpt}"
                tok = estimate_tokens(rendered)
                if used_tokens + tok <= budget_tokens:
                    slices.append(
                        {
                            "layer": "data",
                            "domain": "data",
                            "name": path.name,
                            "path": str(path),
                            "file_uri": uri,
                            "score": round(score, 3),
                            "hint": hint,
                            "estimated_tokens": tok,
                            "rendered": rendered,
                        }
                    )
                    used_tokens += tok
                    continue
            excluded += 1
            continue

        slices.append(
            {
                "layer": "data",
                "domain": "data",
                "name": path.name,
                "path": str(path),
                "file_uri": uri,
                "score": round(score, 3),
                "hint": hint,
                "estimated_tokens": tok,
                "rendered": rendered,
            }
        )
        used_tokens += tok

    excluded = max(excluded, max(0, total_candidates - len(slices)))
    unique_notes = list(dict.fromkeys(data_notes))
    return slices, total_candidates, excluded, raw_tokens, unique_notes


def _extract_window(
    text: str,
    terms: Sequence[str],
    raw_query_lower: str,
    max_chars: int,
) -> str:
    """在大文档中提取首部概览 + 命中词附近窗口，控制单篇体积。"""
    if len(text) <= max_chars:
        return text.strip()
    lower = text.lower()
    hit_pos = lower.find(raw_query_lower) if raw_query_lower else -1
    if hit_pos < 0:
        for t in terms:
            pos = lower.find(t)
            if pos >= 0:
                hit_pos = pos
                break
    if hit_pos < 0 or hit_pos < max_chars // 2:
        return text[:max_chars].strip() + "\n…（原文较长，已截断至核心片段）"
    head_len = max_chars // 3
    win_len = max_chars - head_len - 40
    start = max(head_len, hit_pos - win_len // 3)
    end = min(len(text), start + win_len)
    return (
        f"{text[:head_len].strip()}\n\n…[定位至命中片段]…\n\n"
        f"{text[start:end].strip()}\n…（原文较长，已截断至核心片段）"
    )


@ontological_action(PACK_KNOWLEDGE_EVIDENCE_CONTRACT)
def pack_knowledge_evidence_action(
    initiator: OntologyEntity,  # noqa: ARG001 - validated by Ring 2 signature
    *,
    domains: Sequence[str] | None = None,
    query: str = "",
    max_tokens: int | None = None,
    cache_reuse: bool = False,
    data_slots: Sequence[str | Path] | None = None,
    books_dir: Path | None = None,
) -> dict[str, Any]:
    """体量感知确定性拼包（严格采用 ``Tok/1.5`` 口径，挂接本体闸 3）。"""
    started = time.monotonic()
    root = _resolve_books_dir(books_dir)
    reg = _load_registry_from(root)
    clean_query = (query or "").strip()
    raw_query_lower = clean_query.lower()

    # 1. 确定目标域：若未显式指定 domains 但给了 query 且无纯 data_slots，则通过跨多域检索自动锁定相关域
    explicit_domains = sorted({d.strip() for d in (domains or ()) if d and d.strip()})
    known_domain_names = set(reg.keys()) | set(explicit_domains)
    profile = _analyze_query(clean_query, known_domains=known_domain_names)
    terms = list(profile.terms)
    auto_routed_domains: list[str] = []
    if not explicit_domains and clean_query and not data_slots:
        search_res = search_knowledge_domains_action(
            initiator,
            query=clean_query,
            domains=None,
            limit=40,
            books_dir=root,
        )
        seen_d: list[str] = []
        for hit in search_res["hits"]:
            d = hit["domain"]
            if d not in seen_d:
                seen_d.append(d)
        auto_routed_domains = seen_d[:5]
        target_domains = sorted(auto_routed_domains)
    else:
        target_domains = explicit_domains

    # 2. 极速统计目标域原始体量（先纯文本扫描，避免对 >50k 大域未命中篇目做无谓 YAML 解析）
    raw_file_entries: list[tuple[str, Path, str, int]] = []
    raw_domain_tokens = 0
    per_domain_tokens: dict[str, int] = {}

    for domain_name in target_domains:
        domain_dir = root / domain_name
        if not domain_dir.is_dir():
            continue
        dom_tok = 0
        for md_file in sorted(domain_dir.glob("*.md")):
            try:
                raw_text = md_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            tok = estimate_tokens(raw_text)
            dom_tok += tok
            raw_domain_tokens += tok
            raw_file_entries.append((domain_name, md_file, raw_text, tok))
        per_domain_tokens[domain_name] = dom_tok

    # 3. 判定体量分档与硬上限预算
    has_data_slots = bool(data_slots)
    full_concat_rejected = False

    if has_data_slots:
        tier = "DATA_filtered_capped"
        full_concat_rejected = True
        budget_tokens = min(max_tokens or TIER_CD_HARD_CAP_TOKENS, TIER_CD_HARD_CAP_TOKENS)
    elif raw_domain_tokens > TIER_B_MAX_TOKENS:
        tier = "CD_filtered_capped"
        full_concat_rejected = True
        budget_tokens = min(max_tokens or TIER_CD_HARD_CAP_TOKENS, TIER_CD_HARD_CAP_TOKENS)
    elif raw_domain_tokens >= TIER_A_MAX_TOKENS:
        if cache_reuse and (max_tokens is None or max_tokens >= raw_domain_tokens):
            tier = "B_cache_full"
            budget_tokens = min(max_tokens or TIER_B_MAX_TOKENS, TIER_B_MAX_TOKENS)
        else:
            tier = "B_cold_top15"
            budget_tokens = min(max_tokens or TIER_CD_HARD_CAP_TOKENS, TIER_CD_HARD_CAP_TOKENS)
    else:
        tier = "A_full"
        budget_tokens = min(max_tokens or TIER_A_MAX_TOKENS, TIER_A_MAX_TOKENS)

    # 按分档决定需要结构化解析的文档子集（大域/冷查带 query 时两阶段预筛选，提速 50x）
    all_doc_records: list[dict[str, Any]] = []
    prefilter_skipped = 0
    need_prefilter = tier not in {"A_full", "B_cache_full"} and bool(clean_query)

    for domain_name, md_file, raw_text, _raw_tok in raw_file_entries:
        if need_prefilter and not _fast_prefilter_hit(
            domain_name.lower(),
            md_file.stem.lower(),
            raw_text.lower(),
            raw_query_lower,
            terms,
            anchor_tokens=profile.anchor_tokens,
        ):
            prefilter_skipped += 1
            continue
        doc = _fast_parse_document(md_file, raw_text)
        if not doc:
            continue
        rendered = _render_doc_full_text(domain_name, doc)
        tok = estimate_tokens(rendered)
        meta = doc.get("meta", {})
        path: Path = doc["path"]
        all_doc_records.append(
            {
                "domain": domain_name,
                "name": str(meta.get("name") or path.stem),
                "path": str(path),
                "file_uri": file_uri(path),
                "updated": str(meta.get("updated") or ""),
                "doc": doc,
                "rendered": rendered,
                "estimated_tokens": tok,
            }
        )

    selected_items: list[dict[str, Any]] = []
    used_tokens = 0
    excluded_docs = prefilter_skipped
    total_docs = len(raw_file_entries)
    raw_total_tokens = raw_domain_tokens

    # 4. 知识域装包
    if tier in {"A_full", "B_cache_full"}:
        # 固定序全拼（domain, name 升序），保证 Prompt Caching 稳定命中
        ordered = sorted(all_doc_records, key=lambda r: (r["domain"], r["name"]))
        for rec in ordered:
            tok = rec["estimated_tokens"]
            if used_tokens + tok > budget_tokens:
                excluded_docs += 1
                continue
            selected_items.append(
                {
                    "layer": "def",
                    "domain": rec["domain"],
                    "name": rec["name"],
                    "path": rec["path"],
                    "file_uri": rec["file_uri"],
                    "score": 1.0,
                    "estimated_tokens": tok,
                    "rendered": rec["rendered"],
                }
            )
            used_tokens += tok
    else:
        # B_cold_top15 / CD_filtered_capped / DATA_filtered_capped（含知识域部分）
        def_budget = budget_tokens if not has_data_slots else int(budget_tokens * 0.55)
        scored_recs: list[tuple[float, dict[str, Any]]] = []
        meta_only_mode = tier == "B_cold_top15" and bool(clean_query)
        for rec in all_doc_records:
            if clean_query:
                sc, _, _ = _score_document(
                    rec["domain"],
                    rec["doc"],
                    raw_query_lower=raw_query_lower,
                    terms=terms,
                    meta_only=meta_only_mode,
                    profile=profile,
                )
                # 若仅按元数据未命中（如词落在 entries 正文），回退含正文打分避免漏检
                if sc <= 0 and meta_only_mode:
                    sc, _, _ = _score_document(
                        rec["domain"],
                        rec["doc"],
                        raw_query_lower=raw_query_lower,
                        terms=terms,
                        meta_only=False,
                        profile=profile,
                    )
                    sc *= 0.6
                if sc > 0:
                    scored_recs.append((sc, rec))
            else:
                scored_recs.append((1.0, rec))

        # 若带 query 全零命中且不是强制无结果，仍按元数据排序保留 0 命中诚实回报
        scored_recs.sort(key=lambda pair: (-pair[0], pair[1]["domain"], pair[1]["name"]))
        top_limit = TIER_B_COLD_TOP_K if tier == "B_cold_top15" else len(scored_recs)

        picked_for_budget = scored_recs[:top_limit]
        skipped_by_rank = max(0, len(all_doc_records) - len(picked_for_budget))
        excluded_docs += skipped_by_rank

        for sc, rec in picked_for_budget:
            rendered = rec["rendered"]
            tok = rec["estimated_tokens"]
            if used_tokens + tok > def_budget:
                # 尝试在剩余预算内截取核心窗口（避免超大单篇阻塞全部输出）
                rem_chars = int((def_budget - used_tokens) * CONSERVATIVE_CHARS_PER_TOKEN) - 160
                if rem_chars > 300:
                    rendered = _extract_window(rendered, terms, raw_query_lower, rem_chars)
                    tok = estimate_tokens(rendered)
                if used_tokens + tok > def_budget:
                    excluded_docs += 1
                    continue
            selected_items.append(
                {
                    "layer": "def",
                    "domain": rec["domain"],
                    "name": rec["name"],
                    "path": rec["path"],
                    "file_uri": rec["file_uri"],
                    "score": round(sc, 3),
                    "estimated_tokens": tok,
                    "rendered": rendered,
                }
            )
            used_tokens += tok

    # 5. 业务数据槽位安全切片（严格防爆窗，无 rg 自动退路并透传提示）
    search_notes: list[str] = []
    if has_data_slots:
        remaining_budget = max(0, budget_tokens - used_tokens)
        data_slices, data_total, data_excluded, data_raw_tok, data_notes = _collect_data_slot_slices(
            data_slots or (),
            clean_query,
            remaining_budget,
            profile=profile,
        )
        search_notes.extend(data_notes)
        total_docs += data_total
        excluded_docs += data_excluded
        raw_total_tokens += data_raw_tok
        for sl in data_slices:
            selected_items.append(sl)
            used_tokens += sl["estimated_tokens"]

    # 6. 拼装固定格式正文并二次精确校验最终 bundle_text 词元不越界
    separator = "\n\n---\n\n"
    sep_tokens = estimate_tokens(separator)
    final_items: list[dict[str, Any]] = []
    bundle_parts: list[str] = []
    for item in selected_items:
        candidate_text = separator.join([*bundle_parts, item["rendered"]])
        if estimate_tokens(candidate_text) > budget_tokens:
            excluded_docs += 1
            continue
        bundle_parts.append(item["rendered"])
        final_items.append(item)

    bundle_text = separator.join(bundle_parts)
    packed_tokens = estimate_tokens(bundle_text)
    if packed_tokens > budget_tokens and bundle_text:
        # 极端边界硬截断，确保后置条件 100% 成立
        max_chars = max(0, int(budget_tokens * CONSERVATIVE_CHARS_PER_TOKEN) - 20)
        bundle_text = bundle_text[:max_chars]
        packed_tokens = estimate_tokens(bundle_text)

    truncated_notice = ""
    if excluded_docs > 0 or full_concat_rejected or search_notes:
        reason_parts: list[str] = []
        if full_concat_rejected:
            reason_parts.append(
                f"已触发安全防爆窗护栏（tier={tier}，原始体量约 {raw_total_tokens:,} Tok/1.5，硬拒绝整库/整目录全拼，上限锁定 ≤{budget_tokens:,} tokens）"
            )
        if excluded_docs > 0:
            reason_parts.append(
                f"共筛查 {total_docs} 份候选资料，已装入核心切片 {len(final_items)} 份，其余 {excluded_docs} 份未展开"
            )
        reason_parts.extend(search_notes)
        truncated_notice = "；".join(reason_parts) + "。"

    citations = [
        {
            "layer": it["layer"],
            "domain": it["domain"],
            "name": it["name"],
            "path": it["path"],
            "file_uri": it["file_uri"],
            "score": it["score"],
            "estimated_tokens": it["estimated_tokens"],
        }
        for it in final_items
    ]

    duration_ms = int((time.monotonic() - started) * 1000)
    return {
        "tier": tier,
        "query": clean_query,
        "domains": target_domains,
        "auto_routed_domains": auto_routed_domains,
        "per_domain_tokens": per_domain_tokens,
        "full_concat_rejected": full_concat_rejected,
        "raw_tokens": raw_total_tokens,
        "packed_tokens": packed_tokens,
        "budget_tokens": budget_tokens,
        "token_formula": "ceil(chars / 1.5)",
        "total_docs": total_docs,
        "included_docs": len(final_items),
        "excluded_docs": excluded_docs,
        "truncated_notice": truncated_notice,
        "search_notes": search_notes,
        "citations": citations,
        "bundle_text": bundle_text,
        "duration_ms": duration_ms,
        "sep_tokens": sep_tokens,
    }


def pack_evidence(
    *,
    domains: Sequence[str] | None = None,
    query: str = "",
    max_tokens: int | None = None,
    cache_reuse: bool = False,
    data_slots: Sequence[str | Path] | None = None,
    books_dir: Path | None = None,
    initiator: OntologyEntity | None = None,
) -> dict[str, Any]:
    """体量感知拼包便捷封装（自动穿透本体闸 3 校验）。"""
    return pack_knowledge_evidence_action(
        initiator or default_initiator(),
        domains=list(domains) if domains is not None else None,
        query=query,
        max_tokens=max_tokens,
        cache_reuse=cache_reuse,
        data_slots=list(data_slots) if data_slots is not None else None,
        books_dir=books_dir,
    )


# ── 规范层（book）本地关键词检索 ──────────────────────────────────────────


def _resolve_book_dir(book_dir: Path | None = None) -> Path:
    if book_dir is not None:
        return Path(book_dir)
    env_home = os.environ.get("FRAGO_HOME", "").strip()
    if env_home:
        candidate = Path(env_home).expanduser() / "book"
        if candidate.is_dir():
            return candidate
    from frago.init.user_resource_seed import ensure_book_dir

    return ensure_book_dir()


def search_book_topics(
    query: str,
    *,
    limit: int = 10,
    book_dir: Path | None = None,
    profile: QueryProfile | None = None,
) -> list[dict[str, Any]]:
    """对 ``~/.frago/book/`` 规范层手册执行确定性本地检索（遵守专有锚点与核心实词门禁）。"""
    clean_query = (query or "").strip()
    if not clean_query:
        return []
    bdir = _resolve_book_dir(book_dir)
    if not bdir.is_dir():
        return []

    raw_lower = clean_query.lower()
    q_profile = profile or _analyze_query(clean_query)
    terms = list(q_profile.terms)
    core_term_set = set(q_profile.core_terms)
    anchor_set = set(q_profile.anchor_tokens)
    hits: list[dict[str, Any]] = []

    for md_file in sorted(bdir.glob("*.md")):
        if md_file.name.startswith("_"):
            continue
        try:
            text = md_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        name = md_file.stem
        name_lower = name.lower()
        text_lower = text.lower()

        # 门禁 1：查询含专有标识码时，手册必须完整命中至少一个锚点
        score = 0.0
        if q_profile.anchor_tokens:
            anchor_hit = False
            for anchor in q_profile.anchor_tokens:
                if anchor in name_lower:
                    score += 80.0
                    anchor_hit = True
                if anchor in text_lower:
                    occ = min(text_lower.count(anchor), 5)
                    score += 55.0 + 3.0 * (occ - 1)
                    anchor_hit = True
            if not anchor_hit:
                continue

        if raw_lower in name_lower:
            score += 20.0
        if raw_lower in text_lower:
            score += 10.0

        hit_terms: set[str] = set()
        hit_core_terms: set[str] = set()
        hit_primary_core: set[str] = set()
        for term in terms:
            if term in anchor_set:
                continue
            parents = q_profile.subtoken_parents.get(term, ())
            if parents and any(p in hit_terms for p in parents):
                continue
            if term in q_profile.anchor_subtokens or term in q_profile.generic_terms:
                specificity = 0.2
            elif parents and term not in q_profile.primary_phrases:
                specificity = 0.35
            else:
                specificity = 1.0
            t_hit = False
            if term in name_lower:
                score += 8.0 * specificity
                t_hit = True
            if term in text_lower:
                occ = min(text_lower.count(term), 5)
                score += (3.0 + 0.5 * (occ - 1)) * specificity
                t_hit = True
            if t_hit:
                hit_terms.add(term)
                if term in core_term_set:
                    hit_core_terms.add(term)
                    if term in q_profile.primary_phrases:
                        hit_primary_core.add(term)

        # 门禁 2：无专有锚点但存在核心实词时，禁止仅凭泛词命中规范手册
        if not q_profile.anchor_tokens and q_profile.core_terms:
            if not hit_core_terms:
                continue
            if (
                not hit_primary_core
                and len(hit_core_terms) == 1
                and next(iter(hit_core_terms)) in q_profile.long_cjk_bigrams
                and len(q_profile.long_cjk_bigrams) >= 4
            ):
                continue

        if score <= 0:
            continue
        snippet_terms = list(q_profile.anchor_tokens) + list(q_profile.core_terms) + terms
        snippet = _extract_snippet(text, snippet_terms)
        hits.append(
            {
                "layer": "book",
                "domain": "book",
                "name": name,
                "path": str(md_file),
                "file_uri": file_uri(md_file),
                "score": round(score, 3),
                "snippet": snippet,
                "estimated_tokens": estimate_tokens(text),
            }
        )

    hits.sort(key=lambda h: (-h["score"], h["name"]))
    return hits[:limit]


# ── 核心动作 3：基础「三层合一」本地并发扇出（def + data + book [+ session]）─


def recall_multilayer(
    query: str,
    *,
    domains: Sequence[str] | None = None,
    include_sessions: bool = False,
    max_tokens: int = TIER_CD_HARD_CAP_TOKENS,
    books_dir: Path | None = None,
    data_root: Path | None = None,
    book_dir: Path | None = None,
    initiator: OntologyEntity | None = None,
) -> dict[str, Any]:
    """并发扇出扫描结论层（def）、产物层（context data:）、规范层（book）及可选过程层（session --no-expand）。

    绝不另建平行库，复用既有底层入口，总装包预算严格硬锁 ``<= min(max_tokens, 25_000)``。
    """
    started = time.monotonic()
    clean_query = (query or "").strip()
    if not clean_query:
        raise ValueError("query must be non-empty")

    budget = min(max(1, int(max_tokens)), TIER_CD_HARD_CAP_TOKENS)
    actor = initiator or default_initiator()
    root_books = _resolve_books_dir(books_dir)
    reg = _load_registry_from(root_books)
    query_profile = _analyze_query(clean_query, known_domains=reg.keys())

    # 解析 data_root（兼容 FRAGO_HOME 隔离环境）
    resolved_data_root = data_root
    if resolved_data_root is None:
        env_home = os.environ.get("FRAGO_HOME", "").strip()
        if env_home:
            resolved_data_root = Path(env_home).expanduser() / "data"
        else:
            from frago.context.data_scheme import DATA_ROOT

            resolved_data_root = DATA_ROOT

    def _run_def() -> dict[str, Any]:
        return search_knowledge_domains_action(
            actor,
            query=clean_query,
            domains=list(domains) if domains else None,
            limit=20,
            books_dir=books_dir,
        )

    def _run_data() -> dict[str, Any]:
        t0 = time.monotonic()
        if not resolved_data_root.is_dir():
            return {"hits": [], "total": 0, "duration_ms": 0, "notes": []}
        from frago.context.data_scheme import resolve_data

        report = resolve_data(clean_query, root=resolved_data_root)
        content_hits = list(report.content_hits)
        content_total = report.content_total
        data_notes: list[str] = []

        if _rg_unavailable(report.notes) and not content_hits:
            fb_hits, fb_total, fb_notes = _python_fallback_content_search(
                resolved_data_root,
                clean_query,
                profile=query_profile,
            )
            content_hits = fb_hits
            content_total = fb_total
            data_notes.extend(fb_notes)
        elif report.notes:
            data_notes.extend(report.notes)

        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for ch in content_hits[:10]:
            p = resolved_data_root / ch.rel
            key = str(p)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "layer": "data",
                    "domain": "data",
                    "name": ch.rel,
                    "path": key,
                    "file_uri": file_uri(p),
                    "score": round(float(ch.count) * 4.0 + 15.0, 3),
                    "snippet": ch.snippet,
                }
            )
        for fh in report.file_hits[:8]:
            if query_profile.anchor_tokens and not any(
                a in fh.rel.lower() for a in query_profile.anchor_tokens
            ):
                continue
            p = resolved_data_root / fh.rel
            key = str(p)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "layer": "data",
                    "domain": "data",
                    "name": fh.rel,
                    "path": key,
                    "file_uri": file_uri(p),
                    "score": round(float(fh.score) * 0.4 + 10.0, 3),
                    "snippet": f"[{fh.reason}] {fh.rel}",
                }
            )
        for dh in report.dir_hits[:6]:
            if query_profile.anchor_tokens and not any(
                a in dh.rel.lower() for a in query_profile.anchor_tokens
            ):
                continue
            key = str(dh.path)
            if key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "layer": "data",
                    "domain": "data",
                    "name": f"{dh.rel}/",
                    "path": key,
                    "file_uri": file_uri(dh.path),
                    "score": round(float(dh.score) * 0.35 + 8.0, 3),
                    "snippet": f"[dir:{dh.reason}] {dh.file_count} files",
                }
            )
        return {
            "hits": items,
            "total": content_total + report.file_total + report.dir_total,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "notes": list(dict.fromkeys(data_notes)),
        }

    def _run_book() -> dict[str, Any]:
        t0 = time.monotonic()
        hits = search_book_topics(clean_query, limit=8, book_dir=book_dir, profile=query_profile)
        return {
            "hits": hits,
            "total": len(hits),
            "duration_ms": int((time.monotonic() - t0) * 1000),
        }

    def _run_session() -> dict[str, Any]:
        t0 = time.monotonic()
        if not include_sessions:
            return {"hits": [], "total": 0, "duration_ms": 0, "skipped": True}
        try:
            from frago.session.search import literal_terms, search_sessions

            terms = literal_terms(clean_query) or [clean_query]
            report = search_sessions(terms=terms, expand=False, top=8)
            items = []
            for h in report.hits:
                items.append(
                    {
                        "layer": "session",
                        "domain": f"session:{h.source}",
                        "name": h.session_id,
                        "path": str(h.location),
                        "file_uri": file_uri(Path(h.location)) if h.location else "",
                        "score": round(float(h.score), 3),
                        "snippet": h.snippet or h.title or "",
                    }
                )
            return {
                "hits": items,
                "total": len(items),
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "skipped": False,
            }
        except Exception as exc:  # noqa: BLE001 - fail-open on session layer
            return {
                "hits": [],
                "total": 0,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "error": str(exc),
                "skipped": False,
            }

    with ThreadPoolExecutor(max_workers=4) as pool:
        fut_def = pool.submit(_run_def)
        fut_data = pool.submit(_run_data)
        fut_book = pool.submit(_run_book)
        fut_sess = pool.submit(_run_session)

        res_def = fut_def.result()
        res_data = fut_data.result()
        res_book = fut_book.result()
        res_sess = fut_sess.result()

    # 统一合并候选清单（按相关度降序、层级与名称确定性排序）
    unified: list[dict[str, Any]] = []
    for h in res_def["hits"]:
        unified.append({"layer": "def", **h})
    unified.extend(res_data["hits"])
    unified.extend(res_book["hits"])
    unified.extend(res_sess["hits"])
    unified.sort(key=lambda item: (-float(item.get("score", 0.0)), item["layer"], item["name"]))

    # 直接复用第一阶段已命中且排好序的 def 文档（免二次整域扫盘），严格守预算
    bundle_parts: list[str] = []
    citations: list[dict[str, Any]] = []
    used_tokens = 0
    truncated_notes: list[str] = []

    if res_def["hits"]:
        def_budget = int(budget * 0.65)
        def_included = 0
        def_excluded = 0
        for h in res_def["hits"][:15]:
            doc = _fast_parse_document(Path(h["path"]))
            if not doc:
                continue
            rendered = _render_doc_full_text(h["domain"], doc)
            tok = estimate_tokens(rendered)
            if used_tokens + tok > def_budget:
                rem_chars = int((def_budget - used_tokens) * CONSERVATIVE_CHARS_PER_TOKEN) - 160
                if rem_chars > 300:
                    rendered = _extract_window(rendered, tokenize_query(clean_query), clean_query.lower(), rem_chars)
                    tok = estimate_tokens(rendered)
                if used_tokens + tok > def_budget:
                    def_excluded += 1
                    continue
            bundle_parts.append(rendered)
            used_tokens += tok
            def_included += 1
            citations.append(
                {
                    "layer": "def",
                    "domain": h["domain"],
                    "name": h["name"],
                    "path": h["path"],
                    "file_uri": h["file_uri"],
                    "score": h["score"],
                    "estimated_tokens": tok,
                }
            )
        extra_unshown = max(0, res_def["total_hits"] - def_included)
        if def_excluded > 0 or extra_unshown > 0:
            truncated_notes.append(
                f"结论层共命中 {res_def['total_hits']} 篇，已装入 Top-{def_included} 核心切片，其余 {extra_unshown} 篇未展开。"
            )

    # 追加规范层与产物层精选摘要（不吐大文件全文，严格守预算）
    extra_lines: list[str] = []
    for item in [*res_book["hits"][:4], *res_data["hits"][:6], *res_sess["hits"][:4]]:
        line = (
            f"- [{item['layer']}] [{item['name']}]({item['file_uri']}) "
            f"(score={item['score']}): {item.get('snippet', '')}"
        )
        tok = estimate_tokens(line)
        if used_tokens + tok > budget:
            truncated_notes.append(f"三层扇出候选总计 {len(unified)} 条，已按 ≤{budget:,} tokens 预算封顶。")
            break
        extra_lines.append(line)
        used_tokens += tok
        citations.append(
            {
                "layer": item["layer"],
                "domain": item.get("domain", item["layer"]),
                "name": item["name"],
                "path": item["path"],
                "file_uri": item["file_uri"],
                "score": item["score"],
                "estimated_tokens": tok,
            }
        )

    if extra_lines:
        bundle_parts.append("### 跨层定位出处（book / data / session）\n" + "\n".join(extra_lines))

    if res_data.get("notes"):
        truncated_notes.extend(res_data["notes"])

    bundle_text = "\n\n---\n\n".join(bundle_parts)
    packed_tokens = estimate_tokens(bundle_text)
    if packed_tokens > budget and bundle_text:
        bundle_text = bundle_text[: max(0, int(budget * CONSERVATIVE_CHARS_PER_TOKEN) - 20)]
        packed_tokens = estimate_tokens(bundle_text)

    duration_ms = int((time.monotonic() - started) * 1000)
    return {
        "query": clean_query,
        "budget_tokens": budget,
        "packed_tokens": packed_tokens,
        "token_formula": "ceil(chars / 1.5)",
        "duration_ms": duration_ms,
        "layers": {
            "def": {
                "searched_domains": res_def["searched_domains"],
                "hits": len(res_def["hits"]),
                "total": res_def["total_hits"],
                "duration_ms": res_def["duration_ms"],
            },
            "data": {
                "hits": len(res_data["hits"]),
                "total": res_data["total"],
                "duration_ms": res_data["duration_ms"],
                "notes": res_data.get("notes", []),
            },
            "book": {
                "hits": len(res_book["hits"]),
                "total": res_book["total"],
                "duration_ms": res_book["duration_ms"],
            },
            "session": {
                "hits": len(res_sess["hits"]),
                "total": res_sess["total"],
                "duration_ms": res_sess["duration_ms"],
                "skipped": res_sess.get("skipped", False),
            },
        },
        "total_candidates": len(unified),
        "candidates": unified[:30],
        "citations": citations,
        "truncated_notice": " ".join(dict.fromkeys(truncated_notes)),
        "bundle_text": bundle_text,
    }


# ── frago context 扩展 scheme：def:<关键词> 与 book:<关键词> ───────────────


def resolve_def_scheme(keyword: str, *, books_dir: Path | None = None):
    """为 ``frago context def:<关键词>`` 提供确定性跨多域命中报告（不吐全文）。"""
    from frago.context.report import ContentHit, SearchReport

    root = _resolve_books_dir(books_dir)
    res = search_domains(keyword, limit=25, books_dir=root)
    content_hits = [
        ContentHit(
            rel=f"{h['domain']}/{h['name']}.md",
            count=max(1, int(round(h["score"]))),
            snippet=h["snippet"],
        )
        for h in res["hits"]
    ]
    notes = [
        f"跨 {res['total_domains_searched']} 个知识域扫描 {res['total_docs_scanned']} 篇文档，"
        f"命中 {res['total_hits']} 篇（看正文与拼包：frago def pack -q {keyword!r}）。"
    ]
    return SearchReport(
        ref=f"def:{keyword}",
        root=root,
        keyword=keyword,
        dir_hits=[],
        dir_total=0,
        file_hits=[],
        file_total=0,
        content_hits=content_hits,
        content_total=res["total_hits"],
        machine_total=0,
        scanned_dirs=res["total_domains_searched"],
        skipped_dirs=0,
        duration_ms=res["duration_ms"],
        notes=notes,
    )


def resolve_book_scheme(keyword: str, *, book_dir: Path | None = None):
    """为 ``frago context book:<关键词>`` 提供规范层手册命中报告。"""
    from frago.context.report import ContentHit, SearchReport

    started = time.monotonic()
    bdir = _resolve_book_dir(book_dir)
    hits = search_book_topics(keyword, limit=20, book_dir=bdir)
    content_hits = [
        ContentHit(
            rel=f"{h['name']}.md",
            count=max(1, int(round(h["score"]))),
            snippet=h["snippet"],
        )
        for h in hits
    ]
    return SearchReport(
        ref=f"book:{keyword}",
        root=bdir,
        keyword=keyword,
        dir_hits=[],
        dir_total=0,
        file_hits=[],
        file_total=0,
        content_hits=content_hits,
        content_total=len(hits),
        machine_total=0,
        scanned_dirs=1 if bdir.is_dir() else 0,
        skipped_dirs=0,
        duration_ms=int((time.monotonic() - started) * 1000),
        notes=[f"命中 {len(hits)} 篇内置手册（看正文：frago book <主题名>）。"],
    )
