"""扫描器 + 后处理全链路的装配测试：不联网，ASR/分析/投稿/发布全用假实现。"""

import json
from pathlib import Path

from bilirec.post import meta, publish, scanner, upload, workflow


def make_flv(record_dir, remark="测试主播", room="10005",
             stamp="2026-12-13T14_00_00"):
    record_dir.mkdir(parents=True, exist_ok=True)
    path = record_dir / f"{remark}_{room}_{stamp}.flv"
    path.write_bytes(b"FLV" + b"\x00" * 64)
    return path


def read_meta(video):
    return json.loads(Path(str(video) + ".meta.json").read_text(encoding="utf-8"))


def config(**overrides):
    cfg = dict(workflow.post_config.DEFAULTS)
    cfg.update({"cookies": "", "cover_enabled": False, "transcribe_enabled": True,
                "upload_enabled": True, "publish_enabled": True,
                "video_retention_days": 0})
    cfg.update(overrides)
    return cfg


def fake_stages(monkeypatch, calls):
    def transcribe(video, cfg, cancel=None):
        srt = Path(str(video) + ".srt")
        srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
        calls.append("transcribe")
        return str(srt)

    def analyze(srt, video, payload, cfg, cancel=None):
        md = Path(str(video) + ".analysis.md")
        md.write_text("# 分析\n## [00:00 - 01:00] 开场\n", encoding="utf-8")
        toc = Path(str(video) + ".toc.txt")
        toc.write_text("00:00 开场\n", encoding="utf-8")
        calls.append("analyze")
        return str(md), [{"start": "00:00", "end": "01:00", "title": "开场"}], 0.01

    def run_upload(info, remark, cfg, log, cover_path=None, cancel=None, **kwargs):
        calls.append("upload")
        return {"bvid": "BV1SCAN00001", "avid": 11, "cid": 22, "is_only_self": True}

    def wait(bvid, cfg, log, cancel=None, notify=None, **kwargs):
        calls.append("wait")
        return {"public_flipped": True, "avid": 11, "cid": 22}

    def run_publish(info, remark, cfg, log, uploaded, notify=None, cancel=None):
        calls.append("publish")
        # 真实写入点在 publish.py：翻公开成功后先落 uploaded，再从 uploaded 落 done。
        meta.update_meta(info["file"], stage="uploaded")
        meta.update_meta(info["file"], stage="done")
        return {"stage": "done"}

    monkeypatch.setattr(workflow, "run_transcribe", transcribe)
    monkeypatch.setattr(workflow, "merge_srt_file", lambda srt: 1)
    monkeypatch.setattr(workflow, "run_analyze", analyze)
    monkeypatch.setattr(workflow.biliapi, "get_live_status",
                        lambda room, cookies=None: {"title": "测试直播间"})
    monkeypatch.setattr(upload, "run_upload", run_upload)
    monkeypatch.setattr(upload, "wait_until_public", wait)
    monkeypatch.setattr(publish, "run_publish", run_publish)


def test_scan_processes_pending_file_to_done(tmp_path, monkeypatch):
    video = make_flv(tmp_path)
    calls = []
    fake_stages(monkeypatch, calls)
    monkeypatch.setattr(scanner, "_duration", lambda path: 60.0)
    # 成功主流程在严格模式下不得产生任何图外转移（pending→uploaded→done）
    monkeypatch.setenv("BILIREC_STATE_STRICT", "1")
    result = scanner.run_scan(tmp_path, config(), lambda *a, **k: None)
    # 上传与转录/分析并行：调用集合固定，先后顺序不固定。
    assert sorted(c for c in calls if c != "cover") == sorted([
        "transcribe", "analyze", "upload", "wait", "publish"])
    assert len(result["done"]) == 1 and not result["failed"]
    data = read_meta(video)
    assert data["stage"] == "done" and data["bvid"] == "BV1SCAN00001"
    assert not data.get("stage_violations"), \
        f"成功路径不得有状态违规：{data.get('stage_violations')}"
    assert data["stage_history"] == ["pending", "uploaded", "done"]
    assert Path(str(video) + ".analysis.md").exists()

    calls.clear()
    again = scanner.run_scan(tmp_path, config(), lambda *a, **k: None)
    assert again["done"] == [] and calls == [], "已完成的场次不能被重复处理"


def test_scan_stops_at_analyzed_when_upload_disabled(tmp_path, monkeypatch):
    video = make_flv(tmp_path)
    calls = []
    fake_stages(monkeypatch, calls)
    monkeypatch.setattr(scanner, "_duration", lambda path: 60.0)
    result = scanner.run_scan(tmp_path, config(upload_enabled=False),
                              lambda *a, **k: None)
    # 关掉投稿时分析照跑，两条轨道都完成，stage 停在 pending（上传没推进它）。
    assert sorted(calls) == ["analyze", "transcribe"]
    assert result["done"], "分析完成不是失败"
    data = read_meta(video)
    assert data["analysis_stage"] == "analyzed"
    # 关掉的是功能不是失败：落 hold（远 next_retry_at + 原因），别每 300s 空转
    assert "upload_enabled" in data["wait_reason"]
    assert data["next_retry_at"] > __import__("time").time() + 30 * 86400

    calls.clear()
    again = scanner.run_scan(tmp_path, config(upload_enabled=False),
                             lambda *a, **k: None)
    assert again["done"] == [] and calls == [], "hold 场次不能被每轮扫描重跑"


def test_scan_holds_private_video_without_spinning(tmp_path, monkeypatch):
    """public_visible=false（默认）：稿件停在 uploaded，落 hold 而不是每轮重跑。"""
    video = make_flv(tmp_path)
    calls = []
    fake_stages(monkeypatch, calls)
    monkeypatch.setattr(scanner, "_duration", lambda path: 60.0)
    monkeypatch.setattr(upload, "wait_until_public", lambda *a, **k: {
        "public_flipped": False, "is_only_self": True, "avid": 11, "cid": 22})
    scanner.run_scan(tmp_path, config(public_visible=False), lambda *a, **k: None)
    data = read_meta(video)
    assert data["stage"] == "uploaded"
    assert "public_visible" in data["wait_reason"]
    assert data["next_retry_at"] > __import__("time").time() + 30 * 86400

    calls.clear()
    again = scanner.run_scan(tmp_path, config(public_visible=False),
                             lambda *a, **k: None)
    assert again["done"] == [] and calls == [], "私有稿件 hold 后不能每轮重跑"


def test_scan_leaves_manual_gate_alone(tmp_path, monkeypatch):
    video = make_flv(tmp_path)
    meta.update_meta(video, stage="video_rejected")
    called = []
    monkeypatch.setattr(workflow, "run", lambda *a, **k: called.append(1))
    monkeypatch.setattr(scanner, "_duration", lambda path: 60.0)
    scanner.run_scan(tmp_path, config(), lambda *a, **k: None)
    assert called == []
