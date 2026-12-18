import pytest

from bilirec import config


def test_load_config(tmp_path):
    path = tmp_path / "bilirec.toml"
    path.write_text(
        'record_dir = "/tmp/rec"\ndisk_min_gb = 5\npreview = true\n\n'
        '[[rooms]]\nroom_id = "10001"\nremark = "测试主播"\n',
        encoding="utf-8")
    cfg = config.load(str(path))
    assert cfg.record_dir == "/tmp/rec"
    assert cfg.disk_min_gb == 5
    assert cfg.preview is True
    assert [(r.room_id, r.remark) for r in cfg.rooms] == [(10001, "测试主播")]


def test_remark_cannot_contain_slash():
    with pytest.raises(config.ConfigError):
        config.Room(10001, "a/b")


def test_remark_cannot_be_empty():
    with pytest.raises(config.ConfigError):
        config.Room(10001, "")


def test_duplicate_room_ids_are_rejected(tmp_path):
    """同一个 room_id 配两遍会算出同名 .part，两个 worker 同秒开录互相截断。"""
    path = tmp_path / "dup.toml"
    path.write_text(
        '[[rooms]]\nroom_id = "10001"\nremark = "测试主播"\n\n'
        '[[rooms]]\nroom_id = 10001\nremark = "另一个"\n',
        encoding="utf-8")
    with pytest.raises(config.ConfigError) as excinfo:
        config.load(str(path))
    assert "10001" in str(excinfo.value)


def test_adhoc_rejects_duplicate_room_ids():
    with pytest.raises(config.ConfigError):
        config.adhoc([10001, 10001])


def test_config_needs_rooms(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('record_dir = "/tmp/rec"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load(str(path))


def test_cli_override_wins():
    cfg = config.adhoc([10001], record_dir="/tmp/x")
    cfg = config.apply_overrides(cfg, {"record_dir": "/tmp/y", "preview": None})
    assert cfg.record_dir == "/tmp/y"
    assert cfg.preview is False


def test_bitrate_is_configurable(tmp_path):
    path = tmp_path / "b.toml"
    path.write_text(
        'video_bitrate = "8000k"\nmax_danmaku = 60\n\n'
        '[[rooms]]\nroom_id = "10001"\nremark = "测试主播"\n',
        encoding="utf-8")
    cfg = config.load(str(path))
    assert cfg.video_bitrate == "8000k"
    assert cfg.max_danmaku == 60


def test_max_danmaku_zero_means_auto_and_negative_is_rejected(tmp_path):
    path = tmp_path / "d.toml"
    path.write_text(
        "max_danmaku = 0\n\n[[rooms]]\nroom_id = \"10001\"\nremark = \"测试主播\"\n",
        encoding="utf-8",
    )
    assert config.load(str(path)).max_danmaku == 0
    path.write_text(
        "max_danmaku = -1\n\n[[rooms]]\nroom_id = \"10001\"\nremark = \"测试主播\"\n",
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError) as excinfo:
        config.load(str(path))
    assert "max_danmaku" in str(excinfo.value)


def test_defaults():
    cfg = config.adhoc([10001])
    assert cfg.video_bitrate == ""
    assert cfg.max_danmaku == 0
    assert cfg.output_width == 1920
    assert cfg.output_height == 1080
    assert cfg.output_fps == 30
    assert cfg.preview is False
    assert cfg.disk_min_gb == 2.0


def test_output_canvas_is_configurable(tmp_path):
    path = tmp_path / "o.toml"
    path.write_text(
        'output_width = 1280\noutput_height = 720\noutput_fps = 60\n\n'
        '[[rooms]]\nroom_id = "10001"\nremark = "测试主播"\n',
        encoding="utf-8")
    cfg = config.load(str(path))
    assert (cfg.output_width, cfg.output_height, cfg.output_fps) == (1280, 720, 60)


def test_output_canvas_rejects_bad_values(tmp_path):
    path = tmp_path / "b.toml"
    path.write_text(
        'output_width = 0\noutput_height = 9000\noutput_fps = 300\n\n'
        '[[rooms]]\nroom_id = "10001"\nremark = "测试主播"\n',
        encoding="utf-8")
    with pytest.raises(config.ConfigError) as excinfo:
        config.load(str(path))
    message = str(excinfo.value)
    assert "output_width" in message
    assert "output_height" in message
    assert "output_fps" in message


def test_config_rejects_bad_types_with_key_names(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(
        'disk_min_gb = "two"\nmax_danmaku = "many"\npreview = "maybe"\n\n'
        '[[rooms]]\nroom_id = "10001"\nremark = "测试主播"\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError) as excinfo:
        config.load(str(path))
    message = str(excinfo.value)
    assert "disk_min_gb" in message
    assert "max_danmaku" in message
    assert "preview" in message


def test_config_rejects_out_of_range_values(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(
        'port = 70000\nmax_danmaku = 500\n\n'
        '[[rooms]]\nroom_id = "10001"\nremark = "测试主播"\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError) as excinfo:
        config.load(str(path))
    message = str(excinfo.value)
    assert "port" in message and "max_danmaku" in message


def test_config_coerces_numeric_strings_and_bool_strings(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text(
        'max_danmaku = "45"\ndisk_min_gb = "2.5"\npreview = "false"\n'
        'notify = "true"\n\n[[rooms]]\nroom_id = "10001"\nremark = "测试主播"\n',
        encoding="utf-8",
    )
    cfg = config.load(str(path))
    assert cfg.max_danmaku == 45
    assert cfg.disk_min_gb == 2.5
    assert cfg.preview is False
    assert cfg.notify is True


def test_config_warns_about_unknown_keys(tmp_path, capsys):
    path = tmp_path / "c.toml"
    path.write_text(
        'record_dir = "/tmp/rec"\nsleeep_seconds = 5\n\n'
        '[[rooms]]\nroom_id = "10001"\nremark = "测试主播"\n',
        encoding="utf-8",
    )
    config.load(str(path))
    err = capsys.readouterr().err
    assert "sleeep_seconds" in err


def test_apply_overrides_validates_too():
    cfg = config.adhoc([10001])
    with pytest.raises(config.ConfigError):
        config.apply_overrides(cfg, {"max_danmaku": "abc"})


def test_cli_reports_config_error_with_exit_code_instead_of_traceback(tmp_path, monkeypatch, capsys):
    """配置写错要打一行「配置错误」并以 2 退出，不抛 traceback。

    抛异常会被 launchd 当成崩溃反复拉起，真正的错因埋在栈里；退出码 2 配合
    plist 的 ThrottleInterval 才是可控的重试。
    """
    from bilirec import __main__ as cli

    path = tmp_path / "c.toml"
    path.write_text(
        'max_danmaku = "many"\n\n[[rooms]]\nroom_id = "10001"\nremark = "测试主播"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("sys.argv", ["bilirec", "--config", str(path)])
    # pytest 的捕获流没有 fileno，faulthandler.enable 在这里必然抛；它和配置校验无关。
    monkeypatch.setattr("faulthandler.enable", lambda: None)

    assert cli.main() == 2
    # 日志走 stdout（launchd 接到 bilirec-record.log），错因得出现在其中一路
    captured = capsys.readouterr()
    assert "max_danmaku" in captured.out + captured.err


@pytest.mark.parametrize("remark", ["主播:甲", "测试主播 ", " .测试主播", "a*b", "a?b"])
def test_remark_must_round_trip_through_filename(remark):
    """remark 会被写进文件名再解析回来当身份，不能被 safe_remark 改写。"""
    with pytest.raises(config.ConfigError):
        config.Room(10001, remark)


def test_safe_remark_round_trip_for_allowed_names():
    from bilirec.record import safe_remark

    for remark in ("测试主播", "Tom Cat", "A.B", "主播_甲"):
        assert safe_remark(remark) == remark
