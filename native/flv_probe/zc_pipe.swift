import CoreMedia
import CoreVideo
import Dispatch
import Foundation
import Metal
import VideoToolbox

func log(_ text: String) {
    FileHandle.standardError.write((text + "\n").data(using: .utf8)!)
}

func readExact(_ fd: Int32, _ count: Int) -> Data? {
    var out = Data(count: count)
    var got = 0
    let ok = out.withUnsafeMutableBytes { raw -> Bool in
        while got < count {
            let n = read(fd, raw.baseAddress!.advanced(by: got), count - got)
            if n <= 0 { return false }
            got += n
        }
        return true
    }
    return ok ? out : nil
}

func u32(_ data: Data, _ at: Int) -> UInt32 {
    UInt32(data[at]) | UInt32(data[at + 1]) << 8 | UInt32(data[at + 2]) << 16 | UInt32(data[at + 3]) << 24
}

func i32(_ data: Data, _ at: Int) -> Int32 { Int32(bitPattern: u32(data, at)) }
func i64(_ data: Data, _ at: Int) -> Int64 { Int64(bitPattern: UInt64(u32(data, at)) | UInt64(u32(data, at + 4)) << 32) }

/// CONFIG 与命令字段的上限。协议本身没有版本号/握手，Python 又和这里共用 stdin，
/// 所以凡是能决定内存分配、线程数或 GPU 资源的值都在用之前校验，非法一律 exit(2)。
let maxPictureSize = 8192
let maxFps = 240
let maxBitrate = 200_000_000
let maxExtradataBytes = 1 << 20
let maxVideoBodyBytes = 1 << 24
let maxAudioBodyBytes = 1 << 20
let maxPatchDim = 4096
let maxPatchUV = 2048
/// 首帧编码成功前音频只能在内存里排队：上限约 2000 包 / 600 秒。
/// 视频链路长期解不出时继续排队会让内存整场线性涨，超限直接 exit(3)。
let maxQueuedAudioPackets = 2000
let maxQueuedAudioSpanMs: Int64 = 600_000
/// 真实直播 GOP 为 60 帧：单个坏帧可能让参考链断到下一个关键帧才恢复，
/// 连续失败阈值必须高于一个 GOP 才不误杀健康录制；连续 90 帧（30fps 约 3 秒）
/// 都解不出说明这一路已不可信，不能等到 QUIT 再按 exit 0 正常封口。
let maxConsecutiveDecodeFailures = 90
/// 编码失败不依赖参考链，连续 30 帧编不出就按致命处理。
let maxConsecutiveEncodeFailures = 30
/// 收到新视频包却这么久没有任何编码帧成功：编码器静默卡死/丢帧的兜底。
let maxNoEncodeMs: Int64 = 15_000
/// 纹理缓存上限。Python 侧每条弹幕出现都会重发 PATCH，被淘汰的文本再次出现时会
/// 补回；缓存只留小窗口，并只淘汰没被引用的条目。环境变量低于 64 或非法时回退默认值。
let patchCacheLimit: Int = {
    if let raw = ProcessInfo.processInfo.environment["BILIREC_PATCH_CACHE"],
       let value = Int(raw), value >= 64 {
        return value
    }
    return 256
}()
let uvCacheLimit = 64
/// 断流/视频停顿时 `lastVideoPts` 冻结，活跃判定再加一层墙钟上限：
/// 停顿期间超过 life + grace 的条目会被清掉，不占满小缓存，恢复后也不补播积压。
let wallGraceMs: Int64 = 2000

/// 协议坐标一律先扩到 64 位再收敛成 Int32：`Int32(x - 6)` 在 x 接近
/// INT32_MIN 时会溢出 trap（SIGTRAP），这里改成 clamp + 夹进画面范围。
func clampedCoord(_ raw: Int64, limit: Int) -> Int32 {
    let upper = Int64(max(0, limit - 1))
    return Int32(clamping: min(max(raw, 0), upper))
}

/// 滚动弹幕的 x 允许是负数（从右侧滑入、还没完全进入画面），只做溢出收敛。
func clampedX(_ raw: Int64) -> Int32 {
    Int32(clamping: raw)
}

/// 主线程与 VideoToolbox 编码回调线程共享的状态（inFlight、帧计数）统一走这把锁。
func withStateLock<T>(_ body: () -> T) -> T {
    stateLock.lock()
    defer { stateLock.unlock() }
    return body()
}

func h264Format(fromAvcC data: Data) -> CMFormatDescription? {
    let bytes = [UInt8](data)
    guard bytes.count >= 7, bytes[0] == 1 else { return nil }
    var i = 5
    let numSps = Int(bytes[i]) & 0x1f
    i += 1
    var params: [[UInt8]] = []
    for _ in 0..<numSps {
        guard i + 2 <= bytes.count else { return nil }
        let n = Int(bytes[i]) << 8 | Int(bytes[i + 1]); i += 2
        guard i + n <= bytes.count else { return nil }
        params.append(Array(bytes[i..<i + n])); i += n
    }
    guard i < bytes.count else { return nil }
    let numPps = Int(bytes[i]); i += 1
    for _ in 0..<numPps {
        guard i + 2 <= bytes.count else { return nil }
        let n = Int(bytes[i]) << 8 | Int(bytes[i + 1]); i += 2
        guard i + n <= bytes.count else { return nil }
        params.append(Array(bytes[i..<i + n])); i += n
    }
    guard !params.isEmpty else { return nil }
    var pointers: [UnsafePointer<UInt8>] = []
    var sizes: [Int] = []
    var allocated: [UnsafeMutablePointer<UInt8>] = []
    for p in params {
        let buf = UnsafeMutablePointer<UInt8>.allocate(capacity: p.count)
        buf.initialize(from: p, count: p.count)
        allocated.append(buf); pointers.append(UnsafePointer(buf)); sizes.append(p.count)
    }
    defer { for b in allocated { b.deallocate() } }
    var fd: CMFormatDescription?
    let status = CMVideoFormatDescriptionCreateFromH264ParameterSets(
        allocator: nil, parameterSetCount: pointers.count,
        parameterSetPointers: &pointers, parameterSetSizes: &sizes,
        nalUnitHeaderLength: 4, formatDescriptionOut: &fd)
    return status == noErr ? fd : nil
}

func avcC(from fd: CMFormatDescription) -> Data? {
    func param(_ index: Int) -> (UnsafePointer<UInt8>, Int)? {
        var ptr: UnsafePointer<UInt8>?
        var size = 0
        guard CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
            fd, parameterSetIndex: index, parameterSetPointerOut: &ptr,
            parameterSetSizeOut: &size, parameterSetCountOut: nil,
            nalUnitHeaderLengthOut: nil) == noErr, let ptr, size > 3 else { return nil }
        return (ptr, size)
    }
    guard let (sps, spsSize) = param(0), let (pps, ppsSize) = param(1) else { return nil }
    var out = Data([1, sps[1], sps[2], sps[3], 0xFF, 0xE1])
    let sn = UInt16(spsSize); out.append(UInt8(sn >> 8)); out.append(UInt8(sn & 0xFF))
    out.append(Data(bytes: sps, count: spsSize)); out.append(1)
    let pn = UInt16(ppsSize); out.append(UInt8(pn >> 8)); out.append(UInt8(pn & 0xFF))
    out.append(Data(bytes: pps, count: ppsSize))
    return out
}

func sampleBuffer(_ data: Data, pts: Int64, fd: CMFormatDescription) -> CMSampleBuffer? {
    var block: CMBlockBuffer?
    guard CMBlockBufferCreateWithMemoryBlock(
        allocator: nil, memoryBlock: nil, blockLength: data.count,
        blockAllocator: nil, customBlockSource: nil, offsetToData: 0,
        dataLength: data.count, flags: 0, blockBufferOut: &block) == noErr,
        let block else { return nil }
    let copied = data.withUnsafeBytes { raw in
        CMBlockBufferReplaceDataBytes(with: raw.baseAddress!, blockBuffer: block,
                                      offsetIntoDestination: 0, dataLength: data.count)
    }
    guard copied == noErr else { return nil }
    var timing = CMSampleTimingInfo(
        duration: CMTime(value: 1, timescale: 30),
        presentationTimeStamp: CMTime(value: pts, timescale: 1000),
        decodeTimeStamp: .invalid)
    var size = data.count
    var sample: CMSampleBuffer?
    guard CMSampleBufferCreateReady(
        allocator: nil, dataBuffer: block, formatDescription: fd, sampleCount: 1,
        sampleTimingEntryCount: 1, sampleTimingArray: &timing,
        sampleSizeEntryCount: 1, sampleSizeArray: &size,
        sampleBufferOut: &sample) == noErr else { return nil }
    return sample
}

let shaderSource = """
#include <metal_stdlib>
using namespace metal;
kernel void copy_y(texture2d<float, access::sample> src [[texture(0)]],
                   texture2d<float, access::write> dst [[texture(1)]],
                   uint2 gid [[thread_position_in_grid]]) {
    if (gid.x >= dst.get_width() || gid.y >= dst.get_height()) return;
    // 源分辨率和输出画布可能不同：按归一化坐标缩放到画布（1:1 时等价于直拷）。
    constexpr sampler s(coord::normalized, address::clamp_to_edge, filter::linear);
    float2 uv = (float2(gid) + 0.5) / float2(dst.get_width(), dst.get_height());
    dst.write(float4(src.sample(s, uv).r, 0.0, 0.0, 1.0), gid);
}
kernel void copy_c(texture2d<float, access::sample> src [[texture(0)]],
                   texture2d<float, access::write> dst [[texture(1)]],
                   uint2 gid [[thread_position_in_grid]]) {
    if (gid.x >= dst.get_width() || gid.y >= dst.get_height()) return;
    constexpr sampler s(coord::normalized, address::clamp_to_edge, filter::linear);
    float2 uv = (float2(gid) + 0.5) / float2(dst.get_width(), dst.get_height());
    dst.write(float4(src.sample(s, uv).rg, 0.0, 1.0), gid);
}
kernel void overlay_y(texture2d<float, access::read> py [[texture(0)]],
                      texture2d<float, access::read> pa [[texture(1)]],
                      texture2d<float, access::read_write> dst [[texture(2)]],
                      constant uint2 &origin [[buffer(0)]],
                      constant uint2 &src [[buffer(1)]],
                      uint2 gid [[thread_position_in_grid]]) {
    uint2 s = src + gid;
    if (s.x >= py.get_width() || s.y >= py.get_height()) return;
    uint2 p = origin + gid;
    if (p.x >= dst.get_width() || p.y >= dst.get_height()) return;
    float a = pa.read(s).r;
    dst.write(float4(mix(dst.read(p).r, py.read(s).r, a), 0.0, 0.0, 1.0), p);
}
kernel void overlay_c(texture2d<float, access::read> pu [[texture(0)]],
                      texture2d<float, access::read> pa [[texture(1)]],
                      texture2d<float, access::read_write> dst [[texture(2)]],
                      constant uint2 &origin [[buffer(0)]],
                      uint2 gid [[thread_position_in_grid]]) {
    if (gid.x >= pu.get_width() || gid.y >= pu.get_height()) return;
    uint2 p = origin + gid;
    if (p.x >= dst.get_width() || p.y >= dst.get_height()) return;
    // 半分辨率色度上采样成 2x2，和 Y 平面共用同一套 alpha，
    // 卡片里的彩色标题栏才不是灰的。
    float a = pa.read(gid * 2).r;
    dst.write(float4(mix(dst.read(p).rg, pu.read(gid).rg, a), 0.0, 1.0), p);
}
"""

struct OverlayPatch {
    let y: MTLTexture
    let a: MTLTexture
    let w: Int
    let h: Int
}

var cache: [UInt32: OverlayPatch] = [:]
var order: [UInt32] = []
var uvs: [UInt32: MTLTexture] = [:]
var uvOrder: [UInt32] = []
var danmaku: [(pid: UInt32, y: Int32, mode: Int32, w: Int, speed: Int, life: Int,
               born: Int64, bornWall: Int64)] = []
var cards: [(id: UInt32, x: Int32, y: Int32, born: Int64, life: Int64,
             bornWall: Int64)] = []

func nowWallMs() -> Int64 {
    Int64(DispatchTime.now().uptimeNanoseconds / 1_000_000)
}

func overlayActive(born: Int64, life: Int64, bornWall: Int64,
                   videoPts: Int64, wallMs: Int64) -> Bool {
    let age = videoPts - born
    let wallAge = wallMs - bornWall
    return age >= 0 && age <= life && wallAge >= 0 && wallAge <= life + wallGraceMs
}

/// 删掉按视频时间或墙钟已经过期的弹幕/卡片：断流时视频时间冻结，靠墙钟收口。
func pruneExpiredOverlays() {
    let wall = nowWallMs()
    danmaku.removeAll {
        !overlayActive(born: $0.born, life: Int64($0.life), bornWall: $0.bornWall,
                       videoPts: lastVideoPts, wallMs: wall)
    }
    cards.removeAll {
        !overlayActive(born: $0.born, life: $0.life, bornWall: $0.bornWall,
                       videoPts: lastVideoPts, wallMs: wall)
    }
}

func makeTexture(_ data: Data, device: MTLDevice, w: Int, h: Int,
                 format: MTLPixelFormat, bytesPerRow: Int) -> MTLTexture? {
    let desc = MTLTextureDescriptor.texture2DDescriptor(
        pixelFormat: format, width: w, height: h, mipmapped: false)
    desc.usage = [.shaderRead]
    guard let tex = device.makeTexture(descriptor: desc) else { return nil }
    data.withUnsafeBytes { raw in
        tex.replace(region: MTLRegionMake2D(0, 0, w, h), mipmapLevel: 0,
                    withBytes: raw.baseAddress!, bytesPerRow: bytesPerRow)
    }
    return tex
}

func makePatch(_ data: Data, device: MTLDevice, w: Int, h: Int) -> OverlayPatch? {
    guard let y = makeTexture(data, device: device, w: w, h: h,
                              format: .r8Unorm, bytesPerRow: w) else { return nil }
    let alpha = data.subdata(in: (w * h)..<(w * h * 2))
    guard let a = makeTexture(alpha, device: device, w: w, h: h,
                              format: .r8Unorm, bytesPerRow: w) else { return nil }
    return OverlayPatch(y: y, a: a, w: w, h: h)
}

/// 当前仍会被画出来的 patch：还活着的弹幕和卡片引用的 pid。
func activePatchIDs() -> Set<UInt32> {
    pruneExpiredOverlays()
    var ids: Set<UInt32> = []
    for d in danmaku { ids.insert(d.pid) }
    for c in cards { ids.insert(c.id) }
    return ids
}

/// 插 PATCH：已存在的更新并把 order 挪到最新；满了只淘汰没有活跃引用的条目。
/// 全都在用就丢新 patch 并计数 + 打日志，不静默少画。
func storePatch(_ id: UInt32, _ patch: OverlayPatch) {
    if cache[id] != nil {
        cache[id] = patch
        if let index = order.firstIndex(of: id) { order.remove(at: index) }
        order.append(id)
        return
    }
    if order.count >= patchCacheLimit {
        let active = activePatchIDs()
        guard let index = order.firstIndex(where: { !active.contains($0) }) else {
            droppedPatches += 1
            log("patch cache full (\(order.count) 项都在用): 丢弃 patch id=\(id)")
            return
        }
        let victim = order.remove(at: index)
        cache.removeValue(forKey: victim)
    }
    cache[id] = patch
    order.append(id)
}

/// 卡片色度平面同样只淘汰无活跃引用的条目。
func storeUV(_ id: UInt32, _ texture: MTLTexture) {
    if uvs[id] != nil {
        uvs[id] = texture
        if let index = uvOrder.firstIndex(of: id) { uvOrder.remove(at: index) }
        uvOrder.append(id)
        return
    }
    if uvOrder.count >= uvCacheLimit {
        let active = activePatchIDs()
        guard let index = uvOrder.firstIndex(where: { !active.contains($0) }) else {
            droppedUVs += 1
            log("patch uv cache full (\(uvOrder.count) 项都在用): 丢弃 uv id=\(id)")
            return
        }
        let victim = uvOrder.remove(at: index)
        uvs.removeValue(forKey: victim)
    }
    uvs[id] = texture
    uvOrder.append(id)
}

// CONFIG
guard let head = readExact(0, 1), head[0] == 1, let cfg = readExact(0, 28) else {
    log("expected CONFIG"); exit(2)
}
let width = Int(u32(cfg, 0)), height = Int(u32(cfg, 4)), fps = Int(u32(cfg, 8))
let bitrate = Int(u32(cfg, 12))
let vlen = Int(u32(cfg, 16)), alen = Int(u32(cfg, 20))
_ = u32(cfg, 24)
guard width > 0, width <= maxPictureSize,
      height > 0, height <= maxPictureSize,
      fps >= 1, fps <= maxFps,
      bitrate > 0, bitrate <= maxBitrate else {
    log("bad CONFIG: \(width)x\(height) fps=\(fps) bitrate=\(bitrate)")
    exit(2)
}
guard vlen > 0, vlen <= maxExtradataBytes, alen <= maxExtradataBytes else {
    log("bad CONFIG: extradata video=\(vlen) audio=\(alen)")
    exit(2)
}
guard let vdata = readExact(0, vlen), let adata = readExact(0, alen),
      let initialFD = h264Format(fromAvcC: vdata) else {
    log("bad CONFIG: truncated extradata or bad avcC"); exit(2)
}
let audioRate = 48000, audioChannels = 2
let audioData = adata.isEmpty ? nil : adata

let attrs: [String: Any] = [
    kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
    kCVPixelBufferIOSurfacePropertiesKey as String: [:],
    kCVPixelBufferMetalCompatibilityKey as String: true,
]
func makeDecodeSession(_ fd: CMFormatDescription) -> VTDecompressionSession? {
    var session: VTDecompressionSession?
    let status = VTDecompressionSessionCreate(
        allocator: nil, formatDescription: fd, decoderSpecification: nil,
        imageBufferAttributes: attrs as CFDictionary, outputCallback: nil,
        decompressionSessionOut: &session)
    return status == noErr ? session : nil
}
var inputFD = initialFD
guard let initialSession = makeDecodeSession(inputFD) else {
    log("decode session create failed"); exit(2)
}
var decodeSession = initialSession

var encodeSession: VTCompressionSession?
let es = VTCompressionSessionCreate(
    allocator: nil, width: Int32(width), height: Int32(height),
    codecType: kCMVideoCodecType_H264, encoderSpecification: nil,
    imageBufferAttributes: attrs as CFDictionary, compressedDataAllocator: nil,
    outputCallback: nil, refcon: nil, compressionSessionOut: &encodeSession)
guard es == noErr, let encodeSession else { log("encode session \(es)"); exit(2) }
/// 平均码率 + 峰值约束。只设 AverageBitRate 时 VideoToolbox 会放任复杂帧，
/// 实际码率能高出目标四成；基准版本一直有 maxrate/bufsize，这里补上同样的口径。
func applyBitrate(_ bps: Int) {
    VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_AverageBitRate,
                         value: bps as CFNumber)
    let peak = Int(Double(bps) * 1.5 / 8)  // 1 秒窗口内的字节上限
    let limits = [peak as CFNumber, 1.0 as CFNumber] as CFArray
    VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_DataRateLimits,
                         value: limits)
}

VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_RealTime, value: kCFBooleanTrue)
applyBitrate(bitrate)
VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_ExpectedFrameRate, value: fps as CFNumber)
VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_MaxKeyFrameInterval, value: (fps * 2) as CFNumber)
VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_AllowFrameReordering, value: kCFBooleanFalse)
VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_ProfileLevel, value: kVTProfileLevel_H264_High_AutoLevel)
VTCompressionSessionPrepareToEncodeFrames(encodeSession)

guard let device = MTLCreateSystemDefaultDevice(), let queue = device.makeCommandQueue() else { exit(2) }
let library = try device.makeLibrary(source: shaderSource, options: nil)
let pipeY = try device.makeComputePipelineState(function: library.makeFunction(name: "copy_y")!)
let pipeC = try device.makeComputePipelineState(function: library.makeFunction(name: "copy_c")!)
let pipeOverlayY = try device.makeComputePipelineState(function: library.makeFunction(name: "overlay_y")!)
let pipeOverlayC = try device.makeComputePipelineState(function: library.makeFunction(name: "overlay_c")!)
var texCache: CVMetalTextureCache?
CVMetalTextureCacheCreate(nil, nil, device, nil, &texCache)
guard let texCache else { exit(2) }
let poolAttrs: [String: Any] = [
    kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
    kCVPixelBufferWidthKey as String: width,
    kCVPixelBufferHeightKey as String: height,
    kCVPixelBufferIOSurfacePropertiesKey as String: [:],
    kCVPixelBufferMetalCompatibilityKey as String: true,
]
var pool: CVPixelBufferPool?
CVPixelBufferPoolCreate(nil, nil, poolAttrs as CFDictionary, &pool)
guard let pool else { exit(2) }

var output: OpaquePointer?
var queuedAudio: [(Data, Int64)] = []
let muxLock = NSRecursiveLock()
/// inFlight 由主线程 append、VideoToolbox 编码回调线程 remove；帧计数也跨线程，
/// 统一用 stateLock 串行化（TSan 在旧的裸数组上稳定报 Swift access race）。
let stateLock = NSLock()
var basePts: Int64 = -1
var lastAudioPts: Int64 = -1
var frames = 0, encoded = 0, decodeFail = 0, encodeFail = 0, writeFail = 0
var received = 0
var ioFailed = false
var consecutiveDecodeFails = 0
var consecutiveEncodeFails = 0
var lastEncodedWall: Int64 = 0
var lastVideoCommandWall: Int64 = 0
var receivedAtLastEncode = 0
var fatalReason: String?
var droppedPatches = 0, droppedUVs = 0
var patchMiss = 0, uvMiss = 0, patchAllocFail = 0

func setFatalLocked(_ reason: String) {
    if fatalReason == nil { fatalReason = reason }
}

func noteDecodeFailure() {
    withStateLock {
        decodeFail += 1
        consecutiveDecodeFails += 1
        if consecutiveDecodeFails >= maxConsecutiveDecodeFailures {
            setFatalLocked("\(consecutiveDecodeFails) consecutive frames failed to decode")
        }
    }
}

func noteEncodeFailure() {
    withStateLock {
        encodeFail += 1
        consecutiveEncodeFails += 1
        if consecutiveEncodeFails >= maxConsecutiveEncodeFailures {
            setFatalLocked("\(consecutiveEncodeFails) consecutive frames failed to encode")
        }
    }
}

func noteWriteFailure(io: Bool) {
    withStateLock {
        writeFail += 1
        if io { ioFailed = true }
        consecutiveEncodeFails += 1
        if consecutiveEncodeFails >= maxConsecutiveEncodeFailures {
            setFatalLocked("\(consecutiveEncodeFails) consecutive frames failed to write")
        }
    }
}

func checkEncodeProgress() {
    let now = nowWallMs()
    withStateLock {
        guard fatalReason == nil else { return }
        if received > receivedAtLastEncode && now - lastEncodedWall > maxNoEncodeMs {
            setFatalLocked("no encoded frame for \(now - lastEncodedWall)ms "
                           + "(received=\(received), encoded=\(encoded))")
        }
    }
}

func checkVideoStall() {
    let now = nowWallMs()
    withStateLock {
        guard fatalReason == nil, lastVideoCommandWall > 0 else { return }
        if now - lastVideoCommandWall > maxNoEncodeMs {
            setFatalLocked("no video packet for \(now - lastVideoCommandWall)ms")
        }
    }
}

func openOutput(_ fmt: Data) -> Bool {
    muxLock.lock(); defer { muxLock.unlock() }
    guard output == nil else { return true }
    func create(_ p: UnsafePointer<UInt8>?, _ n: Int32) -> Bool {
        output = fmt.withUnsafeBytes { fraw in
            zc_output_open("pipe:1", Int32(width), Int32(height), Int32(fps),
                           fraw.bindMemory(to: UInt8.self).baseAddress, Int32(fmt.count),
                           p, n, Int32(audioRate), Int32(audioChannels))
        }
        return output != nil
    }
    let ok: Bool
    if let audioData {
        ok = audioData.withUnsafeBytes { araw in
            create(araw.bindMemory(to: UInt8.self).baseAddress, Int32(audioData.count))
        }
    } else { ok = create(nil, 0) }
    guard ok else {
        log("open output: \(String(cString: zc_error()))")
        withStateLock { ioFailed = true }
        return false
    }
    for (data, pts) in queuedAudio {
        let r = data.withUnsafeBytes { raw in
            zc_output_audio(output, raw.bindMemory(to: UInt8.self).baseAddress, Int32(data.count), pts, pts)
        }
        if r < 0 {
            log("audio: \(String(cString: zc_error()))")
            noteWriteFailure(io: true)
        }
    }
    queuedAudio.removeAll()
    return true
}

func writeVideo(_ sample: CMSampleBuffer) {
    muxLock.lock(); defer { muxLock.unlock() }
    guard let fd = CMSampleBufferGetFormatDescription(sample), let fmt = avcC(from: fd),
          openOutput(fmt), let block = CMSampleBufferGetDataBuffer(sample) else {
        noteWriteFailure(io: false)
        return
    }
    var length = 0
    var ptr: UnsafeMutablePointer<Int8>?
    guard CMBlockBufferGetDataPointer(block, atOffset: 0, lengthAtOffsetOut: nil,
                                      totalLengthOut: &length, dataPointerOut: &ptr) == noErr,
          let ptr else {
        noteWriteFailure(io: false)
        return
    }
    var key = true
    if let atts = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false) as? [[CFString: Any]],
       let first = atts.first, let notSync = first[kCMSampleAttachmentKey_NotSync] as? Bool {
        key = !notSync
    }
    let pts = Int64(CMTimeGetSeconds(CMSampleBufferGetPresentationTimeStamp(sample)) * 1000)
    let rawDts = CMSampleBufferGetDecodeTimeStamp(sample)
    let dts = rawDts.isValid ? Int64(CMTimeGetSeconds(rawDts) * 1000) : pts
    let r = zc_output_video(output, UnsafeRawPointer(ptr).assumingMemoryBound(to: UInt8.self),
                            Int32(length), pts, dts, key ? 1 : 0)
    if r < 0 {
        log("video: \(String(cString: zc_error()))")
        noteWriteFailure(io: true)
    } else {
        withStateLock {
            encoded += 1
            consecutiveEncodeFails = 0
            lastEncodedWall = nowWallMs()
            receivedAtLastEncode = received
        }
    }
}



var inFlight: [CVPixelBuffer] = []

/// 当前正在合成的视频帧时间戳（毫秒，相对开录）。按输出帧率发牌，
/// Python 那边已经按墙钟限了每秒帧数，所以这里按帧计数不会把时间轴拉长。
var lastVideoPts: Int64 = 0

func frameMs(_ n: Int) -> Int64 {
    (Int64(n) * 1000 + Int64(fps) / 2) / Int64(fps)
}

func encodeImage(_ buffer: CVPixelBuffer, pts: Int64) {
    withStateLock { inFlight.append(buffer) }
    let er = VTCompressionSessionEncodeFrame(
        encodeSession, imageBuffer: buffer,
        presentationTimeStamp: CMTime(value: pts, timescale: 1000),
        duration: .invalid, frameProperties: nil, infoFlagsOut: nil
    ) { status, _, sample in
        if status == noErr, let sample {
            writeVideo(sample)
        } else {
            noteEncodeFailure()
        }
        withStateLock {
            if let i = inFlight.firstIndex(where: { $0 === buffer }) { inFlight.remove(at: i) }
        }
    }
    if er != noErr {
        withStateLock {
            if let i = inFlight.firstIndex(where: { $0 === buffer }) { inFlight.remove(at: i) }
        }
        noteEncodeFailure()
    }
}

var pending: [(Int64, CVPixelBuffer)] = []

let nativePacing = ProcessInfo.processInfo.environment["BILIREC_NATIVE_PACING"] == "1"
let readyLimit = max(8, min(30, fps / 2))
/// 输出时间轴按墙钟发牌；pending 只用来重排 B 帧，ready 是当前可显示的解码帧。
/// 源比墙钟多出来的帧按迟到丢弃，源断档时补上一张已解码帧。
var ready: [(Int64, CVPixelBuffer)] = []
var lastShown: CVPixelBuffer?
var pacingClock: Int64 = 0
var pacingLast: Int64?
var lastAudioMs: Int64 = -1

func processImage(_ image: CVPixelBuffer) {
    let t = frameMs(frames)
    lastVideoPts = t
    let wall = nowWallMs()
    var ops: [(UInt32, Int32, Int32)] = []
    var alive: [(pid: UInt32, y: Int32, mode: Int32, w: Int, speed: Int, life: Int,
                 born: Int64, bornWall: Int64)] = []
    for d in danmaku {
        if !overlayActive(born: d.born, life: Int64(d.life), bornWall: d.bornWall,
                          videoPts: t, wallMs: wall) { continue }
        let age = t - d.born
        alive.append(d)
        var x = Int64(width - d.w) / 2
        if d.mode == 1 { x = Int64(width) - Int64(d.speed) * age / 1000 }
        if x + Int64(d.w) < -4 { continue }
        // 坐标保留负值，贴图时按视口裁掉越界部分；提前跳过负坐标会让最后几个字还没出画就整条消失。
        ops.append((d.pid, clampedX(x - 6), Int32(clamping: Int64(d.y) - 6)))
    }
    danmaku = alive
            var out: CVPixelBuffer?
            CVPixelBufferPoolCreatePixelBuffer(nil, pool, &out)
            guard let out else { return }
            func texture(_ pb: CVPixelBuffer, _ plane: Int, _ format: MTLPixelFormat) -> MTLTexture? {
                let w = CVPixelBufferGetWidthOfPlane(pb, plane), h = CVPixelBufferGetHeightOfPlane(pb, plane)
                var cv: CVMetalTexture?
                let r = CVMetalTextureCacheCreateTextureFromImage(nil, texCache, pb, nil, format, w, h, plane, &cv)
                guard r == kCVReturnSuccess, let cv else { return nil }
                return CVMetalTextureGetTexture(cv)
            }
            guard let sy = texture(image, 0, .r8Unorm), let sc = texture(image, 1, .rg8Unorm),
                  let dy = texture(out, 0, .r8Unorm), let dc = texture(out, 1, .rg8Unorm),
                  let cmd = queue.makeCommandBuffer() else { return }
            if let enc = cmd.makeComputeCommandEncoder() {
                enc.setComputePipelineState(pipeY); enc.setTexture(sy, index: 0); enc.setTexture(dy, index: 1)
                enc.dispatchThreads(MTLSize(width: Int(dy.width), height: Int(dy.height), depth: 1),
                                    threadsPerThreadgroup: MTLSize(width: 16, height: 16, depth: 1))
                enc.endEncoding()
            }
            if let enc = cmd.makeComputeCommandEncoder() {
                enc.setComputePipelineState(pipeC); enc.setTexture(sc, index: 0); enc.setTexture(dc, index: 1)
                enc.dispatchThreads(MTLSize(width: Int(dc.width), height: Int(dc.height), depth: 1),
                                    threadsPerThreadgroup: MTLSize(width: 16, height: 16, depth: 1))
                enc.endEncoding()
            }
            for (id, px, py) in ops {
                guard let patch = cache[id] else { patchMiss += 1; continue }
                let destX = max(0, Int(px)), destY = max(0, Int(py))
                let srcX = destX - Int(px), srcY = destY - Int(py)
                guard destX < width, destY < height,
                      srcX < patch.w, srcY < patch.h else { continue }
                let origin = SIMD2<UInt32>(UInt32(destX), UInt32(destY))
                let src = SIMD2<UInt32>(UInt32(srcX), UInt32(srcY))
                let threads = MTLSize(width: patch.w - srcX, height: patch.h - srcY, depth: 1)
                let group = MTLSize(width: 16, height: 16, depth: 1)
                if let enc = cmd.makeComputeCommandEncoder() {
                    enc.setComputePipelineState(pipeOverlayY); enc.setTexture(patch.y, index: 0)
                    enc.setTexture(patch.a, index: 1); enc.setTexture(dy, index: 2)
                    enc.setBytes([origin.x, origin.y], length: 8, index: 0)
                    enc.setBytes([src.x, src.y], length: 8, index: 1)
                    enc.dispatchThreads(threads, threadsPerThreadgroup: group); enc.endEncoding()
                }

            }
            let group = MTLSize(width: 16, height: 16, depth: 1)
            for c in cards {
                if !overlayActive(born: c.born, life: c.life, bornWall: c.bornWall,
                                  videoPts: t, wallMs: wall) { continue }
                guard let patch = cache[c.id] else { patchMiss += 1; continue }
                let cx = clampedCoord(Int64(c.x), limit: width)
                let cy = clampedCoord(Int64(c.y), limit: height)
                if let enc = cmd.makeComputeCommandEncoder() {
                    let origin = SIMD2<UInt32>(UInt32(cx), UInt32(cy))
                    enc.setComputePipelineState(pipeOverlayY)
                    enc.setTexture(patch.y, index: 0)
                    enc.setTexture(patch.a, index: 1)
                    enc.setTexture(dy, index: 2)
                    enc.setBytes([origin.x, origin.y], length: 8, index: 0)
                    enc.setBytes([UInt32(0), UInt32(0)], length: 8, index: 1)
                    enc.dispatchThreads(MTLSize(width: patch.w, height: patch.h, depth: 1),
                                        threadsPerThreadgroup: group)
                    enc.endEncoding()
                }
                guard let uv = uvs[c.id] else { uvMiss += 1; continue }
                if let enc = cmd.makeComputeCommandEncoder() {
                    let origin = SIMD2<UInt32>(UInt32(cx / 2), UInt32(cy / 2))
                    enc.setComputePipelineState(pipeOverlayC)
                    enc.setTexture(uv, index: 0)
                    enc.setTexture(patch.a, index: 1)
                    enc.setTexture(dc, index: 2)
                    enc.setBytes([origin.x, origin.y], length: 8, index: 0)
                    enc.dispatchThreads(MTLSize(width: uv.width, height: uv.height, depth: 1),
                                        threadsPerThreadgroup: group)
                    enc.endEncoding()
                }
            }
            // 过期卡片不再保护它的纹理，否则 patch 缓存永远淘汰不掉；墙钟同样参与。
            cards.removeAll {
                !overlayActive(born: $0.born, life: $0.life, bornWall: $0.bornWall,
                               videoPts: t, wallMs: wall)
            }
            cmd.commit(); cmd.waitUntilCompleted()
            encodeImage(out, pts: t)
            withStateLock { frames += 1 }
}

/// 直播 CDN 正常会把一两秒的数据攒成突发再发，包到达间隔超过 1 秒并不代表源停了。
/// 这种间隔要继续推进发牌时钟，否则整段墙钟时间会被从成片时间轴里抹掉。只有远超
/// 突发的长停顿（长断流/系统休眠）才清队列并把时钟对齐到已出帧；与 Python 侧
/// MEDIA_CLOCK_RESYNC_GAP_MS 同口径。
let pacingResyncGapMs: Int64 = 10_000

func pacingTick() {
    let now = nowWallMs()
    if let last = pacingLast {
        let gap = now - last
        if gap > 0 {
            if gap <= pacingResyncGapMs {
                pacingClock += gap
            } else {
                pending.removeAll()
                ready.removeAll()
                lastShown = nil
                pacingClock = Int64(frames) * 1000 / Int64(fps)
            }
        }
    }
    pacingLast = now
}

func pacingEmit(canFill: Bool) {
    let desired = pacingClock * Int64(fps) / 1000
    while !ready.isEmpty && Int64(frames) < desired {
        let item = ready.removeFirst()
        processImage(item.1)
        lastShown = item.1
    }
    if canFill, ready.isEmpty, let last = lastShown, Int64(frames) < desired - 1 {
        while Int64(frames) < desired - 1 {
            processImage(last)
        }
    }
}

func runCommand(_ command: UInt8) -> Bool {
    switch command {
    case 2: // VIDEO
        guard let meta = readExact(0, 16) else { log("truncated VIDEO header"); exit(2) }
        let pts = i64(meta, 0), size = Int(u32(meta, 8))
        guard size > 0, size < maxVideoBodyBytes else {
            log("bad VIDEO size=\(size)"); exit(2)
        }
        guard let data = readExact(0, size) else { log("truncated VIDEO body"); exit(2) }
        let videoWall = nowWallMs()
        withStateLock {
            // 断流/长时间没有视频包后再恢复，不能把空档算成编码卡死；从当前包重新计时。
            if received == 0 || videoWall - lastVideoCommandWall > maxNoEncodeMs {
                lastEncodedWall = videoWall
            }
            lastVideoCommandWall = videoWall
            received += 1
        }
        if basePts < 0 { basePts = pts }
        guard let sb = sampleBuffer(data, pts: pts - basePts, fd: inputFD) else {
            noteDecodeFailure()
            checkEncodeProgress()
            return true
        }
        var decoded: [(Int64, CVPixelBuffer)] = []
        let dr = VTDecompressionSessionDecodeFrame(
            decodeSession, sampleBuffer: sb, flags: [], infoFlagsOut: nil
        ) { status, _, buffer, _, _ in
            if status == noErr, let buffer {
                decoded.append((pts - basePts, buffer))
            }
        }
        VTDecompressionSessionWaitForAsynchronousFrames(decodeSession)
        if dr != noErr || decoded.isEmpty {
            noteDecodeFailure()
            checkEncodeProgress()
            return true
        }
        withStateLock { consecutiveDecodeFails = 0 }
        if nativePacing {
            pacingTick()
            pending.append(contentsOf: decoded)
            pending.sort { $0.0 < $1.0 }
            while pending.count > 8 {
                ready.append(pending.removeFirst())
            }
            if ready.count > readyLimit {
                ready.removeFirst(ready.count - readyLimit)
            }
            pacingEmit(canFill: true)
        } else {
            pending.append(contentsOf: decoded)
            pending.sort { $0.0 < $1.0 }
            while pending.count > 8 {
                let item = pending.removeFirst()
                processImage(item.1)
            }
        }
        checkEncodeProgress()
    case 3: // AUDIO
        guard let meta = readExact(0, 12) else { log("truncated AUDIO header"); exit(2) }
        let pts = i64(meta, 0), size = Int(u32(meta, 8))
        guard size > 0, size < maxAudioBodyBytes else {
            log("bad AUDIO size=\(size)"); exit(2)
        }
        guard let data = readExact(0, size) else { log("truncated AUDIO body"); exit(2) }
        checkVideoStall()
        if basePts < 0 { basePts = pts }
        let t = pts - basePts
        if nativePacing {
            pacingTick()
            lastAudioMs = t
            pacingEmit(canFill: false)
        }
        muxLock.lock()
        if output == nil {
            // 首帧编码成功前音频只能排队；无上限的话视频长期解不出会整场涨内存。
            let span = queuedAudio.isEmpty ? 0 : t - queuedAudio[0].1
            if queuedAudio.count >= maxQueuedAudioPackets || span > maxQueuedAudioSpanMs {
                muxLock.unlock()
                log("audio queue overflow before first encoded frame: "
                    + "\(queuedAudio.count) packets span=\(span)ms")
                exit(3)
            }
            queuedAudio.append((data, t))
        } else {
            if t <= lastAudioPts { lastAudioPts += 1 } else { lastAudioPts = t }
            let tt = max(t, lastAudioPts)
            let r = data.withUnsafeBytes { raw in
                zc_output_audio(output, raw.bindMemory(to: UInt8.self).baseAddress, Int32(data.count), tt, tt)
            }
            if r < 0 {
                log("audio: \(String(cString: zc_error()))")
                noteWriteFailure(io: true)
            }
        }
        muxLock.unlock()
    case 4: // PATCH
        guard let meta = readExact(0, 12) else { log("truncated PATCH header"); exit(2) }
        let id = u32(meta, 0), w = Int(u32(meta, 4)), h = Int(u32(meta, 8))
        guard w > 0, w <= maxPatchDim, h > 0, h <= maxPatchDim else {
            log("bad PATCH size=\(w)x\(h)"); exit(2)
        }
        guard let body = readExact(0, w * h * 2) else { log("truncated PATCH body"); exit(2) }
        if let patch = makePatch(body, device: device, w: w, h: h) {
            storePatch(id, patch)
        } else {
            patchAllocFail += 1
            log("patch texture create failed id=\(id)")
        }
    case 7: // DANMAKU
        guard let meta = readExact(0, 24) else { log("truncated DANMAKU"); exit(2) }
        pruneExpiredOverlays()
        let pid = u32(meta, 0)
        // y 夹到画面内、速度/宽度/寿命夹到合理上限：这些值参与后续 64 位运算和
        // Int32 转换，垃圾输入不能把进程带进 trap 或长整型溢出。
        let y = clampedCoord(Int64(i32(meta, 4)), limit: height)
        let mode = i32(meta, 8)
        let w = Int(min(u32(meta, 12), UInt32(maxPictureSize)))
        let speed = Int(min(u32(meta, 16), 10_000))
        let life = Int(min(u32(meta, 20), 600_000))
        danmaku.append((pid, y, mode, w, speed, life, lastVideoPts, nowWallMs()))
    case 8: // CARD
        guard let meta = readExact(0, 20) else { log("truncated CARD"); exit(2) }
        pruneExpiredOverlays()
        let bornWall = nowWallMs()
        let id = u32(meta, 0)
        let x = clampedCoord(Int64(i32(meta, 4)), limit: width)
        let y = clampedCoord(Int64(i32(meta, 8)), limit: height)
        var life = i64(meta, 12)
        if life < 0 { life = 0 }
        if life > 600_000 { life = 600_000 }
        if id == 0 {
            cards.removeAll()
        } else if life <= 0 {
            cards.removeAll(where: { $0.id == id })
        } else if let i = cards.firstIndex(where: { $0.id == id }) {
            cards[i] = (id, x, y, lastVideoPts, life, bornWall)
        } else {
            cards.append((id, x, y, lastVideoPts, life, bornWall))
        }
    case 9: // PATCH_UV
        guard let meta = readExact(0, 12) else { log("truncated PATCH_UV header"); exit(2) }
        let id = u32(meta, 0), w = Int(u32(meta, 4)), h = Int(u32(meta, 8))
        guard w > 0, w <= maxPatchUV, h > 0, h <= maxPatchUV else {
            log("bad PATCH_UV size=\(w)x\(h)"); exit(2)
        }
        guard let body = readExact(0, w * h * 2) else { log("truncated PATCH_UV body"); exit(2) }
        if let uv = makeTexture(body, device: device, w: w, h: h,
                                format: .rg8Unorm, bytesPerRow: w * 2) {
            storeUV(id, uv)
        } else {
            patchAllocFail += 1
            log("patch uv texture create failed id=\(id)")
        }
    case 10: // RECONFIG
        guard let meta = readExact(0, 12) else { log("truncated RECONFIG header"); exit(2) }
        let sw = Int(u32(meta, 0)), sh = Int(u32(meta, 4)), rlen = Int(u32(meta, 8))
        guard sw > 0, sw <= maxPictureSize, sh > 0, sh <= maxPictureSize,
              rlen > 0, rlen <= maxExtradataBytes else {
            log("bad RECONFIG: \(sw)x\(sh) extradata=\(rlen)"); exit(2)
        }
        guard let rdata = readExact(0, rlen), let fd = h264Format(fromAvcC: rdata) else {
            log("bad RECONFIG: truncated extradata or bad avcC"); exit(2)
        }
        guard let newSession = makeDecodeSession(fd) else {
            log("reconfig decode session create failed"); exit(2)
        }
        let old = decodeSession
        inputFD = fd
        decodeSession = newSession
        VTDecompressionSessionInvalidate(old)
        log("reconfig source \(sw)x\(sh)")
    case 6: // QUIT
        return false
    default:
        log("unknown command \(command)")
        exit(2)
    }
    return true
}

while true {
    if withStateLock({ fatalReason != nil }) { break }
    var quit = false
    autoreleasepool {
        guard let cmd = readExact(0, 1) else {
            log("unexpected end of protocol (no QUIT)")
            exit(2)
        }
        quit = !runCommand(cmd[0])
    }
    if quit || withStateLock({ fatalReason != nil }) { break }
}
if nativePacing {
    while !pending.isEmpty {
        ready.append(pending.removeFirst())
    }
    let audioDesired = lastAudioMs >= 0 ? Int(lastAudioMs) * fps / 1000 : 0
    let target = max(Int(pacingClock) * fps / 1000, audioDesired) + 1
    while !ready.isEmpty && frames < target {
        let item = ready.removeFirst()
        processImage(item.1)
    }
} else {
    while !pending.isEmpty {
        let item = pending.removeFirst()
        processImage(item.1)
    }
}
VTCompressionSessionCompleteFrames(encodeSession, untilPresentationTimeStamp: .invalid)
if let output {
    let ret = zc_output_close(output)
    if ret < 0 {
        log("write trailer: \(String(cString: zc_error()))")
        withStateLock { ioFailed = true }
    }
}
if let fatal = withStateLock({ fatalReason }) {
    log("fatal: \(fatal)")
}
var finalCode: Int32 = 0
let stats = withStateLock {
    // 0=正常 QUIT；2=CONFIG/协议错（上面各分支直接 exit(2)）；
    // 3=IO 失败、持续解码/编码失败、或收到视频包却一帧都没编出来。
    if ioFailed || fatalReason != nil || (received > 0 && encoded == 0) { finalCode = 3 }
    return "frames=\(frames) encoded=\(encoded) decode_fail=\(decodeFail) "
        + "encode_fail=\(encodeFail) write_fail=\(writeFail) received=\(received) "
        + "patch_drop=\(droppedPatches) uv_drop=\(droppedUVs) "
        + "patch_limit=\(patchCacheLimit) uv_limit=\(uvCacheLimit) "
        + "patch_miss=\(patchMiss) uv_miss=\(uvMiss) "
        + "patch_alloc_fail=\(patchAllocFail)"
}
log(stats)
exit(finalCode)
