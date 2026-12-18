import CoreMedia
import CoreVideo
import Foundation
import Metal
import VideoToolbox

func log(_ text: String) {
    FileHandle.standardError.write((text + "\n").data(using: .utf8)!)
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
        let n = Int(bytes[i]) << 8 | Int(bytes[i + 1])
        i += 2
        guard i + n <= bytes.count else { return nil }
        params.append(Array(bytes[i..<i + n]))
        i += n
    }
    guard i < bytes.count else { return nil }
    let numPps = Int(bytes[i])
    i += 1
    for _ in 0..<numPps {
        guard i + 2 <= bytes.count else { return nil }
        let n = Int(bytes[i]) << 8 | Int(bytes[i + 1])
        i += 2
        guard i + n <= bytes.count else { return nil }
        params.append(Array(bytes[i..<i + n]))
        i += n
    }
    guard !params.isEmpty else { return nil }
    var pointers: [UnsafePointer<UInt8>] = []
    var sizes: [Int] = []
    var allocated: [UnsafeMutablePointer<UInt8>] = []
    for p in params {
        let buf = UnsafeMutablePointer<UInt8>.allocate(capacity: p.count)
        buf.initialize(from: p, count: p.count)
        allocated.append(buf)
        pointers.append(UnsafePointer(buf))
        sizes.append(p.count)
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
    let sn = UInt16(spsSize)
    out.append(UInt8(sn >> 8)); out.append(UInt8(sn & 0xFF))
    out.append(Data(bytes: sps, count: spsSize))
    out.append(1)
    let pn = UInt16(ppsSize)
    out.append(UInt8(pn >> 8)); out.append(UInt8(pn & 0xFF))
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
kernel void copy_y(texture2d<float, access::read> src [[texture(0)]],
                   texture2d<float, access::write> dst [[texture(1)]],
                   uint2 gid [[thread_position_in_grid]]) {
    if (gid.x >= dst.get_width() || gid.y >= dst.get_height()) return;
    float y = src.read(gid).r;
    dst.write(float4(y, 0.0, 0.0, 1.0), gid);
}
kernel void copy_c(texture2d<float, access::read> src [[texture(0)]],
                   texture2d<float, access::write> dst [[texture(1)]],
                   uint2 gid [[thread_position_in_grid]]) {
    if (gid.x >= dst.get_width() || gid.y >= dst.get_height()) return;
    float2 c = src.read(gid).rg;
    dst.write(float4(c, 0.0, 1.0), gid);
}
kernel void overlay_y(texture2d<float, access::read> py [[texture(0)]],
                      texture2d<float, access::read> pa [[texture(1)]],
                      texture2d<float, access::read_write> dst [[texture(2)]],
                      constant uint2 &origin [[buffer(0)]],
                      uint2 gid [[thread_position_in_grid]]) {
    if (gid.x >= py.get_width() || gid.y >= py.get_height()) return;
    uint2 p = origin + gid;
    if (p.x >= dst.get_width() || p.y >= dst.get_height()) return;
    float a = pa.read(gid).r;
    float y = py.read(gid).r;
    float d = dst.read(p).r;
    dst.write(float4(mix(d, y, a), 0.0, 0.0, 1.0), p);
}
kernel void overlay_c(texture2d<float, access::read> pa [[texture(0)]],
                      texture2d<float, access::read_write> dst [[texture(1)]],
                      constant uint2 &origin [[buffer(0)]],
                      uint2 gid [[thread_position_in_grid]]) {
    if (gid.x >= pa.get_width() || gid.y >= pa.get_height()) return;
    uint2 p = origin + gid;
    if (p.x >= dst.get_width() || p.y >= dst.get_height()) return;
    float a = pa.read(gid).r;
    float2 d = dst.read(p).rg;
    dst.write(float4(mix(d, float2(0.5, 0.5), a), 0.0, 1.0), p);
}
"""

guard CommandLine.arguments.count >= 3 else {
    log("usage: zc_flv <in.flv> <out.flv> [max_frames]")
    exit(2)
}
let inPath = CommandLine.arguments[1]
let outPath = CommandLine.arguments[2]
let maxFrames = CommandLine.arguments.count > 3 ? Int(CommandLine.arguments[3]) ?? 300 : 300
var input = zc_input_open(inPath)
guard let firstInput = input else { fatalError("open input: \(String(cString: zc_error()))") }
/// 重连时 close 之后要先把指针置空：还留着悬空指针就 continue 会 UAF。
var currentInput: OpaquePointer? = firstInput
let width = Int(zc_input_width(firstInput))
let height = Int(zc_input_height(firstInput))
var vxLen: Int32 = 0
guard let vx = zc_input_video_extradata(firstInput, &vxLen), vxLen > 0,
      let inputFD = h264Format(fromAvcC: Data(bytes: vx, count: Int(vxLen))) else {
    fatalError("bad video extradata")
}
var axLen: Int32 = 0
let ax = zc_input_audio_extradata(firstInput, &axLen)
let audioData = ax != nil && axLen > 0 ? Data(bytes: ax!, count: Int(axLen)) : nil
let audioRate = zc_input_audio_rate(firstInput)
let audioChannels = zc_input_audio_channels(firstInput)

var decodeSession: VTDecompressionSession?
let decodeAttrs: [String: Any] = [
    kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
    kCVPixelBufferIOSurfacePropertiesKey as String: [:],
    kCVPixelBufferMetalCompatibilityKey as String: true,
]
let ds = VTDecompressionSessionCreate(
    allocator: nil, formatDescription: inputFD, decoderSpecification: nil,
    imageBufferAttributes: decodeAttrs as CFDictionary, outputCallback: nil,
    decompressionSessionOut: &decodeSession)
guard ds == noErr, let decodeSession else { fatalError("decode session \(ds)") }

var encodeSession: VTCompressionSession?
let es = VTCompressionSessionCreate(
    allocator: nil, width: Int32(width), height: Int32(height),
    codecType: kCMVideoCodecType_H264, encoderSpecification: nil,
    imageBufferAttributes: [
        kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
        kCVPixelBufferIOSurfacePropertiesKey as String: [:],
    ] as CFDictionary, compressedDataAllocator: nil, outputCallback: nil,
    refcon: nil, compressionSessionOut: &encodeSession)
guard es == noErr, let encodeSession else { fatalError("encode session \(es)") }
VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_RealTime, value: kCFBooleanTrue)
VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_AverageBitRate, value: 4_950_000 as CFNumber)
VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_ExpectedFrameRate, value: 30 as CFNumber)
VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_MaxKeyFrameInterval, value: 60 as CFNumber)
VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_AllowFrameReordering, value: kCFBooleanFalse)
VTSessionSetProperty(encodeSession, key: kVTCompressionPropertyKey_ProfileLevel, value: kVTProfileLevel_H264_High_AutoLevel)
VTCompressionSessionPrepareToEncodeFrames(encodeSession)

guard let device = MTLCreateSystemDefaultDevice(), let queue = device.makeCommandQueue() else {
    fatalError("no metal")
}
let library = try device.makeLibrary(source: shaderSource, options: nil)
let pipeY = try device.makeComputePipelineState(function: library.makeFunction(name: "copy_y")!)
let pipeC = try device.makeComputePipelineState(function: library.makeFunction(name: "copy_c")!)
let pipeOverlayY = try device.makeComputePipelineState(function: library.makeFunction(name: "overlay_y")!)
let pipeOverlayC = try device.makeComputePipelineState(function: library.makeFunction(name: "overlay_c")!)
var cache: CVMetalTextureCache?
CVMetalTextureCacheCreate(nil, nil, device, nil, &cache)
guard let cache else { fatalError("texture cache") }
let poolAttrs: [String: Any] = [
    kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
    kCVPixelBufferWidthKey as String: width,
    kCVPixelBufferHeightKey as String: height,
    kCVPixelBufferIOSurfacePropertiesKey as String: [:],
    kCVPixelBufferMetalCompatibilityKey as String: true,
]
var pool: CVPixelBufferPool?
CVPixelBufferPoolCreate(nil, nil, poolAttrs as CFDictionary, &pool)
guard let pool else { fatalError("pool") }
let overlay = OverlayState()
let controlEnabled = CommandLine.arguments.count > 4 && CommandLine.arguments[4] == "--control"
var quitFlag = false
let quitLock = NSLock()
if controlEnabled {
    startControl(state: overlay, device: device) {
        quitLock.lock(); quitFlag = true; quitLock.unlock()
    }
}

struct OverlayPatch {
    let y: MTLTexture
    let a: MTLTexture
    let w: Int
    let h: Int
}

final class OverlayState: @unchecked Sendable {
    private let lock = NSLock()
    private var cache: [UInt32: OverlayPatch] = [:]
    private var ops: [(UInt32, Int32, Int32)] = []
    private var order: [UInt32] = []

    func put(_ id: UInt32, _ patch: OverlayPatch) {
        lock.lock()
        if cache[id] == nil { order.append(id) }
        cache[id] = patch
        if order.count > 300 {
            let old = order.removeFirst()
            cache.removeValue(forKey: old)
        }
        lock.unlock()
    }

    func setOps(_ new: [(UInt32, Int32, Int32)]) {
        lock.lock(); ops = new; lock.unlock()
    }

    func snapshot() -> [(OverlayPatch, Int32, Int32)] {
        lock.lock()
        let current = ops
        var out: [(OverlayPatch, Int32, Int32)] = []
        for (id, x, y) in current {
            if let p = cache[id] { out.append((p, x, y)) }
        }
        lock.unlock()
        return out
    }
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

func i32(_ data: Data, _ at: Int) -> Int32 {
    Int32(bitPattern: u32(data, at))
}

func makePatch(_ data: Data, device: MTLDevice, w: Int, h: Int) -> OverlayPatch? {
    func texture(_ offset: Int) -> MTLTexture? {
        let desc = MTLTextureDescriptor.texture2DDescriptor(
            pixelFormat: .r8Unorm, width: w, height: h, mipmapped: false)
        desc.usage = [.shaderRead]
        guard let tex = device.makeTexture(descriptor: desc) else { return nil }
        data.withUnsafeBytes { raw in
            tex.replace(region: MTLRegionMake2D(0, 0, w, h), mipmapLevel: 0,
                        withBytes: raw.baseAddress!.advanced(by: offset), bytesPerRow: w)
        }
        return tex
    }
    guard let y = texture(0), let a = texture(w * h) else { return nil }
    return OverlayPatch(y: y, a: a, w: w, h: h)
}

func startControl(state: OverlayState, device: MTLDevice, quit: @escaping () -> Void) {
    Thread.detachNewThread {
        while true {
            guard let head = readExact(0, 1) else { quit(); return }
            switch head[0] {
            case 1:
                guard let meta = readExact(0, 8) else { quit(); return }
                let id = u32(meta, 0)
                let w = Int(u32(meta, 4))
                guard w > 0, w <= 4096 else { quit(); return }
                // height follows in the patch header; protocol is id,w,h
                guard let hdata = readExact(0, 4) else { quit(); return }
                let h = Int(u32(hdata, 0))
                guard h > 0, h <= 4096 else { quit(); return }
                guard let body = readExact(0, w * h * 2) else { quit(); return }
                if let patch = makePatch(body, device: device, w: w, h: h) {
                    state.put(id, patch)
                }
            case 2:
                guard let cnt = readExact(0, 4) else { quit(); return }
                let n = Int(u32(cnt, 0))
                guard n >= 0, n <= 256 else { quit(); return }
                guard let body = readExact(0, n * 12) else { quit(); return }
                var ops: [(UInt32, Int32, Int32)] = []
                for i in 0..<n {
                    ops.append((u32(body, i * 12), i32(body, i * 12 + 4), i32(body, i * 12 + 8)))
                }
                state.setOps(ops)
            case 3:
                state.setOps([])
            case 4:
                quit(); return
            default:
                quit(); return
            }
        }
    }
}

final class Sink {
    var output: OpaquePointer?
    var audio: [(Data, Int64, Int64)] = []
    var video = 0
    var audioWritten = 0
    var error = ""
    var format: Data?
}
let sink = Sink()

func openOutput(format: Data) -> Bool {
    guard sink.output == nil else { return true }
    func create(_ axp: UnsafePointer<UInt8>?, _ axn: Int32) -> Bool {
        sink.output = format.withUnsafeBytes { fraw in
            zc_output_open(outPath == "-" ? "pipe:1" : outPath, Int32(width), Int32(height), 30,
                           fraw.bindMemory(to: UInt8.self).baseAddress,
                           Int32(format.count), axp, axn,
                           Int32(audioRate), Int32(audioChannels))
        }
        return sink.output != nil
    }
    let ok: Bool
    if let audioData {
        ok = audioData.withUnsafeBytes { araw in
            create(araw.bindMemory(to: UInt8.self).baseAddress, Int32(audioData.count))
        }
    } else {
        ok = create(nil, 0)
    }
    guard ok else {
        sink.error = String(cString: zc_error()); return false
    }
    for (data, pts, dts) in sink.audio {
        let r = data.withUnsafeBytes { raw in
            zc_output_audio(sink.output, raw.bindMemory(to: UInt8.self).baseAddress,
                            Int32(data.count), pts, dts)
        }
        if r < 0 { sink.error = String(cString: zc_error()); return false }
        sink.audioWritten += 1
    }
    sink.audio.removeAll()
    return true
}

func writeAudio(_ data: Data, _ pts: Int64, _ dts: Int64) {
    if sink.output != nil {
        let r = data.withUnsafeBytes { raw in
            zc_output_audio(sink.output, raw.bindMemory(to: UInt8.self).baseAddress,
                            Int32(data.count), pts, dts)
        }
        if r < 0 { sink.error = String(cString: zc_error()) } else { sink.audioWritten += 1 }
    } else {
        sink.audio.append((data, pts, dts))
    }
}

func writeVideo(_ sample: CMSampleBuffer) {
    guard let fd = CMSampleBufferGetFormatDescription(sample), let fmt = avcC(from: fd) else {
        sink.error = "no avcC"; return
    }
    if !openOutput(format: fmt) { return }
    guard let block = CMSampleBufferGetDataBuffer(sample) else { sink.error = "no data"; return }
    var length = 0
    var ptr: UnsafeMutablePointer<Int8>?
    let br = CMBlockBufferGetDataPointer(block, atOffset: 0, lengthAtOffsetOut: nil,
                                         totalLengthOut: &length, dataPointerOut: &ptr)
    guard br == noErr, let ptr else { sink.error = "data pointer"; return }
    var key = true
    if let atts = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: false) as? [[CFString: Any]],
       let first = atts.first, let notSync = first[kCMSampleAttachmentKey_NotSync] as? Bool {
        key = !notSync
    }
    let pts = Int64(CMTimeGetSeconds(CMSampleBufferGetPresentationTimeStamp(sample)) * 1000)
    let r = zc_output_video(sink.output, UnsafeRawPointer(ptr).assumingMemoryBound(to: UInt8.self), Int32(length),
                            pts, pts, key ? 1 : 0)
    if r < 0 { sink.error = String(cString: zc_error()) } else { sink.video += 1 }
}

let cpu0 = {
    var u = rusage(); getrusage(RUSAGE_SELF, &u)
    return Double(u.ru_utime.tv_sec) + Double(u.ru_utime.tv_usec) / 1e6 +
           Double(u.ru_stime.tv_sec) + Double(u.ru_stime.tv_usec) / 1e6
}()
let wall0 = Date().timeIntervalSinceReferenceDate
var frames = 0
var failed = 0
var lastPts: Int64 = 0
var basePts: Int64 = -1
var ptsOffset: Int64 = 0
var reconnects = 0
var waitingKey = false
while true {
    quitLock.lock(); let shouldQuit = quitFlag; quitLock.unlock()
    if shouldQuit { break }
    var packet = ZCPacket()
    guard let liveInput = currentInput else { break }
    let readResult = zc_input_read(liveInput, &packet)
    if readResult <= 0 {
        if !inPath.hasPrefix("http") { break }
        zc_input_close(liveInput)
        currentInput = nil
        input = nil
        reconnects += 1
        log("reconnect #\(reconnects): \(String(cString: zc_error()))")
        Thread.sleep(forTimeInterval: 1.0)
        guard let reopened = zc_input_open(inPath) else { continue }
        currentInput = reopened
        input = reopened
        waitingKey = true
        continue
    }
    if waitingKey && packet.type == 0 && packet.key == 0 { continue }
    if waitingKey && packet.type == 0 { waitingKey = false }
    var ts = packet.pts >= 0 ? packet.pts : packet.dts
    if ptsOffset == 0 && lastPts > 0 && ts < lastPts {
        ptsOffset = lastPts + 40 - ts
    }
    ts += ptsOffset
    if basePts < 0 { basePts = ts }
    ts -= basePts
    let pts = ts
    if packet.type == 1 {
        let data = Data(bytes: packet.data, count: Int(packet.size))
        writeAudio(data, pts, pts)
        continue
    }
    guard packet.type == 0 else { continue }
    let data = Data(bytes: packet.data, count: Int(packet.size))
    guard let sb = sampleBuffer(data, pts: pts, fd: inputFD) else { failed += 1; continue }
    var image: CVPixelBuffer?
    let dr = VTDecompressionSessionDecodeFrame(
        decodeSession, sampleBuffer: sb, flags: [], infoFlagsOut: nil
    ) { status, _, buffer, _, _ in
        if status == noErr, let buffer { image = buffer }
    }
    VTDecompressionSessionWaitForAsynchronousFrames(decodeSession)
    guard dr == noErr, let image else { failed += 1; continue }

    var out: CVPixelBuffer?
    CVPixelBufferPoolCreatePixelBuffer(nil, pool, &out)
    guard let out else { failed += 1; continue }
    func texture(_ pb: CVPixelBuffer, _ plane: Int, _ format: MTLPixelFormat) -> MTLTexture? {
        let w = CVPixelBufferGetWidthOfPlane(pb, plane)
        let h = CVPixelBufferGetHeightOfPlane(pb, plane)
        var cv: CVMetalTexture?
        let r = CVMetalTextureCacheCreateTextureFromImage(nil, cache, pb, nil, format, w, h, plane, &cv)
        guard r == kCVReturnSuccess, let cv else { return nil }
        return CVMetalTextureGetTexture(cv)
    }
    guard let sy = texture(image, 0, .r8Unorm), let sc = texture(image, 1, .rg8Unorm),
          let dy = texture(out, 0, .r8Unorm), let dc = texture(out, 1, .rg8Unorm) else {
        failed += 1; continue
    }
    guard let cmd = queue.makeCommandBuffer() else { failed += 1; continue }
    if let enc = cmd.makeComputeCommandEncoder() {
        enc.setComputePipelineState(pipeY)
        enc.setTexture(sy, index: 0); enc.setTexture(dy, index: 1)
        enc.dispatchThreads(MTLSize(width: Int(sy.width), height: Int(sy.height), depth: 1),
                            threadsPerThreadgroup: MTLSize(width: 16, height: 16, depth: 1))
        enc.endEncoding()
    }
    if let enc = cmd.makeComputeCommandEncoder() {
        enc.setComputePipelineState(pipeC)
        enc.setTexture(sc, index: 0); enc.setTexture(dc, index: 1)
        enc.dispatchThreads(MTLSize(width: Int(sc.width), height: Int(sc.height), depth: 1),
                            threadsPerThreadgroup: MTLSize(width: 16, height: 16, depth: 1))
        enc.endEncoding()
    }
    for (patch, px, py) in overlay.snapshot() {
        guard px >= 0, py >= 0 else { continue }
        let origin = SIMD2<UInt32>(UInt32(px), UInt32(py))
        let threads = MTLSize(width: patch.w, height: patch.h, depth: 1)
        let group = MTLSize(width: 16, height: 16, depth: 1)
        if let enc = cmd.makeComputeCommandEncoder() {
            enc.setComputePipelineState(pipeOverlayY)
            enc.setTexture(patch.y, index: 0)
            enc.setTexture(patch.a, index: 1)
            enc.setTexture(dy, index: 2)
            enc.setBytes([origin.x, origin.y], length: 8, index: 0)
            enc.dispatchThreads(threads, threadsPerThreadgroup: group)
            enc.endEncoding()
        }
        if let enc = cmd.makeComputeCommandEncoder() {
            enc.setComputePipelineState(pipeOverlayC)
            enc.setTexture(patch.a, index: 0)
            enc.setTexture(dc, index: 1)
            enc.setBytes([origin.x, origin.y], length: 8, index: 0)
            enc.dispatchThreads(threads, threadsPerThreadgroup: group)
            enc.endEncoding()
        }
    }
    cmd.commit()
    cmd.waitUntilCompleted()

    lastPts = pts
    let er = VTCompressionSessionEncodeFrame(
        encodeSession, imageBuffer: out,
        presentationTimeStamp: CMTime(value: pts, timescale: 1000),
        duration: .invalid, frameProperties: nil, infoFlagsOut: nil
    ) { status, _, sample in
        if status == noErr, let sample { writeVideo(sample) }
    }
    if er != noErr { failed += 1 }
    frames += 1
    if frames >= maxFrames { break }
}
VTCompressionSessionCompleteFrames(encodeSession, untilPresentationTimeStamp: .invalid)
if let current = input { zc_input_close(current); input = nil }
if let output = sink.output {
    if zc_output_close(output) < 0 { sink.error = String(cString: zc_error()) }
    sink.output = nil
}
let wall = Date().timeIntervalSinceReferenceDate - wall0
var usage = rusage(); getrusage(RUSAGE_SELF, &usage)
let cpu = Double(usage.ru_utime.tv_sec) + Double(usage.ru_utime.tv_usec) / 1e6 +
          Double(usage.ru_stime.tv_sec) + Double(usage.ru_stime.tv_usec) / 1e6
log("frames=\(frames) failed=\(failed) video=\(sink.video) audio=\(sink.audioWritten) queued_audio=\(sink.audio.count)")
log("wall=\(String(format: "%.3f", wall))s cpu=\(String(format: "%.3f", cpu))s ms/frame=\(String(format: "%.2f", (cpu - cpu0) / Double(max(frames, 1)) * 1000)) rss=\(usage.ru_maxrss / 1024 / 1024)MB err=\(sink.error)")
