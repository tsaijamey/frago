"""阶段 5 门禁单测：标杆配方 frago_text_studio 并发版本锁（.lock + tmp + replace + base_rev/hash）与段落无损合并实测。"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load_fts_module():
    import os
    candidates = [
        Path.home() / ".frago/recipes/workflows/frago_text_studio/recipe.py",
    ]
    try:
        import pwd

        candidates.append(
            Path(pwd.getpwuid(os.getuid()).pw_dir)
            / ".frago/recipes/workflows/frago_text_studio/recipe.py"
        )
    except Exception:
        pass
    recipe_path = next((p for p in candidates if p.is_file()), None)
    if recipe_path is None:
        pytest.skip("本机未安装用户级 frago_text_studio 配方")
    runtime_dir = str(Path(__file__).resolve().parents[3] / "src/frago/recipes/runtime")
    if runtime_dir not in sys.path:
        sys.path.insert(0, runtime_dir)
    lines = recipe_path.read_text(encoding="utf-8").rstrip().splitlines()
    assert lines[-1].strip() == "FragoTextStudio.main()"
    mod = type(sys)("fts_phase5_test")
    mod.__file__ = str(recipe_path)
    exec(compile("\n".join(lines[:-1]), str(recipe_path), "exec"), mod.__dict__)
    return mod


def _make_studio(mod, tmp_path: Path, params: dict):
    class _Store:
        def __init__(self, root: Path):
            self.root = root

        def path(self, *parts: str) -> Path:
            return self.root.joinpath(*parts)

    class _TestStudio(mod.FragoTextStudio):
        store = _Store(tmp_path)
        data_dir = tmp_path
        is_visitor = False

        def warn(self, *_a, **_kw):
            return None

        def log(self, *_a, **_kw):
            return None

        def progress(self, *_a, **_kw):
            return None

        def publish(self, *_a, **_kw):
            return "http://127.0.0.1:8093/app/frago_text_studio/"

        def open_page(self, *_a, **_kw):
            return False

        def fail(self, msg):
            return RuntimeError(msg)

    studio = object.__new__(_TestStudio)
    studio.params = dict(params)
    return studio


def test_frago_text_studio_concurrent_edit_zero_overwrite(tmp_path: Path):
    """实测人在第 1 段修改的同时代理改第 3 段：盲覆盖被拒绝，三方合并与精准段落补丁零覆写丢字。"""
    mod = _load_fts_module()
    doc_id = "20261217-220500-concurrent-doc"
    base_content = "第一段原始文字。\n\n第二段原始文字。\n\n第三段原始文字。"

    # 1. 写入初始文档（rev=1）
    s_init = _make_studio(mod, tmp_path, {})
    doc = {
        "id": doc_id,
        "title": "并发测试",
        "draft": "",
        "content": base_content,
        "instruction": "",
        "state": "generated",
        "created": mod.now_iso(),
        "history": [],
    }
    s_init._write_doc(doc)
    rev1 = doc["rev"]
    hash1 = doc["content_hash"]
    assert rev1 == 1
    assert len(hash1) == 16

    # 2. 人类先修改第 1 段并保存（rev -> 2）
    human_content = "第一段人类刚刚改好的文字。\n\n第二段原始文字。\n\n第三段原始文字。"
    s_human = _make_studio(
        mod,
        tmp_path,
        {
            "mode": "save_content",
            "doc_id": doc_id,
            "content": human_content,
            "base_rev": rev1,
            "base_hash": hash1,
        },
    )
    res_human = s_human.mode_save_content()
    assert res_human["rev"] == 2
    assert (tmp_path / "docs" / doc_id / ".doc.lock").exists()

    # 3. 代理带着过期的 base_rev=1 且不给 base_content 试图整篇盲覆盖 -> 必须 CONFLICT 拒绝！
    agent_stale = "第一段原始文字。\n\n第二段原始文字。\n\n第三段代理盲改版本。"
    s_blind = _make_studio(
        mod,
        tmp_path,
        {
            "mode": "save_content",
            "doc_id": doc_id,
            "content": agent_stale,
            "base_rev": rev1,
        },
    )
    with pytest.raises(RuntimeError, match="CONFLICT"):
        s_blind.mode_save_content()

    # 磁盘上人类的第 1 段毫发无损
    assert s_init._read_doc(doc_id)["content"] == human_content

    # 4. 代理带着 base_rev=1 + base_content 修改第 3 段 -> 段落级三方无损合并成功，零丢字！
    s_merge = _make_studio(
        mod,
        tmp_path,
        {
            "mode": "save_content",
            "doc_id": doc_id,
            "content": agent_stale,
            "base_rev": rev1,
            "base_content": base_content,
        },
    )
    res_merge = s_merge.mode_save_content()
    assert res_merge["rev"] == 3
    assert res_merge["merged"] is True
    assert res_merge["changed_paragraphs"] == [2]
    final_content = s_init._read_doc(doc_id)["content"]
    assert "第一段人类刚刚改好的文字。" in final_content
    assert "第三段代理盲改版本。" in final_content

    # 5. 代理通过 paragraph_edits 精准改第 3 段 -> 同样完整保留人类第 1 段
    s_patch = _make_studio(
        mod,
        tmp_path,
        {
            "mode": "save_content",
            "doc_id": doc_id,
            "paragraph_edits": [{"index": 2, "text": "第三段精准补丁终稿。"}],
        },
    )
    res_patch = s_patch.mode_save_content()
    assert res_patch["rev"] == 4
    patched = s_init._read_doc(doc_id)["content"]
    assert "第一段人类刚刚改好的文字。" in patched
    assert "第三段精准补丁终稿。" in patched
