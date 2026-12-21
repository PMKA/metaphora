import { useState } from "react";
import { api, type Status } from "../lib/api";

export function SetupView({ status, onChange }: { status: Status; onChange: () => void }) {
  const [pasted, setPasted] = useState("");
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const { source, target } = status;
  const loopback = /^http:\/\/127\.0\.0\.1[:/]/.test(status.redirect_uri);

  return (
    <div className="body single">
      <main className="main">
        <div className="setup">
          <h1>Setup</h1>
          <p>Metaphora reads your Spotify playlists and writes copies, covers included, into Navidrome.</p>

          <hr className="rule" />
          <h2 className="page-title">
            Spotify <span className={source.ready ? "status-ok" : "status-failed"}>· {source.ready ? `connected as ${source.account}` : source.detail}</span>
          </h2>
          {!source.configured ? (
            <ol>
              <li>
                Create an app at <a href="https://developer.spotify.com/dashboard" target="_blank" rel="noreferrer">developer.spotify.com/dashboard</a>{" "}
                and tick Web API.
              </li>
              <li>
                Add this redirect URI to it: <code>{status.redirect_uri}</code>
              </li>
              <li>
                Set <code>METAPHORA_SPOTIFY_CLIENT_ID</code> to the app's client ID and restart Metaphora.
              </li>
            </ol>
          ) : (
            <>
              <p>
                Your Spotify app's redirect URI must be exactly <code>{status.redirect_uri}</code>.
              </p>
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
                    Spotify only sends you back to <code>127.0.0.1</code> or an https address. If you opened Metaphora from
                    another machine, the page after signing in won't load. Copy its address from the browser bar and paste
                    it here.
                  </p>
                  <form
                    className="row"
                    onSubmit={async (e) => {
                      e.preventDefault();
                      try {
                        await api.spotifyPasteBack(pasted);
                        setMsg({ ok: true, text: "Spotify is connected." });
                        setPasted("");
                        onChange();
                      } catch (err) {
                        setMsg({ ok: false, text: err instanceof Error ? err.message : String(err) });
                      }
                    }}
                  >
                    <input className="field" placeholder="http://127.0.0.1:8484/api/auth/spotify/callback?code=…" value={pasted} onChange={(e) => setPasted(e.target.value)} />
                    <button className="btn" disabled={!pasted}>
                      Finish
                    </button>
                  </form>
                  {msg && <p className={msg.ok ? "status-ok" : "status-failed"}>{msg.text}</p>}
                </>
              )}
            </>
          )}

          <hr className="rule" />
          <h2 className="page-title">
            Navidrome <span className={target.ready ? "status-ok" : "status-failed"}>· {target.ready ? `${target.detail}, as ${target.account}` : target.detail}</span>
          </h2>
          <p>
            Set <code>METAPHORA_NAVIDROME_URL</code>, <code>METAPHORA_NAVIDROME_USER</code> and{" "}
            <code>METAPHORA_NAVIDROME_PASSWORD</code>. Playlists are created as this user. For covers, Navidrome needs{" "}
            <code>EnableArtworkUpload</code> on (it is by default).
          </p>

          <hr className="rule" />
          <h2 className="page-title">Import folder · {status.import_enabled ? <span className="status-ok">on</span> : <span className="dim">off</span>}</h2>
          <p>
            Set <code>METAPHORA_INBOX_DIR</code> and <code>METAPHORA_LIBRARY_DIR</code> to have new files filed into your
            library and matched automatically.
          </p>
          <p className="dim" style={{ fontSize: "var(--f-xs)" }}>Metaphora {status.version}</p>
        </div>
      </main>
    </div>
  );
}
