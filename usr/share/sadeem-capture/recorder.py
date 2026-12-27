#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
High-Performance On-Demand Video Recorder for Sadeem OS.
Captures screen, window, or selection via PipeWire and Hardware DMA-BUF VA-API.
Transmuxes temporary MKV to MP4 with FFmpeg upon completion.
Zero GTK/GUI overhead; runs purely during recording.
"""

import argparse
import datetime
import fcntl
import os
import signal
import subprocess
import sys
import time

import gi
gi.require_version("GLib", "2.0")
gi.require_version("Gio", "2.0")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gio, Gst

from capture.portal_screencast import ScreenCastPortalSession
from capture.video_recorder import (
    attach_even_crop_caps_probe,
    build_video_encoder_spec,
    sanitize_gst_device_name,
    sanitize_gst_path,
)
from capture import media_probe
import i18n


def format_size(bytes_val: int) -> str:
    val = float(bytes_val)
    for unit in ["B", "KB", "MB", "GB"]:
        if val < 1024.0:
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} TB"


class VideoRecorderApp:
    def __init__(self, args):
        self.args = args
        self.portal = None
        self.pipeline = None
        self.loop = None
        self.is_running = False
        self.stop_requested = False
        self.tmp_mkv = ""
        self.final_mp4 = ""
        self.current_level = 1
        self.node_id = None
        self.fd = -1
        self._bus_watch_id = 0
        self._active_bus = None
        self._force_quit_id = 0
        self._signal_ids = []
        self._got_video_frame = False
        self._fallback_triggered = False
        self._level3_triggered = False
        self._switching_level = False

    def build_pipeline_str(self, node_id: int, fd: int, level: int = 1, set_props_externally: bool = False) -> str:
        codec = self.args.codec.lower()
        fps = int(self.args.fps) if int(self.args.fps) in (30, 60) else 60
        res = self.args.resolution.lower()

        v_enc = (
            build_video_encoder_spec(codec, fps, force_software=True)
            if level >= 3
            else build_video_encoder_spec(codec, fps)
        )
        enc_str = v_enc["full_str"]
        use_va_postproc = bool(v_enc.get("uses_va_postproc"))
        rate_elem = f"videorate drop-only=true max-rate={fps}"
        vqueue = "queue name=vqueue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0"

        size_props = ""
        if res == "1080p":
            size_props = ",width=1920,height=1080"
        elif res == "720p":
            size_props = ",width=1280,height=720"

        # Level 1: Zero-copy DMA-BUF (screen mode at native resolution with VA postproc)
        if level == 1 and self.args.mode == "screen" and res == "native" and use_va_postproc:
            va_caps = "video/x-raw(memory:VAMemory),format=NV12,colorimetry=bt709"
            video_pipeline = (
                f"pipewiresrc fd={fd} path=\"{node_id}\" do-timestamp=true keepalive-time=1000 ! "
                f"video/x-raw(memory:DMABuf),pixel-aspect-ratio=1/1 ! vapostproc ! {va_caps} ! {rate_elem} ! "
                f"{vqueue} ! {enc_str} ! queue ! mux."
            )
        elif level == 1 and self.args.mode == "screen" and res == "native":
            yuv_fmt = v_enc["yuv_format"]
            color_prop = ",colorimetry=bt709" if yuv_fmt == "I420" else ""
            video_pipeline = (
                f"pipewiresrc fd={fd} path=\"{node_id}\" do-timestamp=true keepalive-time=1000 ! "
                f"video/x-raw,pixel-aspect-ratio=1/1 ! videoconvert n-threads=0 ! "
                f"video/x-raw,format={yuv_fmt}{color_prop},pixel-aspect-ratio=1/1 ! {rate_elem} ! "
                f"{vqueue} ! {enc_str} ! queue ! mux."
            )
        else:
            # Level 2 / 3: Fixate pixel-aspect-ratio=1/1 on BGRx BEFORE videocrop and vapostproc
            # to prevent unfixated upstream PAR (e.g. 1/2147483647) overflowing gst_va_vpp_fixate_size.
            has_crop = False
            if self.args.mode == "selection" and self.args.crop:
                try:
                    parts = [int(p) for p in self.args.crop.split(",")]
                    has_crop = len(parts) == 4
                except Exception:
                    has_crop = False

            needs_scale = (self.args.mode == "window" or res != "native")
            if use_va_postproc:
                bgrx_caps = "video/x-raw,format=BGRx,pixel-aspect-ratio=1/1"
                prep = f"videoconvert n-threads=0 ! {bgrx_caps} ! videocrop name=crop ! " if has_crop else f"videoconvert n-threads=0 ! {bgrx_caps} ! "
                scale_part = f"videoscale n-threads=0 add-borders=true ! video/x-raw,format=BGRx{size_props},pixel-aspect-ratio=1/1 ! " if needs_scale else ""
                va_caps = "video/x-raw(memory:VAMemory),format=NV12,colorimetry=bt709"
                video_pipeline = (
                    f"pipewiresrc fd={fd} path=\"{node_id}\" do-timestamp=true keepalive-time=1000 ! "
                    f"{prep}{scale_part}vapostproc ! {va_caps} ! {rate_elem} ! "
                    f"{vqueue} ! {enc_str} ! queue ! mux."
                )
            else:
                yuv_fmt = v_enc["yuv_format"]
                color_prop = ",colorimetry=bt709" if yuv_fmt == "I420" else ""
                prep = "videoconvert n-threads=0 ! video/x-raw,format=BGRx,pixel-aspect-ratio=1/1 ! videocrop name=crop ! " if has_crop else "video/x-raw,pixel-aspect-ratio=1/1 ! "
                scale_part = "videoscale n-threads=0 add-borders=true ! " if needs_scale else ""
                raw_caps = f"video/x-raw,format={yuv_fmt}{color_prop}{size_props},pixel-aspect-ratio=1/1"
                video_pipeline = (
                    f"pipewiresrc fd={fd} path=\"{node_id}\" do-timestamp=true keepalive-time=1000 ! "
                    f"{prep}videoconvert n-threads=0 ! {scale_part}{raw_caps} ! {rate_elem} ! "
                    f"{vqueue} ! {enc_str} ! queue ! mux."
                )

        # Audio branch (consistent buffering + 48kHz stereo caps across all modes)
        audio_mode = self.args.audio.lower()
        audio_pipeline = ""
        a_caps = "audio/x-raw,rate=48000,channels=2"
        q_audio = "queue max-size-buffers=0 max-size-time=1000000000 max-size-bytes=0"
        a_enc = media_probe.probe_audio_encoder()
        a_enc_str = f"{a_enc['pipeline_str']} ! {a_enc['parser']}"
        safe_mic = sanitize_gst_device_name(self.args.mic)
        mic_dev = "" if set_props_externally else (f'device="{safe_mic}"' if safe_mic else "")
        if audio_mode == "system":
            audio_pipeline = (
                f'pulsesrc device="@DEFAULT_SINK@.monitor" ! {q_audio} ! audioconvert ! audioresample ! '
                f"{a_caps} ! {a_enc_str} ! queue ! mux."
            )
        elif audio_mode == "mic":
            audio_pipeline = (
                f"pulsesrc name=micsrc {mic_dev} ! {q_audio} ! audioconvert ! audioresample ! "
                f"{a_caps} ! {a_enc_str} ! queue ! mux."
            )
        elif audio_mode == "both":
            audio_pipeline = (
                f'pulsesrc device="@DEFAULT_SINK@.monitor" ! {q_audio} ! audioconvert ! audioresample ! {a_caps} ! queue ! mixer. '
                f"pulsesrc name=micsrc {mic_dev} ! {q_audio} ! audioconvert ! audioresample ! {a_caps} ! queue ! mixer. "
                f"audiomixer name=mixer force-live=true ignore-inactive-pads=true ! audioconvert ! audioresample ! {a_caps} ! {a_enc_str} ! queue ! mux."
            )

        if set_props_externally:
            sink_str = "matroskamux name=mux ! filesink name=filesink"
        else:
            safe_mkv = sanitize_gst_path(self.tmp_mkv)
            sink_str = f'matroskamux name=mux ! filesink name=filesink location="{safe_mkv}"'

        full_pipeline = f"{video_pipeline} {audio_pipeline} {sink_str}"
        return full_pipeline

    def run(self) -> int:
        Gst.init(None)

        # Setup destination directory (canonical <XDG_VIDEOS_DIR>/Recordings across all locales)
        try:
            GLib.reload_user_special_dirs_cache()
        except Exception:
            pass
        videos_dir = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_VIDEOS) or os.path.expanduser("~/Videos")
        recordings_dir = os.path.join(videos_dir, "Recordings")
        os.makedirs(recordings_dir, exist_ok=True)

        now_str = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        prefix = i18n.t("filename_video_prefix") or "Sadeem_Recording"
        self.final_mp4 = os.path.join(recordings_dir, f"{prefix}_{now_str}.mp4")
        idx = 1
        while os.path.exists(self.final_mp4):
            self.final_mp4 = os.path.join(recordings_dir, f"{prefix}_{now_str}_{idx}.mp4")
            idx += 1
        self.tmp_mkv = os.path.join(recordings_dir, f".sadeem_tmp_{now_str}_{os.getpid()}.mkv")

        # 1. Register GLib unix signal handlers BEFORE Portal dialog so SIGINT/SIGTERM closes portal cleanly
        self._signal_ids = [
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, self._handle_signal),
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, self._handle_signal),
        ]

        # 2. Establish Portal Screencast Session
        self.portal = ScreenCastPortalSession()
        cursor_mode = 2 if self.args.cursor else 1
        status, node_id, fd = self.portal.request_screencast(
            mode=self.args.mode,
            cursor_mode=cursor_mode,
            monitor=self.args.monitor,
        )

        if self.stop_requested or status == "canceled":
            # Portal dialog dismissed by user or canceled by signal: exit code 2
            self.portal.close()
            self.portal = None
            self._remove_signal_handlers()
            return 2
        if status != "success" or node_id is None or fd < 0:
            print("[Recorder] Failed to obtain screencast portal session", file=sys.stderr)
            self.portal.close()
            self.portal = None
            self._remove_signal_handlers()
            return 1

        self.node_id = node_id
        self.fd = fd
        self.loop = GLib.MainLoop()

        # 3. Setup GStreamer pipeline (Level 1 zero-copy -> Level 2 raw HW -> Level 3 software)
        initial_level = 2 if (self.args.mode == "selection" and self.args.crop) else 1
        started = self._setup_and_start_pipeline(initial_level)
        if not started and initial_level == 1:
            self._fallback_triggered = True
            started = self._setup_and_start_pipeline(2)
        if not started:
            self._level3_triggered = True
            started = self._setup_and_start_pipeline(3)
        if not started:
            self.portal.close()
            self.portal = None
            self._cleanup_empty_tmp_mkv()
            self._remove_signal_handlers()
            return 1

        self.is_running = True
        # Output status to listening captureUI
        print("STATUS:RECORDING", flush=True)

        try:
            self.loop.run()
        except KeyboardInterrupt:
            self._do_stop()

        self._remove_signal_handlers()

        # 5. Clean teardown and remuxing
        return self._finalize_recording()

    def _remove_signal_handlers(self):
        for sid in self._signal_ids:
            try:
                if GLib.MainContext.default().find_source_by_id(sid):
                    GLib.source_remove(sid)
            except Exception:
                pass
        self._signal_ids = []

    def _cleanup_empty_tmp_mkv(self):
        if self.tmp_mkv and os.path.isfile(self.tmp_mkv):
            try:
                if os.path.getsize(self.tmp_mkv) == 0:
                    os.unlink(self.tmp_mkv)
            except Exception:
                pass

    def _detach_bus_watch(self):
        if self._bus_watch_id:
            try:
                GLib.source_remove(self._bus_watch_id)
            except Exception:
                pass
            self._bus_watch_id = 0
        self._active_bus = None

    def _teardown_pipeline(self):
        if self._force_quit_id:
            try:
                GLib.source_remove(self._force_quit_id)
            except Exception:
                pass
            self._force_quit_id = 0
        self._detach_bus_watch()
        if self.pipeline:
            try:
                self.pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            self.pipeline = None

    def _attach_probes(self):
        if not self.pipeline:
            return
        if self.args.mode == "selection" and self.args.crop:
            try:
                parts = [int(p) for p in self.args.crop.split(",")]
                if len(parts) == 4:
                    cx, cy, cw, ch = parts
                    lw, lh = 0, 0
                    mon_sz = getattr(self.args, "monitor_size", "") or ""
                    if mon_sz:
                        ms_parts = [int(v) for v in mon_sz.split(",")]
                        if len(ms_parts) == 2 and ms_parts[0] > 0 and ms_parts[1] > 0:
                            lw, lh = ms_parts[0], ms_parts[1]
                    attach_even_crop_caps_probe(
                        self.pipeline, "crop", cx, cy, cw, ch,
                        logical_w=lw, logical_h=lh,
                    )
            except Exception:
                pass

        vqueue = self.pipeline.get_by_name("vqueue")
        if vqueue:
            sink_pad = vqueue.get_static_pad("sink")
            if sink_pad:
                def _on_first_video_frame(_pad, _info):
                    self._got_video_frame = True
                    return Gst.PadProbeReturn.REMOVE
                sink_pad.add_probe(Gst.PadProbeType.BUFFER, _on_first_video_frame)

    def _setup_and_start_pipeline(self, level: int) -> bool:
        self._teardown_pipeline()
        self.current_level = level
        self._got_video_frame = False
        self._switching_level = False
        dup_fd = -1
        if self.fd >= 0:
            try:
                dup_fd = os.dup(self.fd)
                fcntl.fcntl(dup_fd, fcntl.F_SETFD, fcntl.FD_CLOEXEC)
            except OSError as e:
                print(f"[Recorder] Failed to duplicate PipeWire fd on Level {level}: {e}", file=sys.stderr)
                if dup_fd >= 0:
                    try:
                        os.close(dup_fd)
                    except OSError:
                        pass
                return False
        try:
            safe_mic = sanitize_gst_device_name(self.args.mic)
            pipe_str = self.build_pipeline_str(self.node_id, dup_fd, level=level, set_props_externally=True)
            self.pipeline = Gst.parse_launch(pipe_str)
            fs = self.pipeline.get_by_name("filesink")
            if fs and self.tmp_mkv:
                fs.set_property("location", self.tmp_mkv)
            ms = self.pipeline.get_by_name("micsrc")
            if ms and safe_mic:
                ms.set_property("device", safe_mic)
            self._attach_probes()
            bus = self.pipeline.get_bus()
            self._active_bus = bus
            self._bus_watch_id = bus.add_watch(GLib.PRIORITY_DEFAULT, self._on_bus_message)
            ret = self.pipeline.set_state(Gst.State.PLAYING)
        except Exception as e:
            print(f"[Recorder] Pipeline parse/start error on Level {level}: {e}", file=sys.stderr)
            if self.pipeline is None and dup_fd >= 0:
                try:
                    os.close(dup_fd)
                except OSError:
                    pass
            self._teardown_pipeline()
            return False

        if ret == Gst.StateChangeReturn.FAILURE:
            print(f"[Recorder] Failed to start pipeline on Level {level}", file=sys.stderr)
            self._teardown_pipeline()
            return False
        return True

    def _switch_to_level2(self) -> bool:
        self._fallback_triggered = True
        if self._setup_and_start_pipeline(2):
            return True
        if not self._level3_triggered:
            return self._switch_to_level3()
        if self.loop and self.loop.is_running():
            self.loop.quit()
        return False

    def _switch_to_level3(self) -> bool:
        self._level3_triggered = True
        if self._setup_and_start_pipeline(3):
            return True
        if self.loop and self.loop.is_running():
            self.loop.quit()
        return False

    def _switch_to_level2_idle(self):
        if not self.stop_requested:
            self._switch_to_level2()
        return GLib.SOURCE_REMOVE

    def _switch_to_level3_idle(self):
        if not self.stop_requested:
            self._switch_to_level3()
        return GLib.SOURCE_REMOVE

    def _handle_signal(self, *_args):
        if not self.stop_requested:
            self.stop_requested = True
            if self.portal and not self.is_running:
                self.portal.cancel()
            else:
                GLib.idle_add(self._do_stop)
        return GLib.SOURCE_REMOVE

    def _do_stop(self):
        if self.pipeline and self.is_running:
            self.is_running = False
            self.pipeline.send_event(Gst.Event.new_eos())

            # Await EOS for up to 4 seconds
            self._force_quit_id = GLib.timeout_add_seconds(4, self._force_quit)
        else:
            self.is_running = False
            self._force_quit()
        return GLib.SOURCE_REMOVE

    def _force_quit(self):
        self._force_quit_id = 0
        if self.loop and self.loop.is_running():
            self.loop.quit()
        return GLib.SOURCE_REMOVE

    def _on_bus_message(self, bus, message):
        if bus is not None and self._active_bus is not None and bus != self._active_bus:
            return GLib.SOURCE_REMOVE
        t = message.type
        if t == Gst.MessageType.EOS:
            if self.loop and self.loop.is_running():
                self.loop.quit()
        elif t == Gst.MessageType.ERROR:
            if self._switching_level and not self._got_video_frame:
                return GLib.SOURCE_REMOVE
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
                self.current_level == 1
                and not self._got_video_frame
                and not self._fallback_triggered
                and not self.stop_requested
                and is_recoverable_l1
            ):
                self._fallback_triggered = True
                self._switching_level = True
                self._detach_bus_watch()
                print(
                    f"[Recorder] Level 1 DMABuf/pipeline error ({err}), falling back to Level 2...",
                    file=sys.stderr,
                )
                GLib.idle_add(self._switch_to_level2_idle)
                return GLib.SOURCE_REMOVE
            if (
                self.current_level <= 2
                and not self._got_video_frame
                and not self._level3_triggered
                and not self.stop_requested
                and is_recoverable_l1
            ):
                self._level3_triggered = True
                self._switching_level = True
                self._detach_bus_watch()
                print(
                    f"[Recorder] Level {self.current_level} encoder/pipeline error ({err}), falling back to Level 3 software encoder...",
                    file=sys.stderr,
                )
                GLib.idle_add(self._switch_to_level3_idle)
                return GLib.SOURCE_REMOVE
            print(f"[Recorder] GStreamer error: {err}, debug: {debug}", file=sys.stderr)
            if self.loop and self.loop.is_running():
                self.loop.quit()
        return True

    def _finalize_recording(self) -> int:
        self._teardown_pipeline()

        if self.portal:
            self.portal.close()
            self.portal = None

        if not os.path.isfile(self.tmp_mkv) or os.path.getsize(self.tmp_mkv) == 0:
            self._cleanup_empty_tmp_mkv()
            print("[Recorder] Recording file is empty or missing", file=sys.stderr)
            return 1

        # Remux temporary MKV to MP4 with FFmpeg (atomic temp file + generous timeout for long recordings)
        tmp_mp4 = self.final_mp4 + ".tmp.mp4"
        remux_cmd = [
            "ffmpeg",
            "-y",
            "-loglevel", "error",
            "-i", self.tmp_mkv,
            "-c", "copy",
            "-movflags", "+faststart",
            tmp_mp4,
        ]

        try:
            res = subprocess.run(remux_cmd, capture_output=True, timeout=300)
            if res.returncode == 0 and os.path.isfile(tmp_mp4) and os.path.getsize(tmp_mp4) > 0:
                os.replace(tmp_mp4, self.final_mp4)
                # Success: delete tmp mkv
                try:
                    os.unlink(self.tmp_mkv)
                except Exception:
                    pass
                final_size = os.path.getsize(self.final_mp4)
                size_str = format_size(final_size)
                print(f"STATUS:SAVED:{size_str}:{self.final_mp4}", flush=True)
                return 0
        except Exception as e:
            print(f"[Recorder] FFmpeg remuxing error: {e}", file=sys.stderr)
        finally:
            if os.path.exists(tmp_mp4):
                try:
                    os.unlink(tmp_mp4)
                except Exception:
                    pass

        # Fallback: keep MKV if remuxing failed
        fb_prefix = i18n.t("filename_video_prefix") or "Sadeem_Recording"
        safe_mkv = self.tmp_mkv.replace("/.sadeem_tmp_", f"/{fb_prefix}_")
        try:
            os.rename(self.tmp_mkv, safe_mkv)
            final_size = os.path.getsize(safe_mkv)
            size_str = format_size(final_size)
            print(f"STATUS:SAVED:{size_str}:{safe_mkv}", flush=True)
            return 0
        except Exception:
            final_size = os.path.getsize(self.tmp_mkv)
            size_str = format_size(final_size)
            print(f"STATUS:SAVED:{size_str}:{self.tmp_mkv}", flush=True)
            return 0


def main():
    parser = argparse.ArgumentParser(description="Sadeem OS High-Performance Screen Recorder")
    parser.add_argument("--mode", default="screen", choices=["selection", "screen", "window"])
    parser.add_argument("--crop", default="", help="Cropping rectangle x,y,w,h")
    parser.add_argument("--monitor", default="0", help="Monitor index")
    parser.add_argument("--monitor-size", default="", help="Logical monitor dimensions W,H for HiDPI scaling")
    parser.add_argument("--resolution", default="native", choices=["native", "1080p", "720p"])
    parser.add_argument("--fps", default="60", choices=["30", "60"])
    parser.add_argument("--codec", default="h264", choices=["h264", "h265"])
    parser.add_argument("--audio", default="none", choices=["none", "system", "mic", "both"])
    parser.add_argument("--mic", default="", help="Microphone source name")
    parser.add_argument("--cursor", action="store_true", help="Include mouse cursor")

    args = parser.parse_args()
    app = VideoRecorderApp(args)
    sys.exit(app.run())


if __name__ == "__main__":
    main()
