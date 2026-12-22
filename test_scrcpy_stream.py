"""Test offline scrcpy_stream: parser protokol 5.1 + decoder libavcodec.

End-to-end sintetis memakai ffmpeg/libx264 bila tersedia (di-skip bila
tidak): h264 Annex B -> framing scrcpy (codec+session+config+paket)
-> parser -> decoder -> LatestFrameBuffer, dengan latensi frame
pertama dan lag pipa terukur. Tidak ada HP/ADB yang disentuh.
"""
import random
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from scrcpy_stream import (FLAG_CONFIG, FLAG_KEY_FRAME, CodecMeta,
                           DeviceMeta, LibAvH264Decoder, MediaPacket,
                           ScrcpyLatestFramePipeline, ScrcpyProtocolError,
                           ScrcpyStreamParser, SessionPacket)


def decoder_or_skip(test):
    try:
        return LibAvH264Decoder()
    except ScrcpyProtocolError as exc:
        test.skipTest(f"libavcodec terverifikasi tidak tersedia: {exc}")


def pipeline_or_skip(test, **kwargs):
    try:
        return ScrcpyLatestFramePipeline(**kwargs)
    except ScrcpyProtocolError as exc:
        test.skipTest(f"libavcodec terverifikasi tidak tersedia: {exc}")


def media(payload: bytes, pts_us: int = 0, *, config=False, keyframe=False):
    flags = (FLAG_CONFIG if config else pts_us) | \
        (FLAG_KEY_FRAME if keyframe else 0)
    return struct.pack(">QI", flags, len(payload)) + payload


def session(width=352, height=800, resized=False):
    return struct.pack(">III", 0x80000000 | (1 if resized else 0),
                       width, height)


def stream_bytes(packets, *, dummy=True, device=None, codec=b"h264"):
    out = b""
    if dummy:
        out += b"\x00"
    if device is not None:
        out += device.encode().ljust(64, b"\x00")[:64]
    if codec is not None:
        out += codec
    return out + b"".join(packets)


class ParserTest(unittest.TestCase):
    def test_full_stream_random_chunking(self):
        packets = [session(),
                   media(b"\x00\x00\x00\x01spspps", config=True),
                   media(b"keyframe-data", pts_us=1_000_000, keyframe=True),
                   media(b"p-frame", pts_us=1_033_333),
                   session(800, 352, resized=True),
                   media(b"key2", pts_us=2_000_000, keyframe=True)]
        blob = stream_bytes(packets)
        rng = random.Random(20261220)
        parser = ScrcpyStreamParser()
        events = []
        pos = 0
        while pos < len(blob):
            n = rng.randint(1, 17)
            events += parser.feed(blob[pos:pos + n])
            pos += n
        self.assertIsInstance(events[0], CodecMeta)
        self.assertEqual(events[0].codec, "h264")
        self.assertEqual(events[1], SessionPacket(352, 800, False))
        self.assertTrue(events[2].config)
        self.assertIsNone(events[2].pts_us)
        self.assertEqual(events[3].pts_us, 1_000_000)
        self.assertTrue(events[3].keyframe)
        self.assertFalse(events[4].keyframe)
        self.assertEqual(events[4].pts_us, 1_033_333)
        self.assertEqual(events[5], SessionPacket(800, 352, True))
        self.assertEqual(events[6].payload, b"key2")

    def test_device_meta_and_no_stream_meta(self):
        parser = ScrcpyStreamParser(send_device_meta=True,
                                    send_stream_meta=False)
        blob = stream_bytes([media(b"x", pts_us=5)], device="Redmi 13C",
                            codec=None)
        events = parser.feed(blob)
        self.assertEqual(events[0], DeviceMeta("Redmi 13C"))
        self.assertEqual(events[1].payload, b"x")

    def test_oversize_and_zero_packet_rejected(self):
        for size in (0, 9 * 1024 * 1024):
            parser = ScrcpyStreamParser()
            blob = stream_bytes([struct.pack(">QI", 0, size)])
            with self.assertRaises(ScrcpyProtocolError):
                parser.feed(blob)

    def test_unknown_and_disabled_codec_rejected(self):
        for codec in (b"\x00\x00\x00\x00", b"\x00\x00\x00\x01", b"zzzz"):
            parser = ScrcpyStreamParser()
            with self.assertRaises(ScrcpyProtocolError):
                parser.feed(stream_bytes([], codec=codec))

    def test_bad_session_dimensions_rejected(self):
        parser = ScrcpyStreamParser()
        with self.assertRaises(ScrcpyProtocolError):
            parser.feed(stream_bytes([session(0, 800)]))
        parser = ScrcpyStreamParser()
        with self.assertRaises(ScrcpyProtocolError):
            parser.feed(stream_bytes([session(99999, 800)]))

    def test_frame_meta_required(self):
        with self.assertRaises(ScrcpyProtocolError):
            ScrcpyStreamParser(send_frame_meta=False)

    def test_truncated_packet_waits(self):
        parser = ScrcpyStreamParser()
        blob = stream_bytes([media(b"hello", pts_us=7)])
        self.assertEqual(len(parser.feed(blob[:-2])), 1)  # baru CodecMeta
        events = parser.feed(blob[-2:])
        self.assertEqual(events[0].payload, b"hello")


def synthetic_h264(width=176, height=400, seconds=3, fps=30):
    """(config_payload, [AU...]) dari testsrc2/libx264, atau None."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return None
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "synth.h264"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
             f"testsrc2=size={width}x{height}:rate={fps}:duration={seconds}",
             "-c:v", "libx264", "-profile:v", "baseline", "-preset",
             "veryfast", "-tune", "zerolatency", "-b:v", "1000k",
             "-g", str(fps), "-bf", "0", "-f", "h264", str(path)],
            check=True, capture_output=True, timeout=60)
        data = path.read_bytes()
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-select_streams", "v",
             "-show_entries", "packet=size", "-of", "csv=p=0", str(path)],
            text=True, timeout=30)
    sizes = [int(x) for x in out.split() if x.strip().isdigit()]
    aus, pos = [], 0
    for size in sizes:
        aus.append(data[pos:pos + size])
        pos += size
    # Config = SPS+PPS NAL dari AU pertama (seperti MediaCodec csd).
    config = b""
    first = aus[0]
    idx = 0
    while True:
        start = first.find(b"\x00\x00\x00\x01", idx)
        if start < 0:
            break
        nxt = first.find(b"\x00\x00\x00\x01", start + 4)
        nal = first[start:nxt if nxt >= 0 else len(first)]
        if len(nal) > 4 and nal[4] & 0x1F in (7, 8):
            config += nal
        if nxt < 0:
            break
        idx = nxt
    return config, aus


class PipelineSyntheticTest(unittest.TestCase):
    def test_end_to_end_first_frame_latency_and_stats(self):
        synth = synthetic_h264()
        if synth is None:
            self.skipTest("ffmpeg/ffprobe tidak tersedia")
        config, aus = synth
        self.assertTrue(config)
        self.assertGreaterEqual(len(aus), 60)
        pipeline = pipeline_or_skip(self)
        try:
            start = time.monotonic()
            pipeline.feed(stream_bytes(
                [session(176, 400), media(config, config=True)]))
            first_frame_after = None
            for i, au in enumerate(aus[:60]):
                pipeline.feed(media(au, pts_us=i * 33333,
                                    keyframe=(i % 30 == 0)))
                if first_frame_after is None and \
                        pipeline.buffer.latest() is not None:
                    first_frame_after = i
            elapsed = time.monotonic() - start
            summary = pipeline.summary()
            print(f"\n[e2e sintetis] first_frame_after_AU="
                  f"{first_frame_after} elapsed_60AU={elapsed:.3f}s "
                  f"frames={summary['frames']} fps={summary['fps']:.1f} "
                  f"pipe_lag_p95={summary['pipe_lag_p95_ms']}ms")
            # Frame pertama dari paket pertama: tanpa probing/holdback.
            self.assertEqual(first_frame_after, 0)
            self.assertGreaterEqual(summary["frames"], 58)
            self.assertEqual(summary["config_packets"], 1)
            self.assertEqual(summary["keyframes"], 2)
            self.assertEqual(summary["restarts"], 0)
            self.assertEqual(summary["session_size"], [176, 400])
            sample = pipeline.buffer.latest()
            self.assertEqual((sample.frame.width, sample.frame.height),
                             (176, 400))
            self.assertFalse(pipeline.is_blind())
        finally:
            pipeline.close()

    def test_captured_at_is_packet_receive_time_and_blind(self):
        synth = synthetic_h264(seconds=1)
        if synth is None:
            self.skipTest("ffmpeg/ffprobe tidak tersedia")
        config, aus = synth
        now = [1000.0]
        pipeline = pipeline_or_skip(self, clock=lambda: now[0])
        try:
            pipeline.feed(stream_bytes(
                [session(176, 400), media(config, config=True)]),
                received_at=now[0])
            pipeline.feed(media(aus[0], pts_us=0, keyframe=True),
                          received_at=now[0])
            sample = pipeline.buffer.latest()
            self.assertIsNotNone(sample)
            self.assertEqual(sample.captured_at, 1000.0)
            self.assertFalse(pipeline.is_blind(1001.9))
            self.assertTrue(pipeline.is_blind(1002.1))
        finally:
            pipeline.close()

    def test_decoder_supported_libav_pair(self):
        decoder = decoder_or_skip(self)
        try:
            self.assertIn((decoder.libavcodec_major,
                           decoder.libavutil_major),
                          {(62, 60), (63, 61)})
        finally:
            decoder.close()

    def test_paced_30fps_decode_lag(self):
        synth = synthetic_h264(seconds=2)
        if synth is None:
            self.skipTest("ffmpeg/ffprobe tidak tersedia")
        config, aus = synth
        pipeline = pipeline_or_skip(self)
        try:
            pipeline.feed(stream_bytes(
                [session(176, 400), media(config, config=True)]))
            start = time.monotonic()
            for i, au in enumerate(aus[:45]):
                target = start + i / 30.0
                delay = target - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                pipeline.feed(media(au, pts_us=i * 33333,
                                    keyframe=(i % 30 == 0)))
            summary = pipeline.summary()
            print(f"\n[paced 30fps] frames={summary['frames']} "
                  f"pipe_lag_p50={summary['pipe_lag_p50_ms']}ms "
                  f"pipe_lag_p95={summary['pipe_lag_p95_ms']}ms "
                  f"first_frame={summary['first_frame_s']}s")
            self.assertGreaterEqual(summary["frames"], 43)
            self.assertLess(summary["pipe_lag_p95_ms"], 100)
        finally:
            pipeline.close()

    def test_decoder_rejects_after_close(self):
        decoder = decoder_or_skip(self)
        decoder.close()
        with self.assertRaises(ScrcpyProtocolError):
            decoder.decode(b"\x00\x00\x00\x01\x67", pts_us=0,
                           keyframe=True)


if __name__ == "__main__":
    unittest.main()
