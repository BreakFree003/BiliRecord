#ifndef BILIREC_FLV_IO_H
#define BILIREC_FLV_IO_H

#include <stdint.h>

typedef struct ZCInput ZCInput;
typedef struct ZCOutput ZCOutput;

typedef struct {
    const uint8_t *data;
    int size;
    int64_t pts;
    int64_t dts;
    int key;
    int stream;
    int type; /* 0 video, 1 audio, 2 other */
} ZCPacket;

ZCInput *zc_input_open(const char *url);
void zc_input_close(ZCInput *in);
int zc_input_read(ZCInput *in, ZCPacket *out);
int zc_input_width(ZCInput *in);
int zc_input_height(ZCInput *in);
int zc_input_video_stream(ZCInput *in);
int zc_input_audio_stream(ZCInput *in);
const uint8_t *zc_input_video_extradata(ZCInput *in, int *size);
const uint8_t *zc_input_audio_extradata(ZCInput *in, int *size);
int zc_input_audio_rate(ZCInput *in);
int zc_input_audio_channels(ZCInput *in);

ZCOutput *zc_output_open(const char *path, int width, int height, int fps,
                         const uint8_t *video_extradata, int video_extradata_size,
                         const uint8_t *audio_extradata, int audio_extradata_size,
                         int audio_rate, int audio_channels);
/* 输出接口非线程安全：同一 ZCOutput 的 video/audio/close 调用必须由调用方串行化
 * （zc_pipe 用一把递归锁，编码回调线程和主线程都经过它）。返回 <0 时错误文本见
 * zc_error()；无对应流时返回 AVERROR_STREAM_NOT_FOUND。 */
int zc_output_video(ZCOutput *out, const uint8_t *data, int size,
                    int64_t pts, int64_t dts, int key);
int zc_output_audio(ZCOutput *out, const uint8_t *data, int size,
                    int64_t pts, int64_t dts);
/* 写 trailer 并释放；返回 trailer 的写入结果（<0 失败，错误文本见 zc_error）。 */
int zc_output_close(ZCOutput *out);
const char *zc_error(void);

#endif
