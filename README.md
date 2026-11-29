# Sadeem Capture

On-demand Wayland screen recorder and capture backend built on `xdg-desktop-portal` ScreenCast, **PipeWire**, **GStreamer**, and **FFmpeg**.

## Features

- Zero-copy DMA-BUF (`memory:DMABuf`) hardware VA-API recording with automatic software fallback
- Even-dimension alignment probes preventing chroma shift or green border artifacts on arbitrary regions
- Safe SIGTERM/SIGINT MKV finalization and FFmpeg transmuxing to MP4
- Cross-desktop `org.freedesktop.portal.ScreenCast` session handling (GNOME and KDE Plasma) with safe `try/except` D-Bus guards when `org.sadeem.CaptureHelper` or `org.gnome.Shell.Screenshot` is unavailable

## Installation on Fedora

```bash
sudo dnf install https://github.com/saifdiv432/sadeem-capture/releases/latest/download/sadeem-capture-latest.noarch.rpm
```

Or pin `v1.0.0`:

```bash
sudo dnf install https://github.com/saifdiv432/sadeem-capture/releases/download/v1.0.0/sadeem-capture-1.0.0-1.noarch.rpm
```

## License

GNU General Public License v3.0 or later — see [LICENSE](LICENSE).
