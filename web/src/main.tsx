import "@fontsource-variable/inter";
import "@fontsource/jetbrains-mono/400.css";
import "@fontsource/jetbrains-mono/600.css";
import "./styles.css";
import * as Tooltip from "@radix-ui/react-tooltip";
import { QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { queryClient } from "./lib/queries";

// The theme is applied before the first paint (the page's CSP allows no inline scripts, so it lives here).
try {
  const t = JSON.parse(localStorage.getItem("rl.theme") || '"glass"');
  document.documentElement.dataset.theme = t === "editorial" ? "editorial" : "glass";
  const m = JSON.parse(localStorage.getItem("rl.mode") || '"system"');
  document.documentElement.dataset.scheme = m === "light" || m === "dark" ? m : matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
} catch { document.documentElement.dataset.scheme = "light"; }

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <Tooltip.Provider delayDuration={350}>
        <App />
      </Tooltip.Provider>
    </QueryClientProvider>
  </StrictMode>,
);
