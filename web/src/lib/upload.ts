// Uploading (spec items 1, 22, 23, 24, 62): each file is fingerprinted in the browser (SHA-256), files the ledger
// already has are reported before anything is sent (keep the existing line, replace it, or keep both), then each file
// goes up with a progress bar and an Idempotency-Key, so a retry after a dropped connection never files it twice.
// Whole folders can be dropped; their files are collected recursively.
import { api } from "./api";
import { queryClient, refreshLedger } from "./queries";
import { announce, useUI } from "./store";

export async function sha256(file: Blob): Promise<string> {
  const buf = await file.arrayBuffer();
  const h = await crypto.subtle.digest("SHA-256", buf);
  return Array.from(new Uint8Array(h)).map((b) => b.toString(16).padStart(2, "0")).join("");
}

const SKIP = /(^|\/)(\.|__MACOSX|Thumbs\.db$|desktop\.ini$)/i;

/** Every file in a drop, walking into dropped folders. */
export async function filesFromDrop(dt: DataTransfer): Promise<File[]> {
  const entries = Array.from(dt.items || []).map((i) => (i as any).webkitGetAsEntry?.()).filter(Boolean);
  if (!entries.length) return Array.from(dt.files);
  const out: File[] = [];
  const walk = async (entry: any, path = ""): Promise<void> => {
    if (out.length > 2000) return;
    if (entry.isFile) {
      const f: File = await new Promise((res, rej) => entry.file(res, rej));
      if (!SKIP.test(path + f.name)) out.push(f);
    } else if (entry.isDirectory) {
      const reader = entry.createReader();
      for (;;) {   // readEntries returns batches until it returns none
        const batch: any[] = await new Promise((res, rej) => reader.readEntries(res, rej));
        if (!batch.length) break;
        for (const e of batch) await walk(e, `${path}${entry.name}/`);
      }
    }
  };
  for (const e of entries) await walk(e);
  return out;
}

function send(file: File, key: string, project: string, onProgress: (p: number) => void, extra: Record<string, string> = {}): Promise<any[]> {
  return new Promise((resolve, reject) => {
    const fd = new FormData();
    fd.append("file", file, file.name);
    fd.append("project_id", project);
    for (const [k, v] of Object.entries(extra)) fd.append(k, v);
    const x = new XMLHttpRequest();
    x.open("POST", "/api/uploads");
    x.setRequestHeader("x-rl", "1");
    x.setRequestHeader("Idempotency-Key", key);
    x.upload.onprogress = (e) => e.lengthComputable && onProgress(Math.round((e.loaded / e.total) * 100));
    x.onload = () => {
      let body: any = null; try { body = JSON.parse(x.responseText); } catch { /* */ }
      x.status < 300 ? resolve(body) : reject(new Error(body?.error || `Upload failed (${x.status})`));
    };
    x.onerror = () => reject(new Error("Network error — check your connection and try again."));
    x.send(fd);
  });
}

/** Follow one new line until it's ready: Cleaning (page images) → Extracting (Gemini) → Ready. Live events usually
 *  get there first; this keeps the drawer honest if they don't arrive. */
async function settle(key: string, entryId: number) {
  const ui = useUI.getState();
  for (let i = 0; i < 60; i++) {
    const cur = useUI.getState().uploads.find((u) => u.key === key);
    if (!cur || !["cleaning", "extracting"].includes(cur.status)) return;
    try {
      const e = await api<any>(`/api/entries/${entryId}`);
      if (e.ai_state === "running") ui.upsertUpload({ key, status: "extracting" });
      else if (e.ai_state === "error") { ui.upsertUpload({ key, status: "failed", error: e.ai_error || "Couldn't be read" }); return; }
      else if (e.ai_state !== "queued") { ui.upsertUpload({ key, status: "ready", rec: e.rec }); return; }
    } catch { /* offline for a moment */ }
    await new Promise((r) => setTimeout(r, i < 10 ? 1000 : 3000));
  }
}

export type Known = { name: string; rec: string | null; project: string | null; vendor: string | null; total_cents: number | null; entry_id: number };
export type Preflight = (known: Known[]) => Promise<"skip" | "replace" | "both">;

export async function uploadFiles(all: File[], project: string, onKnown?: Preflight, extra: Record<string, string> = {}) {
  const ui = useUI.getState();
  // system files that ride along in folders (.DS_Store, Thumbs.db, __MACOSX/…) are never receipts
  const files = all.filter((f) => !SKIP.test(((f as any).webkitRelativePath || "") + "/" + f.name) && !SKIP.test(f.name));
  if (!files.length) return 0;
  const items = files.map((f) => ({ f, key: `${f.name}:${f.size}:${f.lastModified}:${Math.random().toString(36).slice(2, 8)}` }));
  for (const { f, key } of items) ui.upsertUpload({ key, name: f.name, size: f.size, status: "checking", progress: 0 });
  const shas = await Promise.all(items.map(({ f }) => sha256(f).catch(() => "")));
  let skip = new Set<number>();
  try {
    const { known } = await api<{ known: Record<string, any> }>("/api/uploads/preflight", { json: { shas: shas.filter(Boolean) } });
    const hits = items.map((_, i) => i).filter((i) => known[shas[i]]);
    if (hits.length) {
      const choice = onKnown ? await onKnown(hits.map((i) => ({ name: items[i].f.name, ...known[shas[i]] }))) : "skip";
      if (choice === "skip") skip = new Set(hits);
      if (choice === "replace") {
        for (const i of hits) {
          try { await api(`/api/entries/${known[shas[i]].entry_id}`, { method: "DELETE" }); }
          catch (e: any) { skip.add(i); ui.upsertUpload({ key: items[i].key, status: "skipped", error: `Kept the existing line: ${e.message}` }); }
        }
      }
    }
  } catch { /* preflight is a courtesy; the server dedupes anyway */ }
  for (const { key } of items) ui.upsertUpload({ key, status: "queued" });
  const st: any = queryClient.getQueryData(["state"]);
  const reads = !!st?.ai?.configured;
  let n = 0;
  for (let i = 0; i < items.length; i++) {
    const { f, key } = items[i];
    if (skip.has(i)) { ui.upsertUpload({ key, status: "skipped", progress: 100 }); continue; }
    ui.upsertUpload({ key, status: "uploading" });
    try {
      const res = await send(f, `up:${shas[i] || key}:${project}`, project, (p) => ui.upsertUpload({ key, progress: p }), extra);
      const rows: any[] = res || [];
      rows.forEach((r, j) => {
        const k = j === 0 ? key : `${key}:${r.name || j}`;
        const status = r.error ? "failed" : r.skipped ? "skipped" : reads ? "cleaning" : "ready";
        ui.upsertUpload({ key: k, name: j === 0 ? f.name : r.name || `part ${j + 1}`, size: j === 0 ? f.size : 0, status, entryId: r.entry_id, rec: r.rec, error: r.error, duplicateOf: r.duplicate_of, progress: 100 });
        if (status === "cleaning" && r.entry_id) settle(k, r.entry_id);
        if (!r.error) n++;
      });
    } catch (e: any) { ui.upsertUpload({ key, status: "failed", error: e.message }); }
  }
  refreshLedger();
  if (n) announce(`${n} file${n === 1 ? "" : "s"} filed${skip.size ? `, ${skip.size} skipped as already in the ledger` : ""}.`);
  return n;
}
