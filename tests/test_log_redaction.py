"""日志脱敏：异常里带进来的 CDN 签名 URL 只能留下路径。"""

from bilirec import log as log_mod


def test_log_redacts_signed_url_query(capsys):
    url = ("https://cdn.example/live.flv?expires=1797355391&sign=SECRET"
           "&token=TOKEN")
    log_mod.log(f"native: 打开源失败 HTTPNotFoundError: '{url}'，重连第 1 次", "WARN")
    out = capsys.readouterr().out
    assert "https://cdn.example/live.flv?<redacted>" in out
    assert "expires=1797355391" not in out
    assert "sign=SECRET" not in out
    assert "token=TOKEN" not in out
    assert "重连第 1 次" in out


def test_log_keeps_plain_url(capsys):
    log_mod.log("preview: http://127.0.0.1:19170/")
    assert "http://127.0.0.1:19170/" in capsys.readouterr().out
