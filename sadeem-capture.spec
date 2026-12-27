Name:           sadeem-capture
Version:        %{?pkg_version}%{!?pkg_version:1.0.5}
Release:        1
Summary:        Sadeem Capture — PipeWire & GStreamer DMA-BUF Screen Recorder and Capture Client
License:        GPL-3.0-or-later
URL:            https://github.com/saifdiv432/sadeem-capture
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch

Requires:       python3
Requires:       python3-gobject
Requires:       glib2
Requires:       gstreamer1
Requires:       gstreamer1-plugins-base
Requires:       gstreamer1-plugins-good
Requires:       gstreamer1-plugins-bad-free
Requires:       pipewire-gstreamer
Requires:       wl-clipboard
Requires:       hicolor-icon-theme
Requires:       (ffmpeg or ffmpeg-free)
Requires:       gstreamer1-plugin-libav
Recommends:     pulseaudio-utils
Recommends:     sadeem-gallery

%description
Sadeem Capture is the on-demand Wayland screen recorder and capture backend
for Sadeem OS, featuring xdg-desktop-portal ScreenCast negotiation, PipeWire
zero-copy DMA-BUF VA-API / hardware & software GStreamer encoding, MKV-to-MP4
FFmpeg remuxing, and safe D-Bus/Wayland fallbacks across GNOME and KDE Plasma.

%prep
%setup -q

%build
# Pure Python + shell launcher; no native compilation required.

%install
install -D -m 0755 usr/bin/sadeem-capture %{buildroot}%{_bindir}/sadeem-capture
install -D -m 0644 usr/share/applications/org.sadeem.Capture.desktop %{buildroot}%{_datadir}/applications/org.sadeem.Capture.desktop
install -D -m 0644 usr/share/icons/hicolor/scalable/apps/org.sadeem.Capture.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/org.sadeem.Capture.svg
ln -sfn org.sadeem.Capture.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/sadeem-capture.svg
install -d -m 0755 %{buildroot}%{_datadir}/sadeem-capture/capture
install -m 0755 usr/share/sadeem-capture/recorder.py %{buildroot}%{_datadir}/sadeem-capture/recorder.py
install -m 0644 usr/share/sadeem-capture/capture_client.py %{buildroot}%{_datadir}/sadeem-capture/capture_client.py
install -m 0644 usr/share/sadeem-capture/i18n.py %{buildroot}%{_datadir}/sadeem-capture/i18n.py
install -m 0644 usr/share/sadeem-capture/capture/*.py %{buildroot}%{_datadir}/sadeem-capture/capture/

%files
%license LICENSE
%doc README.md
%attr(0755,root,root) %{_bindir}/sadeem-capture
%{_datadir}/applications/org.sadeem.Capture.desktop
%{_datadir}/icons/hicolor/scalable/apps/org.sadeem.Capture.svg
%{_datadir}/icons/hicolor/scalable/apps/sadeem-capture.svg
%dir %{_datadir}/sadeem-capture
%dir %{_datadir}/sadeem-capture/capture
%attr(0755,root,root) %{_datadir}/sadeem-capture/recorder.py
%{_datadir}/sadeem-capture/capture_client.py
%{_datadir}/sadeem-capture/i18n.py
%{_datadir}/sadeem-capture/capture/*.py

%changelog
* Sun Dec 27 2026 Sadeem OS <saifdiv432@users.noreply.github.com> - 1.0.5-1
- Always reload XDG user-dirs cache and save to canonical Screenshots and Recordings subfolders across all locales to prevent duplicate localized folders on language switches

* Thu Dec 03 2026 Sadeem OS <saifdiv432@users.noreply.github.com> - 1.0.2-1
- Fix i18n.t(lang=...) parameter handling and Chinese recording filename prefix
- Use probed audio encoder and omit DMABuf/vapostproc when use_va_postproc=False
- Add Level 2 fallback in VideoRecorder, dup PipeWire fd, and close leaked portal sessions/timers
- Sanitize GStreamer mic/path inputs, raise FFmpeg remux timeout with atomic replace, use GLib.unix_signal_add, LC_ALL=C pactl, and unique screenshot names
- Add unit tests for i18n, audio encoder probing, DMABuf gating, mic sanitization, and pactl LC_ALL=C

* Sun Nov 29 2026 Sadeem OS <saifdiv432@users.noreply.github.com> - 1.0.0-1
- Initial standalone RPM release (v1.0.0) split from Sadeem OS
