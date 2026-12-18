"""测试环境隔离：不真发飞书、不真发桌面通知。"""

import pytest

FIXTURE_DOC_URL = "https://feishu.example/docx/test-fixture"


@pytest.fixture(autouse=True)
def _no_real_feishu_publish(monkeypatch, request):
    from bilirec.post.feishu import PublishResult

    if request.node.path.name == "test_feishu.py":
        return

    def fake_publish(md_path, title=None, timeout=None, trim_header=False):
        return PublishResult(url=FIXTURE_DOC_URL, exit_code=0)

    monkeypatch.setattr("bilirec.post.feishu.publish_markdown", fake_publish)


@pytest.fixture(autouse=True)
def _asr_lock_in_tmp(tmp_path, monkeypatch):
    """ASR 锁是进程间文件锁：测试里指到 tmp_path，别污染 ~/.cache 或跨套件互锁。"""
    from bilirec.post import meta

    monkeypatch.setattr(meta, "_ASR_LOCK_PATH", tmp_path / "asr.lock")
