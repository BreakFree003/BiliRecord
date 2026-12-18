"""后处理工作流编排：转录 → 分析 → 封面，失败/取消/幂等。"""

import json
import threading
from pathlib import Path

import pytest

from bilirec.post import meta, workflow


def make_video(tmp_path, stamp="2026-12-08T17_00_00"):
    video = tmp_path / f"测试_10005_{stamp}.flv"
    video.write_bytes(b"FLV" + b"\x00" * 1024)
    return video


def info_for(video):
    return {"file": str(video), "room": "10005",
            "started": "2026-12-08T17:00:00", "duration": "120",
            "segments": ["测试主播_10005_2026-12-08T17_00_00.flv"]}


def base_config(**overrides):
    """只测「到分析为止」的阶段；投稿和发布有各自的测试文件。"""
    config = dict(workflow.post_config.DEFAULTS)
    config["cookies"] = ""
    config["upload_enabled"] = False
    config["publish_enabled"] = False
    config.update(overrides)
    return config


class Stages:
    def __init__(self, tmp_path, fail=None):
        self.tmp_path = tmp_path
        self.calls = []
        self.fail = fail

    def transcribe(self, video, config, cancel=None):
        self.calls.append("transcribe")
        if self.fail == "transcribe":
            return None
        srt = self.tmp_path / (str(video) + ".srt")
        with open(srt, "w", encoding="utf-8") as fh:
            fh.write("1\n00:00:00,000 --> 00:00:02,000\n你好\n")
        return str(srt)

    def merge(self, srt):
        self.calls.append("merge")
        return 1

    def analyze(self, srt, video, payload, config, cancel=None):
        self.calls.append("analyze")
        if self.fail == "analyze":
            return None, None, 0.5
        md = self.tmp_path / (str(video) + ".analysis.md")
        # 真实收尾是「代码补的头部 + 正文 + 同轮写 .toc.txt」，缺一样就算残稿
        md.write_text(
            "# 测试直播间 深度分析\n\n> 录制时间：2026-12-08\n"
            "> 直播间：测试主播（https://live.bilibili.com/10005）\n\n"
            "## [0:00 - 1:00] 开场\n\n内容。\n", encoding="utf-8")
        Path(str(video) + ".toc.txt").write_text("0:00 开场\n", encoding="utf-8")
        return str(md), [{"start": "0:00", "end": "1:00", "title": "开场"}], 0.1

    def cover(self, out_path, **kwargs):
        self.calls.append("cover")
        with open(out_path, "wb") as fh:
            fh.write(b"jpg")
        return out_path


@pytest.fixture
def stages(tmp_path, monkeypatch):
    fake = Stages(tmp_path)

    monkeypatch.setattr(workflow, "run_transcribe", fake.transcribe)
    monkeypatch.setattr(workflow, "merge_srt_file", fake.merge)
    monkeypatch.setattr(workflow, "run_analyze", fake.analyze)
    monkeypatch.setattr(workflow.cover, "render_cover", fake.cover)
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda room, cookies=None: {"title": "测试直播间"})
    return fake


def read_meta(video):
    return json.loads(Path(str(video) + ".meta.json").read_text(encoding="utf-8"))


def test_runs_all_stages_and_records_meta(tmp_path, stages):
    video = make_video(tmp_path)
    result = workflow.run(info_for(video), remark="测试主播", log=lambda *a: None,
                          config=base_config())
    # 上传轨道和分析轨道并行：封面先于转录（封面不依赖字幕），
    # 但两条轨道的调用集合是固定的。
    assert sorted(stages.calls) == sorted(["transcribe", "merge", "analyze", "cover"])
    meta = read_meta(video)
    assert meta["analysis_stage"] == "analyzed"
    assert meta["analysis_md_path"] == str(tmp_path / (str(video) + ".analysis.md"))
    assert meta["cover_path"].endswith(".cover.jpg")
    assert meta["room_title"] == "测试直播间"
    assert meta["outline"][0]["title"] == "开场"
    assert result["topics"] == 1


def test_second_run_skips_analyzed(tmp_path, stages):
    video = make_video(tmp_path)
    workflow.run(info_for(video), remark="测试主播", log=lambda *a: None, config=base_config())
    stages.calls.clear()
    result = workflow.run(info_for(video), remark="测试主播", log=lambda *a: None,
                          config=base_config())
    assert result["skipped"] == "upload_disabled"
    assert stages.calls == []


def test_transcribe_failure_marks_stage_and_is_retried_next_run(tmp_path, stages):
    """transcribe_failed 在 state.py 里是 auto_retry 而非人工闸门，下一次运行必须重试。

    旧断言是「第二次 skipped」，那正是 2026-12-08 复盘第 10 条记的矛盾：
    --status 说会自动重试，workflow 却把失败态当人工闸门跳过。
    """
    stages.fail = "transcribe"
    video = make_video(tmp_path)
    with pytest.raises(workflow.WorkflowError) as err:
        workflow.run(info_for(video), remark="测试主播", log=lambda *a: None,
                     config=base_config())
    assert err.value.stage == "transcribe"
    assert read_meta(video)["analysis_stage"] == "transcribe_failed"
    stages.calls.clear()
    with pytest.raises(workflow.WorkflowError):
        workflow.run(info_for(video), remark="测试主播", log=lambda *a: None,
                     config=base_config())
    assert stages.calls == ["transcribe"], "第二次必须重新跑，而不是跳过"
    assert read_meta(video)["analysis_stage"] == "transcribe_failed"


def test_analyze_failure_keeps_srt(tmp_path, stages):
    stages.fail = "analyze"
    video = make_video(tmp_path)
    with pytest.raises(workflow.WorkflowError) as err:
        workflow.run(info_for(video), remark="测试主播", log=lambda *a: None,
                     config=base_config())
    assert err.value.stage == "analyze"
    assert read_meta(video)["analysis_stage"] == "analyze_failed"
    assert (tmp_path / (str(video) + ".srt")).exists()


def test_cancel_between_stages_skips_analyze(tmp_path, stages, monkeypatch):
    video = make_video(tmp_path)
    cancel = threading.Event()

    def transcribe_then_cancel(video_path, config, cancel=None):
        result = stages.transcribe(video_path, config)
        cancel.set()
        return result

    monkeypatch.setattr(workflow, "run_transcribe", transcribe_then_cancel)
    result = workflow.run(info_for(video), remark="测试主播", log=lambda *a: None,
                          config=base_config(), cancel=cancel)
    assert result["canceled"] is True
    assert "analyze" not in stages.calls


def test_load_config_uses_defaults_when_missing(tmp_path):
    warns = []
    config = workflow.load_config("测试主播", str(tmp_path / "nope.conf"),
                                  log=lambda msg, level="INFO": warns.append(msg))
    assert config["asr_model"]
    assert warns


@pytest.mark.parametrize("with_srt", [False, True],
                         ids=["no-subtitle", "existing-subtitle"])
def test_transcribe_disabled_skips_without_failure(tmp_path, stages, with_srt):
    """转录关掉是「这个功能没开」：不跑 ASR/pi、不落失败态；已有字幕也不删不用。"""
    video = make_video(tmp_path)
    srt = tmp_path / (str(video) + ".srt")
    if with_srt:
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
    config = base_config(transcribe_enabled=False)
    result = workflow.run(info_for(video), remark="测试主播",
                          log=lambda *a: None, config=config)
    assert stages.calls == ["cover"]
    meta = read_meta(video)
    assert meta["analysis_stage"] == "disabled"
    assert not meta.get("attempts") and not meta.get("last_error"), "关掉转录不是失败"
    # base_config 里 upload_enabled/publish_enabled 都关着，会落 hold（等人工改回
    # 配置），那不是失败重试
    assert "enabled=false" in (meta.get("wait_reason") or "")
    assert srt.exists() is with_srt, "关掉转录不该删掉已有的字幕"
    assert not (tmp_path / (str(video) + ".analysis.md")).exists()
    assert result["md"] == "" and result["topics"] == 0


def test_failed_stages_are_retried_not_treated_as_human_gates():
    """state.py 把 transcribe_failed / analyze_failed 标成 auto_retry + 非人工闸门：
    workflow 的跳过集合不能把它们当人工闸门，否则 --status 的「自动重试」永远是假话。"""
    assert "transcribe_failed" not in workflow.MANUAL_STAGES
    assert "analyze_failed" not in workflow.MANUAL_STAGES
    assert workflow.MANUAL_STAGES == set(workflow.state.HUMAN_GATED)


def test_analyzed_without_md_reruns_instead_of_skipping(tmp_path, stages):
    """stage=analyzed 但 md 不见了，必须重跑。

    旧跳过条件同时认 stage 和 md 存在；若跳过条件放宽成「只看 stage」，
    md 丢了也会被当成已处理，坏状态就永久固化。这里锁住「必须两个条件都成立」。
    """
    video = make_video(tmp_path)
    workflow.run(info_for(video), remark="测试主播", log=lambda *a: None, config=base_config())
    md = tmp_path / (str(video) + ".analysis.md")
    assert md.exists()
    md.unlink()
    stages.calls.clear()
    workflow.run(info_for(video), remark="测试主播", log=lambda *a: None, config=base_config())
    # srt 和封面还在，按产物缓存只重跑分析；关键是分析必须重跑，不能跳过
    assert "analyze" in stages.calls, "md 没了却没重跑分析"
    assert md.exists()


def test_build_payload_reuses_persisted_title_and_times(tmp_path, monkeypatch):
    """重跑必须得到首轮的标题/起止时间：现查直播间标题会漂移，查重键随之失效。"""
    video = make_video(tmp_path)
    meta.update_meta(video, room_title="标题A", start_time=1000, end_time=1720)
    monkeypatch.setattr(workflow, "_room_title", lambda *a, **k: "标题B")
    def log(*a, **k):
        return None
    payload = workflow.build_payload(info_for(video), "测试", base_config(), log)
    assert payload["room_title"] == "标题A"
    assert payload["start_time"] == 1000
    assert payload["end_time"] == 1720


def test_build_payload_fetches_title_only_on_first_run(tmp_path, monkeypatch):
    video = make_video(tmp_path)
    calls = []
    monkeypatch.setattr(workflow, "_room_title",
                        lambda *a, **k: calls.append(1) or "标题B")
    def log(*a, **k):
        return None
    payload = workflow.build_payload(info_for(video), "测试", base_config(), log)
    assert payload["room_title"] == "标题B"
    assert calls == [1]


def test_force_clears_upload_need_manual(tmp_path, monkeypatch):
    """--force 的语义是人工确认过了：粘性标记要一起清，否则完成也不会离开人工闸门。"""
    video = make_video(tmp_path)
    meta.update_meta(video, stage="video_rejected", upload_need_manual=True)
    def log(*a, **k):
        return None

    def stop(*_a, **_k):
        raise RuntimeError("stop-here")

    monkeypatch.setattr(workflow, "build_payload", stop)
    with pytest.raises(RuntimeError):
        workflow.run(info_for(video), remark="测试", log=log,
                     config=base_config(), force=True)
    assert meta.load_meta(video)["upload_need_manual"] is None


def test_without_force_upload_need_manual_stays_human_gated(tmp_path):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="video_rejected", upload_need_manual=True)
    def log(*a, **k):
        return None
    result = workflow.run(info_for(video), remark="测试", log=log,
                          config=base_config())
    assert result.get("skipped") == "needs_manual"
    assert meta.load_meta(video)["upload_need_manual"] is True


def test_missing_file_returns_skipped_not_error(tmp_path):
    """候选列表生成后 flv 被 cleanup 删掉：返回 skipped，不抛异常、不重建 meta。

    判别点：改回 `raise WorkflowError("prepare", 文件不存在)`，扫描器会把它记成
    失败并给已删文件重建一份 meta（archive 之后永远拒绝归档）。
    """
    missing = tmp_path / "测试主播_10005_2026-12-13T14_00_00.flv"
    info = {"file": str(missing), "room": "10005",
            "started": "2026-12-13T14:00:00", "duration": "120"}
    result = workflow.run(info, remark="测试主播", log=lambda *a: None,
                          config=base_config())
    assert result.get("skipped") == "missing"
    assert not (tmp_path / (missing.name + ".meta.json")).exists()


def test_cancel_during_transcribe_keeps_session_resumable(tmp_path, monkeypatch):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="pending", session_resumable=True)
    cancel = threading.Event()

    def transcribe(video_path, config, cancel=None):
        cancel.set()
        return None

    monkeypatch.setattr(workflow, "run_transcribe", transcribe)
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda room, cookies=None: {"live_status": 0})
    result = workflow.run(info_for(video), remark="测试主播", log=lambda *a, **k: None,
                          config=base_config(), cancel=cancel)
    assert result["canceled"] is True
    data = meta.load_meta(video) or {}
    assert data.get("session_resumable") is True, "复播中止期间必须保留可续录标记"
    assert data.get("analysis_stage") != "transcribe_failed"


def test_normal_run_clears_session_resumable(tmp_path, stages):
    video = make_video(tmp_path)
    meta.update_meta(video, stage="pending", session_resumable=True)
    workflow.run(info_for(video), remark="测试主播", log=lambda *a, **k: None,
                 config=base_config())
    assert meta.load_meta(video).get("session_resumable") is False
