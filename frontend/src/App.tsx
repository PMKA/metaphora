import { useCallback, useEffect, useState } from "react";
import { api, type AuthState, type Status } from "./lib/api";
import { useAsync } from "./lib/useAsync";
import { ScheduleControl } from "./components/ScheduleControl";
import { PlaylistsView } from "./components/PlaylistsView";
import { MissingView } from "./components/MissingView";
import { RunsView } from "./components/RunsView";
import { ImportsView } from "./components/ImportsView";
import { SetupView } from "./components/SetupView";
import { AccountView } from "./components/AccountView";
import { DownloadsView } from "./components/DownloadsView";
import { MatchesView } from "./components/MatchesView";
import { SearchView } from "./components/SearchView";
import { LoginView, SetupWizard, TotpChallenge } from "./components/AuthView";

type Tab = "playlists" | "search" | "missing" | "matches" | "downloads" | "imports" | "runs" | "setup" | "account";
const TABS: Tab[] = ["playlists", "search", "missing", "matches", "downloads", "imports", "runs", "setup", "account"];
const title = (name: string) => name.charAt(0).toUpperCase() + name.slice(1);

function readNotice(): { kind: "ok" | "bad"; text: string } | null {
  const q = new URLSearchParams(window.location.search);
  const text = q.get("error")
    ? `Spotify sign-in failed: ${q.get("error")}`
    : q.get("connected")
      ? "Spotify is connected. Your playlists are listed on the left."
      : null;
  if (text) window.history.replaceState(null, "", "/#playlists");
  return text ? { kind: q.get("error") ? "bad" : "ok", text } : null;
}

export default function App() {
  const [auth, setAuth] = useState<AuthState | null>(null);
  const [checking, setChecking] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const refreshAuth = useCallback(async () => {
    try {
      setAuth(await api.authState());
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setChecking(false);
    }
  }, []);

  useEffect(() => {
    void refreshAuth();
  }, [refreshAuth]);

  if (checking) {
    return <div className="auth-page">Loading…</div>;
  }
  if (error && !auth) {
    return <div className="auth-page status-failed">{error}</div>;
  }
  if (!auth) return null;
  if (auth.needs_setup) {
    return <SetupWizard onDone={refreshAuth} />;
  }
  if (!auth.authenticated && auth.pending_totp) {
    return (
      <TotpChallenge username={auth.username} enrolled={auth.enrolled} onDone={refreshAuth} />
    );
  }
  if (!auth.authenticated) {
    return <LoginView onDone={refreshAuth} />;
  }
  return <MainApp username={auth.username ?? ""} onLoggedOut={refreshAuth} />;
}

function MainApp({ username, onLoggedOut }: { username: string; onLoggedOut: () => void }) {
  const status = useAsync(api.status, [], 5000);
  const [tab, setTabState] = useState<Tab>(() => {
    const fromHash = location.hash.slice(1).split("?")[0] as Tab;
    return TABS.includes(fromHash) ? fromHash : "playlists";
  });
  const setTab = (t: Tab) => {
    setTabState(t);
    history.replaceState(null, "", t === "playlists" ? location.pathname : `#${t}`);
  };
  const [notice, setNotice] = useState(readNotice);
  const [missingCount, setMissingCount] = useState<number | null>(null);
  const [downloadCount, setDownloadCount] = useState<number | null>(null);
  const s = status.data;
  const ready = !!s?.source.ready && !!s?.target.ready;

  useEffect(() => {
    if (s && !ready && tab === "playlists") setTabState("setup");
    // only on first status load
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [s === undefined]);

  useEffect(() => {
    api
      .missing()
      .then((m) => setMissingCount(m.length))
      .catch(() => undefined);
  }, [s?.sync.running]);

  useEffect(() => {
    let cancelled = false;
    const check = () => {
      api
        .downloads()
        .then((jobs) => {
          if (!cancelled) {
            setDownloadCount(jobs.filter((j) => j.status === "queued" || j.status === "running").length);
          }
        })
        .catch(() => undefined);
    };
    check();
    const id = window.setInterval(check, 4000);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [tab]);

  const tabs: [Tab, string, number | null][] = [
    ["playlists", "Playlists", null],
    ["search", "Search", null],
    ["missing", "Missing", missingCount],
    ["matches", "Matches", null],
    ["downloads", "Downloads", downloadCount || null],
    ...(s?.import_enabled ? ([["imports", "Imports", null]] as [Tab, string, null][]) : []),
    ["runs", "History", null],
    ["setup", "Setup", null],
    ["account", "Account", null],
  ];

  return (
    <div className="shell">
      <header className="topbar">
        <div className="wordmark">
          metaphora<span>.</span>
        </div>
        <nav className="nav" aria-label="Sections">
          {tabs.map(([key, label, count]) => (
            <button
              key={key}
              aria-current={tab === key ? "page" : undefined}
              onClick={() => setTab(key)}
            >
              {label}
              {count ? <span className="count">{count}</span> : null}
            </button>
          ))}
        </nav>
        <div className="spacer" />
        <div className="topbar-tools">
          {s && <Connections status={s} />}
          {s?.sync.schedule && (
            <ScheduleControl schedule={s.sync.schedule} onSaved={status.reload} />
          )}
          {s && <SyncButton status={s} onStarted={status.reload} />}
          <button className="btn quiet account-btn" onClick={() => setTab("account")} title="Account">
            {username}
          </button>
        </div>
      </header>
      {s?.sync.cooldown_until && (
        <div className="notice warn">
          Spotify is rate-limiting requests until about{" "}
          {new Date(s.sync.cooldown_until).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}.
          Downloads keep working, and syncs re-match your stored playlists without asking Spotify.
        </div>
      )}
      {notice && (
        <div className={`notice ${notice.kind}`} onClick={() => setNotice(null)}>
          {notice.text}
        </div>
      )}
      {tab === "playlists" && (
        <PlaylistsView syncing={!!s?.sync.running} ready={ready} onSync={status.reload} />
      )}
      {tab === "search" && <SearchView />}
      {tab === "missing" && <MissingView lidarr={!!s?.lidarr_enabled} />}
      {tab === "matches" && <MatchesView />}
      {tab === "downloads" && <DownloadsView />}
      {tab === "imports" && <ImportsView />}
      {tab === "runs" && <RunsView running={!!s?.sync.running} schedule={s?.sync.schedule ?? null} />}
      {tab === "setup" && s && <SetupView status={s} onChange={status.reload} />}
      {tab === "account" && <AccountView username={username} onLoggedOut={onLoggedOut} />}
    </div>
  );
}

function Connections({ status }: { status: Status }) {
  const item = (label: string, p: Status["source"]) => (
    <span title={p.detail}>
      <i className={`dot ${p.ready ? "on" : p.configured ? "off" : ""}`} />
      {label}
      {p.account ? ` · ${p.account}` : ""}
    </span>
  );
  return (
    <div className="conn">
      {item(title(status.source.name), status.source)}
      {item(title(status.target.name), status.target)}
    </div>
  );
}

function SyncButton({ status, onStarted }: { status: Status; onStarted: () => void }) {
  const [busy, setBusy] = useState(false);
  const running = status.sync.running;
  const ready = status.source.ready && status.target.ready;
  return (
    <button
      className="btn primary"
      title={
        running && status.sync.progress
          ? status.sync.progress.current
          : "Sync every included playlist now"
      }
      disabled={!ready || running || busy}
      onClick={async () => {
        setBusy(true);
        try {
          await api.sync();
          onStarted();
        } finally {
          setBusy(false);
        }
      }}
    >
      {running
        ? status.sync.progress
          ? `Syncing ${status.sync.progress.done + 1} of ${status.sync.progress.total}`
          : "Syncing…"
        : "Sync all now"}
    </button>
  );
}
