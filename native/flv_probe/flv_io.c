#include "flv_io.h"

#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/avutil.h>
#include <libavutil/channel_layout.h>
#include <libavutil/error.h>
#include <libavutil/mem.h>
#include <string.h>

struct ZCInput {
    AVFormatContext *ctx;
    AVPacket *pkt;
    int video;
    int audio;
    int eof;
};

struct ZCOutput {
    AVFormatContext *ctx;
    AVStream *video;
    AVStream *audio;
    int64_t last_video_dts;
    int64_t last_audio_dts;
};

static char last_error[256];

static void set_error(int err)
{
    av_strerror(err, last_error, sizeof(last_error));
}

const char *zc_error(void)
{
    return last_error[0] ? last_error : "ok";
}

ZCInput *zc_input_open(const char *url)
{
    ZCInput *in = av_mallocz(sizeof(*in));
    if (!in) {
        return NULL;
    }
    AVDictionary *opts = NULL;
    av_dict_set(&opts, "rw_timeout", "8000000", 0);
    int ret = avformat_open_input(&in->ctx, url, NULL, &opts);
    av_dict_free(&opts);
    if (ret < 0) {
        set_error(ret);
        av_free(in);
        return NULL;
    }
    ret = avformat_find_stream_info(in->ctx, NULL);
    if (ret < 0) {
        set_error(ret);
        avformat_close_input(&in->ctx);
        av_free(in);
        return NULL;
    }
    in->video = av_find_best_stream(in->ctx, AVMEDIA_TYPE_VIDEO, -1, -1, NULL, 0);
    in->audio = av_find_best_stream(in->ctx, AVMEDIA_TYPE_AUDIO, -1, -1, NULL, 0);
    in->pkt = av_packet_alloc();
    if (!in->pkt) {
        avformat_close_input(&in->ctx);
        av_free(in);
        return NULL;
    }
    return in;
}

void zc_input_close(ZCInput *in)
{
    if (!in) {
        return;
    }
    av_packet_free(&in->pkt);
    avformat_close_input(&in->ctx);
    av_free(in);
}

int zc_input_read(ZCInput *in, ZCPacket *out)
{
    if (in->eof) {
        return 0;
    }
    av_packet_unref(in->pkt);
    for (;;) {
        int ret = av_read_frame(in->ctx, in->pkt);
        if (ret == AVERROR_EOF) {
            in->eof = 1;
            return 0;
        }
        if (ret < 0) {
            set_error(ret);
            return -1;
        }
        int stream = in->pkt->stream_index;
        AVCodecParameters *par = in->ctx->streams[stream]->codecpar;
        if (par->codec_type != AVMEDIA_TYPE_VIDEO && par->codec_type != AVMEDIA_TYPE_AUDIO) {
            av_packet_unref(in->pkt);
            continue;
        }
        out->data = in->pkt->data;
        out->size = in->pkt->size;
        out->pts = in->pkt->pts;
        out->dts = in->pkt->dts;
        out->key = (in->pkt->flags & AV_PKT_FLAG_KEY) != 0;
        out->stream = stream;
        out->type = par->codec_type == AVMEDIA_TYPE_VIDEO ? 0 : 1;
        return 1;
    }
}

int zc_input_width(ZCInput *in)
{
    return in->video >= 0 ? in->ctx->streams[in->video]->codecpar->width : 0;
}

int zc_input_height(ZCInput *in)
{
    return in->video >= 0 ? in->ctx->streams[in->video]->codecpar->height : 0;
}

int zc_input_video_stream(ZCInput *in)
{
    return in->video;
}

int zc_input_audio_stream(ZCInput *in)
{
    return in->audio;
}

const uint8_t *zc_input_video_extradata(ZCInput *in, int *size)
{
    if (in->video < 0) {
        *size = 0;
        return NULL;
    }
    AVCodecParameters *par = in->ctx->streams[in->video]->codecpar;
    *size = par->extradata_size;
    return par->extradata;
}

const uint8_t *zc_input_audio_extradata(ZCInput *in, int *size)
{
    if (in->audio < 0) {
        *size = 0;
        return NULL;
    }
    AVCodecParameters *par = in->ctx->streams[in->audio]->codecpar;
    *size = par->extradata_size;
    return par->extradata;
}

int zc_input_audio_rate(ZCInput *in)
{
    return in->audio >= 0 ? in->ctx->streams[in->audio]->codecpar->sample_rate : 48000;
}

int zc_input_audio_channels(ZCInput *in)
{
    if (in->audio < 0) {
        return 2;
    }
    AVCodecParameters *par = in->ctx->streams[in->audio]->codecpar;
    return par->ch_layout.nb_channels > 0 ? par->ch_layout.nb_channels : 2;
}

static int add_stream(AVFormatContext *ctx, AVStream **out, enum AVMediaType type,
                      enum AVCodecID codec, int width, int height, int fps,
                      const uint8_t *extradata, int extradata_size,
                      int audio_rate, int audio_channels)
{
    AVStream *st = avformat_new_stream(ctx, NULL);
    if (!st) {
        return AVERROR(ENOMEM);
    }
    AVCodecParameters *par = st->codecpar;
    par->codec_type = type;
    par->codec_id = codec;
    if (type == AVMEDIA_TYPE_VIDEO) {
        par->width = width;
        par->height = height;
        par->format = AV_PIX_FMT_YUV420P;
        st->avg_frame_rate = (AVRational){fps, 1};
    } else {
        par->sample_rate = audio_rate;
        av_channel_layout_default(&par->ch_layout, audio_channels);
        par->frame_size = 1024;
    }
    if (extradata && extradata_size > 0) {
        par->extradata = av_mallocz(extradata_size + AV_INPUT_BUFFER_PADDING_SIZE);
        if (!par->extradata) {
            return AVERROR(ENOMEM);
        }
        memcpy(par->extradata, extradata, extradata_size);
        par->extradata_size = extradata_size;
    }
    st->time_base = (AVRational){1, 1000};
    *out = st;
    return 0;
}

ZCOutput *zc_output_open(const char *path, int width, int height, int fps,
                         const uint8_t *video_extradata, int video_extradata_size,
                         const uint8_t *audio_extradata, int audio_extradata_size,
                         int audio_rate, int audio_channels)
{
    ZCOutput *out = av_mallocz(sizeof(*out));
    if (!out) {
        return NULL;
    }
    int ret = avformat_alloc_output_context2(&out->ctx, NULL, "flv", path);
    if (ret < 0) {
        set_error(ret);
        av_free(out);
        return NULL;
    }
    ret = add_stream(out->ctx, &out->video, AVMEDIA_TYPE_VIDEO, AV_CODEC_ID_H264,
                     width, height, fps, video_extradata, video_extradata_size, 0, 0);
    if (ret < 0) {
        goto fail;
    }
    if (audio_extradata && audio_extradata_size > 0) {
        ret = add_stream(out->ctx, &out->audio, AVMEDIA_TYPE_AUDIO, AV_CODEC_ID_AAC,
                         0, 0, 0, audio_extradata, audio_extradata_size,
                         audio_rate, audio_channels);
        if (ret < 0) {
            goto fail;
        }
    }
    ret = avio_open(&out->ctx->pb, path, AVIO_FLAG_WRITE);
    if (ret < 0) {
        goto fail;
    }
    AVDictionary *mux_opts = NULL;
    av_dict_set(&mux_opts, "flvflags", "no_duration_filesize", 0);
    ret = avformat_write_header(out->ctx, &mux_opts);
    av_dict_free(&mux_opts);
    if (ret < 0) {
        goto fail;
    }
    out->last_video_dts = AV_NOPTS_VALUE;
    out->last_audio_dts = AV_NOPTS_VALUE;
    return out;

fail:
    set_error(ret);
    if (out->ctx->pb) {
        avio_closep(&out->ctx->pb);
    }
    avformat_free_context(out->ctx);
    av_free(out);
    return NULL;
}

static int write_packet(ZCOutput *out, AVStream *st, const uint8_t *data, int size,
                        int64_t pts, int64_t dts, int key)
{
    AVPacket *pkt = av_packet_alloc();
    if (!pkt) {
        return AVERROR(ENOMEM);
    }
    int ret = av_new_packet(pkt, size);
    if (ret < 0) {
        av_packet_free(&pkt);
        return ret;
    }
    memcpy(pkt->data, data, size);
    pkt->stream_index = st->index;
    pkt->pts = pts;
    pkt->dts = dts;
    if (key) {
        pkt->flags |= AV_PKT_FLAG_KEY;
    }
    av_packet_rescale_ts(pkt, (AVRational){1, 1000}, st->time_base);
    ret = av_interleaved_write_frame(out->ctx, pkt);
    av_packet_free(&pkt);
    return ret;
}

int zc_output_video(ZCOutput *out, const uint8_t *data, int size,
                    int64_t pts, int64_t dts, int key)
{
    if (!out) {
        set_error(AVERROR(EINVAL));
        return -1;
    }
    if (!out->video) {
        set_error(AVERROR_STREAM_NOT_FOUND);
        return -1;
    }
    if (dts == AV_NOPTS_VALUE) {
        dts = pts;
    }
    if (out->last_video_dts != AV_NOPTS_VALUE && dts <= out->last_video_dts) {
        dts = out->last_video_dts + 1;
    }
    if (pts < dts) {
        pts = dts;
    }
    out->last_video_dts = dts;
    int ret = write_packet(out, out->video, data, size, pts, dts, key);
    if (ret < 0) {
        set_error(ret);
    }
    return ret;
}

int zc_output_audio(ZCOutput *out, const uint8_t *data, int size,
                    int64_t pts, int64_t dts)
{
    if (!out) {
        set_error(AVERROR(EINVAL));
        return -1;
    }
    if (!out->audio) {
        set_error(AVERROR_STREAM_NOT_FOUND);
        return -1;
    }
    if (dts == AV_NOPTS_VALUE) {
        dts = pts;
    }
    if (out->last_audio_dts != AV_NOPTS_VALUE && dts <= out->last_audio_dts) {
        dts = out->last_audio_dts + 1;
    }
    if (pts < dts) {
        pts = dts;
    }
    out->last_audio_dts = dts;
    int ret = write_packet(out, out->audio, data, size, pts, dts, 0);
    if (ret < 0) {
        set_error(ret);
    }
    return ret;
}

int zc_output_close(ZCOutput *out)
{
    if (!out) {
        return 0;
    }
    int ret = 0;
    if (out->ctx) {
        ret = av_write_trailer(out->ctx);
        if (ret < 0) {
            set_error(ret);
        }
        if (out->ctx->pb) {
            avio_closep(&out->ctx->pb);
        }
        avformat_free_context(out->ctx);
    }
    av_free(out);
    return ret;
}
