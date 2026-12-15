//! Opt-in headless E2E driver for verifying the real in-app updater end-to-end.
//!
//! Compiled only when `--features updater-e2e` is explicitly passed; completely
//! absent from standard and release builds. Activated at runtime only when
//! `--updater-e2e-config=<path>` (or `TRANSLATOR_UPDATER_E2E_CONFIG`) is set.

use std::{
    fs::{self, OpenOptions},
    io::Write,
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
    time::{Duration, Instant},
};

use serde::Deserialize;
use serde_json::json;
use tauri::Manager;
use tauri_plugin_updater::UpdaterExt;

const CONFIG_ARG_PREFIX: &str = "--updater-e2e-config=";
const CONFIG_ENV_VAR: &str = "TRANSLATOR_UPDATER_E2E_CONFIG";

#[derive(Debug, Clone, Deserialize)]
struct E2eConfig {
    report_path: PathBuf,
    mode: String,
    #[serde(default)]
    target_version: Option<String>,
    #[serde(default)]
    app_data_dir: Option<PathBuf>,
    #[serde(default)]
    sidecar_info_file: Option<PathBuf>,
    #[serde(default)]
    relaunched_sidecar_info_file: Option<PathBuf>,
    #[serde(default)]
    wait_before_install_file: Option<PathBuf>,
    #[serde(default)]
    wait_after_relaunch_file: Option<PathBuf>,
    #[serde(default = "default_true")]
    relaunch_after_install: bool,
    #[serde(default)]
    relaunch_via_main_thread_restart: bool,
}

fn default_true() -> bool {
    true
}

fn config_path_from_process() -> Option<PathBuf> {
    for arg in std::env::args().skip(1) {
        if let Some(value) = arg.strip_prefix(CONFIG_ARG_PREFIX) {
            if !value.trim().is_empty() {
                return Some(PathBuf::from(value.trim()));
            }
        }
    }
    std::env::var_os(CONFIG_ENV_VAR)
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)
}

fn load_config() -> Option<(PathBuf, E2eConfig)> {
    let path = config_path_from_process()?;
    let raw = fs::read_to_string(&path).ok()?;
    let config: E2eConfig = serde_json::from_str(&raw).ok()?;
    Some((path, config))
}

fn append_event(report_path: &Path, payload: serde_json::Value) {
    if let Some(parent) = report_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(mut file) = OpenOptions::new()
        .create(true)
        .append(true)
        .open(report_path)
    {
        let _ = writeln!(file, "{payload}");
        let _ = file.flush();
    }
}

fn write_json_atomic(path: &Path, payload: &serde_json::Value) {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let tmp = path.with_extension("tmp");
    if let Ok(mut file) = fs::File::create(&tmp) {
        let _ = file.write_all(payload.to_string().as_bytes());
        let _ = file.flush();
        let _ = fs::rename(&tmp, path);
    }
}

fn wait_for_file(path: &Path, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if path.is_file() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    path.is_file()
}

/// Apply isolated `TRANSLATOR_APP_DATA_DIR` and loopback `NO_PROXY` before
/// Tauri starts or spawns the sidecar.
///
/// On macOS, `tauri::process::restart` relaunches via LaunchServices
/// (`open -n -g <bundle> --args ...`), which forwards CLI arguments but not
/// shell environment variables. Reading `app_data_dir` from the config file
/// referenced by `--updater-e2e-config=<path>` keeps both the initial and
/// relaunched processes strictly isolated from real user data.
pub(crate) fn apply_early_env() {
    let Some((_, config)) = load_config() else {
        return;
    };
    if let Some(app_data_dir) = &config.app_data_dir {
        std::env::set_var("TRANSLATOR_APP_DATA_DIR", app_data_dir);
    }
    std::env::set_var("NO_PROXY", "127.0.0.1,localhost");
    std::env::set_var("no_proxy", "127.0.0.1,localhost");
}

/// Returns `true` if E2E mode is active and handled the sidecar startup failure
/// without popping a blocking GUI dialog.
pub(crate) fn handle_sidecar_failure(error: &str) -> bool {
    let Some((_, config)) = load_config() else {
        return false;
    };
    append_event(
        &config.report_path,
        json!({
            "event": "sidecar_start_failed",
            "pid": std::process::id(),
            "error": error,
        }),
    );
    true
}

pub(crate) fn maybe_start(app: tauri::AppHandle) {
    let Some((config_path, config)) = load_config() else {
        return;
    };

    let current_version = app.package_info().version.to_string();
    let current_exe = std::env::current_exe()
        .map(|path| path.display().to_string())
        .unwrap_or_default();
    let update_env = super::update_environment();
    let sidecar_info = app
        .state::<super::SidecarState>()
        .0
        .lock()
        .ok()
        .and_then(|guard| guard.as_ref().map(|running| running.info.clone()));

    append_event(
        &config.report_path,
        json!({
            "event": "started",
            "version": current_version,
            "pid": std::process::id(),
            "exe": current_exe,
            "config_path": config_path.display().to_string(),
            "mode": config.mode,
            "sidecar_running": sidecar_info.is_some(),
            "update_env": {
                "canSelfUpdate": update_env.can_self_update,
                "reason": update_env.reason,
                "installBehavior": update_env.install_behavior,
            }
        }),
    );

    let is_relaunched_target = config
        .target_version
        .as_deref()
        .is_some_and(|target| target == current_version);

    let sidecar_target_file = if is_relaunched_target {
        config.relaunched_sidecar_info_file.as_ref()
    } else {
        config.sidecar_info_file.as_ref()
    };
    if let (Some(path), Some(info)) = (sidecar_target_file, &sidecar_info) {
        write_json_atomic(
            path,
            &json!({
                "port": info.port,
                "token": info.token,
                "executable": info.executable,
                "version": current_version,
                "pid": std::process::id(),
            }),
        );
    }

    tauri::async_runtime::spawn(async move {
        run_flow(app, config, current_version, is_relaunched_target).await;
    });
}

async fn run_flow(
    app: tauri::AppHandle,
    config: E2eConfig,
    current_version: String,
    is_relaunched_target: bool,
) {
    if is_relaunched_target {
        append_event(
            &config.report_path,
            json!({
                "event": "relaunched",
                "version": current_version,
                "pid": std::process::id(),
            }),
        );
        if let Some(wait_path) = &config.wait_after_relaunch_file {
            let ready = wait_for_file(wait_path, Duration::from_secs(45));
            append_event(
                &config.report_path,
                json!({
                    "event": "relaunch_wait_done",
                    "ready": ready,
                }),
            );
        }
        app.exit(0);
        return;
    }

    if config.mode == "record_only" {
        app.exit(0);
        return;
    }

    if let Some(wait_path) = &config.wait_before_install_file {
        let ready = wait_for_file(wait_path, Duration::from_secs(60));
        append_event(
            &config.report_path,
            json!({
                "event": "pre_install_wait_done",
                "ready": ready,
            }),
        );
        if !ready {
            append_event(
                &config.report_path,
                json!({
                    "event": "error",
                    "stage": "wait_before_install",
                    "error": "timed out waiting for pre-install signal file",
                }),
            );
            app.exit(1);
            return;
        }
    }

    let updater = match app.updater() {
        Ok(updater) => updater,
        Err(error) => {
            append_event(
                &config.report_path,
                json!({
                    "event": "error",
                    "stage": "updater_init",
                    "error": error.to_string(),
                }),
            );
            app.exit(1);
            return;
        }
    };

    let update = match updater.check().await {
        Ok(Some(update)) => {
            append_event(
                &config.report_path,
                json!({
                    "event": "checked",
                    "found": true,
                    "current_version": update.current_version,
                    "version": update.version,
                    "target": update.target,
                    "download_url": update.download_url.as_str(),
                }),
            );
            update
        }
        Ok(None) => {
            append_event(
                &config.report_path,
                json!({
                    "event": "checked",
                    "found": false,
                    "current_version": current_version,
                }),
            );
            app.exit(if config.mode == "update" { 1 } else { 0 });
            return;
        }
        Err(error) => {
            append_event(
                &config.report_path,
                json!({
                    "event": "error",
                    "stage": "check",
                    "error": error.to_string(),
                }),
            );
            app.exit(1);
            return;
        }
    };

    let chunks = AtomicU64::new(0);
    let total_bytes = AtomicU64::new(0);
    let downloaded = update
        .download(
            |chunk_len, _content_len| {
                chunks.fetch_add(1, Ordering::Relaxed);
                total_bytes.fetch_add(chunk_len as u64, Ordering::Relaxed);
            },
            || {},
        )
        .await;

    let bytes = match downloaded {
        Ok(bytes) => {
            append_event(
                &config.report_path,
                json!({
                    "event": "downloaded",
                    "version": update.version,
                    "bytes": bytes.len(),
                    "chunks": chunks.load(Ordering::Relaxed),
                    "streamed_bytes": total_bytes.load(Ordering::Relaxed),
                }),
            );
            bytes
        }
        Err(error) => {
            let error_text = error.to_string();
            if config.mode == "negative" {
                append_event(
                    &config.report_path,
                    json!({
                        "event": "negative_rejected",
                        "stage": "download",
                        "error": error_text,
                    }),
                );
                app.exit(0);
            } else {
                append_event(
                    &config.report_path,
                    json!({
                        "event": "error",
                        "stage": "download",
                        "error": error_text,
                    }),
                );
                app.exit(1);
            }
            return;
        }
    };

    append_event(
        &config.report_path,
        json!({
            "event": "installing",
            "version": update.version,
        }),
    );

    match update.install(bytes) {
        Ok(()) => {
            if config.mode == "negative" {
                append_event(
                    &config.report_path,
                    json!({
                        "event": "negative_unexpected_success",
                        "stage": "install",
                    }),
                );
                app.exit(1);
                return;
            }
            append_event(
                &config.report_path,
                json!({
                    "event": "installed",
                    "version": update.version,
                }),
            );
            if config.relaunch_after_install {
                append_event(
                    &config.report_path,
                    json!({
                        "event": "relaunching",
                        "method": if config.relaunch_via_main_thread_restart {
                            "main_thread_restart"
                        } else {
                            "request_restart"
                        },
                    }),
                );
                if config.relaunch_via_main_thread_restart {
                    let handle = app.clone();
                    let _ = app.run_on_main_thread(move || {
                        handle.restart();
                    });
                } else {
                    app.request_restart();
                }
            } else {
                app.exit(0);
            }
        }
        Err(error) => {
            let error_text = error.to_string();
            if config.mode == "negative" {
                append_event(
                    &config.report_path,
                    json!({
                        "event": "negative_rejected",
                        "stage": "install",
                        "error": error_text,
                    }),
                );
                app.exit(0);
            } else {
                append_event(
                    &config.report_path,
                    json!({
                        "event": "error",
                        "stage": "install",
                        "error": error_text,
                    }),
                );
                app.exit(1);
            }
        }
    }
}
