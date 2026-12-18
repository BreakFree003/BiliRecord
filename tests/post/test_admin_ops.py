"""`post/admin.py` 未覆盖的公开运维入口。

归档 meta/产物解析、post.conf cookies 回退、笔记查询与 --force/失败分支、
评论列表标记、评论增删/置顶/兜底链接、目录校验与置顶失败、字幕裁剪/失败、
合集列表与失败、封面 PNG 转换与失败分支、飞书 list/publish 失败与 JSON、
以及 argparse 错误码映射。全部用本地 FakeApi 与 tmp_path，不联网。
"""

import hashlib
import io
import json
import sys
from pathlib import Path

from bilirec.post import admin, biliapi, feishu, meta, publish
from bilirec.post import config as post_config
from bilirec.post.feishu import PublishResult
from bilirec.post.outline_checks import MAX_TOC_CHARS

COOKIES = {"SESSDATA": "s", "bili_jct": "j", "DedeUserID": "1"}
TOC = "00:01 开场\n00:05 正题"

API_FUNCS = (
    "get_archive_info",
    "get_note_info",
    "get_note_list",
    "note_add",
    "note_del",
    "reply_add",
    "reply_del",
    "reply_top",
    "list_replies",
    "list_all_replies",
    "list_seasons",
    "add_episode_to_season",
    "subtitle_save",
    "cover_up",
    "edit_video_info",
)


class FakeApi:
    def __init__(self):
        self.calls = []
        self.archive = {
            "title": "房间标题 2026-12-13",
            "aid": 1001,
            "state": 0,
            "state_desc": "已通过",
            "duration": 100.0,
        }
        self.videos = [{"cid": 2002, "desc": "简介"}]
        self.note_info = {
            "pub_status": 2,
            "pub_reason": "",
            "title": "笔记标题",
            "summary": "摘要",
        }
        self.note_ids = ["9001"]
        self.note_id = "9001"
        self.note_add_code = 0
        self.note_del_code = 0
        self.reply_add_result = {"code": 0, "data": {"rpid": "5001"}}
        self.reply_del_result = {"code": 0, "message": ""}
        self.reply_top_result = {"code": 0, "message": ""}
        self.top_replies = []
        self.all_replies = []
        self.seasons = {"code": 0, "data": {"seasons": []}}
        self.season_result = {"code": 0, "message": ""}
        self.subtitle_result = {"code": 0, "message": ""}
        self.cover_result = {
            "code": 0,
            "data": {"url": "https://i0.hdslb.com/bfs/archive/new.jpg"},
        }
        self.cover_bytes = None
        self.edit_result = {"code": 0}

    def install(self, monkeypatch, *, patch_cookies=True):
        for name in API_FUNCS:
            monkeypatch.setattr(biliapi, name, getattr(self, name))
        if patch_cookies:
            monkeypatch.setattr(biliapi, "load_cookies", lambda path: dict(COOKIES))

    def names(self):
        return [call[0] for call in self.calls]

    def _record(self, *call):
        self.calls.append(call)

    def get_archive_info(self, bvid, cookies):
        self._record("get_archive_info", bvid)
        return {
            "code": 0,
            "data": {
                "archive": dict(self.archive),
                "videos": [dict(v) for v in self.videos],
            },
        }

    def get_note_info(self, avid, note_id, cookies):
        self._record("get_note_info", avid, note_id)
        return {"code": 0, "data": dict(self.note_info)}

    def get_note_list(self, avid, cookies):
        self._record("get_note_list", avid)
        return {"code": 0, "data": {"noteIds": list(self.note_ids)}}

    def note_add(self, avid, title, summary, content_delta, cookies, **kwargs):
        self._record("note_add", avid, title, summary, content_delta, kwargs)
        if self.note_add_code != 0:
            return {"code": self.note_add_code, "message": "发布失败"}
        return {"code": 0, "data": {"note_id": self.note_id}}

    def note_del(self, note_id, cookies):
        self._record("note_del", note_id)
        message = "删除失败" if self.note_del_code else ""
        return {"code": self.note_del_code, "message": message}

    def reply_add(self, oid, message, cookies):
        self._record("reply_add", oid, message)
        return dict(self.reply_add_result)

    def reply_del(self, oid, rpid, cookies):
        self._record("reply_del", oid, rpid)
        return dict(self.reply_del_result)

    def reply_top(self, oid, rpid, cookies, action=1):
        self._record("reply_top", oid, rpid, action)
        return dict(self.reply_top_result)

    def list_replies(self, oid, cookies):
        self._record("list_replies", oid)
        return {"code": 0, "data": {"top_replies": list(self.top_replies)}}

    def list_all_replies(self, oid, cookies):
        self._record("list_all_replies", oid)
        return list(self.all_replies)

    def list_seasons(self, cookies):
        self._record("list_seasons")
        return self.seasons

    def add_episode_to_season(self, section_id, aid, cid, title, cookies):
        self._record("add_episode_to_season", section_id, aid, cid, title)
        return dict(self.season_result)

    def subtitle_save(self, bvid, cid, payload, cookies, **kwargs):
        self._record("subtitle_save", bvid, cid, payload)
        return dict(self.subtitle_result)

    def cover_up(self, image_path, cookies):
        self._record("cover_up", str(image_path))
        self.cover_bytes = Path(image_path).read_bytes()
        return self.cover_result

    def edit_video_info(
        self, bvid, title, desc, cookies, cover=None, is_only_self=None
    ):
        self._record("edit_video_info", bvid, title, desc, cover)
        return self.edit_result


def _video(record_dir, **fields):
    record_dir = Path(record_dir)
    record_dir.mkdir(parents=True, exist_ok=True)
    video = record_dir / "主播_10001_2026-12-13T19_30_00.flv"
    video.write_bytes(b"")
    data = {
        "stage": "done",
        "bvid": "BV1test",
        "avid": 1001,
        "cid": 2002,
        "duration_sec": 100.0,
        "outline": [{"start": "00:01", "title": "话题一"}],
        "streamer": "主播",
        "room_title": "房间标题",
    }
    data.update(fields)
    meta.save_meta(video, data)
    return video


def _write(video, suffix, text=""):
    path = Path(f"{video}{suffix}")
    path.write_text(text, encoding="utf-8")
    return path


def _run(*argv):
    return admin.main([str(arg) for arg in argv])


def _target_args(video, record_dir, *extra):
    return [
        str(video),
        "--record-dir",
        str(record_dir),
        "--cookies",
        str(Path(record_dir) / "cookies.json"),
        *extra,
    ]


def _md(video):
    return _write(
        video,
        ".analysis.md",
        "# 深度分析\n\n## [00:01] 话题一\n**核心观点**：某观点\n",
    )


def test_archived_meta_resolves_by_bvid_and_name_and_finds_root_artifact(
    monkeypatch, tmp_path, capsys
):
    name = "主播_10001_2026-12-13T19_30_00.flv"
    archive = tmp_path / "archive" / "2026-12"
    archive.mkdir(parents=True)
    archived_video = archive / name
    meta.save_meta(
        archived_video,
        {
            "stage": "done",
            "bvid": "BV1arc",
            "avid": 1001,
            "cid": 2002,
            "outline": [{"start": "00:01", "title": "话题一"}],
        },
    )
    _write(
        tmp_path / name,
        ".analysis.md",
        "# 深度分析\n\n## [00:01] 话题一\n**核心观点**：某观点\n",
    )
    fake = FakeApi()
    fake.install(monkeypatch)

    assert (
        _run(
            "video",
            "info",
            "BV1arc",
            "--record-dir",
            tmp_path,
            "--cookies",
            tmp_path / "c.json",
            "--json",
        )
        == 0
    )
    by_bvid = json.loads(capsys.readouterr().out)
    assert by_bvid["video"] == str(archived_video)
    assert by_bvid["meta"]["bvid"] == "BV1arc"

    stem = name[: -len(".flv")]
    assert (
        _run(
            "video",
            "info",
            stem,
            "--record-dir",
            tmp_path,
            "--cookies",
            tmp_path / "c.json",
            "--json",
        )
        == 0
    )
    by_name = json.loads(capsys.readouterr().out)
    assert by_name["video"] == str(archived_video)
    assert by_name["meta"]["bvid"] == "BV1arc"

    assert (
        _run(
            "note",
            "publish",
            stem,
            "--record-dir",
            tmp_path,
            "--cookies",
            tmp_path / "c.json",
            "--apply",
            "--update-meta",
            "--json",
        )
        == 0
    )
    note_call = next(call for call in fake.calls if call[0] == "note_add")
    assert note_call[2] == "房间标题 2026-12-13"
    result = json.loads(capsys.readouterr().out)
    assert result["note_id"] == "9001"
    assert meta.load_meta(archived_video)["note_id"] == "9001"

    assert (
        _run(
            "video",
            "info",
            "missing.flv",
            "--record-dir",
            tmp_path,
            "--cookies",
            tmp_path / "c.json",
        )
        == 1
    )
    assert "找不到 meta" in capsys.readouterr().err


def test_video_info_human_output_and_post_conf_cookies_fallback(
    monkeypatch, tmp_path, capsys
):
    video = _video(
        tmp_path,
        note_fallback_url="https://feishu.cn/docx/abc",
        note_fallback_comment_rpid="6001",
    )
    fake = FakeApi()
    fake.archive["reject_reason"] = "标题违规"
    fake.archive["state"] = 2
    fake.archive["state_desc"] = "已退回"
    fake.install(monkeypatch)

    assert _run("video", "info", *_target_args(video, tmp_path)) == 0
    out = capsys.readouterr().out
    assert "房间标题 2026-12-13" in out
    assert "拒因：标题违规" in out
    assert "https://feishu.cn/docx/abc" in out
    assert "评论 rpid 6001" in out

    conf = tmp_path / "post.conf"
    conf.write_text("[default]\ncookies = /tmp/from-post-conf.json\n", encoding="utf-8")
    monkeypatch.setattr(post_config, "CONFIG_PATH", conf)
    seen = []
    monkeypatch.setattr(
        biliapi, "load_cookies", lambda path: seen.append(path) or dict(COOKIES)
    )
    assert _run("video", "info", video, "--record-dir", tmp_path, "--json") == 0
    assert seen == ["/tmp/from-post-conf.json"]
    capsys.readouterr()

    monkeypatch.setattr(post_config, "CONFIG_PATH", tmp_path / "absent.conf")
    assert _run("video", "info", video, "--record-dir", tmp_path) == 1
    assert "post.conf" in capsys.readouterr().err


def test_note_info_and_list_paths_with_avid_fallback(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    meta.update_meta(video, avid=None)
    fake = FakeApi()
    fake.archive["aid"] = 3003
    fake.note_ids = ["9001", "9002"]
    fake.install(monkeypatch)

    assert _run("note", "info", *_target_args(video, tmp_path, "--json")) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows == {"code": 0, "data": {"noteIds": ["9001", "9002"]}}
    assert ("get_note_list", 3003) in fake.calls

    assert _run("note", "list", *_target_args(video, tmp_path, "--json")) == 0
    assert json.loads(capsys.readouterr().out) == rows

    assert _run("note", "list", *_target_args(video, tmp_path)) == 0
    out = capsys.readouterr().out
    assert "9001" in out and "9002" in out
    assert "笔记标题" in out
    assert ("get_note_info", 3003, "9001") in fake.calls
    assert ("get_note_info", 3003, "9002") in fake.calls

    meta.update_meta(video, note_id="9001")
    assert _run("note", "info", *_target_args(video, tmp_path, "--json")) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["data"]["title"] == "笔记标题"
    assert ("get_note_info", 3003, "9001") in fake.calls

    fake.note_info["pub_reason"] = "标题违规"
    assert _run("note", "info", *_target_args(video, tmp_path)) == 0
    out = capsys.readouterr().out
    assert "pub_status=2" in out
    assert "拒因：标题违规" in out
    assert "笔记标题" in out


def test_note_publish_force_overrides_and_keeps_meta_without_update_flag(
    monkeypatch, tmp_path, capsys
):
    video = _video(tmp_path, note_id="old-note")
    _md(video)
    fake = FakeApi()
    fake.install(monkeypatch)

    assert (
        _run(
            "note",
            "publish",
            *_target_args(
                video,
                tmp_path,
                "--force",
                "--title",
                "自定标题",
                "--summary",
                "自定摘要",
                "--no-card",
                "--apply",
                "--json",
            ),
        )
        == 0
    )
    note_call = next(call for call in fake.calls if call[0] == "note_add")
    assert note_call[2] == "自定标题"
    assert note_call[3] == "自定摘要"
    assert note_call[5]["auto_comment"] == 0
    assert note_call[5]["publish"] == 1
    result = json.loads(capsys.readouterr().out)
    assert result == {"code": 0, "note_id": "9001", "title": "自定标题"}
    assert meta.load_meta(video)["note_id"] == "old-note"

    fake.note_add_code = -400
    assert (
        _run(
            "note",
            "publish",
            *_target_args(
                video, tmp_path, "--force", "--apply", "--update-meta", "--json"
            ),
        )
        == 1
    )
    out, err = capsys.readouterr()
    assert json.loads(out) == {
        "code": -400,
        "note_id": None,
        "title": "房间标题 2026-12-13",
    }
    assert "code=-400" in err
    assert meta.load_meta(video)["note_id"] == "old-note"


def test_note_publish_rejects_missing_artifact_and_title(monkeypatch, tmp_path, capsys):
    fake = FakeApi()
    fake.install(monkeypatch)

    no_artifact = _video(tmp_path / "noartifact")
    assert (
        _run(
            "note",
            "publish",
            *_target_args(no_artifact, tmp_path / "noartifact", "--apply"),
        )
        == 1
    )
    assert "没有分析产物" in capsys.readouterr().err
    assert "note_add" not in fake.names()

    fake.archive["title"] = ""
    no_title = _video(tmp_path / "notitle")
    _md(no_title)
    assert (
        _run(
            "note", "publish", *_target_args(no_title, tmp_path / "notitle", "--apply")
        )
        == 1
    )
    assert "拿不到投稿标题" in capsys.readouterr().err
    assert "note_add" not in fake.names()


def test_corrupt_or_missing_meta_fields_report_precondition_errors(
    monkeypatch, tmp_path, capsys
):
    fake = FakeApi()
    fake.install(monkeypatch)

    broken_dir = tmp_path / "broken"
    broken_name = "主播_10001_2026-12-13T19_30_00.flv"
    broken_meta = broken_dir / "archive" / "2026-12" / f"{broken_name}.meta.json"
    broken_meta.parent.mkdir(parents=True)
    broken_meta.write_text("{not json", encoding="utf-8")
    assert (
        _run(
            "video",
            "info",
            broken_name[: -len(".flv")],
            "--record-dir",
            broken_dir,
            "--cookies",
            broken_dir / "c.json",
        )
        == 1
    )
    assert "没有 bvid" in capsys.readouterr().err
    assert "get_archive_info" not in fake.names()

    no_bvid = _video(tmp_path / "nobvid", bvid=None)
    assert _run("video", "info", *_target_args(no_bvid, tmp_path / "nobvid")) == 1
    assert "没有 bvid" in capsys.readouterr().err

    no_avid = _video(tmp_path / "noavid", avid=None)
    fake.archive.pop("aid", None)
    assert _run("note", "info", *_target_args(no_avid, tmp_path / "noavid")) == 1
    assert "拿不到 avid" in capsys.readouterr().err

    no_cid = _video(tmp_path / "nocid", cid=None)
    fake.videos = [{"desc": "简介"}]
    Path(f"{no_cid}.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n你好\n", encoding="utf-8"
    )
    assert (
        _run("subtitle", "upload", *_target_args(no_cid, tmp_path / "nocid", "--apply"))
        == 1
    )
    assert "拿不到 cid" in capsys.readouterr().err
    assert "subtitle_save" not in fake.names()


def test_note_delete_only_clears_meta_for_matching_note_and_success(
    monkeypatch, tmp_path, capsys
):
    video = _video(tmp_path, note_id="9001")
    fake = FakeApi()
    fake.install(monkeypatch)

    assert (
        _run(
            "note",
            "delete",
            *_target_args(
                video, tmp_path, "9002", "--apply", "--update-meta", "--json"
            ),
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result == {"code": 0, "note_id": "9002", "cleared_meta": False}
    assert meta.load_meta(video)["note_id"] == "9001"

    fake.note_del_code = 5
    assert (
        _run(
            "note",
            "delete",
            *_target_args(
                video, tmp_path, "9001", "--apply", "--update-meta", "--json"
            ),
        )
        == 1
    )
    result = json.loads(capsys.readouterr().out)
    assert result == {"code": 5, "note_id": "9001", "cleared_meta": False}
    assert meta.load_meta(video)["note_id"] == "9001"

    fake.note_del_code = 0
    assert (
        _run(
            "note",
            "delete",
            *_target_args(video, tmp_path, "9001", "--apply", "--json"),
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["cleared_meta"] is False
    assert meta.load_meta(video)["note_id"] == "9001"


def test_reply_list_marks_pinned_toc_and_fallback_links(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    meta.update_meta(
        video,
        note_fallback_url="https://feishu.cn/docx/abc",
        note_fallback_comment_rpid=6001,
    )
    fake = FakeApi()
    fake.top_replies = [{"rpid": 5001}]
    fake.all_replies = [
        {
            "rpid": 5001,
            "member": {"uname": "A"},
            "content": {"message": "置顶评论"},
        },
        {
            "rpid": 5002,
            "member": {"uname": "B"},
            "content": {"message": "00:01 话题一"},
        },
        {
            "rpid": 6001,
            "member": {"uname": "C"},
            "content": {"message": "全文见飞书文档：https://feishu.cn/docx/abc"},
        },
        {
            "rpid": 6002,
            "member": {"uname": "D"},
            "content": {"message": "https://feishu.cn/docx/abc"},
        },
        {
            "rpid": 6003,
            "member": {"uname": "E"},
            "content": {"message": "  普通评论  "},
        },
    ]
    fake.install(monkeypatch)

    assert _run("reply", "list", *_target_args(video, tmp_path, "--json")) == 0
    rows = json.loads(capsys.readouterr().out)
    tags = {row["rpid"]: row["tags"] for row in rows}
    assert tags == {
        5001: ["置顶"],
        5002: ["目录"],
        6001: ["飞书链接"],
        6002: ["飞书链接"],
        6003: [],
    }
    assert rows[-1]["message"] == "普通评论"
    assert rows[0]["author"] == "A"
    assert ("list_replies", 1001) in fake.calls
    assert ("list_all_replies", 1001) in fake.calls

    assert _run("reply", "list", *_target_args(video, tmp_path)) == 0
    out = capsys.readouterr().out
    assert "[置顶]" in out
    assert "[目录]" in out
    assert "[飞书链接]" in out
    assert "普通评论" in out


def test_reply_add_dry_run_validation_and_file_inputs(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    fake = FakeApi()
    fake.install(monkeypatch)

    assert _run("reply", "add", *_target_args(video, tmp_path, "--text", "你好")) == 2
    assert "reply_add" not in fake.names()
    capsys.readouterr()

    assert (
        _run("reply", "add", *_target_args(video, tmp_path, "--text", "   ", "--apply"))
        == 1
    )
    assert "空的评论内容" in capsys.readouterr().err

    assert (
        _run(
            "reply",
            "add",
            *_target_args(video, tmp_path, "--text", "字" * 1001, "--apply"),
        )
        == 1
    )
    assert "超过" in capsys.readouterr().err
    assert (
        _run(
            "reply",
            "add",
            *_target_args(video, tmp_path, "--text", "字" * 1000),
        )
        == 2
    )
    capsys.readouterr()
    assert "reply_add" not in fake.names()

    comment_file = tmp_path / "comment.txt"
    comment_file.write_text("  文件评论  \n", encoding="utf-8")
    assert (
        _run(
            "reply",
            "add",
            *_target_args(video, tmp_path, "--file", comment_file, "--apply", "--json"),
        )
        == 0
    )
    assert ("reply_add", 1001, "文件评论") in fake.calls
    result = json.loads(capsys.readouterr().out)
    assert result == {"code": 0, "rpid": "5001", "pinned": False}

    monkeypatch.setattr(sys, "stdin", io.StringIO("  来自标准输入\n第二行  \n"))
    assert (
        _run(
            "reply",
            "add",
            *_target_args(video, tmp_path, "--file", "-", "--apply", "--json"),
        )
        == 0
    )
    assert ("reply_add", 1001, "来自标准输入\n第二行") in fake.calls
    assert json.loads(capsys.readouterr().out)["rpid"] == "5001"


def test_reply_add_pin_success_failure_and_api_failure(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    fake = FakeApi()
    fake.install(monkeypatch)

    assert (
        _run(
            "reply",
            "add",
            *_target_args(
                video, tmp_path, "--text", "hi", "--pin", "--apply", "--json"
            ),
        )
        == 0
    )
    flow = [name for name in fake.names() if name in ("reply_add", "reply_top")]
    assert flow == ["reply_add", "reply_top"]
    assert ("reply_top", 1001, "5001", 1) in fake.calls
    assert json.loads(capsys.readouterr().out) == {
        "code": 0,
        "rpid": "5001",
        "pinned": True,
    }

    fake.reply_top_result = {"code": -404, "message": "还没生效"}
    assert (
        _run(
            "reply",
            "add",
            *_target_args(
                video, tmp_path, "--text", "hi", "--pin", "--apply", "--json"
            ),
        )
        == 0
    )
    out, err = capsys.readouterr()
    assert json.loads(out) == {"code": 0, "rpid": "5001", "pinned": False}
    assert "置顶" in err

    top_calls_before = fake.names().count("reply_top")
    fake.reply_add_result = {"code": -412, "data": {}}
    assert (
        _run(
            "reply",
            "add",
            *_target_args(
                video, tmp_path, "--text", "hi", "--pin", "--apply", "--json"
            ),
        )
        == 1
    )
    out, _ = capsys.readouterr()
    assert json.loads(out) == {"code": -412, "rpid": None, "pinned": False}
    assert fake.names().count("reply_top") == top_calls_before


def test_reply_del_clears_matching_fallback_pointer_and_survives_failure(
    monkeypatch, tmp_path, capsys
):
    video = _video(
        tmp_path,
        toc_rpid="5001",
        toc_hash="h",
        note_fallback_url="u",
        note_fallback_comment_rpid="6001",
    )
    fake = FakeApi()
    fake.install(monkeypatch)

    assert _run("reply", "del", *_target_args(video, tmp_path, "5001")) == 2
    assert "reply_del" not in fake.names()
    capsys.readouterr()

    assert (
        _run(
            "reply",
            "del",
            *_target_args(
                video, tmp_path, "6001", "--apply", "--update-meta", "--json"
            ),
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["cleared_meta"] == ["note_fallback_comment_rpid"]
    m = meta.load_meta(video)
    assert m["note_fallback_comment_rpid"] is None
    assert m["toc_rpid"] == "5001"
    assert m["toc_hash"] == "h"

    assert (
        _run(
            "reply",
            "del",
            *_target_args(
                video, tmp_path, "9999", "--apply", "--update-meta", "--json"
            ),
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["cleared_meta"] == []
    assert meta.load_meta(video)["toc_rpid"] == "5001"

    fake.reply_del_result = {"code": -101, "message": "无权删除"}
    assert (
        _run(
            "reply",
            "del",
            *_target_args(
                video, tmp_path, "5001", "--apply", "--update-meta", "--json"
            ),
        )
        == 1
    )
    result = json.loads(capsys.readouterr().out)
    assert result == {"code": -101, "rpid": "5001", "cleared_meta": []}
    assert meta.load_meta(video)["toc_rpid"] == "5001"

    fake.reply_del_result = {"code": 0, "message": ""}
    meta.update_meta(
        video, toc_rpid="7001", toc_hash="h7", note_fallback_comment_rpid="7001"
    )
    assert (
        _run(
            "reply",
            "del",
            *_target_args(
                video, tmp_path, "7001", "--apply", "--update-meta", "--json"
            ),
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["cleared_meta"] == [
        "toc_rpid",
        "note_fallback_comment_rpid",
    ]
    m = meta.load_meta(video)
    assert m["toc_rpid"] is None and m["toc_hash"] is None
    assert m["note_fallback_comment_rpid"] is None


def test_reply_top_dry_run_apply_off_and_failure(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    fake = FakeApi()
    fake.install(monkeypatch)

    assert _run("reply", "top", *_target_args(video, tmp_path, "5001")) == 2
    assert "reply_top" not in fake.names()
    capsys.readouterr()

    assert (
        _run(
            "reply", "top", *_target_args(video, tmp_path, "5001", "--apply", "--json")
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {
        "code": 0,
        "rpid": "5001",
        "pinned": True,
    }
    assert ("reply_top", 1001, "5001", 1) in fake.calls

    assert (
        _run(
            "reply",
            "top",
            *_target_args(video, tmp_path, "5001", "--off", "--apply", "--json"),
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {
        "code": 0,
        "rpid": "5001",
        "pinned": False,
    }
    assert ("reply_top", 1001, "5001", 0) in fake.calls

    fake.reply_top_result = {"code": -101, "message": "denied"}
    assert (
        _run(
            "reply", "top", *_target_args(video, tmp_path, "5001", "--apply", "--json")
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["code"] == -101


def test_reply_fallback_url_override_force_and_failure(monkeypatch, tmp_path, capsys):
    video = _video(
        tmp_path,
        note_fallback_url="https://feishu.cn/docx/old",
        note_fallback_comment_rpid="123",
    )
    fake = FakeApi()
    fake.install(monkeypatch)

    assert (
        _run("reply", "fallback", *_target_args(video, tmp_path, "--apply", "--json"))
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"skipped": "already", "rpid": "123"}
    assert "reply_add" not in fake.names()

    assert (
        _run(
            "reply",
            "fallback",
            *_target_args(
                video,
                tmp_path,
                "--url",
                "https://feishu.cn/docx/new",
                "--force",
                "--apply",
                "--json",
            ),
        )
        == 0
    )
    assert (
        "reply_add",
        1001,
        "全文见飞书文档：https://feishu.cn/docx/new",
    ) in fake.calls
    assert json.loads(capsys.readouterr().out) == {"code": 0, "rpid": "5001"}
    m = meta.load_meta(video)
    assert m["note_fallback_url"] == "https://feishu.cn/docx/old"
    assert str(m["note_fallback_comment_rpid"]) == "123"

    assert (
        _run(
            "reply",
            "fallback",
            *_target_args(
                video,
                tmp_path,
                "--url",
                "https://feishu.cn/docx/new",
                "--force",
                "--apply",
                "--update-meta",
                "--json",
            ),
        )
        == 0
    )
    capsys.readouterr()
    m = meta.load_meta(video)
    assert m["note_fallback_url"] == "https://feishu.cn/docx/new"
    assert m["note_fallback_comment_rpid"] == "5001"

    fake.reply_add_result = {"code": -412, "data": {}}
    assert (
        _run(
            "reply",
            "fallback",
            *_target_args(
                video,
                tmp_path,
                "--force",
                "--apply",
                "--update-meta",
                "--json",
            ),
        )
        == 1
    )
    assert json.loads(capsys.readouterr().out)["code"] == -412
    m = meta.load_meta(video)
    assert m["note_fallback_url"] == "https://feishu.cn/docx/new"
    assert m["note_fallback_comment_rpid"] == "5001"

    no_url = _video(tmp_path / "nourl")
    fake.calls.clear()
    assert (
        _run(
            "reply",
            "fallback",
            *_target_args(no_url, tmp_path / "nourl", "--apply"),
        )
        == 1
    )
    assert "没有飞书链接" in capsys.readouterr().err
    assert "reply_add" not in fake.names()


def test_toc_file_validation_and_no_pin_repost(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path, toc_rpid="5000", toc_hash="old-hash")
    fake = FakeApi()
    fake.install(monkeypatch)

    assert (
        _run(
            "toc",
            "post",
            *_target_args(
                video, tmp_path, "--file", tmp_path / "missing.txt", "--apply"
            ),
        )
        == 1
    )
    assert "不存在" in capsys.readouterr().err

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert (
        _run("toc", "post", *_target_args(video, tmp_path, "--file", empty, "--apply"))
        == 1
    )
    assert "没有目录内容" in capsys.readouterr().err

    long_toc = tmp_path / "long.txt"
    long_toc.write_text("字" * (MAX_TOC_CHARS + 1), encoding="utf-8")
    assert (
        _run(
            "toc", "post", *_target_args(video, tmp_path, "--file", long_toc, "--apply")
        )
        == 1
    )
    assert "超过" in capsys.readouterr().err
    assert not {"reply_add", "reply_del", "reply_top"} & set(fake.names())

    toc_file = tmp_path / "toc.txt"
    toc_file.write_text(TOC + "\n\n", encoding="utf-8")
    assert (
        _run(
            "toc",
            "post",
            *_target_args(
                video,
                tmp_path,
                "--file",
                toc_file,
                "--apply",
                "--no-pin",
                "--update-meta",
                "--json",
            ),
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "code": 0,
        "rpid": "5001",
        "pinned": False,
        "replaced_rpid": None,
        "already": False,
    }
    assert ("reply_add", 1001, TOC) in fake.calls
    assert "reply_del" not in fake.names()
    assert "reply_top" not in fake.names()
    m = meta.load_meta(video)
    assert m["toc_rpid"] == "5001"
    assert m["toc_hash"] == hashlib.md5(TOC.encode("utf-8")).hexdigest()


def test_toc_post_add_failure_and_pin_failure(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    fake = FakeApi()
    fake.install(monkeypatch)

    fake.reply_add_result = {"code": -403, "message": "denied", "data": {}}
    assert (
        _run(
            "toc",
            "post",
            *_target_args(video, tmp_path, "--apply", "--update-meta", "--json"),
        )
        == 1
    )
    out, err = capsys.readouterr()
    assert json.loads(out) == {
        "code": -403,
        "rpid": None,
        "pinned": False,
        "replaced_rpid": None,
    }
    assert "-403" in err
    assert "toc_rpid" not in meta.load_meta(video)
    assert "reply_top" not in fake.names()

    monkeypatch.setattr(publish, "TOC_PIN_DELAYS", ())
    fake.reply_add_result = {"code": 0, "data": {"rpid": "5001"}}
    fake.reply_top_result = {"code": -404, "message": "还没生效"}
    assert (
        _run(
            "toc",
            "post",
            *_target_args(video, tmp_path, "--apply", "--update-meta", "--json"),
        )
        == 1
    )
    out, err = capsys.readouterr()
    assert json.loads(out) == {
        "code": 0,
        "rpid": "5001",
        "pinned": False,
        "replaced_rpid": None,
        "already": False,
    }
    assert "需人工置顶" in err
    assert ("reply_top", 1001, "5001", 1) in fake.calls
    m = meta.load_meta(video)
    assert m["toc_rpid"] == "5001"
    assert m["toc_hash"] == hashlib.md5("00:01 话题一".encode()).hexdigest()


def test_subtitle_upload_uses_strictest_duration_and_records_failure(
    monkeypatch, tmp_path, capsys
):
    video = _video(tmp_path)
    srt = tmp_path / "custom.srt"
    srt.write_text(
        "1\n00:00:05,000 --> 00:00:10,000\n第一句\n\n"
        "2\n00:00:12,000 --> 00:00:16,000\n跨界句\n\n"
        "3\n00:00:15,000 --> 00:00:20,000\n超时句\n",
        encoding="utf-8",
    )
    fake = FakeApi()
    fake.archive["duration"] = 15.0
    fake.install(monkeypatch)

    assert (
        _run("subtitle", "upload", *_target_args(video, tmp_path, "--file", srt)) == 2
    )
    assert "subtitle_save" not in fake.names()
    capsys.readouterr()

    assert (
        _run(
            "subtitle",
            "upload",
            *_target_args(
                video, tmp_path, "--file", srt, "--apply", "--update-meta", "--json"
            ),
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result == {"code": 0, "entries": 2, "cid": 2002}
    sub_call = next(call for call in fake.calls if call[0] == "subtitle_save")
    assert sub_call[1] == "BV1test" and sub_call[2] == 2002
    body = json.loads(sub_call[3])["body"]
    assert [(item["from"], item["to"]) for item in body] == [(5.0, 10.0), (12.0, 14.9)]
    assert meta.load_meta(video)["subtitle_submitted"] is True

    fake.subtitle_result = {"code": 79014, "message": "too long"}
    assert (
        _run(
            "subtitle",
            "upload",
            *_target_args(
                video, tmp_path, "--file", srt, "--apply", "--update-meta", "--json"
            ),
        )
        == 1
    )
    out, err = capsys.readouterr()
    assert json.loads(out)["code"] == 79014
    assert "79014" in err
    assert meta.load_meta(video)["subtitle_submitted"] is False

    nosrt_dir = tmp_path / "nosrt"
    no_srt = _video(nosrt_dir)
    before = len(fake.calls)
    assert (
        _run(
            "subtitle",
            "upload",
            *_target_args(no_srt, nosrt_dir, "--apply"),
        )
        == 1
    )
    assert "没有字幕文件" in capsys.readouterr().err
    assert len(fake.calls) == before


def test_subtitle_upload_rejects_empty_and_fully_clipped_srt(
    monkeypatch, tmp_path, capsys
):
    video = _video(tmp_path)
    empty_srt = tmp_path / "empty.srt"
    empty_srt.write_text("", encoding="utf-8")
    fake = FakeApi()
    fake.install(monkeypatch)

    for extra in ((), ("--apply", "--update-meta", "--json")):
        assert (
            _run(
                "subtitle",
                "upload",
                *_target_args(video, tmp_path, "--file", empty_srt, *extra),
            )
            == 1
        )
        out, err = capsys.readouterr()
        assert out == ""
        assert "字幕为空" in err
        assert "subtitle_save" not in fake.names()
        assert "subtitle_submitted" not in meta.load_meta(video)

    clipped_dir = tmp_path / "clipped"
    clipped = _video(clipped_dir, duration_sec=5.0)
    fake.archive["duration"] = 5.0
    clipped_srt = tmp_path / "clipped.srt"
    clipped_srt.write_text("1\n00:00:10,000 --> 00:00:12,000\n越界\n", encoding="utf-8")
    assert (
        _run(
            "subtitle",
            "upload",
            *_target_args(
                clipped,
                clipped_dir,
                "--file",
                clipped_srt,
                "--apply",
                "--update-meta",
                "--json",
            ),
        )
        == 1
    )
    out, err = capsys.readouterr()
    assert out == ""
    assert "字幕为空" in err
    assert "subtitle_save" not in fake.names()
    assert "subtitle_submitted" not in meta.load_meta(clipped)


def test_season_list_output_and_add_failure_paths(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    fake = FakeApi()
    fake.seasons = {
        "code": 0,
        "data": {
            "seasons": [
                {
                    "season": {"id": 777, "title": "合集"},
                    "sections": {
                        "sections": [{"id": 88, "title": "小节", "epCount": 3}]
                    },
                }
            ]
        },
    }
    fake.install(monkeypatch)

    assert _run("season", "list", "--json") == 0
    assert json.loads(capsys.readouterr().out) == fake.seasons
    assert "list_seasons" in fake.names()

    assert _run("season", "list") == 0
    out = capsys.readouterr().out
    assert "777" in out and "合集" in out
    assert "88" in out and "小节" in out and "3" in out

    fake.season_result = {"code": -1, "message": "denied"}
    assert (
        _run(
            "season",
            "add",
            *_target_args(video, tmp_path, "--section-id", 88, "--apply"),
        )
        == 1
    )
    assert (
        "add_episode_to_season",
        88,
        1001,
        2002,
        "房间标题 2026-12-13",
    ) in fake.calls

    meta.update_meta(video, avid=None)
    fake.archive.pop("aid", None)
    before = fake.names().count("add_episode_to_season")
    assert (
        _run(
            "season",
            "add",
            *_target_args(video, tmp_path, "--section-id", 88, "--apply"),
        )
        == 1
    )
    assert "拿不到 aid" in capsys.readouterr().err
    assert fake.names().count("add_episode_to_season") == before


def test_cover_png_converts_to_jpeg_and_removes_temp_file(
    monkeypatch, tmp_path, capsys
):
    from PIL import Image

    video = _video(tmp_path)
    png = tmp_path / "cover.png"
    Image.new("RGB", (8, 8), (255, 0, 0)).save(png)
    fake = FakeApi()
    fake.install(monkeypatch)

    assert (
        _run("cover", "set", *_target_args(video, tmp_path, png, "--apply", "--json"))
        == 0
    )
    uploaded = next(call for call in fake.calls if call[0] == "cover_up")[1]
    uploaded_path = Path(uploaded)
    assert uploaded != str(png)
    assert uploaded_path.suffix == ".jpg"
    assert fake.cover_bytes[:2] == b"\xff\xd8"
    assert not uploaded_path.exists(), "转换用的临时 JPEG 必须清掉"
    assert png.exists()
    names = fake.names()
    assert names.index("cover_up") < names.index("edit_video_info")
    assert json.loads(capsys.readouterr().out) == {
        "code": 0,
        "cover_url": fake.cover_result["data"]["url"],
    }


def test_cover_set_invalid_image_reports_admin_error_and_cleans_temp(
    monkeypatch, tmp_path, capsys
):
    video = _video(tmp_path)
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not an image")
    fake = FakeApi()
    fake.install(monkeypatch)

    created = []
    real_mkstemp = admin.tempfile.mkstemp

    def spy_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        created.append(Path(name))
        return fd, name

    monkeypatch.setattr(admin.tempfile, "mkstemp", spy_mkstemp)

    assert (
        _run("cover", "set", *_target_args(video, tmp_path, bad, "--apply", "--json"))
        == 1
    )
    out, err = capsys.readouterr()
    assert out == ""
    assert "图片无法识别或转换失败" in err
    assert "cover_up" not in fake.names()
    assert "edit_video_info" not in fake.names()
    assert len(created) == 1
    assert not created[0].exists()


def test_cover_set_preconditions_and_api_failures(monkeypatch, tmp_path, capsys):
    video = _video(tmp_path)
    image = tmp_path / "cover.jpg"
    image.write_bytes(b"jpeg")
    fake = FakeApi()
    fake.install(monkeypatch)

    assert (
        _run(
            "cover",
            "set",
            *_target_args(video, tmp_path, tmp_path / "nope.jpg", "--apply"),
        )
        == 1
    )
    assert "没有这张图" in capsys.readouterr().err

    fake.archive = {}
    fake.videos = []
    assert _run("cover", "set", *_target_args(video, tmp_path, image, "--apply")) == 1
    assert "字段缺失" in capsys.readouterr().err
    assert "cover_up" not in fake.names()

    fake.archive = {"title": "房间标题 2026-12-13", "aid": 1001, "duration": 100.0}
    fake.videos = [{"cid": 2002, "desc": "简介"}]
    fake.cover_result = {"code": -1, "message": "上传失败", "data": {}}
    assert (
        _run("cover", "set", *_target_args(video, tmp_path, image, "--apply", "--json"))
        == 1
    )
    out, err = capsys.readouterr()
    assert json.loads(out) == {"code": -1, "cover_url": None}
    assert "封面上传失败" in err
    assert "edit_video_info" not in fake.names()

    fake.cover_result = {
        "code": 0,
        "data": {"url": "https://i0.hdslb.com/bfs/archive/new.jpg"},
    }
    fake.edit_result = {"code": -2}
    assert (
        _run("cover", "set", *_target_args(video, tmp_path, image, "--apply", "--json"))
        == 1
    )
    out, _ = capsys.readouterr()
    assert json.loads(out)["code"] == -2
    assert "cover_up" in fake.names() and "edit_video_info" in fake.names()


def test_feishu_publish_failure_missing_file_and_json_warning(
    monkeypatch, tmp_path, capsys
):
    md = tmp_path / "note.md"
    md.write_text("# 标题\n正文\n", encoding="utf-8")
    results = []

    def fake_publish(md_path, title=None, timeout=None, trim_header=False):
        return results.pop(0)

    monkeypatch.setattr(feishu, "publish_markdown", fake_publish)

    assert _run("feishu", "publish", tmp_path / "missing.md", "--apply") == 1
    assert "没有这个文件" in capsys.readouterr().err

    results.append(PublishResult(error="脚本炸了", exit_code=1))
    assert _run("feishu", "publish", md, "--apply") == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert "脚本炸了" in err
    assert "https://" not in out

    results.append(
        PublishResult(
            url="https://feishu.example/docx/x",
            exit_code=0,
            warning="标题过长",
            public=False,
        )
    )
    assert _run("feishu", "publish", md, "--apply", "--json") == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == {
        "url": "https://feishu.example/docx/x",
        "public": False,
        "warning": "标题过长",
    }
    assert "标题过长" in err
    assert "公开链接" in err


def test_feishu_publish_stdout_only_url_or_json(monkeypatch, tmp_path, capsys):
    md = tmp_path / "note.md"
    md.write_text("# 标题\n正文\n", encoding="utf-8")
    url = "https://feishu.example/docx/strict"
    calls = []
    results = [
        PublishResult(url=url, exit_code=0, public=True),
        PublishResult(url=url, exit_code=0, public=False, warning="标题过长"),
    ]

    def fake_publish(md_path, title=None, timeout=None, trim_header=False):
        calls.append(title)
        return results.pop(0)

    monkeypatch.setattr(feishu, "publish_markdown", fake_publish)

    assert _run("feishu", "publish", md) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "只读" in err
    assert "文件：" in err and "正文：" in err
    assert calls == []

    assert _run("feishu", "publish", md, "--apply") == 0
    out, err = capsys.readouterr()
    assert out == url + "\n"
    for word in ("文件", "正文", "只读", "标题", "剥头部"):
        assert word not in out
    assert "文件：" in err
    assert "正文：" in err
    assert "标题：" in err
    assert "剥头部：" in err
    assert calls == [None]


def test_feishu_list_invokes_script_and_checks_prerequisites(
    monkeypatch, tmp_path, capsys
):
    script = tmp_path / "feishu-publish.mjs"
    script.write_text("// stub\n", encoding="utf-8")
    monkeypatch.setattr(feishu, "PUBLISH_SCRIPT", script)
    calls = []
    monkeypatch.setattr(admin.shutil, "which", lambda name: "/opt/homebrew/bin/node")
    monkeypatch.setattr(admin.subprocess, "call", lambda argv: calls.append(argv) or 0)

    assert _run("feishu", "list") == 0
    assert calls == [["/opt/homebrew/bin/node", str(script), "--list"]]

    monkeypatch.setattr(admin.shutil, "which", lambda name: None)
    assert _run("feishu", "list") == 1
    assert "node" in capsys.readouterr().err

    monkeypatch.setattr(admin.shutil, "which", lambda name: "/opt/homebrew/bin/node")
    monkeypatch.setattr(feishu, "PUBLISH_SCRIPT", tmp_path / "missing.mjs")
    assert _run("feishu", "list") == 1
    assert "找不到发布脚本" in capsys.readouterr().err
    assert len(calls) == 1


def test_main_maps_argument_errors_to_exit_1_and_help_to_0(capsys):
    assert admin.main(["bogus"]) == 1
    assert admin.main(["video", "info"]) == 1
    assert admin.main(["toc", "post"]) == 1
    assert admin.main(["--help"]) == 0
    out, err = capsys.readouterr()
    assert "usage" in out.lower()
    assert "usage" in err.lower()


def test_admin_uses_target_streamer_cookies(tmp_path, monkeypatch, capsys):
    """手工命令必须按目标场次的 streamer 取 cookies，不能一律用 default 账号。"""
    cfg = tmp_path / "post.conf"
    cfg.write_text(
        "[default]\ncookies=/c/default.json\n\n"
        "[streamer.测试主播]\ncookies=/c/xiaoxiao.json\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(post_config, "CONFIG_PATH", cfg)
    video = _video(tmp_path, streamer="测试主播", remark="测试主播")
    fake = FakeApi()
    fake.install(monkeypatch, patch_cookies=False)
    seen = []
    monkeypatch.setattr(biliapi, "load_cookies",
                        lambda path: seen.append(path) or dict(COOKIES))

    assert _run("video", "info", video, "--record-dir", tmp_path, "--json") == 0

    assert seen == ["/c/xiaoxiao.json"]
