use process_wrap::std::{ChildWrapper, CommandWrap};
use serde::Serialize;
use serde_json::Value;
use std::{
    collections::BTreeMap,
    env,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{ChildStdin, Command, ExitStatus, Stdio},
    sync::mpsc::{self, Receiver},
    thread,
    time::{Duration, Instant},
};

const RESPONSE_TIMEOUT: Duration = Duration::from_secs(6);
const EXIT_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Serialize, serde::Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum Request {
    ListCases,
    Sources,
    ConnectTelegram,
    SaveSources {
        account: String,
        provider: String,
        model: String,
        groups: BTreeMap<String, bool>,
    },
    StartReader,
    StopReader,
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
    child: Box<dyn ChildWrapper>,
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
        let work = match env::var("AENEA_DESKTOP_MODE").as_deref() {
            Ok("work") => true,
            Ok("demo") => false,
            Err(env::VarError::NotPresent) => explicit_db.is_some(),
            _ => return Err("AENEA_DESKTOP_MODE должен быть work или demo.".into()),
        };
        let create = work && explicit_db.is_none();
        let db = if work {
            explicit_db.unwrap_or_else(|| root.join("runtime/desktop/work.sqlite"))
        } else {
            root.join("runtime/desktop/demo.sqlite")
        };
        if !db.is_absolute() || !python.is_absolute() {
            return Err("Укажите абсолютные пути к Python и базе очереди.".into());
        }
        let profile = work
            .then(|| env::var_os("AENEA_DESKTOP_PASS_PROFILE").map(PathBuf::from))
            .flatten();
        if profile
            .as_ref()
            .is_some_and(|path| !path.is_absolute() || !path.is_file())
        {
            return Err("Укажите существующий абсолютный путь AENEA_DESKTOP_PASS_PROFILE.".into());
        }
        Self::launch(&root, &python, &db, !work, create, profile.as_deref())
    }

    fn launch(
        root: &Path,
        python: &Path,
        db: &Path,
        demo: bool,
        create: bool,
        profile: Option<&Path>,
    ) -> Result<Self, String> {
        if !create && !db.is_file() {
            return Err(if demo {
                "Демо-база не найдена. Создайте её командой seed-demo из инструкции запуска.".into()
            } else {
                format!("База очереди не найдена: {}", db.display())
            });
        }
        let mut command = if let Some(profile) = profile {
            let mut pass = Command::new("pass-cli");
            pass.args(["run", "--env-file"])
                .arg(profile)
                .arg("--")
                .arg(python);
            pass
        } else {
            Command::new(python)
        };
        command
            .current_dir(root)
            .args(["-I", "-u", "-X", "utf8", "-m", "aenea_desktop", "serve"])
            .arg(db)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(if profile.is_some() {
                Stdio::null()
            } else {
                Stdio::inherit()
            });
        for name in [
            "AENEA_ENV",
            "TELEGRAM_API_ID",
            "TELEGRAM_API_HASH",
            "TELEGRAM_SESSION",
            "TELEGRAM_PHONE",
            "OPENAI_API_KEY",
        ] {
            command.env_remove(name);
        }
        if demo {
            command.arg("--demo");
        }
        if create {
            command.arg("--create-work-db");
        }
        let mut python = Self::spawn(command).map_err(|error| {
            if profile.is_some() {
                format!("Не удалось запустить Python через pass-cli: {error}")
            } else {
                format!("Не удалось запустить Python. Проверьте установку через uv sync: {error}")
            }
        })?;
        let ready = if profile.is_some() {
            python.read_reply_with_timeout(Duration::from_secs(30)).map_err(|_| {
                "Proton Pass не запустил Python. Проверьте pass-cli login, dev-профиль и сессию. Первый вход описан в docs/telegram-reader.md."
            })?
        } else {
            python.read_reply()?
        };
        if ready["ok"] != true {
            return Err(ready["error"]
                .as_str()
                .unwrap_or("Python не смог открыть базу очереди.")
                .to_owned());
        }
        Ok(python)
    }

    fn spawn(command: Command) -> std::io::Result<Self> {
        // Start the launcher inside the group before it can spawn Python.
        let mut command = CommandWrap::from(command);
        #[cfg(unix)]
        command.wrap(process_wrap::std::ProcessGroup::leader());
        #[cfg(windows)]
        {
            use process_wrap::std::{CreationFlags, JobObject};
            const CREATE_NO_WINDOW: u32 = 0x08000000;
            command
                .wrap(CreationFlags(CREATE_NO_WINDOW))
                .wrap(JobObject);
        }
        let mut child = command.spawn()?;
        let stdin = child.stdin().take();
        let stdout = child.stdout().take().expect("stdout is piped");
        let (sender, replies) = mpsc::sync_channel(1);
        thread::spawn(move || {
            for line in BufReader::new(stdout).lines() {
                let Ok(line) = line else { break };
                if sender.send(line).is_err() {
                    break;
                }
            }
        });
        Ok(Self {
            child,
            stdin,
            replies,
        })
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
        self.read_reply_with_timeout(RESPONSE_TIMEOUT)
    }

    fn read_reply_with_timeout(&self, timeout: Duration) -> Result<Value, String> {
        let line = self.replies.recv_timeout(timeout).map_err(|error| {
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
                // The launcher and Python share the same process group or Job Object.
                self.child.kill()?;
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

        let mut runtime = Python::launch(&root, &python, &db, true, false, None).unwrap();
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

        let mut restarted = Python::launch(&root, &python, &db, true, false, None).unwrap();
        let card = restarted.request(&Request::GetCase { case_id }).unwrap();
        assert_eq!(card["data"]["status"], "reviewed");
        assert!(restarted.stop().unwrap().success());
    }
    #[test]
    fn opens_work_queue_and_reports_missing_credentials() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..");
        let python = root.join(if cfg!(windows) {
            ".venv/Scripts/python.exe"
        } else {
            ".venv/bin/python"
        });
        let directory = tempfile::tempdir().unwrap();
        let db = directory.path().join("work.sqlite");
        let mut runtime = Python::launch(&root, &python, &db, false, true, None).unwrap();
        let queue = runtime.request(&Request::ListCases).unwrap();
        assert_eq!(queue["data"]["demo"], false);
        assert_eq!(
            runtime.request(&Request::Sources).unwrap()["data"]["phase"],
            "idle"
        );
        runtime.request(&Request::ConnectTelegram).unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            let status = runtime.request(&Request::Sources).unwrap();
            if status["data"]["phase"] == "idle" {
                assert!(status["data"]["error"].is_string());
                break;
            }
            assert!(Instant::now() < deadline);
            thread::sleep(Duration::from_millis(20));
        }
        assert!(runtime.stop().unwrap().success());
    }
    #[test]
    fn forced_stop_closes_stdout_inherited_by_the_worker() {
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..");
        let python = root.join(if cfg!(windows) {
            ".venv/Scripts/python.exe"
        } else {
            ".venv/bin/python"
        });
        let launcher = r#"
import subprocess
import sys

worker = """import time; print('{"ok": true, "data": null}', flush=True); time.sleep(30)"""
raise SystemExit(subprocess.call([sys.executable, "-I", "-c", worker]))
"#;
        let mut command = Command::new(python);
        command
            .args(["-I", "-c", launcher])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped());
        let mut runtime = Python::spawn(command).unwrap();
        assert_eq!(runtime.read_reply().unwrap()["ok"], true);
        assert!(!runtime.stop().unwrap().success());
        assert!(matches!(
            runtime.replies.recv_timeout(Duration::from_secs(3)),
            Err(mpsc::RecvTimeoutError::Disconnected)
        ));
    }
}
