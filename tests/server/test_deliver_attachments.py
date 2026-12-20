"""Phase 8（spec 20260627 交付即核心）：交付层 drain 附件并逐条经 notify_recipe 投递。

覆盖：TaskLifecycle.deliver 把 outbox 制品作为独立 notify 调用发送（文本一条 +
每个附件一条）；image/file/dir 分别映射到 image_path / file_path（dir 先安全打 zip
并在投递结束后可靠清理暂存目录）；单文件受控只读放行参数 ``readable_files`` 传递。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from frago.server.services.task_lifecycle import TaskLifecycle


class _RecordingRunner:
    """记录每次 notify_recipe 调用的 params、readable_files 及运行期文件存在状态。"""

    calls: list[dict] = []
    readable_grants: list[list[Path]] = []
    zip_existed_during_run: list[bool] = []

    def run(self, recipe, params=None, secret_profile=None, readable_files=None):  # noqa: ARG002
        p = dict(params or {})
        type(self).calls.append(p)
        type(self).readable_grants.append(list(readable_files or []))
        if p.get("file_path", "").endswith(".zip"):
            type(self).zip_existed_during_run.append(Path(p["file_path"]).exists())
        return {"status": "ok"}


@pytest.fixture(autouse=True)
def _patch_runner(monkeypatch, tmp_path):
    _RecordingRunner.calls = []
    _RecordingRunner.readable_grants = []
    _RecordingRunner.zip_existed_during_run = []
    monkeypatch.setenv("FRAGO_OUTBOX_STAGING_DIR", str(tmp_path / "staging"))
    import frago.recipes.runner as runner_mod

    monkeypatch.setattr(runner_mod, "RecipeRunner", _RecordingRunner)
    monkeypatch.setattr(
        TaskLifecycle,
        "_resolve_channel_delivery",
        staticmethod(lambda _channel: ("fake_notify", None)),
    )


def test_text_plus_file_attachment_each_one_call(tmp_path):
    f = tmp_path / "report.md"
    f.write_text("data", encoding="utf-8")
    lc = TaskLifecycle()
    res = lc.deliver(
        "feishu",
        {"text": "done"},
        reply_context={"chat_id": "c1"},
        attachments=[{"kind": "file", "path": str(f)}],
    )
    assert res["status"] == "ok"
    assert res["text_delivered"] is True
    assert len(res["sent_attachments"]) == 1
    assert res["failed_attachments"] == []
    assert len(_RecordingRunner.calls) == 2
    # 第一条是文本正文。
    assert _RecordingRunner.calls[0]["text"] == "done"
    # 第二条是文件附件，并传递单文件真实路径只读授权。
    assert _RecordingRunner.calls[1]["file_path"] == str(f.resolve())
    assert _RecordingRunner.calls[1]["reply_context"] == {"chat_id": "c1"}
    assert _RecordingRunner.readable_grants[1] == [f.resolve()]


def test_image_attachment_uses_image_path(tmp_path):
    img = tmp_path / "chart.png"
    img.write_text("x", encoding="utf-8")
    res = TaskLifecycle().deliver(
        "feishu",
        {"text": "see chart"},
        attachments=[{"kind": "image", "path": str(img)}],
    )
    assert res["status"] == "ok"
    assert _RecordingRunner.calls[1]["image_path"] == str(img.resolve())
    assert _RecordingRunner.readable_grants[1] == [img.resolve()]


def test_dir_attachment_zipped_to_file_and_cleaned_up(tmp_path):
    d = tmp_path / "build"
    d.mkdir()
    (d / "a.txt").write_text("a", encoding="utf-8")
    res = TaskLifecycle().deliver(
        "feishu",
        {"text": "bundle"},
        attachments=[{"kind": "dir", "path": str(d)}],
    )
    assert res["status"] == "ok"
    fp = _RecordingRunner.calls[1]["file_path"]
    assert fp.endswith(".zip")
    # 发送期间 zip 存在且被精确放行；发送完毕后暂存目录已被可靠清理（SEC-B04）。
    assert _RecordingRunner.zip_existed_during_run == [True]
    assert _RecordingRunner.readable_grants[1] == [Path(fp)]
    assert not Path(fp).exists()
    assert not Path(fp).parent.exists()


def test_missing_attachment_path_reported_as_failed_without_resending_text(tmp_path):
    res = TaskLifecycle().deliver(
        "feishu",
        {"text": "hi"},
        attachments=[{"kind": "file", "path": str(tmp_path / "ghost.md")}],
    )
    # 正文已发，缺失附件记录为失败明细（不静默吞掉）。
    assert len(_RecordingRunner.calls) == 1
    assert _RecordingRunner.calls[0]["text"] == "hi"
    assert res["status"] == "error"
    assert res["text_delivered"] is True
    assert res["partial_failure"] is True
    assert len(res["failed_attachments"]) == 1
    assert "不存在" in res["failed_attachments"][0]["error"]


def test_empty_text_with_attachment_sends_only_attachment(tmp_path):
    f = tmp_path / "x.md"
    f.write_text("x", encoding="utf-8")
    res = TaskLifecycle().deliver(
        "feishu",
        {"text": "  "},
        attachments=[{"kind": "file", "path": str(f)}],
    )
    assert res["status"] == "ok"
    assert len(_RecordingRunner.calls) == 1
    assert _RecordingRunner.calls[0]["file_path"] == str(f.resolve())
