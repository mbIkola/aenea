use serde::Serialize;
use serde_json::Value;
use std::{
    env,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, Command, ExitStatus, Stdio},
    sync::mpsc::{self, Receiver},
    thread,
    time::{Duration, Instant},
};

const RESPONSE_TIMEOUT: Duration = Duration::from_secs(6);
const EXIT_TIMEOUT: Duration = Duration::from_secs(1);

#[derive(Serialize, serde::Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum Request {
    ListCases,
    GetCase {
        case_id: String,
    },
    SetStatus {
        case_id: String,
        status: OperatorStatus,
    },
}

#[derive(Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OperatorStatus {
    Reviewed,
    NotSuitable,
}

pub struct Python {
    child: Child,
    stdin: Option<ChildStdin>,
    replies: Receiver<String>,
}

impl Python {
    pub fn start() -> Result<Self, String> {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..");
        let python = env::var_os("AENEA_DESKTOP_PYTHON").map_or_else(
            || {
                root.join(if cfg!(windows) {
                    ".venv/Scripts/python.exe"
                } else {
                    ".venv/bin/python"
                })
            },
            PathBuf::from,
        );
        let explicit_db = env::var_os("AENEA_DESKTOP_DB").map(PathBuf::from);
        let demo = explicit_db.is_none();
        let db = explicit_db.unwrap_or_else(|| root.join("runtime/desktop/demo.sqlite"));
        if !db.is_absolute() || !python.is_absolute() {
            return Err("Укажите абсолютные пути к Python и базе очереди.".into());
        }
        if !db.is_file() {
            return Err(if demo {
                "Демо-база не найдена. Создайте её командой seed-demo из инструкции запуска.".into()
            } else {
                format!("База очереди не найдена: {}", db.display())
            });
        }
        Self::launch(&root, &python, &db, demo)
    }

    fn launch(root: &Path, python: &Path, db: &Path, demo: bool) -> Result<Self, String> {
        let mut command = Command::new(python);
        command
            .current_dir(root)
            .args(["-I", "-u", "-X", "utf8", "-m", "aenea_desktop", "serve"])
            .arg(db)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());
        if demo {
            command.arg("--demo");
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x08000000;
            command.creation_flags(CREATE_NO_WINDOW);
        }
        let mut child = command.spawn().map_err(|error| {
            format!("Не удалось запустить Python. Проверьте установку через uv sync: {error}")
        })?;
        let stdin = child.stdin.take();
        let stdout = child.stdout.take().expect("stdout is piped");
        let (sender, replies) = mpsc::sync_channel(1);
        thread::spawn(move || {
            for line in BufReader::new(stdout).lines() {
                let Ok(line) = line else { break };
                if sender.send(line).is_err() {
                    break;
                }
            }
        });

        let mut python = Self {
            child,
            stdin,
            replies,
        };
        let ready = python.read_reply()?;
        if ready["ok"] != true {
            return Err(ready["error"]
                .as_str()
                .unwrap_or("Python не смог открыть базу очереди.")
                .to_owned());
        }
        Ok(python)
    }

    pub fn request(&mut self, request: &Request) -> Result<Value, String> {
        if let Request::GetCase { case_id } | Request::SetStatus { case_id, .. } = request {
            if case_id.parse::<i64>().ok().filter(|id| *id > 0).is_none() || case_id.len() > 19 {
                return Err("Некорректный номер кейса.".into());
            }
        }
        let mut bytes = serde_json::to_vec(request).map_err(|error| error.to_string())?;
        bytes.push(b'\n');
        self.stdin
            .as_mut()
            .ok_or("Runtime остановлен.")?
            .write_all(&bytes)
            .map_err(|error| format!("Связь с Python прервана: {error}"))?;
        self.read_reply()
    }

    fn read_reply(&mut self) -> Result<Value, String> {
        let line = self
            .replies
            .recv_timeout(RESPONSE_TIMEOUT)
            .map_err(|error| {
                use mpsc::RecvTimeoutError;
                match error {
                    RecvTimeoutError::Timeout => "Python не ответил вовремя.",
                    RecvTimeoutError::Disconnected => "Python завершился. Проверьте вывод запуска.",
                }
            })?;
        let reply: Value = serde_json::from_str(&line).map_err(|_| "Некорректный ответ Python.")?;
        match reply["ok"].as_bool() {
            Some(true) if reply.get("data").is_some() => Ok(reply),
            Some(false) if reply["error"].is_string() => Ok(reply),
            _ => Err("Некорректный ответ Python.".into()),
        }
    }

    pub fn is_running(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }

    fn stop(&mut self) -> std::io::Result<ExitStatus> {
        // EOF lets Python finish its current transaction and close SQLite.
        drop(self.stdin.take());
        let deadline = Instant::now() + EXIT_TIMEOUT;
        loop {
            if let Some(status) = self.child.try_wait()? {
                return Ok(status);
            }
            if Instant::now() >= deadline {
                let _ = self.child.kill();
                return self.child.wait();
            }
            thread::sleep(Duration::from_millis(20));
        }
    }
}

impl Drop for Python {
    fn drop(&mut self) {
        let _ = self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn starts_python_and_exits_cleanly_on_eof() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..");
        let python = root.join(if cfg!(windows) {
            ".venv/Scripts/python.exe"
        } else {
            ".venv/bin/python"
        });
        let directory = tempfile::tempdir().unwrap();
        let db = directory.path().join("очередь.sqlite");
        let status = Command::new(&python)
            .args(["-I", "-X", "utf8", "-m", "aenea_desktop", "seed-demo"])
            .arg(&db)
            .status()
            .unwrap();
        assert!(status.success());

        let mut runtime = Python::launch(&root, &python, &db, true).unwrap();
        let queue = runtime.request(&Request::ListCases).unwrap();
        let case_id = queue["data"]["cases"][0]["id"].as_str().unwrap().to_owned();
        let decision = runtime
            .request(&Request::SetStatus {
                case_id: case_id.clone(),
                status: OperatorStatus::Reviewed,
            })
            .unwrap();
        assert_eq!(decision["ok"], true);
        assert!(runtime.stop().unwrap().success());

        let mut restarted = Python::launch(&root, &python, &db, true).unwrap();
        let card = restarted.request(&Request::GetCase { case_id }).unwrap();
        assert_eq!(card["data"]["status"], "reviewed");
        assert!(restarted.stop().unwrap().success());
    }
}
