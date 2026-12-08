//! Native system tray for Frago desktop.
//!
//! Closing the main window only hides it to the tray; the background server keeps
//! running uninterrupted. The user can explicitly choose "Stop Server & Quit" here.

use crate::bootstrap::{discover_live_server, restart_backend_server, stop_backend_server};
use crate::doctor::{query_autostart, set_autostart};
use crate::paths::frago_home_dir;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, Runtime};
use tauri_plugin_opener::OpenerExt;

pub const MENU_OPEN: &str = "open_cockpit";
pub const MENU_RESTART: &str = "restart_server";
pub const MENU_AUTOSTART: &str = "toggle_autostart";
pub const MENU_DIAGNOSTICS: &str = "open_diagnostics";
pub const MENU_LOGS: &str = "open_logs_dir";
pub const MENU_HIDE: &str = "hide_window";
pub const MENU_QUIT_ALL: &str = "quit_all";

pub fn show_main_window<R: Runtime>(app: &AppHandle<R>) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

pub fn navigate_to_server_or_bootstrap<R: Runtime>(app: &AppHandle<R>) {
    if let Some(window) = app.get_webview_window("main") {
        if let Some((url, _)) = discover_live_server() {
            if let Ok(parsed) = url.parse() {
                let _ = window.navigate(parsed);
            }
        }
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

pub fn setup_tray<R: Runtime>(app: &tauri::App<R>) -> tauri::Result<()> {
    let autostart_enabled = query_autostart().enabled;

    let open_item = MenuItem::with_id(app, MENU_OPEN, "Open Frago Cockpit", true, None::<&str>)?;
    let restart_item =
        MenuItem::with_id(app, MENU_RESTART, "Restart Background Server", true, None::<&str>)?;
    let autostart_item = CheckMenuItem::with_id(
        app,
        MENU_AUTOSTART,
        "Start on Login",
        true,
        autostart_enabled,
        None::<&str>,
    )?;
    let diag_item =
        MenuItem::with_id(app, MENU_DIAGNOSTICS, "Run Environment Diagnostics", true, None::<&str>)?;
    let logs_item = MenuItem::with_id(app, MENU_LOGS, "Open Logs Folder (~/.frago)", true, None::<&str>)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let hide_item =
        MenuItem::with_id(app, MENU_HIDE, "Hide Window (Keep Server Running)", true, None::<&str>)?;
    let quit_all_item =
        MenuItem::with_id(app, MENU_QUIT_ALL, "Stop Server && Quit", true, None::<&str>)?;

    let menu = Menu::with_items(
        app,
        &[
            &open_item,
            &restart_item,
            &autostart_item,
            &diag_item,
            &logs_item,
            &sep1,
            &hide_item,
            &quit_all_item,
        ],
    )?;

    let autostart_handle = autostart_item.clone();

    let mut builder = TrayIconBuilder::with_id("frago-tray")
        .menu(&menu)
        .tooltip("Frago — Running in background")
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        })
        .on_menu_event(move |app, event| match event.id.as_ref() {
            MENU_OPEN => {
                navigate_to_server_or_bootstrap(app);
            }
            MENU_RESTART => {
                let app_handle = app.clone();
                std::thread::spawn(move || {
                    let outcome = restart_backend_server();
                    if outcome.ok {
                        navigate_to_server_or_bootstrap(&app_handle);
                    }
                });
            }
            MENU_AUTOSTART => {
                let target = autostart_handle.is_checked().unwrap_or(false);
                let item_clone = autostart_handle.clone();
                std::thread::spawn(move || {
                    let result = set_autostart(target);
                    let _ = item_clone.set_checked(result.enabled);
                });
            }
            MENU_DIAGNOSTICS => {
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.eval("window.location.href = 'index.html?view=doctor';");
                    let _ = window.show();
                    let _ = window.set_focus();
                }
            }
            MENU_LOGS => {
                let dir = frago_home_dir();
                let _ = std::fs::create_dir_all(&dir);
                let _ = app
                    .opener()
                    .open_path(dir.to_string_lossy().to_string(), None::<&str>);
            }
            MENU_HIDE => {
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.hide();
                }
            }
            MENU_QUIT_ALL => {
                let app_handle = app.clone();
                std::thread::spawn(move || {
                    let _ = stop_backend_server();
                    app_handle.exit(0);
                });
            }
            _ => {}
        });

    if let Some(icon) = app.default_window_icon() {
        builder = builder.icon(icon.clone());
    }

    builder.build(app)?;
    Ok(())
}
