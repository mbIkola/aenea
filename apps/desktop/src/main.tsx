import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  CaseCard, CasePreview, CaseStatus, OperatorStatus, Queue, QueueError,
  getCase, listCases, openOriginal, runtimeRunning, setStatus,
} from "./api";
import { Sources } from "./sources";
import "./style.css";

type Filter = "all" | CaseStatus;
type Runtime = "starting" | "online" | "offline";

const labels: Record<Filter, string> = {
  all: "Все",
  new: "Новые",
  reviewed: "Разобран",
  not_suitable: "Не подходит",
};

const dateFormat = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
});

function date(value: string) {
  return <time dateTime={value}>{dateFormat.format(new Date(value))}</time>;
}

function visible(cases: CasePreview[], filter: Filter) {
  return cases.filter((item) => filter === "all" || item.status === filter);
}

function Priority({ value }: { value: CasePreview["priority"] }) {
  return <span className={`priority ${value}`}>
    {value === "high" ? "Высокий" : "Обычный"}
  </span>;
}

function Card({ item, disabled, decide, open }: {
  item: CaseCard;
  disabled: boolean;
  decide: (status: OperatorStatus) => void;
  open: (url: string) => void;
}) {
  return <article className="card">
    <div className="card-heading">
      <p className="meta">{item.group} <span aria-hidden="true">·</span> {date(item.sent_at)}</p>
      <h2>{item.decision?.summary || "Кейс"}</h2>
      <div className="tags">
        <Priority value={item.priority} />
        <span className="status">{item.status === "new" ? "Новый" : labels[item.status]}</span>
      </div>
    </div>
    <section className="message">
      <h3>Исходное сообщение</h3>
      <p>{item.text}</p>
      {item.original && <button className="original" onClick={() => open(item.original!)}>Открыть в Telegram</button>}
    </section>
    <section className="reason">
      <h3>Причина отбора</h3>
      <p>{item.decision?.reason || "Причина отсутствует."}</p>
    </section>
    <section className="history">
      <h3>История сообщений <span>{item.messages.length}</span></h3>
      <ol>
        {item.messages.map((message) => <li key={message.id}>
          <div className="meta">
            {date(message.sent_at)}
            {message.sender && <span> · Участник {message.sender}</span>}
          </div>
          <p>{message.text}</p>
        </li>)}
      </ol>
    </section>
    <div className="actions">
      <button className="primary" disabled={disabled || item.status === "reviewed"}
        onClick={() => decide("reviewed")}>Разобран</button>
      <button disabled={disabled || item.status === "not_suitable"}
        onClick={() => decide("not_suitable")}>Не подходит</button>
    </div>
  </article>;
}

function App() {
  const [tab, setTab] = useState<"queue" | "sources">("queue");
  const [queue, setQueue] = useState<Queue | null>(null);
  const [filter, setFilter] = useState<Filter>("new");
  const [selected, setSelected] = useState<string | null>(null);
  const [card, setCard] = useState<CaseCard | null>(null);
  const [runtime, setRuntime] = useState<Runtime>("starting");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const revision = useRef(0);

  async function run(action: () => Promise<void>) {
    if (pending.current) return;
    pending.current = true;
    revision.current += 1;
    setBusy(true);
    setError("");
    try {
      await action();
      setRuntime("online");
    } catch (failure) {
      if (!(failure instanceof QueueError)) setRuntime("offline");
      setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  async function show(id: string | null) {
    setSelected(id);
    setCard(null);
    if (id !== null) setCard(await getCase(id));
  }

  async function load(nextFilter: Filter, preferred: string | null = null) {
    const next = await listCases();
    setRuntime("online");
    setQueue(next);
    const cases = visible(next.cases, nextFilter);
    await show(cases.find((item) => item.id === preferred)?.id ?? cases[0]?.id ?? null);
  }

  useEffect(() => {
    void run(() => load("new"));
  }, []);

  useEffect(() => {
    let active = true;
    let polling = false;
    const timer = window.setInterval(async () => {
      if (pending.current || polling) return;
      polling = true;
      const started = revision.current;
      const current = () => active && revision.current === started;
      try {
        const running = await runtimeRunning();
        if (!current()) return;
        if (!running) {
          setRuntime((status) => status === "online" ? "offline" : status);
          return;
        }
        if (tab !== "queue" || queue?.demo) return;
        const next = await listCases();
        if (!current()) return;
        const cases = visible(next.cases, filter);
        const id = cases.find((item) => item.id === selected)?.id ?? cases[0]?.id ?? null;
        const detail = id === null ? null : await getCase(id);
        if (!current()) return;
        setQueue(next);
        setSelected(id);
        setCard(detail);
        setRuntime("online");
      } catch (failure) {
        if (current()) setError(failure instanceof Error ? failure.message : String(failure));
      } finally {
        polling = false;
      }
    }, 2500);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [filter, selected, tab, queue?.demo]);

  const cases = queue?.cases ?? [];
  const filtered = visible(cases, filter);

  function changeFilter(value: Filter) {
    void run(async () => {
      setFilter(value);
      if (runtime !== "online") {
        await load(value, selected);
      } else {
        const next = visible(cases, value);
        await show(next.find((item) => item.id === selected)?.id ?? next[0]?.id ?? null);
      }
    });
  }

  function decide(status: OperatorStatus) {
    if (!card || card.id !== selected) return;
    void run(async () => {
      await setStatus(card.id, status);
      await load(filter, card.id);
    });
  }

  return <>
    <header className="topbar">
      <div className="brand"><span className="mark" aria-hidden="true">A</span>Aenea</div>
      {queue && !queue.demo && <nav className="tabs" aria-label="Разделы">
        <button aria-pressed={tab === "queue"} onClick={() => setTab("queue")}>Очередь</button>
        <button aria-pressed={tab === "sources"} onClick={() => setTab("sources")}>Источники</button>
      </nav>}
      <div className="connection">
        {queue?.demo && <span className="demo">Офлайн-демо</span>}
        <span className={`runtime ${runtime}`} role="status">{
          { starting: "Запуск Python", online: "Python работает", offline: "Python недоступен" }[runtime]
        }</span>
      </div>
    </header>
    {error && <div className="error" role="alert">{error}</div>}
    {tab === "sources" ? <Sources /> : <main>
      <aside className="queue">
        <div className="queue-heading">
          <h1>Очередь кейсов</h1>
          <button disabled={busy} onClick={() => void run(() => load(filter, selected))}>Обновить</button>
        </div>
        <div className="filters" aria-label="Статус кейса">
          {(Object.keys(labels) as Filter[]).map((value) =>
            <button key={value} disabled={busy} aria-pressed={filter === value}
              onClick={() => changeFilter(value)}>
              {value === "reviewed" ? "Разобранные" : labels[value]}
            </button>
          )}
        </div>
        <div className="case-list">
          {filtered.map((item) => <button className="case-row" key={item.id}
            disabled={busy || runtime !== "online"} aria-current={selected === item.id ? "true" : undefined}
            onClick={() => void run(() => show(item.id))}>
            <span className="row-top"><Priority value={item.priority} />{item.status !== "new" &&
              <span className="status">{labels[item.status]}</span>}</span>
            <strong>{item.decision?.summary || item.text}</strong>
            <span className="meta">{item.group} · {date(item.sent_at)}</span>
          </button>)}
          {queue && !filtered.length && <p className="empty">
            {cases.length ? "Кейсов с этим статусом нет." : "Очередь пуста."}
          </p>}
        </div>
      </aside>
      <div className="detail">
        {card ? <Card key={card.id} item={card} decide={decide} disabled={busy || runtime !== "online"}
          open={(url) => void openOriginal(url).catch((failure) => setError(String(failure)))} /> :
          <p className="placeholder">{busy ? "Загрузка…" : queue ?
            (filtered.length ? "Выберите кейс в очереди." : "Нет кейсов для просмотра.") :
            "Очередь недоступна."}</p>}
      </div>
    </main>}
  </>;
}

createRoot(document.getElementById("root")!).render(<App />);
