//! Cross-platform absolute path resolution and server discovery (`~/.frago/run/server.json`).
//!
//! Desktop apps launched from macOS Finder/Spotlight, Linux `.desktop`, or Windows
//! Start Menu do NOT inherit the user's interactive shell PATH. Every lookup here
//! probes well-known absolute locations first so bare-machine launches never require
//! reopening a terminal.

use serde::{Deserialize, Serialize};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};

pub const DEFAULT_SERVER_PORT: u16 = 8093;
pub const DEFAULT_SERVER_HOST: &str = "127.0.0.1";

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ServerDiscovery {
    pub port: u16,
    pub pid: u32,
    #[serde(default)]
    pub host: Option<String>,
    #[serde(default)]
    pub version: Option<String>,
    pub url: String,
    #[serde(default)]
    pub started_at: Option<String>,
}

/// Return the user's home directory.
pub fn home_dir() -> Option<PathBuf> {
    dirs::home_dir()
}

/// Return `~/.frago`.
pub fn frago_home_dir() -> PathBuf {
    home_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join(".frago")
}

/// Return `~/.frago/run/server.json` (the single source of truth written by `frago server start`).
pub fn server_discovery_path() -> PathBuf {
    frago_home_dir().join("run").join("server.json")
}

/// Read and parse a `server.json` discovery file from an arbitrary path.
pub fn read_server_discovery_from(path: &Path) -> Option<ServerDiscovery> {
    let raw = fs::read_to_string(path).ok()?;
    let parsed: ServerDiscovery = serde_json::from_str(&raw).ok()?;
    if parsed.port == 0 || parsed.pid == 0 || parsed.url.trim().is_empty() {
        return None;
    }
    Some(parsed)
}

/// Read `~/.frago/run/server.json` if present and valid.
pub fn read_server_discovery() -> Option<ServerDiscovery> {
    read_server_discovery_from(&server_discovery_path())
}

/// Candidate bin directories across macOS, Linux, and Windows.
pub fn platform_bin_candidates() -> Vec<PathBuf> {
    let mut dirs_list: Vec<PathBuf> = Vec::new();
    if let Some(home) = home_dir() {
        dirs_list.push(home.join(".local").join("bin"));
        dirs_list.push(home.join(".cargo").join("bin"));
        #[cfg(target_os = "windows")]
        {
            if let Ok(local_app_data) = env::var("LOCALAPPDATA") {
                let base = PathBuf::from(local_app_data);
                dirs_list.push(base.join("uv").join("bin"));
                dirs_list.push(base.join("Programs").join("uv"));
            }
            if let Ok(user_profile) = env::var("USERPROFILE") {
                dirs_list.push(PathBuf::from(user_profile).join(".local").join("bin"));
            }
        }
    }

    #[cfg(target_os = "macos")]
    {
        dirs_list.push(PathBuf::from("/opt/homebrew/bin"));
        dirs_list.push(PathBuf::from("/usr/local/bin"));
        dirs_list.push(PathBuf::from("/usr/bin"));
        dirs_list.push(PathBuf::from("/bin"));
    }

    #[cfg(target_os = "linux")]
    {
        dirs_list.push(PathBuf::from("/usr/local/bin"));
        dirs_list.push(PathBuf::from("/usr/bin"));
        dirs_list.push(PathBuf::from("/bin"));
    }

    dirs_list
}

/// Build an augmented PATH string that combines well-known absolute locations with current PATH.
pub fn build_augmented_path() -> String {
    let sep = if cfg!(target_os = "windows") { ";" } else { ":" };
    let mut entries: Vec<String> = Vec::new();

    for cand in platform_bin_candidates() {
        let s = cand.to_string_lossy().to_string();
        if !s.is_empty() && !entries.contains(&s) {
            entries.push(s);
        }
    }

    if let Ok(existing) = env::var("PATH") {
        for part in existing.split(sep) {
            let trimmed = part.trim();
            if !trimmed.is_empty() && !entries.iter().any(|e| e == trimmed) {
                entries.push(trimmed.to_string());
            }
        }
    }

    entries.join(sep)
}

/// Resolve an executable by checking platform absolute directories first, then PATH.
pub fn resolve_binary(name: &str) -> Option<PathBuf> {
    let exe_name = if cfg!(target_os = "windows") && !name.ends_with(".exe") {
        format!("{name}.exe")
    } else {
        name.to_string()
    };

    for dir in platform_bin_candidates() {
        let candidate = dir.join(&exe_name);
        if candidate.is_file() {
            return Some(candidate);
        }
    }

    let sep = if cfg!(target_os = "windows") { ";" } else { ":" };
    if let Ok(path_var) = env::var("PATH") {
        for dir in path_var.split(sep) {
            if dir.trim().is_empty() {
                continue;
            }
            let candidate = Path::new(dir).join(&exe_name);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }

    None
}

pub fn resolve_uv_binary() -> Option<PathBuf> {
    resolve_binary("uv")
}

pub fn resolve_frago_binary() -> Option<PathBuf> {
    resolve_binary("frago")
}

/// On Windows, Smart App Control (SAC) can silently block the unsigned per-machine
/// `frago.exe` launcher generated by `uv tool install`. When available, invoke the
/// fixed Python interpreter inside the uv tool venv via `-m frago.cli.main` instead.
pub fn resolve_frago_invocation(subcommand_args: &[&str]) -> Option<(PathBuf, Vec<String>)> {
    #[cfg(target_os = "windows")]
    {
        if let Some(python) = resolve_windows_uv_tool_python() {
            let mut args = vec!["-m".to_string(), "frago.cli.main".to_string()];
            args.extend(subcommand_args.iter().map(|s| s.to_string()));
            return Some((python, args));
        }
    }

    let frago_bin = resolve_frago_binary()?;
    let args = subcommand_args.iter().map(|s| s.to_string()).collect();
    Some((frago_bin, args))
}

#[cfg(target_os = "windows")]
fn resolve_windows_uv_tool_python() -> Option<PathBuf> {
    let mut roots: Vec<PathBuf> = Vec::new();
    if let Ok(tool_dir) = env::var("UV_TOOL_DIR") {
        roots.push(PathBuf::from(tool_dir));
    }
    if let Ok(app_data) = env::var("APPDATA") {
        roots.push(PathBuf::from(app_data).join("uv").join("tools"));
    }
    if let Some(home) = home_dir() {
        roots.push(home.join(".local").join("share").join("uv").join("tools"));
    }
    for root in roots {
        for exe in ["pythonw.exe", "python.exe"] {
            let candidate = root.join("frago-cli").join("Scripts").join(exe);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn parse_valid_server_discovery_json() {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let tmp = env::temp_dir().join(format!("frago-discovery-test-{nanos}.json"));
        let content = r#"{
            "port": 8095,
            "pid": 12345,
            "host": "0.0.0.0",
            "version": "1.5.146",
            "url": "http://127.0.0.1:8095",
            "started_at": "2026-12-07T21:30:00Z"
        }"#;
        fs::write(&tmp, content).unwrap();

        let parsed = read_server_discovery_from(&tmp).expect("should parse valid discovery");
        assert_eq!(parsed.port, 8095);
        assert_eq!(parsed.pid, 12345);
        assert_eq!(parsed.url, "http://127.0.0.1:8095");
        assert_eq!(parsed.version.as_deref(), Some("1.5.146"));

        let _ = fs::remove_file(&tmp);
    }

    #[test]
    fn reject_corrupt_or_incomplete_server_discovery() {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let tmp = env::temp_dir().join(format!("frago-discovery-bad-{nanos}.json"));
        fs::write(&tmp, r#"{"port": 0, "pid": 0, "url": ""}"#).unwrap();
        assert!(read_server_discovery_from(&tmp).is_none());

        fs::write(&tmp, "not json").unwrap();
        assert!(read_server_discovery_from(&tmp).is_none());

        let _ = fs::remove_file(&tmp);
    }

    #[test]
    fn augmented_path_contains_local_bin() {
        let path = build_augmented_path();
        assert!(!path.is_empty());
        if let Some(home) = home_dir() {
            let expected = home.join(".local").join("bin").to_string_lossy().to_string();
            assert!(path.contains(&expected));
        }
    }
}
