import { useEffect, useRef, useState } from "react";
import { api, type Status, type TidalTest } from "../lib/api";
import { useAsync } from "../lib/useAsync";

export function SetupView({ status, onChange }: { status: Status; onChange: () => void }) {
  const { source, target } = status;
  const loopback = /^http:\/\/127\.0\.0\.1[:/]/.test(status.redirect_uri);
  const settings = useAsync(api.settings, []);
  const dlSettings = useAsync(api.downloadSettings, [], 10000);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<TidalTest | null>(null);
  const [dlMsg, setDlMsg] = useState<string | null>(null);
  const [spotifyId, setSpotifyId] = useState("");
  const [ndUrl, setNdUrl] = useState("");
  const [ndUser, setNdUser] = useState("");
  const [ndPass, setNdPass] = useState("");
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [pasted, setPasted] = useState("");
  const [pasteMsg, setPasteMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [layout, setLayout] = useState("{artist}/{album}{album_year}/{trackpad}{title}{ext}");
  const [multidisc, setMultidisc] = useState<"flat" | "subfolder">("flat");
  const [subdir, setSubdir] = useState("");
  const [dedup, setDedup] = useState(true);
  const [preview, setPreview] = useState<string | null>(null);
  const [previewErr, setPreviewErr] = useState<string | null>(null);
  const previewTimer = useRef<number | null>(null);

  useEffect(() => {
    const data = settings.data;
    if (!data) return;
    setSpotifyId(data.spotify_client_id ?? "");
    setNdUrl(data.navidrome_url ?? "");
    setNdUser(data.navidrome_user ?? "");
    setNdPass("");
    setLayout(data.import_layout);
    setMultidisc(data.import_multidisc);
    setSubdir(data.import_subdir);
    setDedup(data.import_nd_dedup);
  }, [settings.data]);

  useEffect(() => {
    if (previewTimer.current) window.clearTimeout(previewTimer.current);
    previewTimer.current = window.setTimeout(async () => {
      if (!layout.trim()) {
        setPreview(null);
        setPreviewErr("Layout cannot be empty");
        return;
      }
      try {
        const result = await api.importPreview({ layout, multidisc, subdir });
        setPreview(result.path);
        setPreviewErr(null);
      } catch (err) {
        setPreview(null);
        setPreviewErr(err instanceof Error ? err.message : String(err));
      }
    }, 250);
    return () => {
      if (previewTimer.current) window.clearTimeout(previewTimer.current);
    };
  }, [layout, multidisc, subdir]);

  const save = async (body: {
    spotify_client_id?: string;
    navidrome_url?: string;
    navidrome_user?: string;
    navidrome_password?: string;
    import_layout?: string;
    import_multidisc?: "flat" | "subfolder";
    import_subdir?: string;
    import_nd_dedup?: boolean;
  }) => {
    setMsg(null);
    try {
      await api.saveSettings(body);
      setMsg({ ok: true, text: "Saved. Connections reloaded." });
      await settings.reload();
      onChange();
    } catch (err) {
      setMsg({ ok: false, text: err instanceof Error ? err.message : String(err) });
    }
  };

  return (
    <div className="body single">
      <main className="main">
        <div className="setup">
          <h1>Setup</h1>
          <p>
            Configure Spotify and Navidrome here. Saved values take precedence over environment
            variables, and secrets are encrypted at rest.
          </p>

          <hr className="rule" />
          <h2 className="page-title">Spotify</h2>
          <p>
            Status:{" "}
            <span className={source.ready ? "status-ok" : source.configured ? "status-partial" : "status-failed"}>
              {source.ready ? `connected as ${source.account}` : source.detail}
            </span>
          </p>
          <p>
            Create an app at{" "}
            <a href="https://developer.spotify.com/dashboard" target="_blank" rel="noreferrer">
              developer.spotify.com/dashboard
            </a>{" "}
            (tick Web API) and add this redirect URI: <code>{status.redirect_uri}</code>
          </p>
          <form
            className="form-stack"
            onSubmit={async (e) => {
              e.preventDefault();
              await save({ spotify_client_id: spotifyId });
            }}
          >
            <label className="form-label">
              Spotify app client ID
              <input
                className="field"
                autoComplete="off"
                value={spotifyId}
                onChange={(e) => setSpotifyId(e.target.value)}
                placeholder="Client ID from the Spotify dashboard"
              />
            </label>
            <button className="btn">Save Spotify client ID</button>
          </form>
          {source.configured && (
            <>
              <div className="row">
                <button
                  className="btn primary"
                  onClick={async () => {
                    const { url } = await api.spotifyLogin();
                    window.location.href = url;
                  }}
                >
                  {source.ready ? "Connect again" : "Connect Spotify"}
                </button>
                {source.ready && (
                  <button
                    className="btn"
                    onClick={async () => {
                      await api.spotifyDisconnect();
                      onChange();
                    }}
                  >
                    Disconnect
                  </button>
                )}
              </div>
              {loopback && (
                <>
                  <p style={{ marginTop: 20 }}>
                    Spotify only sends you back to <code>127.0.0.1</code> or an https address. If
                    you opened Metaphora from another machine, copy the address from the browser
                    bar after signing in and paste it here.
                  </p>
                  <form
                    className="row"
                    onSubmit={async (e) => {
                      e.preventDefault();
                      try {
                        await api.spotifyPasteBack(pasted);
                        setPasteMsg({ ok: true, text: "Spotify is connected." });
                        setPasted("");
                        onChange();
                      } catch (err) {
                        setPasteMsg({
                          ok: false,
                          text: err instanceof Error ? err.message : String(err),
                        });
                      }
                    }}
                  >
                    <input
                      className="field"
                      placeholder="http://127.0.0.1:8484/api/auth/spotify/callback?code=…"
                      value={pasted}
                      onChange={(e) => setPasted(e.target.value)}
                    />
                    <button className="btn" disabled={!pasted}>
                      Finish
                    </button>
                  </form>
                  {pasteMsg && (
                    <p className={pasteMsg.ok ? "status-ok" : "status-failed"}>{pasteMsg.text}</p>
                  )}
                </>
              )}
            </>
          )}

          <hr className="rule" />
          <h2 className="page-title">Navidrome</h2>
          <p>
            Status:{" "}
            <span className={target.ready ? "status-ok" : target.configured ? "status-partial" : "status-failed"}>
              {target.ready ? `${target.detail}, as ${target.account}` : target.detail}
            </span>
          </p>
          <p>
            Playlists are created as this user. For covers, Navidrome needs{" "}
            <code>EnableArtworkUpload</code> on (it is by default).
          </p>
          <form
            className="form-stack"
            onSubmit={async (e) => {
              e.preventDefault();
              const body: {
                navidrome_url: string;
                navidrome_user: string;
                navidrome_password?: string;
              } = { navidrome_url: ndUrl, navidrome_user: ndUser };
              if (ndPass) body.navidrome_password = ndPass;
              await save(body);
              setNdPass("");
            }}
          >
            <label className="form-label">
              Navidrome URL
              <input
                className="field"
                placeholder="http://navidrome:4533"
                value={ndUrl}
                onChange={(e) => setNdUrl(e.target.value)}
              />
            </label>
            <label className="form-label">
              Username
              <input
                className="field"
                autoComplete="off"
                value={ndUser}
                onChange={(e) => setNdUser(e.target.value)}
              />
            </label>
            <label className="form-label">
              Password {settings.data?.navidrome_password_set ? "(saved — leave blank to keep)" : ""}
              <input
                className="field"
                type="password"
                autoComplete="new-password"
                value={ndPass}
                onChange={(e) => setNdPass(e.target.value)}
                placeholder={settings.data?.navidrome_password_set ? "••••••••" : ""}
              />
            </label>
            <button className="btn">Save Navidrome settings</button>
          </form>
          {msg && <p className={msg.ok ? "status-ok" : "status-failed"}>{msg.text}</p>}

          <hr className="rule" />
          <h2 className="page-title">Tidal downloads</h2>
          {(() => {
            const dl = dlSettings.data;
            const tidal = dl?.tidal;
            if (!tidal)
              return <p className="dim">{dlSettings.error ? dlSettings.error : "Checking Tidal status…"}</p>;
            const cls =
              tidal.status === "ready"
                ? "status-ok"
                : tidal.status === "disabled"
                  ? "dim"
                  : tidal.expired || tidal.status === "not_signed_in"
                    ? "status-partial"
                    : "status-failed";
            const label =
              tidal.status === "ready"
                ? `Ready — signed in as user ${tidal.account ?? "?"}${tidal.country ? `, ${tidal.country}` : ""}, quality ${tidal.quality}`
                : tidal.status === "not_signed_in"
                  ? "Not signed in — run the tiddl login in the container"
                  : tidal.status === "expired"
                    ? "Session expired — run the tiddl login in the container again"
                    : tidal.status === "missing_binary"
                      ? "tiddl binary missing in the container"
                      : tidal.detail;
            const bothOff = !dl?.tidal_enabled && !dl?.spotify_enabled;
            const nextSources = (tidalOn: boolean, spotifyOn: boolean) =>
              [
                ...(tidalOn ? (["tidal"] as const) : []),
                ...(spotifyOn ? (["spotify"] as const) : []),
              ];
            const updateDl = async (body: Parameters<typeof api.setDownloadSettings>[0]) => {
              setDlMsg(null);
              try {
                await api.setDownloadSettings(body);
                await dlSettings.reload();
              } catch (err) {
                setDlMsg(err instanceof Error ? err.message : String(err));
              }
            };
            return (
              <>
                <p>
                  Status: <span className={cls}>{label}</span>
                </p>
                <div className="row">
                  <button
                    className="btn"
                    disabled={testing}
                    onClick={async () => {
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
                        await dlSettings.reload();
                      }
                    }}
                  >
                    {testing ? "Testing…" : "Test connection"}
                  </button>
                  {testResult && (
                    <span className={testResult.ok ? "status-ok" : "status-failed"}>
                      {testResult.detail}
                    </span>
                  )}
                </div>
                <details style={{ marginTop: 10 }}>
                  <summary className="dim">Tidal login is done once from the container CLI</summary>
                  <p className="dim" style={{ fontSize: "var(--f-xs)" }}>
                    Run this in the container, open the link.tidal.com address it prints, and enter
                    the code Tidal emails you:
                    <br />
                    <code>
                      docker exec -it metaphora sh -c &apos;TIDDL_PATH=/data/tiddl tiddl auth login&apos;
                    </code>
                  </p>
                </details>

                <h3 className="page-title" style={{ fontSize: "var(--f-md)" }}>
                  Download sources
                </h3>
                <p className="dim" style={{ fontSize: "var(--f-xs)" }}>
                  Order is always Tidal first, then Spotify. Tidal runs one download at a time with
                  a gap and a cap of {dl.tidal_hourly_cap} per hour.
                </p>
                <label className="toggle" style={{ margin: "8px 0", marginLeft: 0 }}>
                  <input
                    type="checkbox"
                    checked={dl.tidal_enabled}
                    disabled={dl.tidal_enabled && !dl.spotify_enabled}
                    onChange={(e) =>
                      void updateDl({
                        tidal_enabled: e.target.checked,
                        sources: nextSources(e.target.checked, dl.spotify_enabled),
                      })
                    }
                  />{" "}
                  Tidal (FLAC via tiddl)
                </label>
                <label className="toggle" style={{ margin: "8px 0", marginLeft: 0 }}>
                  <input
                    type="checkbox"
                    checked={dl.spotify_enabled}
                    disabled={dl.spotify_enabled && !dl.tidal_enabled}
                    onChange={(e) =>
                      void updateDl({
                        spotify_enabled: e.target.checked,
                        sources: nextSources(dl.tidal_enabled, e.target.checked),
                      })
                    }
                  />{" "}
                  Spotify (spotify-lossless)
                </label>
                {!dl.spotify_enabled && (
                  <p className="dim" style={{ fontSize: "var(--f-xs)" }}>
                    Spotify downloads are paused; re-enable here when wanted.
                  </p>
                )}
                {bothOff && (
                  <p className="status-partial">No source is enabled; nothing will be queued.</p>
                )}
                <label className="form-label" style={{ marginTop: 8 }}>
                  Tidal quality
                  <select
                    className="field"
                    value={dl.tidal_quality}
                    onChange={(e) =>
                      void updateDl({
                        tidal_quality: e.target.value === "max" ? "max" : "high",
                      })
                    }
                  >
                    <option value="high">High — FLAC 16-bit/44.1 kHz (default)</option>
                    <option value="max">Max — up to 24-bit/192 kHz (opt-in)</option>
                  </select>
                </label>
                {dlMsg && <p className="status-failed">{dlMsg}</p>}
              </>
            );
          })()}

          <hr className="rule" />
          <p className="dim" style={{ fontSize: "var(--f-xs)" }}>
            Credentials and TOTP seeds are encrypted with the server key (currently from{" "}
            {settings.data?.secret_key_source === "env"
              ? "METAPHORA_SECRET_KEY"
              : "the generated key file in /data"}
            ). If that key is ever lost, only the stored Spotify/Navidrome credentials need
            re-entering — your library, playlists and database are unaffected.
          </p>

          <hr className="rule" />
          <h2 className="page-title">Import folder</h2>
          <p>
            Downloads and inbox drops are staged in the inbox folder, then filed into the library
            using this layout. Placeholders:{" "}
            <code>{"{artist} {album} {year} {album_year} {track} {trackpad} {disc} {title} {ext}"}</code>
            .
          </p>
          <form
            className="form-stack"
            onSubmit={async (e) => {
              e.preventDefault();
              await save({
                import_layout: layout.trim(),
                import_multidisc: multidisc,
                import_subdir: subdir.trim(),
                import_nd_dedup: dedup,
              });
            }}
          >
            <label className="form-label">
              Path layout (under the library folder)
              <input
                className="field"
                autoComplete="off"
                value={layout}
                onChange={(e) => setLayout(e.target.value)}
                placeholder="{artist}/{album}/{title}{ext}"
                required
              />
            </label>
            <div className="form-label">
              Example for a track in a multi-disc album (disc 2, track 3, 2019):
              <code className="preview-path">
                {previewErr ? previewErr : preview ? `Music/Albums/${preview}` : "…"}
              </code>
            </div>
            <label className="form-label">
              Multi-disc albums
              <select
                className="field"
                value={multidisc}
                onChange={(e) => setMultidisc(e.target.value as "flat" | "subfolder")}
              >
                <option value="flat">flat (keep disc numbers in layout placeholders)</option>
                <option value="subfolder">CDn subfolder for disc 2+</option>
              </select>
            </label>
            <label className="form-label">
              Optional subfolder under the library (e.g. Imported)
              <input
                className="field"
                autoComplete="off"
                value={subdir}
                onChange={(e) => setSubdir(e.target.value)}
                placeholder=""
              />
            </label>
            <label className="toggle" style={{ margin: "12px 0 0", marginLeft: 0 }}>
              <input
                type="checkbox"
                checked={dedup}
                onChange={(e) => setDedup(e.target.checked)}
              />{" "}
              Skip files already in the Navidrome library (ISRC, then title+artist+album)
            </label>
            <button className="btn primary" disabled={!layout.trim()}>
              Save import settings
            </button>
          </form>
          <p className="dim" style={{ fontSize: "var(--f-xs)" }}>
            Import folder is currently{" "}
            {status.import_enabled ? (
              <span className="status-ok">on</span>
            ) : (
              <span className="dim">off (set METAPHORA_INBOX_DIR / METAPHORA_LIBRARY_DIR)</span>
            )}
            . The inbox/library mount paths themselves stay in the container environment.
          </p>
          <p className="dim" style={{ fontSize: "var(--f-xs)" }}>
            Metaphora {status.version}
          </p>
        </div>
      </main>
    </div>
  );
}
