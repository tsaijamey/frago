//! Thin client over Frago's unified diagnostics (`GET /api/init/diagnostics` / `frago doctor --json`)
//! and user-level autostart (`GET/PUT /api/system/autostart` / `frago autostart`).

use crate::bootstrap::discover_live_server;
use crate::paths::{build_augmented_path, resolve_frago_invocation};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::process::{Command, Stdio};
use std::time::Duration;

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AutostartState {
    pub supported: bool,
    pub enabled: bool,
    pub platform: String,
    pub config_path: Option<String>,
    pub message: Option<String>,
}

fn configure_cmd(cmd: &mut Command) {
    cmd.env("PATH", build_augmented_path());
    cmd.stdin(Stdio::null());
    #[cfg(target_os = "windows")]
    {
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
}

/// Fetch unified diagnostics from running server HTTP API first, falling back to `frago doctor --json`.
pub fn run_doctor_snapshot() -> Value {
    if let Some((url, _)) = discover_live_server() {
        if let Ok(client) = reqwest::blocking::Client::builder()
            .timeout(Duration::from_secs(5))
            .no_proxy()
            .build()
        {
            if let Ok(resp) = client
                .get(format!("{}/api/init/diagnostics", url.trim_end_matches('/')))
                .send()
            {
                if resp.status().is_success() {
                    if let Ok(val) = resp.json::<Value>() {
                        return val;
                    }
                }
            }
        }
    }

    if let Some((program, args)) = resolve_frago_invocation(&["doctor", "--json"]) {
        let mut cmd = Command::new(&program);
        configure_cmd(&mut cmd);
        cmd.args(&args);
        if let Ok(out) = cmd.output() {
            if out.status.success() {
                if let Ok(val) = serde_json::from_slice::<Value>(&out.stdout) {
                    return val;
                }
            }
        }
    }

    json!({
        "schema_version": 1,
        "overall_status": "error",
        "ready_for_first_run": false,
        "issues": [
            {
                "code": "FRAGO_CLI_UNAVAILABLE",
                "severity": "error",
                "summary": "Frago 运行时尚未就绪，无法调用 frago doctor。",
                "remediation": "请先完成底座安装（uv + Python 3.13 + frago-cli）后重试。"
            }
        ]
    })
}

/// Query user-level autostart state via HTTP API or CLI fallback.
pub fn query_autostart() -> AutostartState {
    if let Some((url, _)) = discover_live_server() {
        if let Ok(client) = reqwest::blocking::Client::builder()
            .timeout(Duration::from_secs(3))
            .no_proxy()
            .build()
        {
            if let Ok(resp) = client
                .get(format!("{}/api/system/autostart", url.trim_end_matches('/')))
                .send()
            {
                if resp.status().is_success() {
                    if let Ok(v) = resp.json::<Value>() {
                        return AutostartState {
                            supported: v["supported"].as_bool().unwrap_or(true),
                            enabled: v["enabled"].as_bool().unwrap_or(false),
                            platform: v["platform"].as_str().unwrap_or("").to_string(),
                            config_path: v["config_path"].as_str().map(|s| s.to_string()),
                            message: v["error"].as_str().map(|s| s.to_string()),
                        };
                    }
                }
            }
        }
    }

    if let Some((program, args)) = resolve_frago_invocation(&["autostart", "status"]) {
        let mut cmd = Command::new(&program);
        configure_cmd(&mut cmd);
        cmd.args(&args);
        if let Ok(out) = cmd.output() {
            let text = String::from_utf8_lossy(&out.stdout);
            let enabled = text.to_lowercase().contains("enabled");
            return AutostartState {
                supported: out.status.success(),
                enabled,
                platform: std::env::consts::OS.to_string(),
                config_path: None,
                message: None,
            };
        }
    }

    AutostartState {
        supported: false,
        enabled: false,
        platform: std::env::consts::OS.to_string(),
        config_path: None,
        message: Some("frago CLI not available".to_string()),
    }
}

/// Toggle user-level autostart via HTTP API or CLI fallback.
pub fn set_autostart(enabled: bool) -> AutostartState {
    if let Some((url, _)) = discover_live_server() {
        if let Ok(client) = reqwest::blocking::Client::builder()
            .timeout(Duration::from_secs(5))
            .no_proxy()
            .build()
        {
            if let Ok(resp) = client
                .put(format!("{}/api/system/autostart", url.trim_end_matches('/')))
                .json(&json!({ "enabled": enabled }))
                .send()
            {
                if resp.status().is_success() {
                    if let Ok(v) = resp.json::<Value>() {
                        return AutostartState {
                            supported: v["supported"].as_bool().unwrap_or(true),
                            enabled: v["enabled"].as_bool().unwrap_or(enabled),
                            platform: v["platform"].as_str().unwrap_or("").to_string(),
                            config_path: v["config_path"].as_str().map(|s| s.to_string()),
                            message: v["message"].as_str().map(|s| s.to_string()),
                        };
                    }
                }
            }
        }
    }

    let action = if enabled { "enable" } else { "disable" };
    if let Some((program, args)) = resolve_frago_invocation(&["autostart", action]) {
        let mut cmd = Command::new(&program);
        configure_cmd(&mut cmd);
        cmd.args(&args);
        if let Ok(out) = cmd.output() {
            let msg = if out.status.success() {
                String::from_utf8_lossy(&out.stdout).trim().to_string()
            } else {
                String::from_utf8_lossy(&out.stderr).trim().to_string()
            };
            return AutostartState {
                supported: true,
                enabled: out.status.success() && enabled,
                platform: std::env::consts::OS.to_string(),
                config_path: None,
                message: Some(msg),
            };
        }
    }

    AutostartState {
        supported: false,
        enabled: false,
        platform: std::env::consts::OS.to_string(),
        config_path: None,
        message: Some("Unable to toggle autostart: frago CLI unavailable".to_string()),
    }
}
