import type { ReactNode } from "react";

export function State({
  kind = "empty",
  title,
  text,
  action,
}: {
  kind?: "empty" | "loading" | "error";
  title: string;
  text?: string;
  action?: ReactNode;
}) {
  return (
    <div className={`state state-${kind}`} role={kind === "error" ? "alert" : "status"}>
      {kind === "loading" ? <span className="spinner" aria-hidden="true" /> : <span className="state-mark" aria-hidden="true" />}
      <div className="state-title">{title}</div>
      {text && <p className="state-text">{text}</p>}
      {action && <div className="state-action">{action}</div>}
    </div>
  );
}
