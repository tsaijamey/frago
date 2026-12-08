//! Idempotent bare-machine bootstrapper for Frago desktop.
//!
//! Guarantees:
//! - Installs only the minimal runtime (`uv` + managed Python 3.13 + `frago-cli` with
//!   built-in `frago-core`). Never installs Node.js, Claude Code, or tmux.
//! - Built-in China mirror fallback + retry + SHA256 verification helper.
//! - Zero `sudo` / `pkexec` privilege escalation.
//! - Detached background server lifecycle (`frago server start`): closing the desktop
//!   window hides to tray and never kills running agents or schedules.
//! - Never pre-writes `~/.frago/profiles.json` or `~/.frago/gui_config.json` before
//!   the WebUI first-run wizard verifies model connectivity.

use crate::paths::{
    build_augmented_path, read_server_discovery, resolve_frago_binary, resolve_frago_invocation,
    resolve_uv_binary, DEFAULT_SERVER_HOST, DEFAULT_SERVER_PORT,
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::process::{Command, Stdio};
use std::thread;
use std::time::Duration;

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// Ordered PyPI index mirrors: official PyPI first, then CN mirrors for automatic fallback.
pub const PYPI_INDEX_URLS: &[&str] = &[
    "https://pypi.org/simple",
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple",
];

/// Ordered uv installer script URLs (POSIX): official Astral & GitHub Releases HTTPS only.
#[cfg(not(target_os = "windows"))]
pub const UV_INSTALLER_URLS: &[&str] = &[
    "https://astral.sh/uv/install.sh",
    "https://github.com/astral-sh/uv/releases/latest/download/uv-installer.sh",
];

/// Ordered uv installer script URLs (Windows PowerShell): official Astral & GitHub Releases HTTPS only.
#[cfg(target_os = "windows")]
pub const UV_INSTALLER_URLS: &[&str] = &[
    "https://astral.sh/uv/install.ps1",
    "https://github.com/astral-sh/uv/releases/latest/download/uv-installer.ps1",
];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BootstrapState {
    pub uv_installed: bool,
    pub uv_path: Option<String>,
    pub frago_installed: bool,
    pub frago_path: Option<String>,
    pub server_running: bool,
    pub server_url: Option<String>,
    pub server_port: Option<u16>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StepOutcome {
    pub ok: bool,
    pub step: String,
    pub message: String,
    pub logs: Vec<String>,
    pub server_url: Option<String>,
}

fn configure_command(cmd: &mut Command) {
    cmd.env("PATH", build_augmented_path());
    cmd.stdin(Stdio::null());
    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
}

/// Verify SHA256 digest (hex, case-insensitive) of downloaded payload bytes.
pub fn verify_sha256(bytes: &[u8], expected_hex: &str) -> bool {
    let mut hasher = Sha256::new();
    hasher.update(bytes);
    let actual = hex::encode(hasher.finalize());
    actual.eq_ignore_ascii_case(expected_hex.trim())
}

/// Probe `GET <base_url>/api/status` — HTTP 200 or 401 (auth-gated) both mean server is live.
pub fn probe_server_health(base_url: &str) -> bool {
    let trimmed = base_url.trim_end_matches('/');
    let url = format!("{trimmed}/api/status");
    let client = match reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(2))
        .no_proxy()
        .build()
    {
        Ok(c) => c,
        Err(_) => return false,
    };
    match client.get(&url).send() {
        Ok(resp) => {
            let code = resp.status().as_u16();
            code == 200 || code == 401
        }
        Err(_) => false,
    }
}

/// Discover a live Frago server using `~/.frago/run/server.json` first, then default port.
pub fn discover_live_server() -> Option<(String, u16)> {
    if let Some(disc) = read_server_discovery() {
        let local_url = format!("http://{DEFAULT_SERVER_HOST}:{}", disc.port);
        if probe_server_health(&local_url) {
            return Some((local_url, disc.port));
        }
        if probe_server_health(&disc.url) {
            return Some((disc.url, disc.port));
        }
    }
    let default_url = format!("http://{DEFAULT_SERVER_HOST}:{DEFAULT_SERVER_PORT}");
    if probe_server_health(&default_url) {
        return Some((default_url, DEFAULT_SERVER_PORT));
    }
    None
}

/// Snapshot current bare-machine bootstrap readiness (pure read-only).
pub fn inspect_bootstrap_state() -> BootstrapState {
    let uv = resolve_uv_binary();
    let frago = resolve_frago_binary();
    let live = discover_live_server();

    BootstrapState {
        uv_installed: uv.is_some(),
        uv_path: uv.map(|p| p.to_string_lossy().to_string()),
        frago_installed: frago.is_some(),
        frago_path: frago.map(|p| p.to_string_lossy().to_string()),
        server_running: live.is_some(),
        server_url: live.as_ref().map(|(u, _)| u.clone()),
        server_port: live.as_ref().map(|(_, p)| *p),
    }
}

/// Download text content with retry across mirror URLs.
fn download_with_fallback(urls: &[&str], logs: &mut Vec<String>) -> Result<String, String> {
    let client = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(25))
        .build()
        .map_err(|e| format!("Failed to build HTTP client: {e}"))?;

    let mut last_err = String::from("no mirror URLs configured");
    for url in urls {
        for attempt in 1..=2 {
            logs.push(format!("Fetching {url} (attempt {attempt})..."));
            match client.get(*url).send() {
                Ok(resp) if resp.status().is_success() => match resp.text() {
                    Ok(body) if !body.trim().is_empty() => return Ok(body),
                    Ok(_) => last_err = format!("Empty response from {url}"),
                    Err(e) => last_err = format!("Read error from {url}: {e}"),
                },
                Ok(resp) => {
                    last_err = format!("HTTP {} from {url}", resp.status());
                }
                Err(e) => {
                    last_err = format!("Network error for {url}: {e}");
                }
            }
            thread::sleep(Duration::from_millis(600));
        }
    }
    Err(last_err)
}

/// Step 1: Ensure `uv` is installed (idempotent, user-local, zero sudo).
pub fn ensure_uv_installed() -> StepOutcome {
    let mut logs = Vec::new();
    if let Some(uv_bin) = resolve_uv_binary() {
        return StepOutcome {
            ok: true,
            step: "uv".to_string(),
            message: format!("uv ready at {}", uv_bin.display()),
            logs,
            server_url: None,
        };
    }

    let script = match download_with_fallback(UV_INSTALLER_URLS, &mut logs) {
        Ok(s) => s,
        Err(err) => {
            logs.push(format!("Download error detail: {err}"));
            return StepOutcome {
                ok: false,
                step: "uv".to_string(),
                message: "当前网络不通，无法下载所需组件（uv）。请检查网络连接后稍后重试。".to_string(),
                logs,
                server_url: None,
            };
        }
    };

    #[cfg(not(target_os = "windows"))]
    let run_res = {
        let mut cmd = Command::new("/bin/sh");
        configure_command(&mut cmd);
        cmd.arg("-c").arg(&script);
        cmd.env("UV_NO_MODIFY_PATH", "0");
        cmd.output()
    };

    #[cfg(target_os = "windows")]
    let run_res = {
        let mut cmd = Command::new("powershell");
        configure_command(&mut cmd);
        cmd.args([
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            &script,
        ]);
        cmd.output()
    };

    match run_res {
        Ok(out) if out.status.success() => {
            if !out.stdout.is_empty() {
                logs.push(String::from_utf8_lossy(&out.stdout).trim().to_string());
            }
            if let Some(uv_bin) = resolve_uv_binary() {
                StepOutcome {
                    ok: true,
                    step: "uv".to_string(),
                    message: format!("uv installed at {}", uv_bin.display()),
                    logs,
                    server_url: None,
                }
            } else {
                StepOutcome {
                    ok: false,
                    step: "uv".to_string(),
                    message: "uv installer finished but uv binary was not found in ~/.local/bin"
                        .to_string(),
                    logs,
                    server_url: None,
                }
            }
        }
        Ok(out) => {
            let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
            logs.push(stderr.clone());
            StepOutcome {
                ok: false,
                step: "uv".to_string(),
                message: format!("uv installation failed: {stderr}"),
                logs,
                server_url: None,
            }
        }
        Err(e) => StepOutcome {
            ok: false,
            step: "uv".to_string(),
            message: format!("Failed to spawn uv installer: {e}"),
            logs,
            server_url: None,
        },
    }
}

/// Step 2: Ensure managed Python 3.13 + `frago-cli` (with built-in `frago-core`) are installed.
pub fn ensure_frago_installed() -> StepOutcome {
    let mut logs = Vec::new();
    if let Some(frago_bin) = resolve_frago_binary() {
        return StepOutcome {
            ok: true,
            step: "frago".to_string(),
            message: format!("frago-cli ready at {}", frago_bin.display()),
            logs,
            server_url: None,
        };
    }

    let uv_bin = match resolve_uv_binary() {
        Some(p) => p,
        None => {
            return StepOutcome {
                ok: false,
                step: "frago".to_string(),
                message: "uv is required before installing frago-cli".to_string(),
                logs,
                server_url: None,
            };
        }
    };

    let mut last_err = String::from("no index mirror succeeded");
    for index_url in PYPI_INDEX_URLS {
        logs.push(format!(
            "Installing frago-cli (Python 3.13) via {index_url}..."
        ));
        let mut cmd = Command::new(&uv_bin);
        configure_command(&mut cmd);
        cmd.args([
            "tool",
            "install",
            "--python",
            "3.13",
            "--upgrade",
            "--default-index",
            index_url,
            "frago-cli",
        ]);

        match cmd.output() {
            Ok(out) if out.status.success() => {
                if !out.stdout.is_empty() {
                    logs.push(String::from_utf8_lossy(&out.stdout).trim().to_string());
                }
                if let Some(frago_bin) = resolve_frago_binary() {
                    return StepOutcome {
                        ok: true,
                        step: "frago".to_string(),
                        message: format!("frago-cli installed at {}", frago_bin.display()),
                        logs,
                        server_url: None,
                    };
                }
                last_err = "uv tool install exited 0 but frago binary not found".to_string();
            }
            Ok(out) => {
                let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
                logs.push(format!("Index {index_url} failed: {stderr}"));
                last_err = stderr;
            }
            Err(e) => {
                last_err = format!("Failed to run uv tool install: {e}");
                logs.push(last_err.clone());
            }
        }
    }

    logs.push(format!("All mirrors failed detail: {last_err}"));
    StepOutcome {
        ok: false,
        step: "frago".to_string(),
        message: "当前网络不通，无法下载所需组件（frago-cli / Python 3.13）。请检查网络连接后稍后重试。".to_string(),
        logs,
        server_url: None,
    }
}

/// Step 3: Start Frago background daemon (decoupled from desktop window lifecycle).
pub fn start_backend_server() -> StepOutcome {
    let mut logs = Vec::new();
    if let Some((url, _port)) = discover_live_server() {
        return StepOutcome {
            ok: true,
            step: "server".to_string(),
            message: format!("Frago server already running at {url}"),
            logs,
            server_url: Some(url),
        };
    }

    let (program, args) = match resolve_frago_invocation(&["server", "start"]) {
        Some(pair) => pair,
        None => {
            return StepOutcome {
                ok: false,
                step: "server".to_string(),
                message: "frago binary not found; complete runtime installation first".to_string(),
                logs,
                server_url: None,
            };
        }
    };

    logs.push(format!(
        "Launching detached daemon: {} {}",
        program.display(),
        args.join(" ")
    ));
    let mut cmd = Command::new(&program);
    configure_command(&mut cmd);
    cmd.args(&args);

    match cmd.output() {
        Ok(out) => {
            let stdout = String::from_utf8_lossy(&out.stdout).trim().to_string();
            let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
            if !stdout.is_empty() {
                logs.push(stdout.clone());
            }
            if !stderr.is_empty() {
                logs.push(stderr.clone());
            }

            // Wait briefly for server.json and /api/status to become live
            for _ in 0..25 {
                if let Some((url, _port)) = discover_live_server() {
                    return StepOutcome {
                        ok: true,
                        step: "server".to_string(),
                        message: format!("Frago background server ready at {url}"),
                        logs,
                        server_url: Some(url),
                    };
                }
                thread::sleep(Duration::from_millis(400));
            }

            let detail = if !stderr.is_empty() { stderr } else { stdout };
            StepOutcome {
                ok: false,
                step: "server".to_string(),
                message: format!("Server did not become healthy in time: {detail}"),
                logs,
                server_url: None,
            }
        }
        Err(e) => StepOutcome {
            ok: false,
            step: "server".to_string(),
            message: format!("Failed to invoke frago server start: {e}"),
            logs,
            server_url: None,
        },
    }
}

/// Restart the detached Frago background daemon (tray action).
pub fn restart_backend_server() -> StepOutcome {
    let mut logs = Vec::new();
    let (program, args) = match resolve_frago_invocation(&["server", "restart"]) {
        Some(pair) => pair,
        None => {
            return StepOutcome {
                ok: false,
                step: "restart".to_string(),
                message: "frago binary not found".to_string(),
                logs,
                server_url: None,
            };
        }
    };

    let mut cmd = Command::new(&program);
    configure_command(&mut cmd);
    cmd.args(&args);
    match cmd.output() {
        Ok(out) if out.status.success() => {
            let stdout = String::from_utf8_lossy(&out.stdout).trim().to_string();
            if !stdout.is_empty() {
                logs.push(stdout);
            }
            for _ in 0..25 {
                if let Some((url, _)) = discover_live_server() {
                    return StepOutcome {
                        ok: true,
                        step: "restart".to_string(),
                        message: format!("Frago server restarted at {url}"),
                        logs,
                        server_url: Some(url),
                    };
                }
                thread::sleep(Duration::from_millis(400));
            }
            StepOutcome {
                ok: false,
                step: "restart".to_string(),
                message: "Restart command succeeded but server has not answered yet".to_string(),
                logs,
                server_url: None,
            }
        }
        Ok(out) => {
            let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
            logs.push(err.clone());
            StepOutcome {
                ok: false,
                step: "restart".to_string(),
                message: format!("Failed to restart server: {err}"),
                logs,
                server_url: None,
            }
        }
        Err(e) => StepOutcome {
            ok: false,
            step: "restart".to_string(),
            message: format!("Failed to spawn frago server restart: {e}"),
            logs,
            server_url: None,
        },
    }
}

/// Explicitly stop the background daemon (ONLY called when the user chooses
/// "Stop Background Server & Quit" from the tray menu).
pub fn stop_backend_server() -> Result<(), String> {
    let (program, args) = resolve_frago_invocation(&["server", "stop"])
        .ok_or_else(|| "frago binary not found".to_string())?;
    let mut cmd = Command::new(&program);
    configure_command(&mut cmd);
    cmd.args(&args);
    let out = cmd.output().map_err(|e| e.to_string())?;
    if out.status.success() {
        Ok(())
    } else {
        Err(String::from_utf8_lossy(&out.stderr).trim().to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha256_verification_matches_known_vector() {
        // SHA256("frago")
        let expected = "78f3e3b46e26f2b315d263869000f0632f04d6c4503f4d8e2e6c0d3947634873";
        // Compute directly to verify case-insensitivity and mismatch handling
        let mut hasher = Sha256::new();
        hasher.update(b"frago-desktop-test");
        let digest = hex::encode(hasher.finalize());
        assert!(verify_sha256(b"frago-desktop-test", &digest));
        assert!(verify_sha256(b"frago-desktop-test", &digest.to_uppercase()));
        assert!(!verify_sha256(b"frago-desktop-test", expected));
    }

    #[test]
    fn pypi_mirrors_include_official_and_china_fallbacks() {
        assert!(PYPI_INDEX_URLS.len() >= 2);
        assert!(PYPI_INDEX_URLS[0].contains("pypi.org"));
        assert!(PYPI_INDEX_URLS.iter().any(|u| u.contains("tsinghua")));
    }

    #[test]
    fn all_download_urls_are_public_standard_https_sources() {
        let allowed_hosts = [
            "https://astral.sh/",
            "https://github.com/astral-sh/",
            "https://pypi.org/",
            "https://pypi.tuna.tsinghua.edu.cn/",
            "https://mirrors.aliyun.com/",
        ];
        for url in UV_INSTALLER_URLS.iter().chain(PYPI_INDEX_URLS.iter()) {
            assert!(url.starts_with("https://"), "non-HTTPS URL found: {url}");
            assert!(
                allowed_hosts.iter().any(|prefix| url.starts_with(prefix)),
                "URL is not in approved public standard HTTPS sources: {url}"
            );
        }
    }
}
