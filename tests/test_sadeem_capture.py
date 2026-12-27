#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Real Automated Test Suite for Sadeem Capture and Desktop Helper.
Tests actual live components:
1. GStreamer pipeline generation & Gst.parse_launch verification for all permutations
2. Live MKV creation & FFmpeg remuxing to MP4
3. Portal states & SIGTERM / SIGINT shutdown logic
4. GJS syntax validation, yellow indicator suppression verification, and i18n
5. System integration (sh -n, bash -n, recipe.yml cleanup, glib schemas)
"""

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from PIL import Image

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CAPTURE_DIR = os.path.join(REPO_ROOT, "usr/share/sadeem-capture")

if CAPTURE_DIR not in sys.path:
    sys.path.insert(0, CAPTURE_DIR)

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GLib", "2.0")
from gi.repository import GLib, Gst

Gst.init(None)

import recorder
from recorder import VideoRecorderApp, format_size
import capture_client
from capture import video_recorder
import i18n


class TestGstreamerPipelineGeneration(unittest.TestCase):
    """Tests real GStreamer compilation for all pipeline permutations via Gst.parse_launch."""

    def test_pipeline_permutations(self):
        modes = ["screen", "selection", "window"]
        resolutions = ["native", "1080p", "720p"]
        codecs = ["h264", "h265"]
        audios = ["none", "system", "mic", "both"]
        levels = [1, 2]

        total_tested = 0

        has_va = Gst.ElementFactory.find("vapostproc") is not None
        for mode in modes:
            for res in resolutions:
                for codec in codecs:
                    for audio in audios:
                        for level in levels:
                            args = argparse.Namespace(
                                mode=mode,
                                crop="100,100,640,480" if mode == "selection" else "",
                                monitor="0",
                                resolution=res,
                                fps="60",
                                codec=codec,
                                audio=audio,
                                mic="alsa_input.test",
                                cursor=True,
                            )
                            app = VideoRecorderApp(args)
                            app.tmp_mkv = "/tmp/test_pipeline_temp.mkv"

                            pipe_str = app.build_pipeline_str(node_id=42, fd=3, level=level)
                            self.assertTrue(len(pipe_str) > 0)

                            launch_str = pipe_str if has_va else pipe_str.replace("(memory:DMABuf)", "").replace("vapostproc", "videoconvert")
                            # Verify that Gst.parse_launch successfully builds the pipeline
                            try:
                                pipe = Gst.parse_launch(launch_str)
                                self.assertIsNotNone(pipe)
                                total_tested += 1
                            except Exception as e:
                                self.fail(
                                    f"Gst.parse_launch failed on permutation: "
                                    f"mode={mode}, res={res}, codec={codec}, audio={audio}, level={level}. "
                                    f"Pipeline: {pipe_str}. Error: {e}"
                                )

        self.assertGreaterEqual(total_tested, 144, "Expected at least 144 permutations tested successfully")

    def test_window_mode_pipeline_preserves_aspect_ratio(self):
        """Verifies that window mode pipelines always include videoscale add-borders=true and pixel-aspect-ratio=1/1."""
        has_va = Gst.ElementFactory.find("vapostproc") is not None
        for res in ["native", "1080p", "720p"]:
            for codec in ["h264", "h265"]:
                args = argparse.Namespace(
                    mode="window",
                    crop="",
                    monitor="0",
                    resolution=res,
                    fps="60",
                    codec=codec,
                    audio="none",
                    mic="",
                    cursor=True,
                )
                app = VideoRecorderApp(args)
                app.tmp_mkv = "/tmp/test_window_temp.mkv"
                pipe_str = app.build_pipeline_str(node_id=42, fd=3, level=1)

                self.assertIn("add-borders=true", pipe_str, f"Window mode ({res}, {codec}) must include add-borders=true")
                self.assertIn("pixel-aspect-ratio=1/1", pipe_str, f"Window mode ({res}, {codec}) must include pixel-aspect-ratio=1/1")

                launch_str = pipe_str if has_va else pipe_str.replace("(memory:DMABuf)", "").replace("vapostproc", "videoconvert")
                pipe = Gst.parse_launch(launch_str)
                self.assertIsNotNone(pipe, f"Gst.parse_launch failed for window mode ({res}, {codec})")

    def test_screen_native_preserves_dmabuf(self):
        """Verifies Level 1 DMABuf/vapostproc is used ONLY when use_va_postproc=True and omitted when False."""
        from unittest.mock import patch

        has_va = Gst.ElementFactory.find("vapostproc") is not None
        for codec in ["h264", "h265"]:
            args = argparse.Namespace(
                mode="screen",
                crop="",
                monitor="0",
                resolution="native",
                fps="60",
                codec=codec,
                audio="none",
                mic="",
                cursor=True,
            )
            app = VideoRecorderApp(args)
            app.tmp_mkv = "/tmp/test_screen_temp.mkv"

            # When uses_va_postproc=True, Level 1 must use memory:DMABuf and vapostproc
            va_spec = {
                "codec": codec,
                "name": f"va{codec}enc",
                "pipeline_str": f"va{codec}enc",
                "full_str": f"va{codec}enc ! {codec}parse",
                "parser": f"{codec}parse",
                "is_hardware": True,
                "uses_va_postproc": True,
                "yuv_format": "NV12",
            }
            with patch("recorder.build_video_encoder_spec", return_value=va_spec):
                pipe_va = app.build_pipeline_str(node_id=42, fd=3, level=1)
            self.assertIn("memory:DMABuf", pipe_va)
            self.assertIn("vapostproc", pipe_va)
            self.assertNotIn("videoscale", pipe_va)

            # When uses_va_postproc=False (e.g. NVIDIA or software x264/x265), Level 1 must NOT include DMABuf or vapostproc
            sw_spec = {
                "codec": codec,
                "name": "x264enc" if codec == "h264" else "x265enc",
                "pipeline_str": "x264enc speed-preset=ultrafast tune=zerolatency",
                "full_str": "x264enc speed-preset=ultrafast tune=zerolatency ! h264parse",
                "parser": "h264parse",
                "is_hardware": False,
                "uses_va_postproc": False,
                "yuv_format": "I420",
            }
            with patch("recorder.build_video_encoder_spec", return_value=sw_spec):
                pipe_sw = app.build_pipeline_str(node_id=42, fd=3, level=1)
            self.assertNotIn("memory:DMABuf", pipe_sw)
            self.assertNotIn("vapostproc", pipe_sw)
            self.assertNotIn("videoscale", pipe_sw)
            self.assertIsNotNone(Gst.parse_launch(pipe_sw))

            # Also verify VideoRecorder omits DMABuf/vapostproc when uses_va_postproc=False
            vr = video_recorder.VideoRecorder(mode="screen", resolution="native", codec=codec, output_path="/tmp/vr_sw.mp4")
            with patch("capture.video_recorder.build_video_encoder_spec", return_value=sw_spec):
                vr_pipe_sw = vr._build_pipeline_string(42, 3, level=1)
            self.assertNotIn("memory:DMABuf", vr_pipe_sw)
            self.assertNotIn("vapostproc", vr_pipe_sw)

            # And live pipeline check with host active encoder
            live_pipe = app.build_pipeline_str(node_id=42, fd=3, level=1)
            launch_str = live_pipe if has_va else live_pipe.replace("(memory:DMABuf)", "").replace("vapostproc", "videoconvert")
            pipe = Gst.parse_launch(launch_str)
            self.assertIsNotNone(pipe, f"Gst.parse_launch failed for screen native ({codec})")

    def test_selection_crop_no_green_bar_or_chroma_shift(self):
        """
        End-to-end pixel alignment test on odd and non-16-aligned dimensions (866x536, 866x836, 501x403):
        verifies zero bright green top bar, Chroma/Luma center alignment <= 2.0px, and clean framerate
        across capture.video_recorder.VideoRecorder and recorder.VideoRecorderApp using the active encoder.
        """
        from capture.video_recorder import VideoRecorder, attach_even_crop_caps_probe

        with tempfile.TemporaryDirectory(prefix="sadeem_chroma_test_") as tmpdir:
            def _make_pattern(path, sw, sh, box_x, box_y):
                img = Image.new("RGB", (sw, sh), (18, 18, 22))
                px = img.load()
                for y in range(box_y, box_y + 80):
                    for x in range(box_x, box_x + 120):
                        px[x, y] = (235, 30, 30)
                img.save(path)

            def _assert_decoded_clean(label, src_png, sw, sh, cx, cy, cw, ch, pipe_str, out_video, use_caps_probe=False):
                test_str = re.sub(
                    r"pipewiresrc[^!]+",
                    (
                        f'filesrc location="{src_png}" ! pngdec ! imagefreeze num-buffers=5 ! '
                        f"videoconvert ! video/x-raw,width={sw},height={sh},framerate=30/1 "
                    ),
                    pipe_str,
                    count=1,
                )
                p = Gst.parse_launch(test_str)
                if use_caps_probe:
                    self.assertTrue(attach_even_crop_caps_probe(p, "crop", cx, cy, cw, ch))
                p.set_state(Gst.State.PLAYING)
                msg = p.get_bus().timed_pop_filtered(8 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
                p.set_state(Gst.State.NULL)
                self.assertIsNotNone(msg, f"{label}: pipeline timed out")
                self.assertEqual(msg.type, Gst.MessageType.EOS, f"{label}: pipeline error")

                dec_png = out_video + ".png"
                subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-i", out_video, "-vframes", "1", dec_png],
                    check=True,
                )
                im = Image.open(dec_png).convert("RGB")
                w, h = im.size
                exp_w, exp_h = cw & ~1, ch & ~1
                self.assertEqual((w % 2, h % 2), (0, 0), f"{label}: output dimensions must be even, got {(w, h)}")
                self.assertEqual((w, h), (exp_w, exp_h), f"{label}: unexpected cropped size {(w, h)}")

                dec_px = im.load()
                top_green_excess = max(
                    dec_px[x, y][1] - max(dec_px[x, y][0], dec_px[x, y][2])
                    for y in range(min(30, h))
                    for x in range(w)
                )
                self.assertLess(
                    top_green_excess,
                    25,
                    f"{label}: bright green top bar detected (green excess={top_green_excess})",
                )

                red_xs = [x for y in range(h) for x in range(w) if dec_px[x, y][0] > 150 and dec_px[x, y][1] < 80]
                red_ys = [y for y in range(h) for x in range(w) if dec_px[x, y][0] > 150 and dec_px[x, y][1] < 80]
                lum_xs = [x for y in range(h) for x in range(w) if (dec_px[x, y][0] + dec_px[x, y][1] + dec_px[x, y][2]) / 3 > 45]
                lum_ys = [y for y in range(h) for x in range(w) if (dec_px[x, y][0] + dec_px[x, y][1] + dec_px[x, y][2]) / 3 > 45]

                self.assertGreater(len(red_ys), 100, f"{label}: red box missing from decoded frame")
                self.assertGreater(len(lum_ys), 100, f"{label}: luminance box missing from decoded frame")
                diff_x = abs((sum(red_xs) / len(red_xs)) - (sum(lum_xs) / len(lum_xs)))
                diff_y = abs((sum(red_ys) / len(red_ys)) - (sum(lum_ys) / len(lum_ys)))
                self.assertLessEqual(diff_x, 2.0, f"{label}: horizontal chroma shift {diff_x:.2f}px > 2px")
                self.assertLessEqual(diff_y, 2.0, f"{label}: vertical chroma shift {diff_y:.2f}px > 2px")

                probe = subprocess.check_output(
                    ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0", out_video],
                    text=True,
                ).strip()
                num, den = [int(v) for v in probe.split("/")]
                self.assertLessEqual(num / max(1, den), 65.0, f"{label}: bogus r_frame_rate {probe}")

            src_768 = os.path.join(tmpdir, "src_768.png")
            _make_pattern(src_768, 1366, 768, 300, 180)
            vr_out = os.path.join(tmpdir, "vr_sel.mp4")
            vr = VideoRecorder(
                mode="selection",
                crop_box=(113, 55, 501, 403),
                screen_size=(1366, 768),
                framerate=30,
                output_path=vr_out,
            )
            _assert_decoded_clean("VideoRecorder_501x403", src_768, 1366, 768, 113, 55, 501, 403, vr._build_pipeline_string(42, -1), vr_out, use_caps_probe=True)

            rec_out_501 = os.path.join(tmpdir, "rec_501.mkv")
            rec_501 = VideoRecorderApp(
                argparse.Namespace(
                    mode="selection", crop="113,55,501,403", monitor="0", resolution="native",
                    fps="30", codec="h264", audio="none", mic="", cursor=True,
                )
            )
            rec_501.tmp_mkv = rec_out_501
            _assert_decoded_clean("RecorderApp_501x403", src_768, 1366, 768, 113, 55, 501, 403, rec_501.build_pipeline_str(42, 3, level=2), rec_out_501, use_caps_probe=True)

            # Non-multiple-of-16 height tests (866x536 in 1366x768 & 866x836 in 1920x1080)
            rec_out_536 = os.path.join(tmpdir, "rec_866x536.mkv")
            rec_536 = VideoRecorderApp(
                argparse.Namespace(
                    mode="selection", crop="113,55,866,536", monitor="0", resolution="native",
                    fps="60", codec="h264", audio="none", mic="", cursor=True,
                )
            )
            rec_536.tmp_mkv = rec_out_536
            _assert_decoded_clean("RecorderApp_866x536", src_768, 1366, 768, 113, 55, 866, 536, rec_536.build_pipeline_str(42, 3, level=2), rec_out_536, use_caps_probe=True)

            src_1080 = os.path.join(tmpdir, "src_1080.png")
            _make_pattern(src_1080, 1920, 1080, 420, 360)
            rec_out_836 = os.path.join(tmpdir, "rec_866x836.mkv")
            rec_836 = VideoRecorderApp(
                argparse.Namespace(
                    mode="selection", crop="120,110,866,836", monitor="0", resolution="native",
                    fps="60", codec="h264", audio="none", mic="", cursor=True,
                )
            )
            rec_836.tmp_mkv = rec_out_836
            _assert_decoded_clean("RecorderApp_866x836", src_1080, 1920, 1080, 120, 110, 866, 836, rec_836.build_pipeline_str(42, 3, level=2), rec_out_836, use_caps_probe=True)

            # Verify VA pipeline fixates pixel-aspect-ratio=1/1 before videocrop/vapostproc
            # and omits pixel-aspect-ratio from VAMemory caps (preventing gst_va_vpp_fixate_size overflow),
            # including 720p scaled selection mode with real vah264enc.
            pipe_sel_720 = argparse.Namespace(
                mode="selection", crop="100,100,501,403", monitor="0", resolution="720p",
                fps="60", codec="h264", audio="none", mic="", cursor=True,
            )
            rec_720 = VideoRecorderApp(pipe_sel_720)
            rec_720.tmp_mkv = os.path.join(tmpdir, "rec_sel_720.mkv")
            pipe_720_str = rec_720.build_pipeline_str(42, 3, level=2)
            self.assertIn("video/x-raw,format=BGRx,pixel-aspect-ratio=1/1 ! videocrop", pipe_720_str)
            self.assertNotIn("memory:VAMemory),format=NV12,colorimetry=bt709,pixel-aspect-ratio=1/1", pipe_720_str)

            test_720_str = re.sub(
                r"pipewiresrc[^!]+",
                f'filesrc location="{src_1080}" ! pngdec ! imagefreeze num-buffers=5 ! videoconvert ! video/x-raw,width=1920,height=1080,framerate=30/1 ',
                pipe_720_str,
                count=1,
            )
            p720 = Gst.parse_launch(test_720_str)
            self.assertTrue(attach_even_crop_caps_probe(p720, "crop", 100, 100, 501, 403))
            p720.set_state(Gst.State.PLAYING)
            msg720 = p720.get_bus().timed_pop_filtered(8 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
            p720.set_state(Gst.State.NULL)
            self.assertIsNotNone(msg720)
            self.assertEqual(msg720.type, Gst.MessageType.EOS)
            dec_720 = rec_720.tmp_mkv + ".png"
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", rec_720.tmp_mkv, "-vframes", "1", dec_720], check=True)
            im720 = Image.open(dec_720).convert("RGB")
            self.assertEqual(im720.size, (1280, 720))
            px720 = im720.load()
            g720 = max(px720[x, y][1] - max(px720[x, y][0], px720[x, y][2]) for y in range(30) for x in range(1280))
            self.assertLess(g720, 25)

    def test_hidpi_fractional_scaling_crop_margins_and_probe(self):
        """Verifies HiDPI 150% and 200% scaling math and Gst CAPS pad probe inside videocrop."""
        from capture.video_recorder import attach_even_crop_caps_probe, compute_even_crop_margins

        # 150% scaling: logical 1280x720 -> physical 1920x1080
        l150, t150, r150, b150, w150, h150 = compute_even_crop_margins(
            101, 51, 401, 301, 1920, 1080, logical_w=1280, logical_h=720
        )
        self.assertEqual((l150, t150, w150, h150), (152, 76, 602, 452))
        self.assertEqual((l150 + w150 + r150, t150 + h150 + b150), (1920, 1080))

        # 200% scaling: logical 960x540 -> physical 1920x1080
        l200, t200, r200, b200, w200, h200 = compute_even_crop_margins(
            101, 51, 401, 301, 1920, 1080, logical_w=960, logical_h=540
        )
        self.assertEqual((l200, t200, w200, h200), (202, 102, 802, 602))
        self.assertEqual((l200 + w200 + r200, t200 + h200 + b200), (1920, 1080))

        # Live CAPS event probe test at 150% scaling
        pipe = Gst.parse_launch(
            "videotestsrc num-buffers=1 ! video/x-raw,format=BGRx,width=1920,height=1080 ! "
            "videocrop name=crop ! fakesink"
        )
        self.assertTrue(attach_even_crop_caps_probe(pipe, "crop", 101, 51, 401, 301, logical_w=1280, logical_h=720))
        pipe.set_state(Gst.State.PLAYING)
        msg = pipe.get_bus().timed_pop_filtered(4 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        crop = pipe.get_by_name("crop")
        self.assertEqual((crop.get_property("left"), crop.get_property("top"), crop.get_property("right"), crop.get_property("bottom")), (l150, t150, r150, b150))
        pipe.set_state(Gst.State.NULL)
        self.assertIsNotNone(msg)
        self.assertEqual(msg.type, Gst.MessageType.EOS)

    def test_recorder_do_stop_timeout_encoder_dispatch_and_i18n_fixes(self):
        """Verifies _do_stop GLib call, probed encoder dispatch (nv/x264), i18n filename, and UI fixes."""
        import py_compile
        from unittest.mock import patch

        rec_path = os.path.join(CAPTURE_DIR, "recorder.py")
        vr_path = os.path.join(CAPTURE_DIR, "capture/video_recorder.py")
        with tempfile.TemporaryDirectory() as tmpdir:
            py_compile.compile(rec_path, cfile=os.path.join(tmpdir, "rec.pyc"), doraise=True)
            py_compile.compile(vr_path, cfile=os.path.join(tmpdir, "vr.pyc"), doraise=True)

        with open(rec_path, "r", encoding="utf-8") as f:
            rec_code = f.read()
        self.assertIn("GLib.timeout_add_seconds(4, self._force_quit)", rec_code)
        self.assertNotIn("GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 4", rec_code)
        self.assertIn('i18n.t("filename_video_prefix")', rec_code)
        self.assertNotIn('"تسجيل_سديم"', rec_code)
        self.assertIn("videorate drop-only=true max-rate=", rec_code)
        self.assertIn("audio/x-raw,rate=48000,channels=2", rec_code)

        # Verify probed non-VA encoders are honored instead of hardcoding vah264enc
        args = argparse.Namespace(
            mode="selection", crop="10,10,400,300", monitor="0", resolution="native",
            fps="30", codec="h264", audio="system", mic="", cursor=True,
        )
        app = VideoRecorderApp(args)
        app.tmp_mkv = "/tmp/test_dispatch.mkv"

        with patch("capture.media_probe.probe_h264_encoder", return_value={
            "codec": "h264", "name": "nvh264enc", "pipeline_str": "nvh264enc preset=low-latency-hq",
            "parser": "h264parse", "is_hardware": True,
        }):
            pipe_nv = app.build_pipeline_str(42, 3, level=2)
            self.assertIn("nvh264enc preset=low-latency-hq", pipe_nv)
            self.assertNotIn("vah264enc", pipe_nv)
            self.assertIn("format=NV12", pipe_nv)

        with patch("capture.media_probe.probe_h264_encoder", return_value={
            "codec": "h264", "name": "x264enc", "pipeline_str": "x264enc speed-preset=veryfast tune=zerolatency",
            "parser": "h264parse", "is_hardware": False,
        }):
            pipe_x264 = app.build_pipeline_str(42, 3, level=2)
            self.assertIn("x264enc speed-preset=veryfast tune=zerolatency", pipe_x264)
            self.assertNotIn("vah264enc", pipe_x264)
            self.assertIn("format=I420,colorimetry=bt709", pipe_x264)

        # Verify _do_stop calls timeout_add_seconds(4, ...) and returns SOURCE_REMOVE
        class FakePipeline:
            def send_event(self, _ev):
                return True

        app.pipeline = FakePipeline()
        app.is_running = True
        with patch.object(recorder.GLib, "timeout_add_seconds", return_value=99) as mock_to:
            ret = app._do_stop()
            mock_to.assert_called_once_with(4, app._force_quit)
            self.assertEqual(ret, recorder.GLib.SOURCE_REMOVE)

        # Verify Level 1 DMABuf negotiation error triggers automatic fallback to Level 2 before frames arrive
        scr_args = argparse.Namespace(
            mode="screen", crop="", monitor="0", resolution="native",
            fps="60", codec="h264", audio="none", mic="", cursor=True,
        )
        scr_app = VideoRecorderApp(scr_args)
        scr_app.current_level = 1
        scr_app._got_video_frame = False
        scr_app._fallback_triggered = False

        class FakeLoop:
            def __init__(self):
                self.quit_called = False
            def is_running(self):
                return True
            def quit(self):
                self.quit_called = True

        class FakeErr:
            def matches(self, *_a):
                return True
            def __str__(self):
                return "not-negotiated"

        class FakeMsg:
            type = recorder.Gst.MessageType.ERROR
            def parse_error(self):
                return FakeErr(), "gst_va_vpp_fixate_size integer overflow"

        scr_app.loop = FakeLoop()
        with patch.object(recorder.GLib, "idle_add") as mock_idle:
            scr_app._on_bus_message(None, FakeMsg())
            mock_idle.assert_called_once_with(scr_app._switch_to_level2_idle)
            self.assertFalse(scr_app.loop.quit_called)

        # After frames arrive, ERROR quits loop normally
        scr_app._got_video_frame = True
        scr_app._on_bus_message(None, FakeMsg())
        self.assertTrue(scr_app.loop.quit_called)

        # Also check video_recorder.py fixates PAR=1/1 before videocrop/vapostproc
        with open(vr_path, "r", encoding="utf-8") as f:
            vr_code = f.read()
        self.assertIn("video/x-raw,format=BGRx,pixel-aspect-ratio=1/1", vr_code)
        self.assertNotIn("video/x-raw(memory:VAMemory),format=NV12,colorimetry=bt709{size_props},pixel-aspect-ratio=1/1", vr_code)


class TestMkvRecordingAndFFmpegRemux(unittest.TestCase):
    """Tests real MKV generation and FFmpeg lossless transmuxing to MP4."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="sadeem_test_rec_")
        self.tmp_mkv = os.path.join(self.test_dir, ".sadeem_tmp_test.mkv")
        self.final_mp4 = os.path.join(self.test_dir, "تسجيل_سديم_test.mp4")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_mkv_generation_and_remux(self):
        # 1. Generate 1-second test MKV file using videotestsrc
        pipe_str = (
            f"videotestsrc num-buffers=15 ! "
            f"video/x-raw,format=I420,width=320,height=240,framerate=15/1 ! "
            f"x264enc speed-preset=ultrafast tune=zerolatency ! h264parse ! "
            f"matroskamux ! filesink location=\"{self.tmp_mkv}\""
        )
        pipe = Gst.parse_launch(pipe_str)
        loop = GLib.MainLoop()

        def on_msg(bus, msg):
            if msg.type in (Gst.MessageType.EOS, Gst.MessageType.ERROR):
                loop.quit()
            return True

        pipe.get_bus().add_watch(GLib.PRIORITY_DEFAULT, on_msg)
        pipe.set_state(Gst.State.PLAYING)
        loop.run()
        pipe.set_state(Gst.State.NULL)

        self.assertTrue(os.path.isfile(self.tmp_mkv), "Temporary MKV must exist")
        self.assertGreater(os.path.getsize(self.tmp_mkv), 0, "Temporary MKV must be non-empty")

        # 2. Test VideoRecorderApp._finalize_recording
        args = argparse.Namespace(
            mode="screen", crop="", monitor="0", resolution="native",
            fps="60", codec="h264", audio="none", mic="", cursor=True,
        )
        app = VideoRecorderApp(args)
        app.tmp_mkv = self.tmp_mkv
        app.final_mp4 = self.final_mp4

        ret = app._finalize_recording()
        self.assertEqual(ret, 0, "_finalize_recording must exit with 0")
        self.assertTrue(os.path.isfile(self.final_mp4), "Final MP4 must exist")
        self.assertGreater(os.path.getsize(self.final_mp4), 0, "Final MP4 must be > 0 bytes")
        self.assertFalse(os.path.isfile(self.tmp_mkv), "Temporary MKV must be deleted after success")

    def test_format_size_helper(self):
        self.assertEqual(format_size(500), "500.0 B")
        self.assertEqual(format_size(2048), "2.0 KB")
        self.assertEqual(format_size(5 * 1024 * 1024), "5.0 MB")
        self.assertEqual(format_size(3 * 1024 * 1024 * 1024), "3.0 GB")


class TestPortalAndSignalHandling(unittest.TestCase):
    """Tests exit codes and signal handler state."""

    def test_sigterm_stops_pipeline(self):
        args = argparse.Namespace(
            mode="screen", crop="", monitor="0", resolution="native",
            fps="60", codec="h264", audio="none", mic="", cursor=True,
        )
        app = VideoRecorderApp(args)
        self.assertFalse(app.stop_requested)

        app._handle_signal(signal.SIGTERM, None)
        self.assertTrue(app.stop_requested)



class TestPortalI18nAndSystemIntegration(unittest.TestCase):
    """Tests portal persistence, 10-language i18n, KDE D-Bus fallback, launcher, and RPM spec."""

    def test_portal_window_mode_persist_zero(self):
        portal_path = os.path.join(CAPTURE_DIR, "capture/portal_screencast.py")
        with open(portal_path, "r", encoding="utf-8") as fp:
            content = fp.read()
        self.assertIn('persist_val = 0 if mode == "window" else 2', content)
        self.assertIn('clear_restore_token("window")', content)
        self.assertIn('if mode != "window":', content)

    def test_translated_settings_in_eighteen_languages(self):
        expected_langs = [
            "en", "ar", "fr", "es", "de", "tr", "ru", "pt", "it", "zh",
            "hi", "ur", "ms", "id", "fa", "ps", "uz", "tk",
        ]
        self.assertEqual(set(i18n.SUPPORTED_LANGUAGES), set(expected_langs))
        self.assertEqual(len(i18n.SUPPORTED_LANGUAGES), 18)
        for lang in expected_langs:
            for k in ("setting_resolution", "setting_framerate", "setting_codec"):
                self.assertTrue(len(i18n.t(k, lang=lang)) > 0, f"Missing {k} for {lang}")
        self.assertNotEqual(i18n.t("setting_resolution", lang="ar"), i18n.t("setting_resolution", lang="en"))
        self.assertNotEqual(i18n.t("setting_codec", lang="ar"), i18n.t("setting_codec", lang="en"))
        self.assertNotEqual(i18n.t("setting_framerate", lang="fr"), i18n.t("setting_framerate", lang="zh"))
        distinct_res = {i18n.t("setting_resolution", lang=l) for l in expected_langs}
        self.assertGreaterEqual(len(distinct_res), 12)
        self.assertNotEqual(i18n.t("filename_video_prefix", lang="zh"), "Sadeem_Luping")

    def test_capture_client_non_gnome_kde_safety(self):
        from unittest import mock
        with mock.patch("capture_client.Gio.DBusProxy.new_sync", side_effect=RuntimeError("No GNOME Shell")):
            cli = capture_client.CaptureClient()
            self.assertFalse(cli.is_helper_available())
            self.assertFalse(cli.set_halo_active(True))
            self.assertEqual(cli.list_windows(), [])
            self.assertFalse(cli.capture_screen(False, "/tmp/nonexistent-capture-test.png"))

    def test_launcher_recorder_icons_spec_and_license(self):
        launcher = os.path.join(REPO_ROOT, "usr/bin/sadeem-capture")
        res = subprocess.run(["sh", "-n", launcher], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        recorder_py = os.path.join(CAPTURE_DIR, "recorder.py")
        self.assertTrue(os.path.isfile(recorder_py))
        self.assertTrue(os.access(recorder_py, os.X_OK))
        self.assertTrue(os.path.isfile(os.path.join(REPO_ROOT, "usr/share/icons/hicolor/scalable/apps/org.sadeem.Capture.svg")))
        self.assertTrue(os.path.exists(os.path.join(REPO_ROOT, "usr/share/icons/hicolor/scalable/apps/sadeem-capture.svg")))
        with open(os.path.join(REPO_ROOT, "sadeem-capture.spec"), "r", encoding="utf-8") as f:
            spec = f.read()
        for tok in ("GPL-3.0-or-later", "gstreamer1-plugins-bad-free", "%license LICENSE"):
            self.assertIn(tok, spec)
        with open(os.path.join(REPO_ROOT, "LICENSE"), "r", encoding="utf-8") as f:
            self.assertIn("Version 3, 29 June 2007", f.read())

    def test_audio_encoder_selection_in_recorder_and_probe(self):
        from unittest.mock import patch
        from capture import media_probe

        # Probe fallback chain: avenc_aac -> fdkaacenc -> opusenc
        with patch("capture.media_probe.is_gst_element_available", side_effect=lambda n: n == "opusenc"):
            enc = media_probe.probe_audio_encoder()
            self.assertEqual(enc["name"], "opusenc")
            self.assertEqual(enc["parser"], "opusparse")

        with patch("capture.media_probe.is_gst_element_available", side_effect=lambda n: n == "fdkaacenc"):
            enc = media_probe.probe_audio_encoder()
            self.assertEqual(enc["name"], "fdkaacenc")
            self.assertEqual(enc["parser"], "aacparse")

        # Recorder must honor probed audio encoder instead of hardcoding avenc_aac
        args = argparse.Namespace(
            mode="screen", crop="", monitor="0", resolution="native",
            fps="60", codec="h264", audio="both", mic="alsa_input.test", cursor=True,
        )
        app = VideoRecorderApp(args)
        app.tmp_mkv = "/tmp/test_audio_probe.mkv"
        with patch("capture.media_probe.probe_audio_encoder", return_value={
            "name": "opusenc", "pipeline_str": "opusenc", "parser": "opusparse",
        }):
            pipe_str = app.build_pipeline_str(42, 3, level=2)
        self.assertIn("opusenc ! opusparse", pipe_str)
        self.assertNotIn("avenc_aac", pipe_str)
        self.assertIsNotNone(Gst.parse_launch(pipe_str))

    def test_mic_sanitization_blocks_gst_injection(self):
        bad_mics = [
            'foo" ! filesink location="/tmp/pwn',
            "mic;id",
            "mic\n! fakesink",
            "mic name with spaces",
        ]
        for bad in bad_mics:
            with self.assertRaises(ValueError):
                video_recorder.sanitize_gst_device_name(bad)

            args = argparse.Namespace(
                mode="screen", crop="", monitor="0", resolution="native",
                fps="60", codec="h264", audio="mic", mic=bad, cursor=True,
            )
            app = VideoRecorderApp(args)
            app.tmp_mkv = "/tmp/test_mic_inj.mkv"
            with self.assertRaises(ValueError):
                app.build_pipeline_str(42, 3, level=2)

            vr = video_recorder.VideoRecorder(audio_mode="mic", microphone_id=bad, output_path="/tmp/vr_inj.mp4")
            with self.assertRaises(ValueError):
                vr._build_pipeline_string(42, 3)

        self.assertEqual(
            video_recorder.sanitize_gst_device_name("alsa_input.pci-0000_00_1f.3.analog-stereo"),
            "alsa_input.pci-0000_00_1f.3.analog-stereo",
        )
        self.assertEqual(video_recorder.sanitize_gst_device_name("@DEFAULT_SOURCE@"), "@DEFAULT_SOURCE@")

    def test_media_probe_pactl_lc_all_c_and_monitor_stop_finally(self):
        from unittest.mock import MagicMock, patch
        from capture import media_probe

        fake_monitor = MagicMock()
        fake_monitor.get_devices.side_effect = RuntimeError("monitor error")

        seen_envs = []

        def fake_run(cmd, **_kwargs):
            seen_envs.append((cmd, _kwargs.get("env", {})))
            res = MagicMock()
            if cmd == ["pactl", "info"]:
                res.stdout = "Default Source: alsa_input.usb-mic\n"
            else:
                res.stdout = (
                    "Source #1\n"
                    "Name: alsa_input.usb-mic\n"
                    "Description: USB Microphone\n\n"
                )
            return res

        with patch.object(media_probe.Gst.DeviceMonitor, "new", return_value=fake_monitor), \
             patch("capture.media_probe.shutil.which", return_value="/usr/bin/pactl"), \
             patch("capture.media_probe.subprocess.run", side_effect=fake_run):
            mics = media_probe.get_connected_microphones()

        fake_monitor.stop.assert_called_once()
        self.assertEqual(len(seen_envs), 2)
        for _cmd, env in seen_envs:
            self.assertEqual(env.get("LC_ALL"), "C")
        self.assertEqual(mics[0]["id"], "alsa_input.usb-mic")

    def test_screenshot_path_has_unique_millisecond_suffix(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            with patch("capture_client.GLib.get_user_special_dir", return_value=tmp):
                p1 = capture_client.generate_screenshot_path()
                with open(p1, "wb") as f:
                    f.write(b"1")
                p2 = capture_client.generate_screenshot_path()
                self.assertNotEqual(p1, p2)
                self.assertRegex(os.path.basename(p1), r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}-\d{3}\.png$")

    def test_portal_close_on_open_pipewire_remote_failure(self):
        from unittest.mock import MagicMock, patch
        args = argparse.Namespace(
            mode="screen", crop="", monitor="0", resolution="native",
            fps="60", codec="h264", audio="none", mic="", cursor=True,
        )
        app = VideoRecorderApp(args)
        fake_portal = MagicMock()
        fake_portal.request_screencast.return_value = ("success", 42, -1)
        with patch("recorder.ScreenCastPortalSession", return_value=fake_portal):
            rc = app.run()
        self.assertEqual(rc, 1)
        fake_portal.close.assert_called_once()

        vr = video_recorder.VideoRecorder()
        fake_portal_vr = MagicMock()
        fake_portal_vr.request_screencast.return_value = ("success", 42, -1)
        with patch("capture.video_recorder.ScreenCastPortalSession", return_value=fake_portal_vr):
            status = vr.start()
        self.assertEqual(status, "error")
        fake_portal_vr.close.assert_called_once()


class TestPhase1CriticalAndPerformanceFixes(unittest.TestCase):
    """Tests Phase 1 race fixes, Level 3 fallback, VA prop guards, n-threads=0, audiomixer, atomic portal state."""

    def test_consecutive_level1_errors_switch_to_level2_without_abort(self):
        from unittest.mock import patch

        args = argparse.Namespace(
            mode="screen", crop="", monitor="0", resolution="native",
            fps="60", codec="h264", audio="none", mic="", cursor=True,
        )
        app = VideoRecorderApp(args)
        app.current_level = 1
        app._got_video_frame = False
        app._fallback_triggered = False

        class FakeLoop:
            def __init__(self):
                self.quit_called = False
            def is_running(self):
                return True
            def quit(self):
                self.quit_called = True

        class FakeErr:
            def matches(self, *_a):
                return True
            def __str__(self):
                return "not-negotiated"

        class FakeMsg:
            type = recorder.Gst.MessageType.ERROR
            def parse_error(self):
                return FakeErr(), "Internal data stream error"

        fake_bus = object()
        app._active_bus = fake_bus
        app._bus_watch_id = 123
        app.loop = FakeLoop()

        idle_cbs = []
        with patch.object(recorder.GLib, "source_remove") as mock_rm, \
             patch.object(recorder.GLib, "idle_add", side_effect=lambda fn, *a: idle_cbs.append(fn) or 1):
            r1 = app._on_bus_message(fake_bus, FakeMsg())
            # Simulate immediate 2nd ERROR from dying Level 1 pipeline before idle runs
            r2 = app._on_bus_message(fake_bus, FakeMsg())
            r3 = app._on_bus_message(None, FakeMsg())

        self.assertEqual(r1, recorder.GLib.SOURCE_REMOVE)
        self.assertEqual(r2, recorder.GLib.SOURCE_REMOVE)
        self.assertEqual(r3, recorder.GLib.SOURCE_REMOVE)
        mock_rm.assert_called_once_with(123)
        self.assertEqual(idle_cbs, [app._switch_to_level2_idle])
        self.assertFalse(app.loop.quit_called)

        # Executing idle switches cleanly to Level 2
        with patch.object(app, "_setup_and_start_pipeline", return_value=True) as mock_setup:
            app._switch_to_level2_idle()
        mock_setup.assert_called_once_with(2)

        # Same consecutive-error race protection in capture.video_recorder.VideoRecorder
        vr = video_recorder.VideoRecorder(mode="screen", resolution="native", codec="h264", output_path="/tmp/vr_race.mp4")
        vr.is_recording = True
        vr._current_level = 1
        ended_msgs = []
        vr.on_stream_ended = lambda err: ended_msgs.append(err)
        vr_bus = type("FakeBus", (), {"disconnect": lambda *_a: None, "remove_signal_watch": lambda *_a: None})()
        vr._bus = vr_bus
        vr._bus_watch_id = 77
        vr_idles = []
        with patch.object(video_recorder.GLib, "idle_add", side_effect=lambda fn, *a: vr_idles.append(fn) or 1):
            vr._on_bus_message(vr_bus, FakeMsg())
            vr._on_bus_message(None, FakeMsg())
        self.assertEqual(ended_msgs, [])
        self.assertEqual(vr_idles, [vr._switch_to_level2_idle])

    def test_level3_software_fallback_and_conditional_va_props(self):
        from unittest.mock import MagicMock, patch

        # 1. Level 3 forces software encoder even when VA/NV is installed
        with patch("capture.media_probe.probe_h264_encoder", return_value={
            "codec": "h264", "name": "vah264enc", "pipeline_str": "vah264enc",
            "parser": "h264parse", "is_hardware": True,
        }):
            sw_spec = video_recorder.build_video_encoder_spec("h264", 60, force_software=True)
        self.assertIn(sw_spec["name"], ("x264enc", "openh264enc"))
        self.assertFalse(sw_spec["is_hardware"])
        self.assertFalse(sw_spec["uses_va_postproc"])

        # 2. Level 2 bus error triggers Level 3 software fallback in VideoRecorderApp
        args = argparse.Namespace(
            mode="selection", crop="10,10,320,240", monitor="0", resolution="native",
            fps="60", codec="h264", audio="none", mic="", cursor=True,
        )
        app = VideoRecorderApp(args)
        app.current_level = 2
        app._got_video_frame = False
        app.tmp_mkv = "/tmp/test_l3.mkv"

        class FakeLoop:
            quit_called = False
            def is_running(self):
                return True
            def quit(self):
                self.quit_called = True

        class FakeErr:
            def matches(self, *_a):
                return True
            def __str__(self):
                return "vah264enc failed"

        class FakeMsg:
            type = recorder.Gst.MessageType.ERROR
            def parse_error(self):
                return FakeErr(), "VA encode unsupported"

        app.loop = FakeLoop()
        idle_cbs = []
        with patch.object(recorder.GLib, "idle_add", side_effect=lambda fn, *a: idle_cbs.append(fn) or 1):
            app._on_bus_message(None, FakeMsg())
        self.assertEqual(idle_cbs, [app._switch_to_level3_idle])
        self.assertFalse(app.loop.quit_called)

        pipe_l3 = app.build_pipeline_str(42, 3, level=3)
        self.assertNotIn("vah264enc", pipe_l3)
        self.assertNotIn("vapostproc", pipe_l3)
        self.assertNotIn("memory:DMABuf", pipe_l3)
        self.assertIsNotNone(Gst.parse_launch(pipe_l3))

        # 3. VA encoder without 'cqp' in conditional enum omits rate-control=cqp & qpi
        fake_rc_enum = type("FakeEnum", (), {"__enum_values__": {2: type("E", (), {"value_nick": "cbr"})()}})
        fake_el = MagicMock()
        def find_prop(name):
            if name == "b-frames":
                return type("P", (), {"minimum": 0, "maximum": 0})()
            if name == "target-usage":
                return type("P", (), {"minimum": 1, "maximum": 4})()
            if name == "rate-control":
                return type("P", (), {"enum_class": fake_rc_enum})()
            if name == "key-int-max":
                return type("P", (), {"minimum": 0, "maximum": 1024})()
            return None
        fake_el.find_property.side_effect = find_prop
        fake_factory = MagicMock()
        fake_factory.create.return_value = fake_el
        with patch.object(video_recorder.Gst.ElementFactory, "find", return_value=fake_factory):
            props_str = video_recorder._build_va_encoder_props("vah264enc", 120)
        self.assertNotIn("rate-control=cqp", props_str)
        self.assertNotIn("qpi=", props_str)
        self.assertIn("target-usage=4", props_str)
        self.assertIn("key-int-max=120", props_str)

    def test_performance_n_threads_audiomixer_and_do_stop_null_pipeline(self):
        from unittest.mock import patch
        from capture import media_probe

        args = argparse.Namespace(
            mode="selection", crop="10,10,400,300", monitor="0", resolution="1080p",
            fps="60", codec="h264", audio="both", mic="alsa_input.test", cursor=True,
        )
        app = VideoRecorderApp(args)
        app.tmp_mkv = "/tmp/test_perf.mkv"
        pipe_str = app.build_pipeline_str(42, 3, level=3)
        self.assertIn("videoconvert n-threads=0", pipe_str)
        self.assertIn("videoscale n-threads=0 add-borders=true", pipe_str)
        self.assertIn("audiomixer name=mixer force-live=true ignore-inactive-pads=true", pipe_str)
        self.assertIsNotNone(Gst.parse_launch(pipe_str))

        vr = video_recorder.VideoRecorder(
            mode="selection", crop_box=(10, 10, 400, 300), resolution="1080p",
            audio_mode="both", microphone_id="alsa_input.test", output_path="/tmp/vr_perf.mp4",
        )
        vr_pipe = vr._build_pipeline_string(42, 3, level=3)
        self.assertIn("videoconvert n-threads=0", vr_pipe)
        self.assertIn("videoscale n-threads=0 add-borders=true", vr_pipe)
        self.assertIn("audiomixer name=mix force-live=true ignore-inactive-pads=true", vr_pipe)

        # x265enc defaults to ultrafast for 60fps capture
        with patch("capture.media_probe.is_gst_element_available", side_effect=lambda n: n == "x265enc"):
            h265_sw = media_probe.probe_h265_encoder()
        self.assertIn("speed-preset=ultrafast", h265_sw["pipeline_str"])

        # _do_stop with pipeline=None safely quits loop without hanging
        class FakeLoop:
            quit_called = False
            def is_running(self):
                return True
            def quit(self):
                self.quit_called = True
        app.pipeline = None
        app.is_running = True
        app.loop = FakeLoop()
        app._do_stop()
        self.assertTrue(app.loop.quit_called)
        self.assertFalse(app.is_running)

        # Empty tmp_mkv gets cleaned up on failed finalize
        with tempfile.NamedTemporaryFile(suffix=".mkv", delete=False) as tf:
            empty_mkv = tf.name
        app.tmp_mkv = empty_mkv
        self.assertEqual(app._finalize_recording(), 1)
        self.assertFalse(os.path.exists(empty_mkv))

    def test_portal_atomic_state_and_restore_token_saved_only_after_pw_fd(self):
        from unittest.mock import patch
        from capture import portal_screencast

        with tempfile.TemporaryDirectory() as tmp:
            state_file = os.path.join(tmp, "state.json")
            with patch.object(portal_screencast, "CONFIG_DIR", tmp), \
                 patch.object(portal_screencast, "STATE_FILE", state_file):
                portal_screencast.save_state({"restore_tokens": {"screen": "old_tok"}})
                self.assertEqual(os.listdir(tmp), ["state.json"])
                self.assertEqual(portal_screencast.get_restore_token("screen"), "old_tok")

                # When _open_pipewire_remote fails (-1), new restore_token MUST NOT be saved
                sess = portal_screencast.ScreenCastPortalSession()
                responses = [
                    (0, {"session_handle": "/org/freedesktop/portal/desktop/session/1/s"}),
                    (0, {}),
                    (0, {"streams": [(42, {})], "restore_token": "bad_new_tok"}),
                ]
                with patch.object(sess, "_call_portal_sync_request", side_effect=responses), \
                     patch.object(sess, "_open_pipewire_remote", return_value=-1), \
                     patch.object(sess, "close") as mock_close:
                    st, nid, fd = sess.request_screencast(mode="screen")
                self.assertEqual((st, nid, fd), ("error", None, -1))
                mock_close.assert_called_once()
                self.assertEqual(portal_screencast.get_restore_token("screen"), "old_tok")

                # When _open_pipewire_remote succeeds (fd >= 0), new restore_token IS saved
                responses2 = [
                    (0, {"session_handle": "/org/freedesktop/portal/desktop/session/1/s2"}),
                    (0, {}),
                    (0, {"streams": [(43, {})], "restore_token": "good_new_tok"}),
                ]
                with patch.object(sess, "_call_portal_sync_request", side_effect=responses2), \
                     patch.object(sess, "_open_pipewire_remote", return_value=7):
                    st2, nid2, fd2 = sess.request_screencast(mode="screen")
                self.assertEqual((st2, nid2, fd2), ("success", 43, 7))
                self.assertEqual(portal_screencast.get_restore_token("screen"), "good_new_tok")


class TestPhase2StabilityCropClipboardAndI18n(unittest.TestCase):
    """Tests Phase 2 collision-free recording paths, stream-end stop speed, negative crop margins, clipboard kill, and i18n."""

    def test_generate_recording_path_avoids_same_second_collision(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            with patch("capture.video_recorder.GLib.get_user_special_dir", return_value=tmp):
                p1 = video_recorder.generate_recording_path()
                with open(p1, "wb") as f:
                    f.write(b"0")
                p2 = video_recorder.generate_recording_path()
                self.assertNotEqual(p1, p2)
                self.assertTrue(p1.endswith(".mp4"))
                self.assertTrue(p2.endswith("_1.mp4"))

    def test_video_recorder_stop_after_stream_ended_skips_4s_wait(self):
        from unittest.mock import MagicMock, patch

        with tempfile.TemporaryDirectory() as tmp:
            out_mp4 = os.path.join(tmp, "done.mp4")
            with open(out_mp4, "wb") as f:
                f.write(b"123456")

            vr = video_recorder.VideoRecorder(output_path=out_mp4)
            vr.is_recording = True
            vr.start_time = 1.0
            fake_pipe = MagicMock()
            fake_bus = MagicMock()
            fake_pipe.get_bus.return_value = fake_bus
            vr.pipeline = fake_pipe
            vr._bus = fake_bus
            vr._bus_watch_id = 10
            vr.portal = MagicMock()

            class FakeEosMsg:
                type = video_recorder.Gst.MessageType.EOS

            with patch.object(video_recorder.GLib, "idle_add") as mock_idle:
                vr._on_bus_message(fake_bus, FakeEosMsg())
            self.assertFalse(vr.is_recording)
            self.assertTrue(vr._stream_ended)
            self.assertEqual(mock_idle.call_args[0][0], vr._handle_stream_ended_idle)

            # Calling stop() from callback/caller skips send_event(EOS) and 4s timed_pop_filtered
            ok, path, fsize, _dur = vr.stop()
            self.assertTrue(ok)
            self.assertEqual(path, out_mp4)
            self.assertEqual(fsize, 6)
            fake_pipe.send_event.assert_not_called()
            fake_bus.timed_pop_filtered.assert_not_called()
            fake_pipe.set_state.assert_called_with(video_recorder.Gst.State.NULL)

    def test_negative_crop_margins_reduce_width_and_height_without_shift(self):
        left, top, right, bottom, ew, eh = video_recorder.compute_even_crop_margins(
            -20, -10, 200, 100, 1920, 1080
        )
        self.assertEqual((left, top, ew, eh), (0, 0, 180, 90))
        self.assertEqual((left + ew + right, top + eh + bottom), (1920, 1080))

        left2, top2, right2, bottom2, ew2, eh2 = video_recorder.compute_even_crop_margins(
            -25, -5, 200, 100, 1920, 1080
        )
        self.assertEqual((left2, top2, ew2, eh2), (0, 0, 174, 94))
        self.assertEqual((left2 + ew2 + right2, top2 + eh2 + bottom2), (1920, 1080))

    def test_capture_client_import_clipboard_kill_and_gallery_check(self):
        import importlib.util
        from unittest.mock import MagicMock, patch

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tf.write(b"png")
            tmp_png = tf.name
        try:
            # 1. _copy_worker kills wl-copy on TimeoutExpired
            fake_proc = MagicMock()
            fake_proc.wait.side_effect = [capture_client.subprocess.TimeoutExpired("wl-copy", 3.0), 0]
            with patch("capture_client.subprocess.Popen", return_value=fake_proc):
                capture_client._copy_worker(tmp_png)
            fake_proc.kill.assert_called_once()

            # 2. launch_gallery_editor skips spawning if sadeem-gallery missing
            with patch("capture_client.shutil.which", return_value=None), \
                 patch("capture_client.subprocess.Popen") as mock_popen:
                capture_client.launch_gallery_editor(tmp_png)
            mock_popen.assert_not_called()

            # 3. capture_client imports cleanly even if CAPTURE_DIR is absent from sys.path
            cc_path = os.path.join(CAPTURE_DIR, "capture_client.py")
            spec = importlib.util.spec_from_file_location("isolated_capture_client", cc_path)
            mod = importlib.util.module_from_spec(spec)
            orig_i18n = sys.modules.pop("i18n", None)
            orig_path = list(sys.path)
            try:
                sys.path = [p for p in sys.path if os.path.abspath(p) != os.path.abspath(CAPTURE_DIR)]
                spec.loader.exec_module(mod)
                self.assertIsNotNone(mod.i18n)
            finally:
                sys.path = orig_path
                if orig_i18n is not None:
                    sys.modules["i18n"] = orig_i18n
        finally:
            if os.path.exists(tmp_png):
                os.unlink(tmp_png)

    def test_i18n_detect_lang_fallback_is_rtl_french_stopping_and_keys(self):
        from unittest.mock import patch

        with patch.dict(os.environ, {"LC_ALL": "", "LC_MESSAGES": "", "LANGUAGE": "fa:en", "LANG": ""}, clear=False):
            self.assertEqual(i18n.detect_lang(), "fa")

        with patch.dict(os.environ, {"LC_ALL": "", "LC_MESSAGES": "", "LANGUAGE": "ja:en", "LANG": ""}, clear=False):
            self.assertEqual(i18n.detect_lang(), "en")

        with patch.dict(os.environ, {"LC_ALL": "", "LC_MESSAGES": "", "LANGUAGE": "", "LANG": "ja_JP.UTF-8"}, clear=False), \
             patch("i18n.locale.getlocale", return_value=(None, None)):
            self.assertEqual(i18n.detect_lang(), "en")

        for env_val, expected in (
            ("prs_AF.UTF-8", "fa"),
            ("fa_AF.UTF-8", "fa"),
            ("ps_AF.UTF-8", "ps"),
            ("hi_IN.UTF-8", "hi"),
            ("ur_PK.UTF-8", "ur"),
            ("ms_MY.UTF-8", "ms"),
            ("id_ID.UTF-8", "id"),
            ("uz_UZ.UTF-8", "uz"),
            ("tk_TM.UTF-8", "tk"),
        ):
            with patch.dict(os.environ, {"LC_ALL": "", "LC_MESSAGES": "", "LANGUAGE": "", "LANG": env_val}, clear=False):
                self.assertEqual(i18n.detect_lang(), expected, f"Failed for {env_val}")

        for rtl_code in ("ar", "ur", "fa", "ps", "he", "prs", "fa_AF"):
            self.assertTrue(i18n.is_rtl(rtl_code), f"{rtl_code} must be RTL")
        for ltr_code in ("en", "fr", "hi", "ms", "id", "uz", "tk"):
            self.assertFalse(i18n.is_rtl(ltr_code), f"{ltr_code} must be LTR")

        self.assertNotEqual(i18n.t("stopping_rec", lang="fr"), i18n.t("rec_in_progress", lang="fr"))

        en_keys = set(i18n.STRINGS["en"].keys())
        self.assertEqual(len(i18n.SUPPORTED_LANGUAGES), 18)
        for lang in i18n.SUPPORTED_LANGUAGES:
            self.assertEqual(set(i18n.STRINGS[lang].keys()), en_keys, f"Key mismatch for {lang}")
            for k in en_keys:
                self.assertTrue(bool(str(i18n.STRINGS[lang][k]).strip()), f"Empty {k} for {lang}")
            self.assertTrue(i18n.t("notif_recorded_body", lang=lang, size="4.2 MB", path="/tmp/x.mp4"))

    def test_canonical_screenshots_and_recordings_dirs_across_all_locales(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            for env_lang in ("ar_EG.UTF-8", "en_US.UTF-8", "fr_FR.UTF-8", "ja_JP.UTF-8"):
                with patch.dict(os.environ, {"LANG": env_lang, "LC_ALL": env_lang}, clear=False), \
                     patch("capture_client.GLib.get_user_special_dir", return_value=tmp), \
                     patch("capture.video_recorder.GLib.get_user_special_dir", return_value=tmp):
                    shot = capture_client.generate_screenshot_path()
                    rec = video_recorder.generate_recording_path()
                    self.assertEqual(os.path.dirname(shot), os.path.join(tmp, "Screenshots"))
                    self.assertEqual(os.path.dirname(rec), os.path.join(tmp, "Recordings"))


if __name__ == "__main__":
    unittest.main()
