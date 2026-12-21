import { useEffect, useState } from "react";
import { api, type Status } from "../lib/api";
import { useAsync } from "../lib/useAsync";

export function SetupView({ status, onChange }: { status: Status; onChange: () => void }) {
  const { source, target } = status;
  const loopback = /^http:\/\/127\.0\.0\.1[:/]/.test(status.redirect_uri);
  const settings = useAsync(api.settings, []);
  const [spotifyId, setSpotifyId] = useState("");
  const [ndUrl, setNdUrl] = useState("");
  const [ndUser, setNdUser] = useState("");
  const [ndPass, setNdPass] = useState("");
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [pasted, setPasted] = useState("");
  const [pasteMsg, setPasteMsg] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    const data = settings.data;
    if (!data) return;
    setSpotifyId(data.spotify_client_id ?? "");
    setNdUrl(data.navidrome_url ?? "");
    setNdUser(data.navidrome_user ?? "");
    setNdPass("");
  }, [settings.data]);

  const save = async (body: {
    spotify_client_id?: string;
    navidrome_url?: string;
    navidrome_user?: string;
    navidrome_password?: string;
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
          <p className="dim" style={{ fontSize: "var(--f-xs)" }}>
            Credentials and TOTP seeds are encrypted with the server key (currently from{" "}
            {settings.data?.secret_key_source === "env"
              ? "METAPHORA_SECRET_KEY"
              : "the generated key file in /data"}
            ). If that key is ever lost, only the stored Spotify/Navidrome credentials need
            re-entering — your library, playlists and database are unaffected.
          </p>

          <hr className="rule" />
          <h2 className="page-title">
            Import folder ·{" "}
            {status.import_enabled ? (
              <span className="status-ok">on</span>
            ) : (
              <span className="dim">off</span>
            )}
          </h2>
          <p>
            Set <code>METAPHORA_INBOX_DIR</code> and <code>METAPHORA_LIBRARY_DIR</code> to have new
            files filed into your library and matched automatically.
          </p>
          <p className="dim" style={{ fontSize: "var(--f-xs)" }}>
            Metaphora {status.version}
          </p>
        </div>
      </main>
    </div>
  );
}
