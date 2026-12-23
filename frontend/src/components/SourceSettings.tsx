import { useEffect, useState } from "react";
import {
  api,
  type DownloadSettings,
  type SourceInfo,
  type SourceLogin,
  type TidalTest,
} from "../lib/api";

function timeOf(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString([], { hour: "2-digit", minute: "2-digit", day: "numeric", month: "short" });
}

function pauseText(s: SourceInfo): string {
  const when = timeOf(s.paused_until) || "later";
  if (s.pause_reason === "rate_limit") return `Rate-limited until ${when}`;
  if (s.pause_reason === "manual") return `Paused by you until ${when}`;
  return `Paused until ${when}`;
}

function pauseDetail(s: SourceInfo): string {
  if (s.pause_reason === "rate_limit") {
    return "Automatic back-off after a throttle; resumes by itself.";
  }
  if (s.pause_reason === "manual") {
    return "Paused by hand; queued downloads wait until you resume.";
  }
  return "Paused by an older global setting; queued downloads wait until you resume.";
}

function stateTitle(s: SourceInfo): string {
  switch (s.state) {
    case "ready":
      return "Logged in";
    case "rate_limited":
      return pauseText(s);
    case "paused":
      return pauseText(s);
    case "expired":
      return "Session expired";
    case "not_signed_in":
      return "Not signed in";
    case "missing_binary":
      return "Binary missing";
    case "not_configured":
      return "Not configured";
    default:
      return s.state;
  }
}

function stateClass(s: SourceInfo): string {
  if (s.state === "ready") return "status-ok";
  if (
    s.state === "rate_limited" ||
    s.state === "paused" ||
    s.state === "expired" ||
    s.state === "not_signed_in"
  ) {
    return "status-partial";
  }
  return "status-failed";
}

function badgeClass(s: SourceInfo): string {
  if (s.state === "ready") return "badge ok";
  if (
    s.state === "rate_limited" ||
    s.state === "paused" ||
    s.state === "expired" ||
    s.state === "not_signed_in"
  ) {
    return "badge warn";
  }
  return "badge bad";
}

function LoginBox({
  login,
  onCancel,
  busy,
}: {
  login: SourceLogin;
  onCancel: () => void;
  busy: boolean;
}) {
  if (login.state === "pending") {
    return (
      <div className="login-box">
        <div className="login-title">Waiting for Tidal sign-in…</div>
        {login.url ? (
          <>
            <p className="dim">
              Open this page and finish signing in (Tidal may email you a code):
            </p>
            <a className="login-link" href={login.url} target="_blank" rel="noreferrer">
              {login.url}
            </a>
            {login.code && (
              <p className="login-code">
                Code: <b>{login.code}</b>
              </p>
            )}
          </>
        ) : (
          <p className="dim">{login.detail || "Starting tiddl auth login…"}</p>
        )}
        <button type="button" className="btn quiet" disabled={busy} onClick={onCancel}>
          Cancel sign-in
        </button>
      </div>
    );
  }
  if (login.state === "done") {
    return <p className="status-ok">{login.detail || "Signed in to Tidal"}</p>;
  }
  if (login.state === "failed" || login.state === "expired" || login.state === "cancelled") {
    return <p className="status-failed">{login.detail || "Sign-in did not finish"}</p>;
  }
  return null;
}

export function SourceSettings({
  dl,
  onChanged,
}: {
  dl: DownloadSettings;
  onChanged: () => void | Promise<void>;
}) {
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<TidalTest | null>(null);
  const [login, setLogin] = useState<SourceLogin | null>(null);

  const sources = [...dl.source_list].sort((a, b) => a.order - b.order);
  const enabled = sources.filter((s) => s.enabled);
  const singleLabel = enabled[0]?.label ?? "no source";
  const singleMode = dl.mode === "single";

  useEffect(() => {
    if (!login || login.state !== "pending") return;
    const id = window.setInterval(() => {
      void (async () => {
        try {
          const next = await api.sourceLoginState("tidal");
          setLogin(next);
          if (next.state === "done") await onChanged();
        } catch (err) {
          setLogin({
            ...login,
            state: "failed",
            detail: err instanceof Error ? err.message : String(err),
          });
        }
      })();
    }, 1500);
    return () => window.clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [login?.state]);

  const update = async (body: Parameters<typeof api.setDownloadSettings>[0], key: string) => {
    setMsg(null);
    setBusy(key);
    try {
      await api.setDownloadSettings(body);
      await onChanged();
    } catch (err) {
      setMsg({ ok: false, text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(null);
    }
  };

  const move = (index: number, delta: number) => {
    const next = sources.map((s) => s.name);
    const target = index + delta;
    if (target < 0 || target >= next.length) return;
    [next[index], next[target]] = [next[target], next[index]];
    void update({ sources: next }, "order");
  };

  const resumeSource = async (source: string) => {
    setMsg(null);
    setBusy(`resume-${source}`);
    try {
      await api.resumeDownloads(source === "spotify" ? "spotify" : "tidal");
      await onChanged();
    } catch (err) {
      setMsg({ ok: false, text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(null);
    }
  };

  const startTidalLogin = async () => {
    setMsg(null);
    setBusy("tidal-login");
    try {
      const state = await api.sourceLoginStart("tidal");
      setLogin(state);
      if (state.state === "done") await onChanged();
    } catch (err) {
      setMsg({
        ok: false,
        text: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setBusy(null);
    }
  };

  const cancelTidalLogin = async () => {
    setBusy("tidal-login");
    try {
      setLogin(await api.sourceLoginCancel("tidal"));
    } finally {
      setBusy(null);
    }
  };

  const connectSpotify = async () => {
    setMsg(null);
    setBusy("spotify-login");
    try {
      const { url } = await api.spotifyLogin();
      window.location.href = url;
    } catch (err) {
      setMsg({ ok: false, text: err instanceof Error ? err.message : String(err) });
      setBusy(null);
    }
  };

  const testTidal = async () => {
    setTesting(true);
    setTestResult(null);
    try {
      setTestResult(await api.tidalTest());
    } catch (err) {
      setTestResult({
        ok: false,
        status: "error",
        detail: err instanceof Error ? err.message : String(err),
        account: null,
        country: null,
      });
    } finally {
      setTesting(false);
      await onChanged();
    }
  };

  return (
    <section className="source-settings">
      <p>
        Pick which downloaders Metaphora may use and in what order. These settings are saved in the
        database and override the container environment.
      </p>

      <div className="order-card">
        <h3 className="source-section-title">Download order</h3>
        <div className="mode-pick" role="radiogroup" aria-label="Download source mode">
          <label className={`mode-option${dl.mode !== "single" ? " on" : ""}`}>
            <input
              type="radio"
              name="download-source-mode"
              checked={dl.mode !== "single"}
              disabled={busy !== null}
              onChange={() => void update({ mode: "fallback" }, "mode")}
            />
            <span>
              <b>Ordered fallback chain</b>
              <small>
                Try the first enabled source, then the next enabled one when it refuses or fails.
              </small>
            </span>
          </label>
          <label className={`mode-option${singleMode ? " on" : ""}`}>
            <input
              type="radio"
              name="download-source-mode"
              checked={singleMode}
              disabled={busy !== null}
              onChange={() => void update({ mode: "single" }, "mode")}
            />
            <span>
              <b>Single source only</b>
              <small>
                Use only the first enabled source below. Other sources are refused, not merely
                skipped.
              </small>
            </span>
          </label>
        </div>
        <p className="dim source-note">
          Fallback triggers: rate-limit pause, not found, no FLAC, download error or verification
          failure — at most one attempt per source per track. A track that finished on one source is
          not tried on another.
        </p>
        {singleMode && (
          <p className="callout warn source-note">
            Single-source mode: only <b>{singleLabel}</b> is used; refused rows say so.
          </p>
        )}
        <ol className="order-list">
          {sources.map((s, index) => (
            <li key={s.name} className={`order-row${s.enabled ? "" : " off"}`}>
              <span className="order-pos" aria-hidden="true">
                {index + 1}
              </span>
              <label className="toggle order-enable">
                <input
                  type="checkbox"
                  checked={s.enabled}
                  disabled={busy !== null}
                  onChange={(e) =>
                    void update({ source_enabled: { [s.name]: e.target.checked } }, s.name)
                  }
                />{" "}
                <span>{s.label}</span>
              </label>
              {singleMode && index === 0 && s.enabled && <span className="badge ok">single</span>}
              {singleMode && index > 0 && s.enabled && (
                <span className="badge warn">not used</span>
              )}
              <span className="order-state t-sub">{stateTitle(s)}</span>
              <span className="source-order">
                <button
                  type="button"
                  className="btn quiet icon-btn"
                  aria-label={`Move ${s.label} up`}
                  title="Higher priority"
                  disabled={index === 0 || busy !== null}
                  onClick={() => move(index, -1)}
                >
                  ↑
                </button>
                <button
                  type="button"
                  className="btn quiet icon-btn"
                  aria-label={`Move ${s.label} down`}
                  title="Lower priority"
                  disabled={index === sources.length - 1 || busy !== null}
                  onClick={() => move(index, 1)}
                >
                  ↓
                </button>
              </span>
            </li>
          ))}
        </ol>
        {enabled.length === 0 && (
          <p className="status-partial">No source is enabled; nothing will be queued.</p>
        )}
        <p className="dim source-note">
          Tidal runs{" "}
          <select
            className="field"
            aria-label="Tidal downloads at a time"
            value={dl.tidal_concurrency}
            disabled={busy !== null}
            onChange={(e) => void update({ tidal_concurrency: Number(e.target.value) }, "tidal-concurrency")}
          >
            {[1, 2, 3].map((n) => (
              <option key={n} value={n}>
                {n}
              </option>
            ))}
          </select>{" "}
          download{dl.tidal_concurrency === 1 ? "" : "s"} at a time (within the worker pool) with
          a gap between starts
          {dl.tidal_hourly_cap > 0 ? ` and a cap of ${dl.tidal_hourly_cap} per hour` : ""}.
        </p>
        {msg && <p className={msg.ok ? "status-ok" : "status-failed"}>{msg.text}</p>}
      </div>

      <div className="source-list">
        {sources.map((s) => {
          const selected = s.qualities.find((q) => q.id === s.quality);
          return (
            <article key={s.name} className={`source-card${s.allowed ? "" : " blocked"}`}>
              <header className="source-head">
                <div className="source-heading">
                  <div className="source-name">
                    {s.label}{" "}
                    <span className={badgeClass(s)}>{stateTitle(s)}</span>
                    {!s.enabled && <span className="badge muted">Disabled</span>}
                    {singleMode && !s.allowed && <span className="badge warn">Not used</span>}
                  </div>
                  <div className="t-sub">{s.description}</div>
                </div>
              </header>

              <p className="source-status">
                <span className={stateClass(s)}>
                  {s.state === "ready"
                    ? s.detail || "Ready"
                    : s.state === "rate_limited" || s.state === "paused"
                      ? pauseDetail(s)
                      : s.detail || stateTitle(s)}
                </span>
                {selected && (
                  <span className="t-sub">
                    {" "}
                    · {selected.label}
                  </span>
                )}
              </p>
              {s.account && s.state === "ready" && (
                <p className="t-sub">
                  Account: {s.account}
                  {s.country ? ` (${s.country})` : ""}
                </p>
              )}
              {s.name === "tidal" && (s.last_refreshed_at || s.expires_at || s.refresh_available) && (
                <p className="t-sub token-state">
                  Token: last refreshed {timeOf(s.last_refreshed_at) || "unknown"} · expires{" "}
                  {timeOf(s.expires_at) || "unknown"} ·{" "}
                  {s.refresh_available ? "refresh available" : "no refresh token"}
                </p>
              )}

              <label className="form-label source-format">
                Format
                <select
                  className="field"
                  value={s.quality}
                  disabled={busy !== null || s.qualities.length === 0}
                  onChange={(e) =>
                    void update({ source_quality: { [s.name]: e.target.value } }, s.name)
                  }
                >
                  {s.qualities.map((q) => (
                    <option key={q.id} value={q.id} disabled={q.available === false}>
                      {q.label}
                      {q.available === false ? " — not on this account" : ""}
                    </option>
                  ))}
                </select>
              </label>
              <p className="dim source-note">
                {selected?.note ? `${selected.note}. ` : ""}
                {s.quality_verified
                  ? "Checked against your account."
                  : "Declared by the source (account check not available)."}
              </p>

              <div className="source-login">
                {s.state === "paused" && (
                  <div className="row source-actions">
                    <button
                      type="button"
                      className="btn primary"
                      disabled={busy !== null}
                      onClick={() => void resumeSource(s.name)}
                    >
                      {busy === `resume-${s.name}` ? "Resuming…" : `Resume ${s.label} downloads`}
                    </button>
                  </div>
                )}
                {s.login === "device_code" && (
                  <>
                    <div className="row source-actions">
                      <button
                        type="button"
                        className="btn primary"
                        disabled={busy !== null}
                        onClick={() => void startTidalLogin()}
                      >
                        {busy === "tidal-login"
                          ? "Starting…"
                          : s.ready
                            ? `Sign in to ${s.label} again`
                            : `Sign in to ${s.label}`}
                      </button>
                      {s.name === "tidal" && (
                        <button
                          type="button"
                          className="btn"
                          disabled={testing || busy !== null}
                          onClick={() => void testTidal()}
                        >
                          {testing ? "Testing…" : "Test connection"}
                        </button>
                      )}
                    </div>
                    {testResult && (
                      <p className={testResult.ok ? "status-ok" : "status-failed"}>
                        {testResult.detail}
                      </p>
                    )}
                    {login && login.source === s.name && (
                      <LoginBox
                        login={login}
                        busy={busy !== null}
                        onCancel={() => void cancelTidalLogin()}
                      />
                    )}
                  </>
                )}
                {s.login === "oauth" && (
                  <div className="row source-actions">
                    {s.configured ? (
                      <button
                        type="button"
                        className="btn"
                        disabled={busy !== null}
                        onClick={() => void connectSpotify()}
                      >
                        {s.signed_in ? `Connect ${s.label} again` : `Connect ${s.label}`}
                      </button>
                    ) : (
                      <span className="dim">Set the Spotify app client ID above first.</span>
                    )}
                  </div>
                )}
              </div>
            </article>
          );
        })}
      </div>
    </section>
  );
}
