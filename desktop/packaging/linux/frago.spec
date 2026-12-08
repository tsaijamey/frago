Name:           frago-desktop
Version:        1.5.146
Release:        1%{?dist}
Summary:        Frago Desktop Cockpit and Bare-Machine Launcher

License:        MIT
URL:            https://github.com/frago-ai/frago

Requires:       webkit2gtk4.1
Requires:       gtk3
Requires:       libayatana-appindicator-gtk3

%description
Lightweight Tauri v2 desktop launcher and system tray host for Frago.
Bootstraps uv, managed Python 3.13, and frago-cli (with built-in frago-core)
on first launch without requiring sudo/pkexec, Node.js, or external CLI agents.

%files
%{_bindir}/frago-desktop
%{_datadir}/applications/frago.desktop
%{_datadir}/icons/hicolor/128x128/apps/frago-desktop.png
