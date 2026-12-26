#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod runtime;

use runtime::{Python, Request};
use serde_json::Value;
use std::sync::Mutex;
use tauri::{AppHandle, Manager, RunEvent};

#[derive(Default)]
struct Runtime {
    python: Option<Python>,
    exiting: bool,
}

#[tauri::command]
async fn queue_request(app: AppHandle, request: Request) -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let state = app.state::<Mutex<Runtime>>();
        let mut runtime = state.lock().map_err(|_| "Ошибка состояния runtime.")?;
        if runtime.exiting {
            return Err("Приложение завершает работу.".into());
        }
        if matches!(request, Request::ListCases)
            && !runtime.python.as_mut().is_some_and(Python::is_running)
        {
            runtime.python = None;
            runtime.python = Some(Python::start()?);
        }
        let python = runtime.python.as_mut().ok_or("Runtime остановлен.")?;
        let result = python.request(&request);
        if result.is_err() {
            runtime.python = None;
        }
        result
    })
    .await
    .map_err(|error| error.to_string())?
}

#[tauri::command]
fn runtime_running(state: tauri::State<'_, Mutex<Runtime>>) -> bool {
    match state.try_lock() {
        Ok(mut runtime) => runtime.python.as_mut().is_some_and(Python::is_running),
        Err(std::sync::TryLockError::WouldBlock) => true,
        Err(std::sync::TryLockError::Poisoned(_)) => false,
    }
}

#[tauri::command]
fn open_original(url: String) -> Result<(), String> {
    // Only internal Telegram links built from numeric IDs can leave the WebView.
    let valid = url.strip_prefix("https://t.me/c/").is_some_and(|path| {
        let ids: Vec<_> = path.split('/').collect();
        matches!(ids.len(), 2 | 3)
            && ids.iter().all(|id| {
                !id.is_empty() && id.len() <= 19 && id.bytes().all(|byte| byte.is_ascii_digit())
            })
    });
    if !valid {
        return Err("Некорректная ссылка Telegram.".into());
    }
    #[cfg(target_os = "macos")]
    let mut command = std::process::Command::new("/usr/bin/open");
    #[cfg(target_os = "windows")]
    let mut command = {
        let mut command = std::process::Command::new("rundll32.exe");
        command.arg("url.dll,FileProtocolHandler");
        command
    };
    #[cfg(all(not(target_os = "macos"), not(target_os = "windows")))]
    let mut command = std::process::Command::new("xdg-open");
    command
        .arg(url)
        .status()
        .ok()
        .filter(|status| status.success())
        .map(|_| ())
        .ok_or_else(|| "Не удалось открыть ссылку Telegram.".into())
}

fn main() {
    tauri::Builder::default()
        .manage(Mutex::new(Runtime::default()))
        .invoke_handler(tauri::generate_handler![
            queue_request,
            runtime_running,
            open_original
        ])
        .build(tauri::generate_context!())
        .expect("failed to build Aenea Desktop")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                let state = app.state::<Mutex<Runtime>>();
                let mut runtime = state.lock().unwrap_or_else(|error| error.into_inner());
                runtime.exiting = true;
                runtime.python = None;
            }
        });
}
