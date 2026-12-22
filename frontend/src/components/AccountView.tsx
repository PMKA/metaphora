import { useState } from "react";
import { api, type TotpSecret } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { applyTextSize, getTextSize, type TextSize } from "../lib/prefs";
import { RecoveryCodes } from "./AuthView";

const SIZE_LABELS: Record<TextSize, string> = {
  compact: "Compact",
  default: "Default",
  large: "Large",
};

export function AccountView({ username, onLoggedOut }: { username: string; onLoggedOut: () => void }) {
  const account = useAsync(api.account, []);
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [pwMsg, setPwMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [textSize, setTextSize] = useState<TextSize>(getTextSize);

  const [totpPassword, setTotpPassword] = useState("");
  const [newTotp, setNewTotp] = useState<TotpSecret | null>(null);
  const [totpCode, setTotpCode] = useState("");
  const [totpMsg, setTotpMsg] = useState<{ ok: boolean; text: string } | null>(null);

  const [regenPassword, setRegenPassword] = useState("");
  const [regenMsg, setRegenMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [codes, setCodes] = useState<string[] | null>(null);

  const msg = (err: unknown) => (err instanceof Error ? err.message : String(err));

  if (codes) {
    return (
      <div className="body single">
        <main className="main">
          <div className="setup">
            <RecoveryCodes codes={codes} onDone={() => setCodes(null)} />
          </div>
        </main>
      </div>
    );
  }

  return (
    <div className="body single">
      <main className="main">
        <div className="setup">
          <h1>Account</h1>
          <p>
            Signed in as <b>{username}</b>.{" "}
            {account.data ? `${account.data.recovery_codes_left} recovery code(s) left.` : ""}
          </p>
          <div className="row">
            <button
              className="btn"
              onClick={async () => {
                await api.logout();
                onLoggedOut();
              }}
            >
              Sign out
            </button>
          </div>

          <hr className="rule" />
          <h2 className="page-title">Text size</h2>
          <p>
            Scales the whole interface on this device. Saved in this browser, so your phone can keep
            its own size.
          </p>
          <div className="text-size-group" role="group" aria-label="Text size">
            {(Object.keys(SIZE_LABELS) as TextSize[]).map((size) => (
              <button
                key={size}
                type="button"
                className={`chip${textSize === size ? " on" : ""}`}
                aria-pressed={textSize === size}
                onClick={() => {
                  setTextSize(size);
                  applyTextSize(size);
                }}
              >
                {SIZE_LABELS[size]}
              </button>
            ))}
          </div>

          <hr className="rule" />
          <h2 className="page-title">Change password</h2>
          <p>Changing your password signs out every other session.</p>
          <form
            className="form-stack"
            onSubmit={async (e) => {
              e.preventDefault();
              if (next !== confirm) {
                setPwMsg({ ok: false, text: "New passwords do not match" });
                return;
              }
              try {
                await api.changePassword(current, next);
                setPwMsg({ ok: true, text: "Password changed." });
                setCurrent("");
                setNext("");
                setConfirm("");
              } catch (err) {
                setPwMsg({ ok: false, text: msg(err) });
              }
            }}
          >
            <label className="form-label">
              Current password
              <input
                className="field"
                type="password"
                autoComplete="current-password"
                value={current}
                onChange={(e) => setCurrent(e.target.value)}
                required
              />
            </label>
            <label className="form-label">
              New password (at least 10 characters)
              <input
                className="field"
                type="password"
                autoComplete="new-password"
                value={next}
                onChange={(e) => setNext(e.target.value)}
                required
              />
            </label>
            <label className="form-label">
              Confirm new password
              <input
                className="field"
                type="password"
                autoComplete="new-password"
                value={confirm}
                onChange={(e) => setConfirm(e.target.value)}
                required
              />
            </label>
            <button className="btn primary">Change password</button>
          </form>
          {pwMsg && <p className={pwMsg.ok ? "status-ok" : "status-failed"}>{pwMsg.text}</p>}

          <hr className="rule" />
          <h2 className="page-title">Authenticator (TOTP)</h2>
          <p>
            Reset the authenticator if you have a new phone. You will be shown a new key and new
            recovery codes; your current session stays signed in.
          </p>
          {!newTotp ? (
            <form
              className="form-stack"
              onSubmit={async (e) => {
                e.preventDefault();
                try {
                  const secret = await api.resetTotp(totpPassword);
                  setNewTotp(secret);
                  setTotpMsg(null);
                  setTotpPassword("");
                } catch (err) {
                  setTotpMsg({ ok: false, text: msg(err) });
                }
              }}
            >
              <label className="form-label">
                Confirm with your password
                <input
                  className="field"
                  type="password"
                  autoComplete="current-password"
                  value={totpPassword}
                  onChange={(e) => setTotpPassword(e.target.value)}
                  required
                />
              </label>
              <button className="btn">Reset authenticator</button>
            </form>
          ) : (
            <>
              <p className="page-sub" style={{ marginBottom: 6 }}>
                New key (add it to your authenticator, then confirm with a 6-digit code):
              </p>
              <code className="totp-secret">{newTotp.totp_secret}</code>
              <form
                className="form-stack"
                onSubmit={async (e) => {
                  e.preventDefault();
                  try {
                    const result = await api.confirmTotp(totpCode.trim());
                    setNewTotp(null);
                    setTotpCode("");
                    setCodes(result.recovery_codes);
                    setTotpMsg({ ok: true, text: "Authenticator updated." });
                    account.reload();
                  } catch (err) {
                    setTotpMsg({ ok: false, text: msg(err) });
                  }
                }}
              >
                <label className="form-label">
                  6-digit code from the new authenticator
                  <input
                    className="field"
                    autoComplete="one-time-code"
                    value={totpCode}
                    onChange={(e) => setTotpCode(e.target.value)}
                    required
                  />
                </label>
                <button className="btn primary">Confirm new authenticator</button>
              </form>
            </>
          )}
          {totpMsg && <p className={totpMsg.ok ? "status-ok" : "status-failed"}>{totpMsg.text}</p>}

          <hr className="rule" />
          <h2 className="page-title">Recovery codes</h2>
          <p>Generate a fresh set of one-time recovery codes (old ones stop working).</p>
          <form
            className="form-stack"
            onSubmit={async (e) => {
              e.preventDefault();
              try {
                const result = await api.regenerateRecoveryCodes(regenPassword);
                setRegenPassword("");
                setCodes(result.recovery_codes);
                setRegenMsg({ ok: true, text: "New recovery codes generated." });
                account.reload();
              } catch (err) {
                setRegenMsg({ ok: false, text: msg(err) });
              }
            }}
          >
            <label className="form-label">
              Confirm with your password
              <input
                className="field"
                type="password"
                autoComplete="current-password"
                value={regenPassword}
                onChange={(e) => setRegenPassword(e.target.value)}
                required
              />
            </label>
            <button className="btn">Generate new recovery codes</button>
          </form>
          {regenMsg && <p className={regenMsg.ok ? "status-ok" : "status-failed"}>{regenMsg.text}</p>}
        </div>
      </main>
    </div>
  );
}
