import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { applyTextSize, getTextSize } from "./lib/prefs";
import "./styles.css";

applyTextSize(getTextSize());

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
