import { useEffect, useRef, useState } from "react";
import {
  connectTelegram, Provider, saveSources, sources, SourceStatus, startReader, stopReader,
} from "./api";

const phases = {
  idle: "Reader остановлен",
  connecting: "Проверка сессии и загрузка групп…",
  starting: "Reader подключается…",
  running: "Reader подключён и принимает новые сообщения",
  stopping: "Reader останавливается…",
};

interface Selection {
  provider: Provider;
  model: string;
  groups: Record<string, boolean>;
}

function saved(status: SourceStatus): Selection {
  return {
    provider: status.provider,
    model: status.model,
    groups: Object.fromEntries(status.groups.filter((group) => group.selected)
      .map((group) => [group.id, group.llm])),
  };
}

export function Sources() {
  const [status, setStatus] = useState<SourceStatus | null>(null);
  const [draft, setDraft] = useState<Selection | null>(null);
  const [query, setQuery] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const revision = useRef(0);

  async function command(action: () => Promise<SourceStatus>, reset = false) {
    if (pending.current) return;
    pending.current = true;
    revision.current += 1;
    setBusy(true);
    setError("");
    try {
      setStatus(await action());
      if (reset) setDraft(null);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  useEffect(() => {
    let active = true;
    let polling = false;
    async function poll() {
      if (pending.current || polling) return;
      polling = true;
      const started = revision.current;
      try {
        const next = await sources();
        if (active && started === revision.current) setStatus(next);
      } catch (failure) {
        if (active && started === revision.current) setError(String(failure));
      } finally {
        polling = false;
      }
    }
    void poll();
    const timer = window.setInterval(poll, 1000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, []);

  if (!status) return <main className="sources"><p>{error || "Загрузка источников…"}</p></main>;

  const selection = draft ?? saved(status);
  const stopped = status.phase === "idle";
  const running = status.phase === "running";
  const editable = Boolean(status.account) && (stopped || running) && !busy;
  const groups = status.groups.filter((group) => group.title.toLocaleLowerCase()
    .includes(query.trim().toLocaleLowerCase()));
  const enabled = Object.keys(selection.groups).length;

  function changeModel(provider: Provider, model: string) {
    setDraft({
      provider, model,
      groups: Object.fromEntries(Object.keys(selection.groups).map((id) => [id, false])),
    });
  }

  function select(id: string, selected: boolean) {
    const choices = { ...selection.groups };
    if (selected) choices[id] = false;
    else delete choices[id];
    setDraft({ ...selection, groups: choices });
  }

  return <main className="sources">
    <section className="source-panel">
      <h1>Источники</h1>
      <p role="status">{phases[status.phase]}</p>
      {status.account && <p className="meta">Аккаунт Telegram {status.account}</p>}
      <div className="source-actions">
        <button disabled={!stopped || busy} onClick={() => void command(connectTelegram, true)}>
          {status.account ? "Обновить группы" : "Подключить Telegram"}
        </button>
        <button className="primary" disabled={!stopped || busy || !enabled || Boolean(draft)}
          onClick={() => void command(startReader)}>Запустить Reader</button>
        <button disabled={busy || !["running", "starting", "connecting"].includes(status.phase)}
          onClick={() => void command(stopReader)}>Остановить</button>
      </div>
      {(error || status.error) && <p className="error" role="alert">{error || status.error}</p>}
      {status.model_errors.length > 0 && <ul className="model-errors" role="status">
        {status.model_errors.map((message, index) => <li key={index}>{message}</li>)}
      </ul>}
      {(!status.account || status.error) && <details open={!status.account}>
        <summary>Вход и восстановление сессии</summary>
        <p>Войдите в Proton Pass CLI, затем выполните первый вход Telegram в терминале.
          Шаги и команды приведены в <code>docs/telegram-reader.md</code>.
          После входа перезапустите Desktop с профилем из <code>docs/desktop.md</code>.</p>
      </details>}
      {status.account && <>
        <fieldset disabled={!editable}>
          <legend>Классификатор</legend>
          <div className="model-fields">
            <label>Провайдер
              <select value={selection.provider}
                onChange={(event) => changeModel(event.target.value as Provider, "")}>
                <option value="">Выключен</option>
                <option value="ollama">Ollama · локально</option>
                <option value="openai-compatible">OpenAI · api.openai.com</option>
              </select>
            </label>
            {selection.provider && <label>Модель
              <input value={selection.model} maxLength={120}
                onChange={(event) => changeModel(selection.provider, event.target.value)} />
            </label>}
          </div>
          <p className="meta">Разрешайте LLM только при допустимом использовании контента
            по условиям Telegram и наличии необходимых согласий. Модель получает текст сообщений
            и контекст ответов. При выборе OpenAI текст передаётся этому провайдеру.</p>
        </fieldset>
        <fieldset disabled={!editable}>
          <legend>Группы Telegram</legend>
          <label>Поиск по названию<input type="search" value={query}
            onChange={(event) => setQuery(event.target.value)} /></label>
          <p className="meta">Выбрано групп: {enabled}</p>
          <ul className="group-list">
            {groups.map((group) => <li key={group.id}>
              <label>
                <input type="checkbox" checked={Object.hasOwn(selection.groups, group.id)}
                  onChange={(event) => select(group.id, event.target.checked)} />
                {group.title}
              </label>
              <label>
                <input type="checkbox" checked={selection.groups[group.id] ?? false}
                  disabled={!selection.provider || !selection.model.trim() ||
                    !Object.hasOwn(selection.groups, group.id)}
                  onChange={(event) => setDraft({ ...selection,
                    groups: { ...selection.groups, [group.id]: event.target.checked },
                  })} />
                Разрешить LLM для группы
              </label>
            </li>)}
          </ul>
          {!groups.length && <p className="meta">{query ? "Совпадений нет." : "Доступных групп нет."}</p>}
        </fieldset>
        <div className="source-actions">
          <button className="primary" disabled={!editable || !draft || !status.account}
            onClick={() => void command(() => saveSources(status.account!, selection.provider,
              selection.model, selection.groups), true)}>
            {running ? "Сохранить и применить" : "Сохранить выбор"}
          </button>
          {draft && <button disabled={!editable} onClick={() => setDraft(null)}>Отменить изменения</button>}
        </div>
      </>}
    </section>
  </main>;
}
