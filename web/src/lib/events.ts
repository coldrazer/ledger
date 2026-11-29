// Live updates (spec item 65): one Server-Sent Events stream per tab. Job and line events refresh the right
// queries (debounced) and move upload rows through Cleaning → Extracting → Ready.
import { useEffect } from "react";
import { queryClient, refreshLedger } from "./queries";
import { announce, useUI } from "./store";

let timer: any = null;
const soon = () => { clearTimeout(timer); timer = setTimeout(() => refreshLedger(queryClient), 350); };

export function useLiveEvents(enabled: boolean) {
  useEffect(() => {
    if (!enabled || typeof EventSource === "undefined") return;
    const es = new EventSource("/api/events");
    const onEntry = (ev: MessageEvent) => {
      const d = JSON.parse(ev.data);
      queryClient.invalidateQueries({ queryKey: ["entry", d.id] });
      if (d.ai_state === "done" || d.ai_state === "error") {
        const st = useUI.getState();
        for (const u of st.uploads) if (u.entryId === d.id && (u.status === "cleaning" || u.status === "extracting")) {
          st.upsertUpload({ key: u.key, status: d.ai_state === "done" ? "ready" : "failed", error: d.error });
          announce(d.ai_state === "done" ? `${u.rec || u.name} is ready.` : `${u.rec || u.name} couldn't be read.`);
        }
      }
      soon();
    };
    const onJob = (ev: MessageEvent) => {
      const d = JSON.parse(ev.data);
      const st = useUI.getState();
      if (d.entry_id) for (const u of st.uploads) {
        if (u.entryId !== d.entry_id || !["cleaning", "extracting"].includes(u.status)) continue;
        if (d.kind === "read" && d.status === "running") st.upsertUpload({ key: u.key, status: "extracting" });
        if (d.kind === "read" && d.status === "dead") st.upsertUpload({ key: u.key, status: "failed", error: d.error || "Couldn't be read" });
      }
      if (["done", "dead"].includes(d.status)) soon();
      if (d.kind === "packet" && d.status === "done") { queryClient.invalidateQueries({ queryKey: ["project"] }); queryClient.invalidateQueries({ queryKey: ["preview"] }); }
    };
    es.addEventListener("entry", onEntry);
    es.addEventListener("job", onJob);
    es.addEventListener("upload", soon);
    es.addEventListener("packet", () => { queryClient.invalidateQueries({ queryKey: ["project"] }); queryClient.invalidateQueries({ queryKey: ["preview"] }); });
    return () => es.close();
  }, [enabled]);
}
