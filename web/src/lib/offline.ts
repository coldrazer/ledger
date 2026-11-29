// Offline (spec item 119): the banner shows while the browser is offline; edits made meanwhile wait in a queue
// and are sent in order when the connection returns.
import { useEffect } from "react";
import { refreshLedger } from "./queries";
import { errorToast, toast, useUI } from "./store";

export function useOfflineQueue() {
  useEffect(() => {
    const flush = async () => {
      useUI.getState().set({ online: true });
      const q = useUI.getState().queue;
      if (!q.length) return;
      let sent = 0;
      for (const item of q) {
        try { await item.run(); sent++; } catch (e) { errorToast(e); }
        useUI.getState().dequeue(item.id);
      }
      refreshLedger();
      if (sent) toast(`Back online — sent ${sent} saved change${sent === 1 ? "" : "s"}.`);
    };
    const off = () => useUI.getState().set({ online: false });
    window.addEventListener("online", flush);
    window.addEventListener("offline", off);
    return () => { window.removeEventListener("online", flush); window.removeEventListener("offline", off); };
  }, []);
}
