import { api } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { when } from "../lib/format";

const LABEL = { imported: "Added", duplicate: "Already there", needs_tags: "Needs tags", failed: "Failed" } as const;
const CLASS = { imported: "status-ok", duplicate: "dim", needs_tags: "status-partial", failed: "status-failed" } as const;

export function ImportsView() {
  const rows = useAsync(api.imports, [], 10000);
  return (
    <div className="body single">
      <main className="main">
        <div className="page">
          <h1 className="page-title">Imports</h1>
          <p className="page-sub">
            Files dropped in the import folder are filed into your library by their tags. Files without title, artist or
            album tags wait in <code>_needs_tags</code>.
          </p>
          <table className="tbl">
            <thead>
              <tr>
                <th className="first">When</th>
                <th>Track</th>
                <th>Result</th>
                <th className="last hide-sm">Where</th>
              </tr>
            </thead>
            <tbody>
              {(rows.data ?? []).map((r) => (
                <tr key={r.id}>
                  <td className="first nowrap dim">{when(r.created_at)}</td>
                  <td>
                    <div className="t-title">{r.title || r.file_name}</div>
                    <div className="t-sub">{[r.artist, r.album].filter(Boolean).join(" · ")}</div>
                  </td>
                  <td className={CLASS[r.status]}>{LABEL[r.status]}</td>
                  <td className="last hide-sm show-card faint">
                    <div className="ellip" style={{ maxWidth: 420 }} title={r.dest_path ?? r.message}>
                      {r.dest_path ?? r.message}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {rows.data?.length === 0 && <p className="page-sub" style={{ marginTop: 16 }}>Nothing imported yet.</p>}
        </div>
      </main>
    </div>
  );
}
