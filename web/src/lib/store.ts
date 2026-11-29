// UI state (spec item 112): server data lives in TanStack Query; this holds what's purely about the screen.
import { create } from "zustand";

export type Toast = { id: number; text: string; tone?: "ok" | "bad"; action?: { label: string; run: () => void }; ms?: number };
/** Per-file progress (spec item 23): Checking → Uploading → Cleaning → Extracting → Ready, or Skipped / Failed. */
export type UploadStatus = "checking" | "queued" | "uploading" | "cleaning" | "extracting" | "ready" | "skipped" | "failed";
export const BUSY: UploadStatus[] = ["checking", "queued", "uploading", "cleaning", "extracting"];
export type UploadItem = { key: string; name: string; size: number; progress: number; status: UploadStatus; entryId?: number; rec?: string | null; error?: string; duplicateOf?: number | null };
export type Queued = { id: number; label: string; run: () => Promise<unknown> };

const read = (k: string, d: any) => { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch { return d; } };
const write = (k: string, v: any) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* private mode */ } };

type S = {
  theme: "glass" | "editorial"; mode: "system" | "light" | "dark"; leftPct: number;
  palette: boolean; help: boolean; drawer: boolean; uploads: UploadItem[]; toasts: Toast[];
  online: boolean; queue: Queued[]; ledgerPct: number; live: { polite: string; assertive: string; n: number };
  set: (p: Partial<S>) => void;
  setTheme: (t: S["theme"]) => void; setMode: (m: S["mode"]) => void; setLeft: (n: number) => void; setLedger: (n: number) => void;
  announce: (text: string, urgent?: boolean) => void;
  toast: (t: Omit<Toast, "id">) => void; dismiss: (id: number) => void;
  upsertUpload: (u: Partial<UploadItem> & { key: string }) => void; clearUploads: () => void;
  enqueue: (q: Omit<Queued, "id">) => void; dequeue: (id: number) => void;
};
let tid = 1;
export const useUI = create<S>((set, get) => ({
  theme: read("rl.theme", "glass"), mode: read("rl.mode", "system"), leftPct: read("rl.left2", 46), ledgerPct: read("rl.ledger", 40),
  live: { polite: "", assertive: "", n: 0 },
  palette: false, help: false, drawer: false, uploads: [], toasts: [], online: typeof navigator === "undefined" ? true : navigator.onLine, queue: [],
  set: (p) => set(p),
  setTheme: (theme) => { write("rl.theme", theme); set({ theme }); },
  setMode: (mode) => { write("rl.mode", mode); set({ mode }); },
  setLeft: (n) => { const v = Math.max(28, Math.min(70, n)); write("rl.left2", v); set({ leftPct: v }); },
  setLedger: (n) => { const v = Math.max(18, Math.min(75, n)); write("rl.ledger", v); set({ ledgerPct: v }); },
  announce: (text, urgent) => { const l = get().live; set({ live: { ...l, [urgent ? "assertive" : "polite"]: text, n: l.n + 1 } }); },
  toast: (t) => { const id = tid++; set({ toasts: [...get().toasts.slice(-3), { ...t, id }] }); setTimeout(() => get().dismiss(id), t.ms ?? (t.action ? 7000 : 4200)); },
  dismiss: (id) => set({ toasts: get().toasts.filter((t) => t.id !== id) }),
  upsertUpload: (u) => {
    const list = get().uploads; const i = list.findIndex((x) => x.key === u.key);
    if (i < 0) set({ uploads: [...list, { name: "", size: 0, progress: 0, status: "queued", ...u } as UploadItem], drawer: true });
    else { const next = list.slice(); next[i] = { ...next[i], ...u }; set({ uploads: next }); }
  },
  clearUploads: () => set({ uploads: get().uploads.filter((u) => BUSY.includes(u.status)) }),
  enqueue: (q) => set({ queue: [...get().queue, { ...q, id: tid++ }] }),
  dequeue: (id) => set({ queue: get().queue.filter((q) => q.id !== id) }),
}));

export const toast = (text: string, extra: Partial<Toast> = {}) => useUI.getState().toast({ text, ...extra });
export const errorToast = (e: any) => useUI.getState().toast({ text: e?.message || String(e), tone: "bad" });

export const announce = (text: string, urgent = false) => useUI.getState().announce(text, urgent);
