import builtins

import pytest

from bilirec.post import config
from bilirec.post.config import load_config


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    p = tmp_path / "config"
    monkeypatch.setattr("bilirec.post.config.CONFIG_PATH", p)
    return p


def test_load_config_defaults(config_file):
    config_file.write_text("[default]\n", encoding="utf-8")
    result = load_config()
    assert result["tid"] == 36  # 知识主分区（171=游戏-电子竞技，勿用）
    assert result["copyright"] == 2
    assert result["publish_mode"] == "video"


def test_load_config_publish_mode_streamer_override(config_file):
    config_file.write_text(
        "[default]\n\n[streamer.测试主播]\npublish_mode=article\n",
        encoding="utf-8",
    )
    result_default = load_config()
    assert result_default["publish_mode"] == "video"
    result_streamer = load_config(streamer_name="测试主播")
    assert result_streamer["publish_mode"] == "article"


def test_load_config_publish_mode_invalid_falls_back_to_video(config_file, capsys):
    """残留 local 等未知 publish_mode 不得静默放行：警告并回退默认 video。"""
    config_file.write_text(
        "[default]\npublish_mode=local\n",
        encoding="utf-8",
    )
    result = load_config()
    assert result["publish_mode"] == "video"
    err = capsys.readouterr().err
    assert "publish_mode" in err and "回退" in err


def test_load_config_publish_mode_invalid_streamer_falls_back_to_default_section(
    config_file, capsys
):
    """streamer 残留 local + default 段合法值（如全局 article）→ 回退继承 default 段值。"""
    config_file.write_text(
        "[default]\npublish_mode=article\n\n[streamer.主播]\npublish_mode=local\n",
        encoding="utf-8",
    )
    result = load_config(streamer_name="主播")
    assert result["publish_mode"] == "article"
    err = capsys.readouterr().err
    assert "回退" in err


def test_load_config_cover_enabled_is_boolean(config_file):
    """配置读进来都是字符串，`"false"` 是真值——开关不显式解析就永远关不掉。"""
    config_file.write_text("[default]\n", encoding="utf-8")
    assert load_config()["cover_enabled"] is True, "默认开：每场投稿都生成封面"

    config_file.write_text("[default]\ncover_enabled=false\n", encoding="utf-8")
    assert load_config()["cover_enabled"] is False

    config_file.write_text("[default]\ncover_enabled=true\n", encoding="utf-8")
    assert load_config()["cover_enabled"] is True


def test_load_config_season_id_streamer_override(config_file):
    config_file.write_text(
        "[default]\n\n[streamer.测试主播]\nseason_id=1234567\n",
        encoding="utf-8",
    )
    assert load_config()["season_id"] == ""
    assert load_config(streamer_name="测试主播")["season_id"] == "1234567"


def test_load_config_int_fields(config_file):
    config_file.write_text("[default]\ntid=200\ncopyright=1\n", encoding="utf-8")
    result = load_config()
    assert result["tid"] == 200
    assert result["copyright"] == 1


def test_load_config_streamer_override(config_file):
    config_file.write_text(
        "[default]\ntid=36\n\n[streamer.测试主播]\ntid=121\nasr_language=English\n",
        encoding="utf-8",
    )
    result = load_config(streamer_name="测试主播")
    assert result["tid"] == 121
    assert result["asr_language"] == "English"
    result_default = load_config(streamer_name="other")
    assert result_default["tid"] == 36


# --- interactive_setup ---


def _patch_cfg_paths(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "bilibili-stream-ai"
    monkeypatch.setattr(config, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(config, "CONFIG_PATH", cfg_dir / "config")


def test_interactive_setup_basic(monkeypatch, tmp_path):
    _patch_cfg_paths(tmp_path, monkeypatch)
    answers = iter(["/path/cookies.json"])
    monkeypatch.setattr(builtins, "input", lambda _: next(answers))

    result = config.interactive_setup()

    assert result["cookies"] == "/path/cookies.json"
    assert config.CONFIG_PATH.exists()
    content = config.CONFIG_PATH.read_text()
    assert "cookies=/path/cookies.json" in content


def test_interactive_setup_empty_uses_default(monkeypatch, tmp_path):
    """cookies 有默认值 ""，空输入直接取默认（不再重试）。"""
    _patch_cfg_paths(tmp_path, monkeypatch)
    answers = iter([""])
    monkeypatch.setattr(builtins, "input", lambda _: next(answers))

    result = config.interactive_setup()

    assert result["cookies"] == ""
    assert config.CONFIG_PATH.exists()
    assert "cookies=" in config.CONFIG_PATH.read_text()


def test_interactive_setup_eof_fallback(monkeypatch, tmp_path):
    _patch_cfg_paths(tmp_path, monkeypatch)

    def raise_eof(_):
        raise EOFError

    monkeypatch.setattr(builtins, "input", raise_eof)

    result = config.interactive_setup()

    assert result["cookies"] == ""
    assert config.CONFIG_PATH.exists()
    content = config.CONFIG_PATH.read_text()
    assert "cookies=" in content


def test_load_config_first_run_triggers_setup(monkeypatch, tmp_path):
    _patch_cfg_paths(tmp_path, monkeypatch)
    answers = iter(["/cookies.json"])
    monkeypatch.setattr(builtins, "input", lambda _: next(answers))

    result = load_config()

    assert result["cookies"] == "/cookies.json"
    assert config.CONFIG_PATH.exists()


def test_load_config_transcribe_enabled_is_boolean(config_file):
    """开关必须显式解析成 bool：字符串 "false" 是真值，开关会永远为开。"""
    config_file.write_text("[default]\n", encoding="utf-8")
    assert load_config()["transcribe_enabled"] is True

    config_file.write_text("[default]\ntranscribe_enabled=false\n", encoding="utf-8")
    assert load_config()["transcribe_enabled"] is False

    config_file.write_text("[default]\ntranscribe_enabled=true\n", encoding="utf-8")
    assert load_config()["transcribe_enabled"] is True


def test_bad_int_value_warns_and_keeps_default(config_file, capsys):
    config_file.write_text("[default]\npi_timeout=soon\n", encoding="utf-8")
    result = load_config()
    assert result["pi_timeout"] == config.DEFAULTS["pi_timeout"]
    assert "pi_timeout" in capsys.readouterr().err


def test_corrupt_ini_falls_back_to_defaults(config_file, capsys):
    config_file.write_text("这不是 ini\n没有段头\n", encoding="utf-8")
    result = load_config()
    assert result["tid"] == config.DEFAULTS["tid"]
    assert "读不了" in capsys.readouterr().err


def test_load_config_bad_title_format_falls_back_with_warning(config_file, capsys):
    """title_format 占位符写错要在加载期识别：告警并回退默认模板，daemon 不崩。"""
    config_file.write_text(
        "[default]\ntitle_format={name} {no_such_placeholder}\n",
        encoding="utf-8",
    )
    result = load_config()
    assert result["title_format"] == config.DEFAULTS["title_format"]
    err = capsys.readouterr().err
    assert "title_format" in err and "回退" in err


def test_load_config_bad_title_format_streamer_falls_back_to_default_section(
    config_file, capsys
):
    config_file.write_text(
        "[default]\ntitle_format={name} {date}\n\n"
        "[streamer.主播]\ntitle_format={name} {typo}\n",
        encoding="utf-8",
    )
    result = load_config(streamer_name="主播")
    assert result["title_format"] == "{name} {date}"
    assert "title_format" in capsys.readouterr().err


def test_load_config_unclosed_brace_title_format_falls_back(config_file, capsys):
    config_file.write_text("[default]\ntitle_format={name\n", encoding="utf-8")
    result = load_config()
    assert result["title_format"] == config.DEFAULTS["title_format"]
    assert "title_format" in capsys.readouterr().err


def test_percent_in_streamer_section_does_not_break_config(config_file):
    config_file.write_text(
        "[default]\n\n[streamer.测试主播]\ntag=知识 100%\n",
        encoding="utf-8",
    )
    result = load_config(streamer_name="测试主播")
    assert result["tag"] == "知识 100%"
