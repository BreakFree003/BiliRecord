# BiliRecord

把 B 站直播的弹幕和 SC 直接烧进画面，一场直播只产出一个可直接播放的 FLV。

## 特点

- 边录边合成，只编码一次：Python 负责拉流、解封装、弹幕调度与录制；原生进程用 VideoToolbox 解码/编码、Metal 合成，不做二次压制。
- 一场直播一个文件：断流重连、进程崩溃、看门狗或 daemon 重启都续写同一个 `.flv.part`，下播或换场才封口，没有中间分段和合并步骤。
- 弹幕与 SC：滚动、顶部、底部弹幕按轨道避让；SC 按金额档位画成卡片；礼物和舰长不上屏。
- 多房间常驻：每个房间独立 worker，支持崩溃恢复与磁盘低水位保护；可选 HTTP-FLV 预览，默认关闭。
- 可选后处理：封口后自动转录、AI 分析、封面、B 站投稿与发布，支持专栏文章模式和飞书文档兜底；发布默认仅自己可见，确认后再公开并补合集、目录评论、笔记和字幕。
- macOS 原生管线：Apple Silicon 上单路 1080p30 实测约 0.06–0.07 核。

## 跑起来

需要 macOS、Xcode Command Line Tools、Python 3.11+，以及 Homebrew 的 ffmpeg 和 pkg-config。

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
tools/build_native.sh
cp bilirec.example.toml bilirec.toml
# 编辑 bilirec.toml 里的 record_dir 和 [[rooms]]
.venv/bin/python -m bilirec --config bilirec.toml
```

单房间试录：`.venv/bin/python -m bilirec 10001 --duration 60 --record-dir /tmp/rec`。

只支持 H.264 视频 + AAC 音频源；会员直播只有 HLS，本链路不录。后处理默认关闭，打开 `post_enabled` 前需配置 `~/.config/bilirec/post.conf`，并准备 B 站 cookies、ASR 与 pi CLI，细节见 [后处理链路](docs/post-pipeline.md) 和 [状态机](docs/spec/state.md)。原生构建与协议见 [native/flv_probe/README.md](native/flv_probe/README.md)。

开发自检：安装 `requirements-dev.txt` 后运行 `tools/check.sh`。

## License

[MIT](LICENSE) © 2026 BreakFree。第三方组件许可见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。本项目为非官方工具，与哔哩哔哩无关联。
