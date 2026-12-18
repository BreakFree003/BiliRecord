# 原生 FLV 零拷贝进程

`zc_pipe` 是零拷贝链路的生产编码进程：`bilirec/native_room.py` 把 H.264 压缩包、AAC
包和弹幕/SC 卡片纹理按二进制协议写进它的 stdin，它在本进程内完成 H.264 解码 →
Metal 合成弹幕与卡片 → VideoToolbox 编码 → libavformat 封 FLV，再从 stdout 吐出
FLV 字节。Python 侧仍负责拉流、解封装、时间轴、弹幕调度、预览和录制泵（见根
README「跑起来」）。`zc_flv` 是同一套原生能力的离线单文件探针，只用于性能验证，
不在生产链路上。

直播源（`NativeRoom._paced`，默认 HTTP 源即开启）下 Python 不再按墙钟丢压缩视频包：每包都送进解码器，
成片时间轴由 `zc_pipe` 在解码之后按墙钟发牌。`NativeEncoder.start(pacing=True)` 会给原生进程注入
`BILIREC_NATIVE_PACING=1`；本地回放与 `BILIREC_TEST_NO_PACING=1` 不注入，保持按源 pts 出帧的旧时间轴。paced 模式每处理
一个命令取墙钟，间隔 ≤10 秒计入输出时钟（CDN 一两秒突发属于正常节奏），只有超过
10 秒的长停顿才视为断流暂停（丢弃重排缓冲与上一张可补帧图，时钟对齐到已输出帧数）；
可显示帧按源 pts 排序后，落后墙钟的丢掉，源帧断档时用最后一帧已解码画面补位，保证
成片时长与录制时长一致且不丢参考链。

## 构建与验收

`zc_pipe` 与 `zc_flv` 都由 `tools/build_native.sh` 构建，产物不进 git；改源码或换机器后重编：

```sh
tools/build_native.sh            # 构建 zc_pipe 与 zc_flv
tools/build_native.sh --clean    # 先删旧产物再构建
tools/check_native.sh            # 构建 + 原生协议测试 + 端到端测试
tools/check_native.sh --tsan     # 再追加 ThreadSanitizer 验收
```

- `build_native.sh`：先检查 macOS/`cc`/`swiftc`/`pkg-config`/`ffmpeg`/Python `av`，打印工具链版本，再用 `cc -O2` 编一次 `flv_io.o`，用 `swiftc -swift-version 5 -O` 分别链接 `zc_pipe` 与 `zc_flv`。产物先写临时文件再原子替换，不会让正在跑的测试读到半成品。退出码：0 成功、2 依赖缺失、1 构建失败。
- `check_native.sh`：先调用 `build_native.sh`，再跑 `tests/test_native_protocol.py` 与 `tests/test_native_e2e.py`；`--tsan` 追加调用 `tools/build_zc_pipe_tsan.sh`，并核对脚本退出码为 0、输出不含 `ThreadSanitizer` 报告且给出「TSan 无报告」确认。退出码：0 通过、1 构建失败、2 依赖缺失、3 pytest 失败、4 TSan 失败。
- 依赖：Xcode Command Line Tools（`cc`/`swiftc`）、`pkg-config` 与 ffmpeg 开发库（`pkg-config --exists libavformat libavcodec libavutil`）、`ffmpeg` 命令（测试生成样片）、带 `av`/`numpy`/`pytest` 的 Python（仓库 `.venv`）。没有编译或编译失败时 `NativeEncoder.start()` 抛 `FileNotFoundError`，日志可见。
- 本机实测（2026-12-15，arm64）：macOS 27.3、Apple Swift 6.4.2、ffmpeg 9.1、pkg-config 3.0.11（libavformat 63.16.100 / libavcodec 63.24.100 / libavutil 61.19.100）、Apple clang 21.0.0、Python 3.14.11 + PyAV 19.0.2。`build_native.sh --clean` 约 4 秒，`check_native.sh` 约 30 秒（32 passed），`check_native.sh --tsan` 约 40 秒。

### ThreadSanitizer 验收

`inFlight`（保留在编 CVPixelBuffer 的数组）在主线程 append、VideoToolbox 编码回调
线程 remove，属于 Python 测试摸不到的跨线程状态。改这里之后跑一遍 TSan：

```sh
tools/check_native.sh --tsan         # 构建 + 测试 + TSan
tools/build_zc_pipe_tsan.sh          # 只跑 TSan：构建 zc_pipe_tsan + 60fps 600 帧端到端
tools/build_zc_pipe_tsan.sh --keep   # 保留临时目录（源样片与 tsan.log）
```

TSan 脚本用 `swiftc -sanitize=thread` 另编一份 `native/flv_probe/zc_pipe_tsan`（产物同样
不进 git），把 60fps 源按协议喂完，断言 stderr 里没有 `ThreadSanitizer` 报告；
`TSAN_OPTIONS` 可覆盖。inFlight 与帧计数统一由一把 `NSLock` 保护。

## 协议

stdin 是命令流，全部小端；stdout 只输出 FLV；状态、错误和收尾统计都走 stderr
（最后一行形如 `frames=… encoded=… decode_fail=… encode_fail=… write_fail=…
received=… patch_drop=… uv_drop=… patch_limit=… uv_limit=… patch_miss=…
uv_miss=… patch_alloc_fail=…`，启动日志会被 Python 侧 40 行缓冲挤掉，默认值与
计数以收尾这一行为准）。所有命令都是「1 字节命令 + 定长头 + body」，
读不满就是协议错。

| 命令 | 值 | 结构（小端） |
| --- | --- | --- |
| CONFIG | `0x01` | `u32 width, u32 height, u32 fps, u32 bitrate, u32 video_extradata_len, u32 audio_extradata_len, u32 source_fps`（28B，`source_fps` 当前忽略），随后 `video_extradata_len` 字节 avcC 与 `audio_extradata_len` 字节 AAC AudioSpecificConfig |
| VIDEO | `0x02` | `i64 pts_ms, u32 size, u32 key`，随后 `size` 字节 H.264 帧（AVCC，4 字节 NAL 长度前缀，与 avcC 配套） |
| AUDIO | `0x03` | `i64 pts_ms, u32 size`，随后 `size` 字节 AAC 原始帧 |
| PATCH | `0x04` | `u32 id, u32 w, u32 h`，随后 `w*h` 字节 Y 与 `w*h` 字节 alpha（各 8bit） |
| QUIT | `0x06` | 无 body，冲刷未编码帧、写 trailer 后正常退出 |
| DANMAKU | `0x07` | `u32 pid, i32 y, i32 mode, u32 w, u32 speed(px/s), u32 life_ms` |
| CARD | `0x08` | `u32 id, i32 x, i32 y, i64 life_ms`；`id=0` 清空全部，`life_ms<=0` 撤掉该卡 |
| PATCH_UV | `0x09` | `u32 id, u32 w, u32 h`，随后 `w*h*2` 字节 RG8 色度平面（卡片专用） |
| RECONFIG | `0x0A` | `u32 src_width, u32 src_height, u32 video_extradata_len`，随后新的 avcC；只替换 H.264 解码器，输出画布/编码器/FLV 路径不变，新尺寸的帧在 Metal 里线性缩放到 CONFIG 的画布 |

字段上限（超出按协议错 `exit 2`）：`width/height` 与 RECONFIG 的 `src_width/src_height` 在 `(0, 8192]`、`fps` 在
`[1, 240]`、`bitrate` 在 `(0, 200_000_000]`、extradata 各 `≤1MiB`、VIDEO body
`<16MiB`、AUDIO body `<1MiB`、PATCH 每边 `≤4096`、PATCH_UV 每边 `≤2048`。
CONFIG 的 `width/height/fps` 是输出画布；初始 video extradata 的分辨率可以和画布不同，
此时首帧开始就按画布缩放。源换分辨率/SPS 时 Python 发 RECONFIG，不重建编码器、不换文件。
坐标（DANMAKU 的 y、CARD 的 x/y）统一经 `Int32(clamping:)` 收敛并夹进画面，垃圾
输入不会再触发 `Int32` 溢出 trap（SIGTRAP）。

### 退出码

| 码 | 含义 |
| --- | --- |
| 0 | 正常收到 QUIT，pending 帧已编码、trailer 已写 |
| 2 | CONFIG 非法（fps/尺寸/码率/extradata 越界）或协议错（未知命令、长度越界、截断、未发 QUIT 就 EOF） |
| 3 | IO 失败（打不开输出、写视频/音频/trailer 失败）、`received>0 && encoded==0`（收到视频包但一帧都没编出来），或持续解码/编码/写出失败达到阈值（见下） |

持续失败判定：连续 90 个视频包解不出（30fps 约 3 秒；真实直播 GOP 为 60 帧，单个
坏帧可能断参考链到下一个关键帧，阈值高于一个 GOP 不误杀）、连续 30 帧编不出或写
不出、或收到新视频包后超过 15 秒没有任何编码帧成功，都会在收尾前 break 主循环、
打一行 `fatal: <原因>`、冲刷已编码帧后 `exit 3`。偶发单坏帧只累计 `decode_fail`，
后续帧/关键帧成功即恢复，不触发 fatal。

Python 侧按约定读取该退出码：非 0 视为异常（`close()` 上报），录制侧据此把场次
计入 fatal，不再按成功封口。收尾 stats 还会被 `NativeRoom` 解析进 meta 的
`encoded/received/decode_fail/encode_fail/write_fail`、`health()` 与收尾日志；
失败计数非 0 时打 WARN，失败帧占多数且达到阈值口径时即使旧二进制 exit 0 也按 fatal
处理。断流空档 `outages` 从最后一个实际写进编码器的媒体包起记到重连后首个实际写进
编码器的媒体包（首次连接失败则从断开开始，或记到收尾），不足 1 秒也按 0.1 秒取整
记录；`reconnects` 记重连尝试次数，同一空档内的重试不重复开段。重连成功会清掉
`_offline_hits` 并推进 probe generation，旧 probe 的迟到结果被丢弃。

### 资源上限与生命周期

- patch 缓存默认 256 项，UV 缓存默认 64 项。`BILIREC_PATCH_CACHE` 只在能解析为整数
  且 `>= 64` 时生效，否则静默回退默认 256（不是 clamp 到 64）；UV 不设环境变量。
  只淘汰当前没有活跃弹幕/卡片引用的纹理；全都占用时丢新 patch 并打日志、
  `patch_drop`/`uv_drop` 计数，不静默少画。
- Python 每条弹幕每次出现都先发 PATCH 再发 DANMAKU，SC 卡片 pid 按实例唯一化；
  被淘汰的纹理再次出现时由重发补回。复用缺失在绘制时分别计入 `patch_miss`
  （弹幕/卡片缺字模）与 `uv_miss`（卡片缺色度），`makePatch`/`makeTexture` 失败计入
  `patch_alloc_fail` 并打日志。正常路径应全 0；非 0 说明有淘汰后没补发或纹理分配失败。
- 断流/视频停顿：活跃判定同时要求 video age ∈ [0, life] 且墙钟 age ≤
  `life + 2000ms`。没有视频帧推进时 `lastVideoPts` 冻结，只靠 video age 会让所有
  新条目一直算活跃、撑满小缓存；墙钟上限保证断流期间不积累过期条目，恢复后也不把
  积压弹幕一次性补画。正常播放时由视频时间主导，行为不变。
- 活跃弹幕/卡片上限由 Python 侧保证（滚动弹幕按 13 条轨道容量自然限制，另有
  200 条安全上限；顶部/底部固定弹各 1 行；卡片 6 张）。协议层故意灌超过缓存的
  并发活跃输入仍可能 `patch_drop`，由计数与日志暴露。
- 首帧编码成功前的音频排队上限 2000 包 / 600 秒，超过 `exit 3`，避免视频长期解不
  出时内存整场线性涨。
- 主循环每条命令包在 `autoreleasepool` 里执行，每帧 Metal 临时对象随命令结束释放；
  3 小时长跑的原生 RSS 单调上涨问题已修复，当前 RSS 由 `native: status` 日志每
  10 秒采样并按长跑回归监控。
- 直播 paced 模式下 `ready` 只保留最近 `max(8, min(30, fps/2))` 个已解码可显示帧
  （30fps 为 15），源端每秒塞进 30–40 个包时多余帧从最旧丢；视频断档时补上一张
  已解码帧；只有到达间隔超过 10 秒的长停顿才不补并清空缓冲，重连后不接旧时间轴。
  B 站 CDN 正常会把一两秒的数据攒成突发再发，这种 >1 秒到达间隔仍按墙钟推进发牌，
  否则成片时间轴会被整段抹掉（真实抓包回放回归见 `tests/test_live_capture_replay.py`）。

## 测试

- `tests/test_native_e2e.py`：起真实录制链路（fault_proxy + bilirec）验证颜色、
  帧序、60fps 时间基和 SC 卡片（310 个后续 patch 在默认 256 下走淘汰路径后卡片纹理
  不被逐出）。另直接驱动 `NativeEncoder` 覆盖：64 项缓存淘汰后缺图计 `patch_miss`、
  重发 PATCH 后像素恢复；UV 淘汰计 `uv_miss`、重发 PATCH_UV 后恢复彩色；无 VIDEO
  断流期间 40+40 组 PATCH+DANMAKU 不触发 `patch_drop`、过期积压不参与恢复后的渲染。
- `tests/test_native_protocol.py`：直接对二进制喂字节，覆盖 CONFIG 极值、
  越界/截断/未知命令一律 `exit 2` 而非负信号、正常 CONFIG+QUIT `exit 0`、
  全帧解码失败 `exit 3`、首帧前音频队列溢出 `exit 3`、收尾 stats 的默认
  `patch_limit=256 uv_limit=64` 与 `BILIREC_PATCH_CACHE` 合法/非法回退语义；
  以及 30 好帧 + 90 坏帧 `exit 3`、单坏帧后关键帧恢复不误杀；另在临时目录编译
  `flv_io` 小 harness，验证音频乱序抬高 dts 时 pts 同步夹到 101/500、muxer 不再
  `Invalid argument`（缺少 cc/pkg-config/ffmpeg 开发库时该用例 skip）。
- `tests/test_native_room_lifecycle.py` / `tests/test_native_offline.py`：覆盖
  偶发坏帧照常封口但计数进 meta/health、持续失败按 fatal 抢救、open 成功无媒体包不
  结束空档、空档从最后一个已写媒体包起算（读超时前停包不丢）、断流中下播/stop/fail
  关闭空档、短空档与连续多次断流恢复、重连触发 RECONFIG、重连重置下播判定与旧
  probe 竞态。这些用例都用假容器/假时钟自动运行，不依赖 gitignored 抓包。
- `tests/test_native_pacing.py`：直播 paced 发送不丢视频包、首包关键帧语义不变、
  音频跟随媒体墙钟并限制领先 500ms、长断流后恢复、本地回放旧行为不变；另直接驱动
  二进制验证 `BILIREC_NATIVE_PACING=1` 对 1.5 倍重复源按墙钟丢帧、1.5 秒视频断档补帧
  后时长仍约 12 秒、1.5 秒 CDN 突发到达间隔不丢时间轴，默认不设时保持原 18 秒时间轴。
- `tests/test_live_capture_replay.py`：有真实抓包时用 `tools/capture_live.py`
  抓下的原始 FLV 和到达轨迹（16 秒里含 7 个 >1 秒到达间隔），缺失时在临时目录生成
  18 秒样片和 1.5 秒一桶的突发轨迹，经 `tools/replay_capture.py` 原节奏回放；验证
  成片仍接近 16 秒、约 30fps、音频末尾紧跟视频。干净检出不再因抓包缺失而 skip。
- `tests/test_fault_proxy.py`：验证 `tools/fault_proxy.py --live-edge --burst-hold`
  会把 tag 分桶攒到桶末突发发送、桶间留有 >1 秒空档，且 `--cut-at` 用正常 FIN
  关闭而不是 RST。

两份测试由 `tools/check_native.sh` 在构建后自动运行；直接跑 pytest 时，没有
`zc_pipe` 就自动 skip，`test_native_protocol.py` 里需要可解码视频帧的用例额外要求
ffmpeg。

### 部署与回滚

- 部署顺序：先停 daemon（`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.bilirec.plist`
  或 `kill` 当前进程并等它收尾）→ 更新代码 → `tools/build_native.sh` 重建二进制 →
  起 daemon（`launchctl bootstrap`）。不要在一场录制进行中重建或替换 `zc_pipe`。
- 混合版本：旧 T7 二进制（默认 2048、有活跃保护）+ 新 Python 可以跑，只是内存仍高；
  新 256 二进制 + 旧 Python 会在淘汰后漏画（旧 Python 不重发），收尾 stats 的
  `patch_miss` 会大于 0。更早的盲淘汰二进制不在兼容范围内。
- 回滚必须代码与二进制一起回滚：`git revert` 对应提交后重新 `tools/build_native.sh`
  （构建产物不进 git，只回滚源码不重建等于没回滚）。临时缓解可在 launchd plist 的
  `EnvironmentVariables` 写 `BILIREC_PATCH_CACHE=2048` 并重启 daemon；它只恢复 patch
  上限，不能恢复 UV 上限（64 是编译期常量）。

## zc_flv（离线探针，不是生产路径）

单文件跑通解封装 → 解码 → 合成 → 编码 → 封装的性能探针，用来对照 Python 路径的
CPU/内存，和 `zc_pipe` 一样由 `tools/build_native.sh` 构建：

```sh
tools/build_native.sh
cd native/flv_probe
./zc_flv ../../recordings/livecap_sample.flv /tmp/zc-native.flv 300
```

（路径换成任一本地 FLV 样片即可。）

2026-12-12 结果：300 帧 1080p30 → 视频 300 包、音频 468 包、1.04ms/帧、
0.031 核、峰值 RSS 50MB、10.0 秒 h264+aac 可解；同机 Python 路径是 9.3ms/帧、
0.28 核、132MB。

第五个参数传 `--control` 后从 stdin 读控制命令（这是 `zc_flv` 自己的旧协议，与上面
`zc_pipe` 的协议无关）：`01`+`u32 id`+`u32 w`+`u32 h`+Y+alpha 注册字模补丁；
`02`+`u32 n`+n×(`u32 id,i32 x,i32 y`) 替换当帧补丁列表；`03` 清空；`04` 收尾退出。
输出路径传 `-` 时 FLV 走 stdout，日志走 stderr。
