//! Frago Tauri v2 desktop shell library entry.

pub mod bootstrap;
pub mod doctor;
pub mod paths;
pub mod tray;

use crate::bootstrap::{
    discover_live_server, ensure_frago_installed, ensure_uv_installed, inspect_bootstrap_state,
    restart_backend_server, start_backend_server, stop_backend_server, BootstrapState, StepOutcome,
};
use crate::doctor::{query_autostart, run_doctor_snapshot, set_autostart, AutostartState};
use crate::paths::frago_home_dir;
use serde_json::Value;
use tauri::{AppHandle, WindowEvent};
use tauri_plugin_opener::OpenerExt;

#[tauri::command]
async fn get_bootstrap_state() -> BootstrapState {
    tauri::async_runtime::spawn_blocking(inspect_bootstrap_state)
        .await
        .unwrap_or(BootstrapState {
            uv_installed: false,
            uv_path: None,
            frago_installed: false,
            frago_path: None,
            server_running: false,
            server_url: None,
            server_port: None,
        })
}

#[tauri::command]
async fn run_bootstrap_step(step: String) -> StepOutcome {
    tauri::async_runtime::spawn_blocking(move || match step.as_str() {
        "uv" => ensure_uv_installed(),
        "frago" => ensure_frago_installed(),
        "server" => start_backend_server(),
        "restart" => restart_backend_server(),
        other => StepOutcome {
            ok: false,
            step: other.to_string(),
            message: format!("Unknown bootstrap step: {other}"),
            logs: Vec::new(),
            server_url: None,
        },
    })
    .await
    .unwrap_or_else(|e| StepOutcome {
        ok: false,
        step: "internal".to_string(),
        message: format!("Task join error: {e}"),
        logs: Vec::new(),
        server_url: None,
    })
}

#[tauri::command]
async fn discover_server() -> Option<String> {
    tauri::async_runtime::spawn_blocking(|| discover_live_server().map(|(url, _)| url))
        .await
        .ok()
        .flatten()
}

#[tauri::command]
async fn run_doctor() -> Value {
    tauri::async_runtime::spawn_blocking(run_doctor_snapshot)
        .await
        .unwrap_or_else(|_| serde_json::json!({ "overall_status": "error", "issues": [] }))
}

#[tauri::command]
async fn get_autostart_status() -> AutostartState {
    tauri::async_runtime::spawn_blocking(query_autostart)
        .await
        .unwrap_or(AutostartState {
            supported: false,
            enabled: false,
            platform: std::env::consts::OS.to_string(),
            config_path: None,
            message: None,
        })
}

#[tauri::command]
async fn update_autostart(enabled: bool) -> AutostartState {
    tauri::async_runtime::spawn_blocking(move || set_autostart(enabled))
        .await
        .unwrap_or(AutostartState {
            supported: false,
            enabled: false,
            platform: std::env::consts::OS.to_string(),
            config_path: None,
            message: Some("Failed to update autostart".to_string()),
        })
}

#[tauri::command]
fn open_logs_dir(app: AppHandle) -> Result<(), String> {
    let dir = frago_home_dir();
    let _ = std::fs::create_dir_all(&dir);
    app.opener()
        .open_path(dir.to_string_lossy().to_string(), None::<&str>)
        .map_err(|e| e.to_string())
}

#[tauri::command]
async fn quit_all(app: AppHandle) {
    let _ = tauri::async_runtime::spawn_blocking(stop_backend_server).await;
    app.exit(0);
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            // Secondary launch focuses the existing main window instead of spawning duplicates.
            tray::show_main_window(app);
        }))
        .setup(|app| {
            tray::setup_tray(app)?;
            Ok(())
        })
        .on_window_event(|window, event| {
            // Decouple background server from window lifecycle: closing hides to tray.
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .invoke_handler(tauri::generate_handler![
            get_bootstrap_state,
            run_bootstrap_step,
            discover_server,
            run_doctor,
            get_autostart_status,
            update_autostart,
            open_logs_dir,
            quit_all,
        ])
        .run(tauri::generate_context!())
        .expect("error while running Frago desktop application");
}
