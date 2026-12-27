#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Video & Audio Recording Engine for Sadeem OS.
Orchestrates ScreenCast Portal + PipeWire + GStreamer with hardware acceleration,
flexible audio mixing (system + mic), window stabilization, and clean MP4 finalizing.
"""

import datetime
import fcntl
import os
import re
import sys
import time

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GLib", "2.0")
from gi.repository import GLib, Gst

try:
    import i18n as _capture_i18n
except Exception:
    _capture_i18n = None

# Initialize GStreamer
if not Gst.is_initialized():
    Gst.init(None)

from capture import media_probe
from capture.portal_screencast import ScreenCastPortalSession


_SAFE_GST_DEVICE_RE = re.compile(r"^[A-Za-z0-9_.:@+\-/]+$")


def sanitize_gst_device_name(name: str) -> str:
    """Validate PulseAudio/PipeWire device identifier to prevent Gst.parse_launch injection."""
    if not name:
        return ""
    cleaned = str(name).strip()
    if not cleaned:
        return ""
    if not _SAFE_GST_DEVICE_RE.fullmatch(cleaned):
        raise ValueError(f"Unsafe audio device name rejected: {name!r}")
    return cleaned


def sanitize_gst_path(path: str) -> str:
    """Validate and escape a filesystem path for safe Gst.parse_launch usage."""
    raw = str(path or "")
    if any(ch in raw for ch in ("\x00", "\n", "\r")):
        raise ValueError("File path contains illegal control characters")
    return raw.replace("\\", "\\\\").replace('"', '\\"')


def compute_even_crop_margins(
    crop_x: int,
    crop_y: int,
    crop_w: int,
    crop_h: int,
    frame_w: int,
    frame_h: int,
    logical_w: int = 0,
    logical_h: int = 0,
):
    """
    Clamp selection rectangle to physical frame dimensions, optionally scaling from logical
    monitor coordinates when HiDPI / fractional scaling is active, and align x, y, width,
    height to strict even integers (& ~1). Returns (left, top, right, bottom, even_w, even_h).
    """
    sx_factor = 1.0
    sy_factor = 1.0
    if logical_w > 0 and logical_h > 0 and frame_w > 0 and frame_h > 0:
        if frame_w != logical_w or frame_h != logical_h:
            sx_factor = float(frame_w) / float(logical_w)
            sy_factor = float(frame_h) / float(logical_h)

    px_x = int(round(crop_x * sx_factor))
    px_y = int(round(crop_y * sy_factor))
    px_w = int(round(crop_w * sx_factor))
    px_h = int(round(crop_h * sy_factor))

    if px_x < 0:
        px_w = max(2, px_w + px_x)
        px_x = 0
    if px_y < 0:
        px_h = max(2, px_h + px_y)
        px_y = 0

    fw = max(2, int(frame_w) & ~1)
    fh = max(2, int(frame_h) & ~1)
    left = min(max(0, px_x & ~1), max(0, fw - 2))
    top = min(max(0, px_y & ~1), max(0, fh - 2))
    max_w = max(2, (fw - left) & ~1)
    max_h = max(2, (fh - top) & ~1)
    even_w = max(2, min(px_w & ~1, max_w))
    even_h = max(2, min(px_h & ~1, max_h))
    right = max(0, int(frame_w) - left - even_w)
    bottom = max(0, int(frame_h) - top - even_h)
    return left, top, right, bottom, even_w, even_h


_VIDEO_SPEC_CACHE = {}


def clear_video_spec_cache():
    """Clear cached video encoder specification results."""
    _VIDEO_SPEC_CACHE.clear()


def _is_mocked(obj) -> bool:
    return getattr(type(obj), "__module__", "").startswith("unittest.mock")


def _build_va_encoder_props(element_name: str, key_int: int) -> str:
    """Inspect a VA-API encoder element cleanly so unsupported conditional props never break parse_launch."""
    props = []
    factory = Gst.ElementFactory.find(element_name)
    el = None
    try:
        if factory:
            el = factory.create(None)
        if el is not None:
            p_bf = el.find_property("b-frames")
            if p_bf is not None:
                lo = getattr(p_bf, "minimum", 0)
                hi = getattr(p_bf, "maximum", 0)
                props.append(f"b-frames={max(lo, min(0, hi))}")

            p_tu = el.find_property("target-usage")
            if p_tu is not None:
                lo = getattr(p_tu, "minimum", 1)
                hi = getattr(p_tu, "maximum", 7)
                props.append(f"target-usage={max(lo, min(7, hi))}")

            p_rc = el.find_property("rate-control")
            nicks = []
            if p_rc is not None and hasattr(p_rc, "enum_class") and hasattr(p_rc.enum_class, "__enum_values__"):
                nicks = [v.value_nick for v in p_rc.enum_class.__enum_values__.values()]
            if "cqp" in nicks:
                props.append("rate-control=cqp")
                p_qpi = el.find_property("qpi")
                if p_qpi is not None:
                    lo = getattr(p_qpi, "minimum", 0)
                    hi = getattr(p_qpi, "maximum", 51)
                    props.append(f"qpi={max(lo, min(24, hi))}")
            elif "icq" in nicks:
                props.append("rate-control=icq")

            p_ki = el.find_property("key-int-max")
            if p_ki is not None:
                lo = getattr(p_ki, "minimum", 0)
                hi = getattr(p_ki, "maximum", key_int)
                props.append(f"key-int-max={max(lo, min(key_int, hi))}")
        else:
            props.append(f"key-int-max={key_int}")
    except Exception:
        props = [f"key-int-max={key_int}"]
    finally:
        if el is not None:
            try:
                el.set_state(Gst.State.NULL)
            except Exception:
                pass
    return " ".join(props)


def build_video_encoder_spec(codec: str, fps: int, force_software: bool = False) -> dict:
    """
    Build encoder command spec respecting the actual probed encoder (vah264enc/vaapi/nvenc/x264/x265)
    and whether VA-API vapostproc zero-copy GPU conversion is supported.
    """
    codec_norm = str(codec).lower()
    fps_val = int(fps) if int(fps) in (30, 60) else 60
    sw_only = bool(force_software)

    use_cache = not any(
        _is_mocked(fn)
        for fn in (
            media_probe.probe_h265_encoder,
            media_probe.probe_h264_encoder,
            media_probe.probe_software_h265_encoder,
            media_probe.probe_software_h264_encoder,
            media_probe.is_gst_element_available,
            Gst.ElementFactory.find,
        )
    )
    cache_key = (codec_norm, fps_val, sw_only)
    if use_cache and cache_key in _VIDEO_SPEC_CACHE:
        return dict(_VIDEO_SPEC_CACHE[cache_key])

    key_int = fps_val * 2
    if sw_only:
        enc_info = (
            media_probe.probe_software_h265_encoder()
            if codec_norm == "h265"
            else media_probe.probe_software_h264_encoder()
        )
    else:
        enc_info = (
            media_probe.probe_h265_encoder()
            if codec_norm == "h265"
            else media_probe.probe_h264_encoder()
        )
    name = str(enc_info.get("name", "x264enc"))
    parser = str(enc_info.get("parser", "h264parse"))
    is_hw = False if sw_only else bool(enc_info.get("is_hardware", False))
    base_pipe = str(enc_info.get("pipeline_str", name))
    has_vapostproc = False if sw_only else (Gst.ElementFactory.find("vapostproc") is not None)

    if not sw_only and name in ("vah264enc", "vah265enc"):
        va_props = _build_va_encoder_props(name, key_int)
        enc_pipe = f"{base_pipe} {va_props}".strip()
        uses_va_postproc = has_vapostproc
        yuv_format = "NV12"
    elif not sw_only and (name in ("vaapih264enc", "vaapih265enc") or name.startswith("nv") or is_hw):
        enc_pipe = base_pipe
        uses_va_postproc = False
        yuv_format = "NV12"
    elif name == "x265enc":
        if "speed-preset=" in base_pipe:
            enc_pipe = base_pipe.replace("speed-preset=veryfast", "speed-preset=ultrafast")
        else:
            enc_pipe = f"{name} speed-preset=ultrafast tune=zerolatency"
        uses_va_postproc = False
        yuv_format = "I420"
    elif name == "x264enc":
        enc_pipe = base_pipe if "speed-preset=" in base_pipe else f"{name} speed-preset=veryfast tune=zerolatency"
        uses_va_postproc = False
        yuv_format = "I420"
    else:
        enc_pipe = base_pipe
        uses_va_postproc = False
        yuv_format = "I420"

    spec = {
        "codec": codec_norm,
        "name": name,
        "pipeline_str": enc_pipe,
        "full_str": f"{enc_pipe} ! {parser}",
        "parser": parser,
        "is_hardware": is_hw,
        "uses_va_postproc": uses_va_postproc,
        "yuv_format": yuv_format,
    }
    if use_cache:
        _VIDEO_SPEC_CACHE[cache_key] = dict(spec)
    return dict(spec)


def get_encoder_yuv_format(enc_info: dict) -> str:
    """Return optimal planar/semi-planar YUV format accepted by the selected encoder."""
    if not enc_info:
        return "I420"
    name = str(enc_info.get("name", ""))
    if enc_info.get("is_hardware") or name.startswith(("va", "nv")):
        return "NV12"
    return "I420"


def attach_even_crop_caps_probe(
    pipeline,
    crop_name: str,
    crop_x: int,
    crop_y: int,
    crop_w: int,
    crop_h: int,
    logical_w: int = 0,
    logical_h: int = 0,
):
    """
    Attach a downstream CAPS event probe on videocrop's sink pad so left/top/right/bottom
    are always aligned to strict even integers matching the actual stream frame size and HiDPI scale.
    """
    if not pipeline:
        return False
    crop_elem = pipeline.get_by_name(crop_name)
    if not crop_elem:
        return False
    sink_pad = crop_elem.get_static_pad("sink")
    if not sink_pad:
        return False

    def _on_caps_probe(_pad, info):
        ev = info.get_event()
        if ev and ev.type == Gst.EventType.CAPS:
            caps = ev.parse_caps()
            if caps and caps.get_size() > 0:
                s = caps.get_structure(0)
                ok_w, in_w = s.get_int("width")
                ok_h, in_h = s.get_int("height")
                if ok_w and ok_h and in_w >= 2 and in_h >= 2:
                    left, top, right, bottom, _ew, _eh = compute_even_crop_margins(
                        crop_x, crop_y, crop_w, crop_h, in_w, in_h,
                        logical_w=logical_w, logical_h=logical_h,
                    )
                    crop_elem.set_property("left", left)
                    crop_elem.set_property("top", top)
                    crop_elem.set_property("right", right)
                    crop_elem.set_property("bottom", bottom)
        return Gst.PadProbeReturn.OK

    sink_pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, _on_caps_probe)
    return True


def generate_recording_path() -> str:
    """Generates destination file path in <XDG_VIDEOS_DIR>/Recordings (canonical across all locales)."""
    try:
        GLib.reload_user_special_dirs_cache()
    except Exception:
        pass
    videos_dir = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_VIDEOS)
    if not videos_dir:
        videos_dir = os.path.expanduser("~/Videos")
    prefix = (_capture_i18n.t("filename_video_prefix") if _capture_i18n else None) or "Sadeem_Recording"
    recordings_dir = os.path.join(videos_dir, "Recordings")
    os.makedirs(recordings_dir, exist_ok=True)

    now_str = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    candidate = os.path.join(recordings_dir, f"{prefix}_{now_str}.mp4")
    idx = 1
    while os.path.exists(candidate):
        candidate = os.path.join(recordings_dir, f"{prefix}_{now_str}_{idx}.mp4")
        idx += 1
    return candidate


class VideoRecorder:
    def __init__(
        self,
        mode="screen",
        crop_box=None,
        screen_size=None,
        scale_factor=1.0,
        resolution="native",
        framerate=30,
        codec="h264",
        audio_mode="none",
        microphone_id="@DEFAULT_SOURCE@",
        cursor_enabled=True,
        halo_enabled=False,
        output_path=None,
        capture_client=None,
        on_stream_ended=None,
    ):
        self.mode = mode  # "screen", "selection", "window"
        self.crop_box = crop_box  # (x, y, w, h)
        self.screen_size = screen_size or (1920, 1080)
        self.scale_factor = scale_factor or 1.0
        self.resolution = resolution  # "native", "1080p", "720p"
        self.framerate = framerate if framerate in (30, 60) else 30
        self.codec = codec  # "h264" or "h265"
        self.audio_mode = audio_mode  # "none", "system", "mic", "both"
        self.microphone_id = microphone_id or "@DEFAULT_SOURCE@"
        self.cursor_enabled = cursor_enabled
        self.halo_enabled = halo_enabled
        self.output_path = output_path or generate_recording_path()
        self.client = capture_client
        self.on_stream_ended = on_stream_ended

        self.portal = None
        self.pipeline = None
        self._bus = None
        self._bus_watch_id = None
        self.is_recording = False
        self._stopping = False
        self._stream_ended = False
        self.start_time = 0.0
        self._current_level = 1
        self._got_video_frame = False
        self._fallback_triggered = False
        self._level3_triggered = False
        self._switching_level = False
        self._node_id = None
        self._pw_fd = -1

    def start(self):
        """
        Starts the video and audio recording pipeline.
        Returns: "success", "canceled", or "error".
        """
        if self.is_recording:
            return "success"
        self._stopping = False
        self._stream_ended = False

        # 1. Suppress GNOME built-in yellow indicator BEFORE portal session request
        if self.client:
            self.client.set_gnome_indicator_suppressed(True)

        # 2. Request ScreenCast session from Portal
        self.portal = ScreenCastPortalSession()
        cursor_mode = 2 if self.cursor_enabled else 1
        status, node_id, pw_fd = self.portal.request_screencast(
            mode=self.mode,
            cursor_mode=cursor_mode,
        )

        if status == "canceled":
            print("[VideoRecorder] Portal request was canceled by user.", file=sys.stderr)
            if self.client:
                self.client.set_gnome_indicator_suppressed(False)
            self.portal.close()
            self.portal = None
            return "canceled"

        if status != "success" or node_id is None or pw_fd < 0:
            print("[VideoRecorder] Portal request failed.", file=sys.stderr)
            if self.client:
                self.client.set_gnome_indicator_suppressed(False)
            self.portal.close()
            self.portal = None
            return "error"

        # 3. Build & start GStreamer Pipeline (Level 1 zero-copy, Level 2 raw HW, Level 3 software fallback)
        self._node_id = node_id
        self._pw_fd = pw_fd
        self._fallback_triggered = False
        self._level3_triggered = False
        initial_level = 2 if (self.mode == "selection" and self.crop_box) else 1

        started = self._setup_and_start_pipeline(initial_level)
        if not started and initial_level == 1:
            self._fallback_triggered = True
            started = self._setup_and_start_pipeline(2)
        if not started:
            self._level3_triggered = True
            started = self._setup_and_start_pipeline(3)
        if not started:
            if self.client:
                self.client.set_gnome_indicator_suppressed(False)
            self._cleanup_on_failure()
            return "error"

        # 4. Activate Halo if requested
        if self.halo_enabled and self.cursor_enabled and self.mode != "window":
            if self.client:
                self.client.set_halo_active(True)

        self.is_recording = True
        self.start_time = time.time()

        # 6. Show Sadeem Red Recording Indicator in panel ONLY after PLAYING succeeds
        if self.client:
            self.client.set_recording_state(True)

        return "success"

    def _detach_bus_watch(self):
        if self._bus and self._bus_watch_id:
            try:
                self._bus.disconnect(self._bus_watch_id)
            except Exception:
                pass
            try:
                self._bus.remove_signal_watch()
            except Exception:
                pass
        self._bus_watch_id = None
        self._bus = None

    def _teardown_pipeline(self):
        self._detach_bus_watch()
        if self.pipeline:
            try:
                self.pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            self.pipeline = None

    def _setup_and_start_pipeline(self, level: int) -> bool:
        self._teardown_pipeline()
        self._current_level = level
        self._got_video_frame = False
        self._switching_level = False
        dup_fd = -1
        if self._pw_fd >= 0:
            try:
                dup_fd = os.dup(self._pw_fd)
                fcntl.fcntl(dup_fd, fcntl.F_SETFD, fcntl.FD_CLOEXEC)
            except OSError as exc:
                print(f"[VideoRecorder] Failed to duplicate PipeWire fd (Level {level}): {exc}", file=sys.stderr)
                if dup_fd >= 0:
                    try:
                        os.close(dup_fd)
                    except OSError:
                        pass
                return False
        try:
            safe_mic = sanitize_gst_device_name(self.microphone_id)
            pipeline_str = self._build_pipeline_string(
                self._node_id, dup_fd, level=level, set_props_externally=True
            )
            self.pipeline = Gst.parse_launch(pipeline_str)
            fs = self.pipeline.get_by_name("filesink")
            if fs and self.output_path:
                fs.set_property("location", self.output_path)
            ms = self.pipeline.get_by_name("micsrc")
            if ms and safe_mic:
                ms.set_property("device", safe_mic)

            if self.mode == "selection" and self.crop_box:
                if self.screen_size and len(self.screen_size) == 2 and self.screen_size[0] > 0 and self.screen_size[1] > 0:
                    attach_even_crop_caps_probe(
                        self.pipeline,
                        "crop",
                        int(self.crop_box[0]),
                        int(self.crop_box[1]),
                        int(self.crop_box[2]),
                        int(self.crop_box[3]),
                        logical_w=int(self.screen_size[0]),
                        logical_h=int(self.screen_size[1]),
                    )
                else:
                    attach_even_crop_caps_probe(
                        self.pipeline,
                        "crop",
                        int(self.crop_box[0] * self.scale_factor),
                        int(self.crop_box[1] * self.scale_factor),
                        int(self.crop_box[2] * self.scale_factor),
                        int(self.crop_box[3] * self.scale_factor),
                    )
            vqueue = self.pipeline.get_by_name("vqueue")
            if vqueue:
                sink_pad = vqueue.get_static_pad("sink")
                if sink_pad:
                    def _on_first_video_frame(_pad, _info):
                        self._got_video_frame = True
                        return Gst.PadProbeReturn.REMOVE
                    sink_pad.add_probe(Gst.PadProbeType.BUFFER, _on_first_video_frame)
        except Exception as exc:
            print(f"[VideoRecorder] Failed to configure GStreamer pipeline (Level {level}): {exc}", file=sys.stderr)
            if self.pipeline is None and dup_fd >= 0:
                try:
                    os.close(dup_fd)
                except OSError:
                    pass
            self._teardown_pipeline()
            return False

        self._bus = self.pipeline.get_bus()
        self._bus.add_signal_watch()
        self._bus_watch_id = self._bus.connect("message", self._on_bus_message)

        ret = self.pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            print(f"[VideoRecorder] GStreamer failed to transition to PLAYING (Level {level}).", file=sys.stderr)
            self._teardown_pipeline()
            return False
        return True

    def _switch_to_level2_idle(self):
        if not self._stopping and self.is_recording:
            if not self._setup_and_start_pipeline(2):
                if not self._level3_triggered:
                    self._level3_triggered = True
                    if self._setup_and_start_pipeline(3):
                        return GLib.SOURCE_REMOVE
                self._cleanup_on_failure()
                if callable(self.on_stream_ended):
                    self.on_stream_ended("Level 2/3 fallback failed")
        return GLib.SOURCE_REMOVE

    def _switch_to_level3_idle(self):
        if not self._stopping and self.is_recording:
            if not self._setup_and_start_pipeline(3):
                self._cleanup_on_failure()
                if callable(self.on_stream_ended):
                    self.on_stream_ended("Level 3 software fallback failed")
        return GLib.SOURCE_REMOVE

    def _build_pipeline_string(self, node_id: int, pw_fd: int, level: int = 1, set_props_externally: bool = False) -> str:
        """Constructs robust, validated GStreamer pipeline string."""
        # Video Source
        if pw_fd >= 0:
            v_src = f'pipewiresrc fd={pw_fd} path="{node_id}" do-timestamp=true keepalive-time=1000'
        else:
            v_src = f'pipewiresrc path="{node_id}" do-timestamp=true'

        # Crop element for selection mode (strict even alignment + packed BGRx before videocrop)
        crop_elem = ""
        even_sel_w, even_sel_h = 0, 0
        if self.mode == "selection" and self.crop_box:
            sel_x, sel_y, sel_w, sel_h = self.crop_box
            sw, sh = self.screen_size

            # Scale to physical coordinates if needed
            sel_x = int(sel_x * self.scale_factor)
            sel_y = int(sel_y * self.scale_factor)
            sel_w = int(sel_w * self.scale_factor)
            sel_h = int(sel_h * self.scale_factor)
            sw = int(sw * self.scale_factor)
            sh = int(sh * self.scale_factor)

            crop_left, crop_top, crop_right, crop_bottom, even_sel_w, even_sel_h = compute_even_crop_margins(
                sel_x, sel_y, sel_w, sel_h, sw, sh
            )
            crop_elem = (
                f"videoconvert n-threads=0 ! video/x-raw,format=BGRx,pixel-aspect-ratio=1/1 ! "
                f"videocrop name=crop top={crop_top} left={crop_left} right={crop_right} bottom={crop_bottom} !"
            )

        # Video encoder spec
        v_enc = (
            build_video_encoder_spec(self.codec, self.framerate, force_software=True)
            if level >= 3
            else build_video_encoder_spec(self.codec, self.framerate)
        )
        is_native_screen = (self.mode == "screen" and self.resolution == "native")
        use_va_postproc = bool(v_enc.get("uses_va_postproc"))
        use_va_dmabuf = (level == 1) and is_native_screen and use_va_postproc and not crop_elem

        scale_size_props = ""
        if self.resolution == "1080p":
            scale_size_props = ",width=1920,height=1080"
        elif self.resolution == "720p":
            scale_size_props = ",width=1280,height=720"
        elif self.mode == "window" and self.crop_box:
            init_w = max(2, int(self.crop_box[2]) & ~1)
            init_h = max(2, int(self.crop_box[3]) & ~1)
            scale_size_props = f",width={init_w},height={init_h}"

        needs_scale = (self.mode == "window" or self.resolution != "native")
        if use_va_dmabuf:
            conv_scale_caps = "video/x-raw(memory:DMABuf),pixel-aspect-ratio=1/1 ! vapostproc ! video/x-raw(memory:VAMemory),format=NV12,colorimetry=bt709"
        elif use_va_postproc:
            pre_src = "" if crop_elem else "videoconvert n-threads=0 ! video/x-raw,format=BGRx,pixel-aspect-ratio=1/1 ! "
            scale_step = f"videoscale n-threads=0 add-borders=true ! video/x-raw,format=BGRx{scale_size_props},pixel-aspect-ratio=1/1 ! " if needs_scale else ""
            conv_scale_caps = f"{pre_src}{scale_step}vapostproc ! video/x-raw(memory:VAMemory),format=NV12,colorimetry=bt709"
        else:
            yuv_fmt = v_enc["yuv_format"]
            color_prop = ",colorimetry=bt709" if yuv_fmt == "I420" else ""
            pre_src = "" if crop_elem else "video/x-raw,pixel-aspect-ratio=1/1 ! "
            scale_step = "" if is_native_screen else "videoscale n-threads=0 add-borders=true ! "
            conv_scale_caps = f"{pre_src}videoconvert n-threads=0 ! {scale_step}video/x-raw,format={yuv_fmt}{color_prop}{scale_size_props},pixel-aspect-ratio=1/1"

        # Drop excess frames cleanly without duplicating on static screen
        rate_elem = f"videorate drop-only=true max-rate={self.framerate} !"
        leaky_queue = "queue name=vqueue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 !"

        v_pipeline = (
            f"{v_src} ! {crop_elem} {conv_scale_caps} ! {rate_elem} "
            f"{leaky_queue} {v_enc['full_str']} ! queue max-size-buffers=0 max-size-time=1000000000 max-size-bytes=0 ! mux."
        )

        # Audio Pipeline
        a_enc = media_probe.probe_audio_encoder()
        a_pipeline = ""
        a_caps = "audio/x-raw,rate=48000,channels=2"
        safe_mic = sanitize_gst_device_name(self.microphone_id)
        mic_prop = "" if set_props_externally else (f'device="{safe_mic}"' if safe_mic else "")

        if self.audio_mode == "system":
            a_pipeline = (
                f'pulsesrc device="@DEFAULT_SINK@.monitor" ! queue max-size-buffers=0 max-size-time=1000000000 max-size-bytes=0 ! '
                f"audioconvert ! audioresample ! {a_caps} ! {a_enc['pipeline_str']} ! {a_enc['parser']} ! queue ! mux."
            )
        elif self.audio_mode == "mic":
            a_pipeline = (
                f"pulsesrc name=micsrc {mic_prop} ! queue max-size-buffers=0 max-size-time=1000000000 max-size-bytes=0 ! "
                f"audioconvert ! audioresample ! {a_caps} ! {a_enc['pipeline_str']} ! {a_enc['parser']} ! queue ! mux."
            )
        elif self.audio_mode == "both":
            a_pipeline = (
                f"audiomixer name=mix force-live=true ignore-inactive-pads=true ! audioconvert ! audioresample ! {a_caps} ! {a_enc['pipeline_str']} ! {a_enc['parser']} ! queue ! mux. "
                f'pulsesrc device="@DEFAULT_SINK@.monitor" ! queue max-size-buffers=0 max-size-time=1000000000 max-size-bytes=0 ! audioconvert ! audioresample ! {a_caps} ! mix. '
                f"pulsesrc name=micsrc {mic_prop} ! queue max-size-buffers=0 max-size-time=1000000000 max-size-bytes=0 ! audioconvert ! audioresample ! {a_caps} ! mix."
            )

        if set_props_externally:
            mux_str = f"{media_probe.get_muxer_element()} name=mux ! filesink name=filesink"
        else:
            safe_out = sanitize_gst_path(self.output_path)
            mux_str = f'{media_probe.get_muxer_element()} name=mux ! filesink name=filesink location="{safe_out}"'

        return f"{mux_str} {v_pipeline} {a_pipeline}"

    def _on_bus_message(self, bus, message):
        if not self.is_recording or self._stopping:
            return
        if bus is not None and self._bus is not None and bus != self._bus:
            return
        mtype = message.type
        if mtype == Gst.MessageType.EOS:
            print("[VideoRecorder] Stream EOS received from bus.", file=sys.stderr)
            self._stream_ended = True
            self.is_recording = False
            self._detach_bus_watch()
            GLib.idle_add(self._handle_stream_ended_idle, None)
        elif mtype == Gst.MessageType.ERROR:
            if self._switching_level and not self._got_video_frame:
                return
            err, debug = message.parse_error()
            err_lower = f"{err} {debug or ''}".lower()
            is_recoverable_l1 = (
                "not-negotiated" in err_lower
                or "negotiation" in err_lower
                or "not negotiated" in err_lower
                or "dmabuf" in err_lower
                or "vamemory" in err_lower
                or "vapostproc" in err_lower
                or "va" in err_lower
                or "allocation" in err_lower
                or "internal data stream error" in err_lower
                or "not-linked" in err_lower
                or "could not link" in err_lower
                or err.matches(Gst.CoreError.quark(), Gst.CoreError.NEGOTIATION)
                or err.matches(Gst.StreamError.quark(), Gst.StreamError.FORMAT)
                or err.matches(Gst.StreamError.quark(), Gst.StreamError.FAILED)
                or err.matches(Gst.ResourceError.quark(), Gst.ResourceError.OPEN_WRITE)
                or err.matches(Gst.ResourceError.quark(), Gst.ResourceError.FAILED)
            )
            if (
                self._current_level == 1
                and not self._got_video_frame
                and not self._fallback_triggered
                and is_recoverable_l1
            ):
                self._fallback_triggered = True
                self._switching_level = True
                self._detach_bus_watch()
                print(
                    f"[VideoRecorder] Level 1 DMABuf/pipeline error ({err}), falling back to Level 2...",
                    file=sys.stderr,
                )
                GLib.idle_add(self._switch_to_level2_idle)
                return
            if (
                self._current_level <= 2
                and not self._got_video_frame
                and not self._level3_triggered
                and is_recoverable_l1
            ):
                self._level3_triggered = True
                self._switching_level = True
                self._detach_bus_watch()
                print(
                    f"[VideoRecorder] Level {self._current_level} encoder/pipeline error ({err}), falling back to Level 3 software encoder...",
                    file=sys.stderr,
                )
                GLib.idle_add(self._switch_to_level3_idle)
                return
            err_str = f"{err} ({debug})"
            print(f"[VideoRecorder] Stream ERROR received from bus: {err_str}", file=sys.stderr)
            self._stream_ended = True
            self.is_recording = False
            self._detach_bus_watch()
            GLib.idle_add(self._handle_stream_ended_idle, err_str)

    def _handle_stream_ended_idle(self, err_str=None):
        if callable(self.on_stream_ended):
            try:
                self.on_stream_ended(err_str)
            except Exception:
                pass
        if not self._stopping:
            self._cleanup_on_failure()
        return GLib.SOURCE_REMOVE

    def stop(self):
        """
        Stops the recording cleanly by sending EOS, flushing headers,
        and shutting down GStreamer and Portal.
        Returns: (success: bool, output_path: str, file_size: int, duration_sec: float)
        """
        if self._stopping or not self.pipeline or (not self.is_recording and not self._stream_ended):
            return False, "", 0, 0.0

        self._stopping = True
        duration_sec = max(0.1, time.time() - self.start_time)

        try:
            # 1. Turn off red panel recording indicator and cursor halo immediately
            # GNOME yellow indicator remains suppressed!
            if self.client:
                try:
                    self.client.set_recording_state(False)
                    self.client.set_halo_active(False)
                except Exception:
                    pass

            # 2. Disconnect bus watch before sending EOS so internal bus watch doesn't double-fire
            self._detach_bus_watch()

            if not self._stream_ended:
                # 3. Send EOS event to flush MP4 moov atom & finalize file
                self.pipeline.send_event(Gst.Event.new_eos())

                # 4. Wait on bus for EOS (up to 4 seconds timeout)
                bus = self.pipeline.get_bus()
                msg = bus.timed_pop_filtered(
                    4 * Gst.SECOND,
                    Gst.MessageType.EOS | Gst.MessageType.ERROR,
                )

                if msg and msg.type == Gst.MessageType.ERROR:
                    err, debug = msg.parse_error()
                    print(f"[VideoRecorder] Error during stop EOS flush: {err} ({debug})", file=sys.stderr)

            # 5. Set state to NULL
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None

            # 6. Close portal session completely
            if self.portal:
                self.portal.close()
                self.portal = None

            # 7. AFTER portal is completely closed, release GNOME yellow indicator suppression
            if self.client:
                try:
                    self.client.set_gnome_indicator_suppressed(False)
                except Exception:
                    pass

            self.is_recording = False

            # 8. Verify file output
            file_size = os.path.getsize(self.output_path) if os.path.isfile(self.output_path) else 0
            success = file_size > 0
            return success, self.output_path, file_size, duration_sec

        finally:
            self._cleanup_on_failure()

    def _cleanup_on_failure(self):
        had_resources = (self.pipeline is not None or self.portal is not None or self.is_recording)
        self.is_recording = False
        if self._bus and self._bus_watch_id:
            try:
                self._bus.disconnect(self._bus_watch_id)
            except Exception:
                pass
            try:
                self._bus.remove_signal_watch()
            except Exception:
                pass
            self._bus_watch_id = None
            self._bus = None
        if self.pipeline:
            try:
                self.pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            self.pipeline = None
        if self.portal:
            try:
                self.portal.close()
            except Exception:
                pass
            self.portal = None
        if had_resources and self.client:
            try:
                self.client.set_recording_state(False)
                self.client.set_halo_active(False)
                self.client.set_gnome_indicator_suppressed(False)
            except Exception:
                pass
