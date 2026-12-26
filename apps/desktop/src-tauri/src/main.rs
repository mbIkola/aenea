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

fn main() {
    tauri::Builder::default()
        .manage(Mutex::new(Runtime::default()))
        .invoke_handler(tauri::generate_handler![queue_request, runtime_running])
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
