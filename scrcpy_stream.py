"""Decoder latest-frame scrcpy-server (offline-proven 20 Des 2026).

Protokol (scrcpy 5.1, diverifikasi dari doc/develop.md + app/src/demuxer.c
upstream Genymobile/scrcpy, bukan tebakan):

- Opsi server yang dipakai jalur ini: ``send_device_meta=false``,
  ``send_frame_meta=true``, ``send_stream_meta=true`` (nama argumen sejak
  v4.0; nama lama ``send_codec_meta`` TIDAK dikenal server 5.1 dan hanya
  memicu warning "unknown option" sehingga stream meta tetap terkirim —
  itulah salah satu sebab percobaan raw fase A 12:37 gagal),
  ``send_dummy_byte=true``, ``tunnel_forward=true``, ``control=false``,
  ``audio=false``.
- Urutan byte di socket video: [dummy byte 1B bila tunnel_forward] ->
  [device name 64B NUL-padded bila send_device_meta] ->
  [codec id 4B big-endian ASCII, mis. ``h264`` = 0x68323634, bila
  send_stream_meta] -> rangkaian paket berheader 12 byte:
  * Session packet (hanya video, bila send_stream_meta): byte0 bit7 = 1,
    byte3 bit0 = client_resized, byte4-7 width u32be, byte8-11 height
    u32be. Tanpa payload. Dikirim di awal dan tiap encoder restart
    (rotasi/resize).
  * Media packet: byte0-7 pts_flags u64be dengan bit63 = 0 (media),
    bit62 = config packet, bit61 = key frame, bit0-60 = PTS mikrodetik
    (config packet: PTS tidak bermakna). Byte8-11 ukuran payload u32be,
    diikuti payload Annex B (config = SPS/PPS untuk H.264).

Decoder: libavcodec langsung (ctypes), persis seperti client scrcpy
(``AV_CODEC_FLAG_LOW_DELAY``, paket per paket), BUKAN ffmpeg CLI pipe.
Alasan terukur offline 20 Des 2026 (stream sintetis 352x800/30fps):

- ffmpeg CLI ``-f h264 pipe:`` konfigurasi lama fase A: frame pertama
  2,07 dtk, lag p50 2068 ms; GOP pertama dibuang probing.
- ``-probesize 32 -analyzeduration 1 -fpsprobesize 0``: frame pertama
  1,07 dtk, lag p50 1068 ms (probing tidak lagi membuang 2 GOP, tetapi
  decoder CLI tetap menahan ~32 frame).
- ``-flags2 +showall -threads 1`` + probe kecil: lag p50 ~102 ms,
  TETAPI frame GOP pertama hasil concealment (mean-abs-diff ~58 dari
  referensi) karena probing membuang paket awal. Tidak layak untuk
  perception: mata bisa melihat frame karangan.
- libavcodec per paket: 90 AU masuk -> 90 frame keluar, frame pertama
  dari paket pertama, tanpa probing. Ini jalur yang dipakai di sini.
  ``FFMPEG_FALLBACK_ARGS`` disimpan hanya sebagai dokumentasi konfigurasi
  CLI terbaik yang terukur, bukan jalur utama.

Batas jujur ctypes: offset field AVPacket (data=24, size=32, pts=8,
dts=16, flags=40) dan AVFrame (data[0]=0, linesize[0]=64, width=104,
height=108, format=116) diverifikasi dari urutan deklarasi header
resmi FFmpeg untuk pasangan libavcodec 62/libavutil 60 dan
libavcodec 63/libavutil 61 (FFmpeg 9.1: packet.h AVPacket mulai
buf/pts/dts/data/size/stream_index/flags; frame.h AVFrame mulai
data[8]/linesize[8]/extended_data/width/height/nb_samples/format).
Field yang dipakai tidak berubah offset pada kedua pasangan itu.
Runtime tetap fail-loud: pasangan major wajib salah satu yang
terverifikasi dan dimensi/format frame pertama wajib masuk akal,
selain itu decoder menolak jalan (bukan frame sampah).
Frame yang dikeluarkan adalah plane Y (luma) apa adanya — itu yang
dibutuhkan perception.Frame grayscale; konversi range tidak dilakukan.

Modul ini TANPA input: tidak ada tap/key/control socket, tidak ada
restart loop. Stream mati = statistik berhenti + ``is_blind()`` benar;
keputusan restart ada di supervisor/sesi terawasi, dengan circuit
breaker yang sudah ada di android_live.py tidak dilemahkan di sini.
"""
from __future__ import annotations

import ctypes
import struct
import time
from collections import deque
from dataclasses import dataclass, field

from android_adapter import LatestFrameBuffer
from perception import Frame

# --- konstanta protokol (demuxer.c upstream) ---
PACKET_HEADER_SIZE = 12
FLAG_SESSION = 1 << 63
FLAG_CONFIG = 1 << 62
FLAG_KEY_FRAME = 1 << 61
PTS_MASK = FLAG_KEY_FRAME - 1
CODEC_ID_H264 = 0x68323634  # "h264"
KNOWN_CODEC_IDS = {
    CODEC_ID_H264: "h264",
    0x68323635: "h265",
    0x00617631: "av1",
    0x00767038: "vp8",
    0x00767039: "vp9",
}
MAX_PACKET_SIZE = 8 * 1024 * 1024
MAX_DIMENSION = 8192

# Konfigurasi ffmpeg CLI terbaik yang terukur offline (lihat docstring);
# hanya fallback/dokumentasi, bukan jalur utama.
FFMPEG_FALLBACK_ARGS = (
    "-fflags", "nobuffer", "-flags", "low_delay",
    "-flags2", "+showall", "-threads", "1",
    "-probesize", "32", "-analyzeduration", "1", "-fpsprobesize", "0",
    "-f", "h264", "-i", "pipe:0",
    "-fps_mode", "passthrough", "-pix_fmt", "gray",
    "-f", "rawvideo", "pipe:1",
)


class ScrcpyProtocolError(ValueError):
    pass


@dataclass(frozen=True)
class DeviceMeta:
    name: str


@dataclass(frozen=True)
class CodecMeta:
    codec: str
    codec_id: int


@dataclass(frozen=True)
class SessionPacket:
    width: int
    height: int
    client_resized: bool


@dataclass(frozen=True)
class MediaPacket:
    payload: bytes
    pts_us: int | None  # None untuk config packet
    config: bool
    keyframe: bool


class ScrcpyStreamParser:
    """Parser incremental socket video scrcpy-server.

    ``feed()`` menerima chunk socket sembarang (termasuk 1 byte) dan
    mengembalikan event yang lengkap. Ukuran paket tidak masuk akal,
    codec tak dikenal, dan dimensi session tak masuk akal ditolak
    dengan ScrcpyProtocolError — parser tidak mencoba resync sendiri;
    stream yang korup harus dihentikan supervisor, bukan ditebak.
    """

    def __init__(self, *, dummy_byte: bool = True,
                 send_device_meta: bool = False,
                 send_stream_meta: bool = True,
                 send_frame_meta: bool = True,
                 max_packet_size: int = MAX_PACKET_SIZE):
        if not send_frame_meta:
            raise ScrcpyProtocolError(
                "send_frame_meta=false tidak didukung parser ini: tanpa "
                "header paket tidak ada batas frame/PTS yang jujur")
        if not (0 < max_packet_size <= 64 * 1024 * 1024):
            raise ScrcpyProtocolError("max_packet_size di luar batas wajar")
        self.dummy_byte = dummy_byte
        self.send_device_meta = send_device_meta
        self.send_stream_meta = send_stream_meta
        self.max_packet_size = max_packet_size
        self._buf = bytearray()
        # tahap awal: dummy -> device -> codec -> paket
        self._stage = ("dummy" if dummy_byte else
                       "device" if send_device_meta else
                       "codec" if send_stream_meta else "packets")
        self._pending_header: tuple[int, int] | None = None  # (pts_flags, size)
        self.bytes_in = 0

    def feed(self, chunk: bytes) -> list:
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise ScrcpyProtocolError("chunk wajib bytes")
        self.bytes_in += len(chunk)
        self._buf += bytes(chunk)
        if len(self._buf) > self.max_packet_size + PACKET_HEADER_SIZE + 128:
            raise ScrcpyProtocolError("buffer parser melebihi batas paket")
        events: list = []
        while True:
            if self._stage == "dummy":
                if len(self._buf) < 1:
                    break
                del self._buf[:1]
                self._stage = ("device" if self.send_device_meta else
                               "codec" if self.send_stream_meta else "packets")
            elif self._stage == "device":
                if len(self._buf) < 64:
                    break
                raw = bytes(self._buf[:64])
                del self._buf[:64]
                name = raw.split(b"\x00", 1)[0].decode("utf-8", "replace")
                events.append(DeviceMeta(name))
                self._stage = "codec" if self.send_stream_meta else "packets"
            elif self._stage == "codec":
                if len(self._buf) < 4:
                    break
                codec_id = struct.unpack(">I", self._buf[:4])[0]
                del self._buf[:4]
                if codec_id == 0:
                    raise ScrcpyProtocolError("stream dinonaktifkan server (codec_id=0)")
                if codec_id == 1:
                    raise ScrcpyProtocolError("error konfigurasi stream di perangkat (codec_id=1)")
                codec = KNOWN_CODEC_IDS.get(codec_id)
                if codec is None:
                    raise ScrcpyProtocolError(f"codec_id tak dikenal: 0x{codec_id:08x}")
                events.append(CodecMeta(codec, codec_id))
                self._stage = "packets"
            else:  # packets
                if self._pending_header is None:
                    if len(self._buf) < PACKET_HEADER_SIZE:
                        break
                    header = bytes(self._buf[:PACKET_HEADER_SIZE])
                    if header[0] & 0x80:  # session packet
                        if not self.send_stream_meta:
                            raise ScrcpyProtocolError(
                                "session packet padahal send_stream_meta=false")
                        width, height = struct.unpack(">II", header[4:12])
                        if not (0 < width <= MAX_DIMENSION
                                and 0 < height <= MAX_DIMENSION):
                            raise ScrcpyProtocolError(
                                f"dimensi session tak masuk akal: {width}x{height}")
                        del self._buf[:PACKET_HEADER_SIZE]
                        events.append(SessionPacket(
                            width, height, bool(header[3] & 1)))
                        continue
                    pts_flags, size = struct.unpack(">QI", header)
                    if size == 0 or size > self.max_packet_size:
                        raise ScrcpyProtocolError(
                            f"ukuran paket tak masuk akal: {size}")
                    del self._buf[:PACKET_HEADER_SIZE]
                    self._pending_header = (pts_flags, size)
                pts_flags, size = self._pending_header
                if len(self._buf) < size:
                    break
                payload = bytes(self._buf[:size])
                del self._buf[:size]
                self._pending_header = None
                config = bool(pts_flags & FLAG_CONFIG)
                events.append(MediaPacket(
                    payload=payload,
                    pts_us=None if config else pts_flags & PTS_MASK,
                    config=config,
                    keyframe=bool(pts_flags & FLAG_KEY_FRAME),
                ))
        return events


class LibAvH264Decoder:
    """Decoder H.264 libavcodec per paket (lihat batas jujur di docstring)."""

    AV_CODEC_ID_H264 = 27
    AV_PIX_FMT_YUV420P = 0
    AV_PIX_FMT_YUVJ420P = 12
    AV_PKT_FLAG_KEY = 0x0001

    # Pasangan (libavcodec, libavutil) yang offset field terpakainya
    # sudah diverifikasi dari header resmi FFmpeg. Jangan tambah versi
    # baru hanya karena soname-nya ada: urutan deklarasi AVFrame/
    # AVPacket wajib dicek dulu (lihat docstring modul).
    _SUPPORTED = {62: 60, 63: 61}

    def __init__(self):
        self._avc = None
        self._avu = None
        errors = []
        for avc_major, avu_major in sorted(self._SUPPORTED.items(),
                                           reverse=True):
            try:
                avc = ctypes.CDLL(f"libavcodec.so.{avc_major}")
                avu = ctypes.CDLL(f"libavutil.so.{avu_major}")
            except OSError as exc:
                errors.append(str(exc))
                continue
            if (avc.avcodec_version() >> 16) != avc_major or \
                    (avu.avutil_version() >> 16) != avu_major:
                errors.append(
                    f"versi runtime libavcodec/libavutil tidak cocok "
                    f"dengan soname {avc_major}/{avu_major}")
                continue
            self._avc, self._avu = avc, avu
            self.libavcodec_major = avc_major
            self.libavutil_major = avu_major
            break
        if self._avc is None:
            raise ScrcpyProtocolError(
                "pasangan libavcodec/libavutil terverifikasi "
                f"{sorted(self._SUPPORTED.items())} tidak tersedia; "
                "offset struct versi lain belum terverifikasi, decoder "
                f"menolak jalan ({'; '.join(errors)})")
        VP = ctypes.c_void_p
        avc, avu = self._avc, self._avu
        avc.avcodec_find_decoder.restype = VP
        avc.avcodec_alloc_context3.restype = VP
        avc.av_packet_alloc.restype = VP
        avu.av_frame_alloc.restype = VP
        for lib, fn, args in [
                (avc, "avcodec_alloc_context3", [VP]),
                (avc, "avcodec_open2", [VP, VP, VP]),
                (avc, "avcodec_free_context", [ctypes.POINTER(VP)]),
                (avc, "av_new_packet", [VP, ctypes.c_int]),
                (avc, "avcodec_send_packet", [VP, VP]),
                (avc, "avcodec_receive_frame", [VP, VP]),
                (avc, "av_packet_unref", [VP]),
                (avc, "av_packet_free", [ctypes.POINTER(VP)]),
                (avu, "av_frame_unref", [VP]),
                (avu, "av_frame_free", [ctypes.POINTER(VP)]),
                (avu, "av_opt_set", [VP, ctypes.c_char_p, ctypes.c_char_p,
                                     ctypes.c_int]),
                (avu, "av_opt_set_int", [VP, ctypes.c_char_p,
                                         ctypes.c_int64, ctypes.c_int])]:
            getattr(lib, fn).argtypes = args
        codec = avc.avcodec_find_decoder(self.AV_CODEC_ID_H264)
        if not codec:
            raise ScrcpyProtocolError("decoder H.264 libavcodec tidak ditemukan")
        self._ctx = avc.avcodec_alloc_context3(VP(codec))
        if not self._ctx:
            raise ScrcpyProtocolError("avcodec_alloc_context3 gagal")
        # AV_OPT_SEARCH_CHILDREN = 1; low_delay seperti client scrcpy.
        avu.av_opt_set(VP(self._ctx), b"flags", b"low_delay", 1)
        avu.av_opt_set_int(VP(self._ctx), b"threads", 1, 1)
        if avc.avcodec_open2(VP(self._ctx), VP(codec), None) != 0:
            raise ScrcpyProtocolError("avcodec_open2 gagal")
        self._pkt = avc.av_packet_alloc()
        self._frame = avu.av_frame_alloc()
        if not self._pkt or not self._frame:
            raise ScrcpyProtocolError("alokasi packet/frame gagal")
        self._verified = False
        self._closed = False

    @staticmethod
    def _i32(ptr: int, off: int) -> int:
        return ctypes.cast(ptr + off, ctypes.POINTER(ctypes.c_int32))[0]

    @staticmethod
    def _set_i32(ptr: int, off: int, v: int) -> None:
        ctypes.cast(ptr + off, ctypes.POINTER(ctypes.c_int32))[0] = v

    @staticmethod
    def _set_i64(ptr: int, off: int, v: int) -> None:
        ctypes.cast(ptr + off, ctypes.POINTER(ctypes.c_int64))[0] = v

    @staticmethod
    def _ptr(ptr: int, off: int) -> int:
        return ctypes.cast(ptr + off, ctypes.POINTER(ctypes.c_void_p))[0]

    def decode(self, payload: bytes, *, pts_us: int | None,
               keyframe: bool) -> list[Frame]:
        """Kirim satu paket Annex B; kembalikan frame Y yang keluar."""
        if self._closed:
            raise ScrcpyProtocolError("decoder sudah ditutup")
        avc, avu = self._avc, self._avu
        VP = ctypes.c_void_p
        if avc.av_new_packet(VP(self._pkt), len(payload)) != 0:
            raise ScrcpyProtocolError("av_new_packet gagal")
        data_ptr = self._ptr(self._pkt, 24)
        size = self._i32(self._pkt, 32)
        if size != len(payload) or not data_ptr:
            avc.av_packet_unref(VP(self._pkt))
            raise ScrcpyProtocolError("layout AVPacket tidak sesuai verifikasi")
        ctypes.memmove(data_ptr, payload, len(payload))
        pts = -1 if pts_us is None else int(pts_us)
        self._set_i64(self._pkt, 8, pts)    # pts
        self._set_i64(self._pkt, 16, pts)   # dts (stream low-delay, tanpa B-frame reorder)
        self._set_i32(self._pkt, 40,
                      self.AV_PKT_FLAG_KEY if keyframe else 0)
        rc = avc.avcodec_send_packet(VP(self._ctx), VP(self._pkt))
        avc.av_packet_unref(VP(self._pkt))
        if rc != 0:
            raise ScrcpyProtocolError(f"avcodec_send_packet rc={rc}")
        frames: list[Frame] = []
        while True:
            rc = avc.avcodec_receive_frame(VP(self._ctx), VP(self._frame))
            if rc != 0:  # EAGAIN/EOF: belum ada frame, itu normal
                break
            width = self._i32(self._frame, 104)
            height = self._i32(self._frame, 108)
            fmt = self._i32(self._frame, 116)
            linesize = self._i32(self._frame, 64)
            plane = self._ptr(self._frame, 0)
            if not (0 < width <= MAX_DIMENSION and 0 < height <= MAX_DIMENSION
                    and fmt in (self.AV_PIX_FMT_YUV420P,
                                self.AV_PIX_FMT_YUVJ420P)
                    and linesize >= width and plane):
                avu.av_frame_unref(VP(self._frame))
                raise ScrcpyProtocolError(
                    f"layout AVFrame tidak sesuai verifikasi: "
                    f"{width}x{height} fmt={fmt} linesize={linesize}")
            self._verified = True
            if linesize == width:
                gray = ctypes.string_at(plane, width * height)
            else:
                gray = b"".join(
                    ctypes.string_at(plane + y * linesize, width)
                    for y in range(height))
            frames.append(Frame(width, height, gray))
            avu.av_frame_unref(VP(self._frame))
        return frames

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        VP = ctypes.c_void_p
        if self._pkt:
            self._avc.av_packet_free(ctypes.byref(VP(self._pkt)))
        if self._frame:
            self._avu.av_frame_free(ctypes.byref(VP(self._frame)))
        if self._ctx:
            self._avc.avcodec_free_context(ctypes.byref(VP(self._ctx)))


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


@dataclass
class PipelineStats:
    packets: int = 0
    config_packets: int = 0
    keyframes: int = 0
    frames: int = 0
    bytes_in: int = 0
    sessions: int = 0
    restarts: int = 0  # modul ini tidak pernah restart sendiri
    first_frame_at: float | None = None
    last_frame_at: float | None = None
    frame_arrivals: list = field(default_factory=list)
    pipe_lags_s: list = field(default_factory=list)

    def summary(self, now: float) -> dict:
        gaps = [b - a for a, b in zip(self.frame_arrivals,
                                      self.frame_arrivals[1:])]
        span = (self.frame_arrivals[-1] - self.frame_arrivals[0]
                if len(self.frame_arrivals) > 1 else 0.0)
        return {
            "packets": self.packets,
            "config_packets": self.config_packets,
            "keyframes": self.keyframes,
            "frames": self.frames,
            "bytes_in": self.bytes_in,
            "sessions": self.sessions,
            "restarts": self.restarts,
            "fps": (len(self.frame_arrivals) - 1) / span if span > 0 else 0.0,
            "gap_p50_ms": (_pct(gaps, 0.5) or 0) * 1000 if gaps else None,
            "gap_p95_ms": (_pct(gaps, 0.95) or 0) * 1000 if gaps else None,
            "gap_max_ms": max(gaps) * 1000 if gaps else None,
            "pipe_lag_p50_ms": ((_pct(self.pipe_lags_s, 0.5) or 0) * 1000
                                if self.pipe_lags_s else None),
            "pipe_lag_p95_ms": ((_pct(self.pipe_lags_s, 0.95) or 0) * 1000
                                if self.pipe_lags_s else None),
            "frame_age_ms": ((now - self.last_frame_at) * 1000
                             if self.last_frame_at is not None else None),
            "first_frame_s": self.first_frame_at,
        }


class ScrcpyLatestFramePipeline:
    """Parser + decoder + LatestFrameBuffer, tanpa input apa pun.

    captured_at frame = waktu monotonic paketnya diterima (bukan waktu
    decode selesai, bukan waktu sekarang saat dibaca), supaya umur
    frame yang dilihat kernel jujur. Lag pipa terukur = decode selesai
    dikurangi waktu terima paket yang menghasilkan frame itu.
    """

    def __init__(self, buffer: LatestFrameBuffer | None = None, *,
                 clock=time.monotonic, parser: ScrcpyStreamParser | None = None,
                 decoder=None):
        self.buffer = buffer if buffer is not None else LatestFrameBuffer()
        self.clock = clock
        self.parser = parser if parser is not None else ScrcpyStreamParser()
        self.decoder = decoder if decoder is not None else LibAvH264Decoder()
        self.stats = PipelineStats()
        self._pending_config: bytes | None = None
        self._recv_times: deque[float] = deque()
        self._started_at: float | None = None
        self._session_size: tuple[int, int] | None = None
        self.codec: str | None = None

    def feed(self, chunk: bytes, *, received_at: float | None = None) -> int:
        """Feed chunk socket; kembalikan jumlah frame baru yang terbit."""
        now = self.clock() if received_at is None else received_at
        if self._started_at is None:
            self._started_at = now
        self.stats.bytes_in += len(chunk)
        published = 0
        for event in self.parser.feed(chunk):
            if isinstance(event, CodecMeta):
                if event.codec != "h264":
                    raise ScrcpyProtocolError(
                        f"codec {event.codec} belum didukung decoder ini")
                self.codec = event.codec
            elif isinstance(event, SessionPacket):
                self.stats.sessions += 1
                size = (event.width, event.height)
                if self._session_size is not None and size != self._session_size:
                    # Encoder restart/resize: decoder lama tidak boleh
                    # mencampur referensi ukuran lama.
                    self.decoder.close()
                    self.decoder = LibAvH264Decoder()
                    self._pending_config = None
                    self._recv_times.clear()
                self._session_size = size
            elif isinstance(event, MediaPacket):
                self.stats.packets += 1
                if event.config:
                    self.stats.config_packets += 1
                    # Seperti packet_merger client scrcpy: config
                    # ditempel ke paket media berikutnya.
                    self._pending_config = event.payload
                    continue
                if event.keyframe:
                    self.stats.keyframes += 1
                payload = event.payload
                if self._pending_config is not None:
                    payload = self._pending_config + payload
                    self._pending_config = None
                self._recv_times.append(now)
                frames = self.decoder.decode(
                    payload, pts_us=event.pts_us, keyframe=event.keyframe)
                done = self.clock()
                for frame in frames:
                    recv = (self._recv_times.popleft()
                            if self._recv_times else now)
                    self.buffer.put(frame, recv)
                    self.stats.frames += 1
                    self.stats.frame_arrivals.append(done)
                    self.stats.pipe_lags_s.append(max(0.0, done - recv))
                    if self.stats.first_frame_at is None:
                        self.stats.first_frame_at = done - self._started_at
                    self.stats.last_frame_at = recv
                    published += 1
        return published

    def is_blind(self, now: float | None = None, *,
                 blind_after_s: float = 2.0) -> bool:
        """Buta = belum ada frame, atau frame terakhir terlalu tua."""
        t = self.clock() if now is None else now
        if self.stats.last_frame_at is None:
            started = self._started_at
            return started is None or (t - started) > blind_after_s
        return (t - self.stats.last_frame_at) > blind_after_s

    def summary(self, now: float | None = None) -> dict:
        t = self.clock() if now is None else now
        out = self.stats.summary(t)
        out["codec"] = self.codec
        out["session_size"] = (list(self._session_size)
                               if self._session_size else None)
        out["dropped_frames"] = self.buffer.dropped
        out["blind"] = self.is_blind(t)
        return out

    def close(self) -> None:
        self.decoder.close()
