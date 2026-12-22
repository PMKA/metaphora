import { useEffect, useState } from "react";
import { api, type TotpSecret } from "../lib/api";

function ErrorLine({ text }: { text: string | null }) {
  if (!text) return null;
  return <p className="status-failed" style={{ margin: "10px 0 0" }}>{text}</p>;
}

function errText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

export function RecoveryCodes({ codes, onDone }: { codes: string[]; onDone: () => void }) {
  const [saved, setSaved] = useState(false);
  return (
    <div>
      <h2 className="page-title">Recovery codes</h2>
      <p>
        Save these somewhere safe (password manager). Each one can be used once if you lose your
        authenticator. They are shown only this once.
      </p>
      <div className="recovery-codes">
        {codes.map((c) => (
          <code key={c}>{c}</code>
        ))}
      </div>
      <label className="toggle" style={{ margin: "14px 0" }}>
        <input type="checkbox" checked={saved} onChange={(e) => setSaved(e.target.checked)} /> I have
        saved these codes
      </label>
      <div className="row">
        <button className="btn primary" disabled={!saved} onClick={onDone}>
          Continue
        </button>
      </div>
    </div>
  );
}

export function LoginView({ onDone }: { onDone: () => void }) {
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  return (
    <div className="auth-page">
      <form
        className="auth-card"
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          setError(null);
          try {
            await api.login({ username, password });
            onDone();
          } catch (err) {
            setError(errText(err));
          } finally {
            setBusy(false);
          }
        }}
      >
        <div className="wordmark" style={{ fontSize: "var(--f-lg)" }}>
          metaphora<span>.</span>
        </div>
        <h1 className="page-title" style={{ marginTop: 18 }}>
          Sign in
        </h1>
        <p className="page-sub">Password, then a code from your authenticator app.</p>
        <label className="form-label">
          Username
          <input
            className="field"
            autoComplete="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            required
          />
        </label>
        <label className="form-label">
          Password
          <input
            className="field"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
          />
        </label>
        <button className="btn primary" style={{ marginTop: 14 }} disabled={busy}>
          {busy ? "Checking…" : "Continue"}
        </button>
        <ErrorLine text={error} />
      </form>
    </div>
  );
}

export function SetupWizard({ onDone }: { onDone: () => void }) {
  const [token, setToken] = useState("");
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  return (
    <div className="auth-page">
      <form
        className="auth-card"
        onSubmit={async (e) => {
          e.preventDefault();
          if (password !== confirm) {
            setError("Passwords do not match");
            return;
          }
          setBusy(true);
          setError(null);
          try {
            await api.setup({ token: token.trim(), username: username.trim(), password });
            onDone();
          } catch (err) {
            setError(errText(err));
          } finally {
            setBusy(false);
          }
        }}
      >
        <div className="wordmark" style={{ fontSize: "var(--f-lg)" }}>
          metaphora<span>.</span>
        </div>
        <h1 className="page-title" style={{ marginTop: 18 }}>
          First-run setup
        </h1>
        <p className="page-sub">
          Enter the one-time token printed in the container log, then create the admin account.
          The token is single use and expires shortly.
        </p>
        <label className="form-label">
          Setup token
          <input
            className="field"
            autoComplete="off"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            required
          />
        </label>
        <label className="form-label">
          Username
          <input
            className="field"
            autoComplete="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            required
          />
        </label>
        <label className="form-label">
          Password (at least 10 characters)
          <input
            className="field"
            type="password"
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
          />
        </label>
        <label className="form-label">
          Confirm password
          <input
            className="field"
            type="password"
            autoComplete="new-password"
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
            required
          />
        </label>
        <button className="btn primary" style={{ marginTop: 14 }} disabled={busy}>
          {busy ? "Creating…" : "Create account"}
        </button>
        <ErrorLine text={error} />
      </form>
    </div>
  );
}

export function TotpChallenge({
  username,
  enrolled,
  onDone,
}: {
  username: string | null;
  enrolled: boolean;
  onDone: () => void;
}) {
  const [secret, setSecret] = useState<TotpSecret | null>(null);
  const [code, setCode] = useState("");
  const [codes, setCodes] = useState<string[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!enrolled) {
      api
        .setupTotpSecret()
        .then(setSecret)
        .catch((err) => setError(errText(err)));
    }
  }, [enrolled]);

  if (codes) {
    return (
      <div className="auth-page">
        <div className="auth-card">
          <RecoveryCodes codes={codes} onDone={onDone} />
        </div>
      </div>
    );
  }

  return (
    <div className="auth-page">
      <form
        className="auth-card"
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          setError(null);
          try {
            const result = await api.loginTotp(code.trim());
            if (result.recovery_codes && result.recovery_codes.length > 0) {
              setCodes(result.recovery_codes);
            } else {
              onDone();
            }
          } catch (err) {
            setError(errText(err));
          } finally {
            setBusy(false);
          }
        }}
      >
        <div className="wordmark" style={{ fontSize: "var(--f-lg)" }}>
          metaphora<span>.</span>
        </div>
        <h1 className="page-title" style={{ marginTop: 18 }}>
          {enrolled ? "Two-factor code" : "Set up your authenticator"}
        </h1>
        {!enrolled && (
          <>
            <p className="page-sub">
              {username ? `Welcome, ${username}. ` : ""}
              Add this key to your authenticator app (Google Authenticator, 1Password, Bitwarden,
              etc.), then enter the 6-digit code it shows.
            </p>
            {secret ? (
              <>
                <p className="page-sub" style={{ marginBottom: 6 }}>
                  Key:
                </p>
                <code className="totp-secret">{secret.totp_secret}</code>
                <p className="dim" style={{ fontSize: "var(--f-xs)", wordBreak: "break-all" }}>
                  {secret.otpauth_uri}
                </p>
              </>
            ) : (
              <p className="dim">Loading enrolment key…</p>
            )}
          </>
        )}
        {enrolled && (
          <p className="page-sub">
            Enter the 6-digit code from your authenticator, or one of your recovery codes.
          </p>
        )}
        <label className="form-label">
          {enrolled ? "Authenticator or recovery code" : "6-digit code"}
          <input
            className="field"
            inputMode="text"
            autoComplete="one-time-code"
            autoFocus
            value={code}
            onChange={(e) => setCode(e.target.value)}
            required
          />
        </label>
        <button className="btn primary" style={{ marginTop: 14 }} disabled={busy}>
          {busy ? "Checking…" : "Verify"}
        </button>
        <ErrorLine text={error} />
      </form>
    </div>
  );
}
