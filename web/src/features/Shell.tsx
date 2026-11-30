import { Command } from "cmdk";
import {
  Bot, CheckCircle2, ClipboardCheck, FileCheck2, FilePlus2, FolderKanban, Inbox, Keyboard, LayoutDashboard, Moon,
  Palette, Plus, Receipt, ScanSearch, Search, Settings, Sparkles, Sun, Upload, WifiOff, X,
} from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { Link, useLocation } from "wouter";
import { api, type Entry } from "../lib/api";
import { useAppState, useOverview, useProjects, refreshLedger } from "../lib/queries";
import { fmt } from "../lib/money";
import { BUSY, errorToast, useUI } from "../lib/store";
import { filesFromDrop, type Known, uploadFiles } from "../lib/upload";
import { AskHost, ChoiceHost, choose, confirm, Kbd, LiveRegions, Modal, Rail, Status, Toasts } from "../ui/kit";

export function Logo() {
  return (
    <svg viewBox="0 0 32 32" fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" aria-hidden>
      <path d="M9 5h14v22l-3-2-2.5 2-2.5-2-2.5 2-2.5-2L9 27z" /><path d="M12.5 11.5h7M12.5 15.5h7M12.5 19.5h4" strokeLinecap="round" />
    </svg>
  );
}

const NAV = [
  { to: "/", label: "Dashboard", icon: LayoutDashboard },
  { to: "/projects", label: "Projects", icon: FolderKanban },
  { to: "/review", label: "Needs review", icon: ScanSearch, count: true },
  { to: "/inbox", label: "Inbox", icon: Inbox },
  { to: "/reconcile", label: "Reconcile", icon: ClipboardCheck },
  { to: "/verify", label: "Verify a packet", icon: FileCheck2 },
  { to: "/pilot", label: "AI pilot", icon: Bot },
  { to: "/settings", label: "Settings", icon: Settings },
];

/** Where dropped files go: the project on screen, the inbox, or the active project. */
export function useDropTarget(): string {
  const [loc] = useLocation();
  const m = loc.match(/^\/p\/(\d+)/);
  if (m) return m[1];
  if (loc.startsWith("/inbox")) return "inbox";
  return "auto";
}

/** Pre-flight duplicate interception (spec item 24): files the ledger already has are held back for a decision. */
export async function askSkip(known: Known[]) {
  return choose<"skip" | "replace" | "both">({
    title: `${known.length} file${known.length === 1 ? " is" : "s are"} already in the ledger`,
    body: (
      <span className="stack tight" style={{ display: "grid" }}>
        {known.slice(0, 6).map((k) => (
          <span key={k.name} className="row small" style={{ flexWrap: "nowrap" }}>
            <b className="grow" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{k.name}</b>
            <span className="muted nowrap">= {k.rec || "Inbox"} · {k.vendor || "unread"}{k.total_cents ? ` · ${fmt(k.total_cents)}` : ""}{k.project ? ` · ${k.project}` : ""}</span>
          </span>
        ))}
        {known.length > 6 && <span className="small muted">…and {known.length - 6} more</span>}
        <span className="small muted">Keep the existing lines, replace them with these uploads (lines in a locked project are kept), or keep both — the copies are flagged as duplicates and left out of the total.</span>
      </span>
    ),
    options: [{ label: "Keep existing", value: "skip", tone: "strong" }, { label: "Replace", value: "replace" }, { label: "Keep both", value: "both", tone: "ghost" }],
    dismiss: "skip",
  });
}

export function pickFiles(target: string, folder = false) {
  const i = document.createElement("input");
  i.type = "file"; i.multiple = true;
  if (folder) (i as any).webkitdirectory = true; else i.accept = "image/*,.pdf,.heic,.heif,.eml,.html,.htm,.txt,.zip";
  i.onchange = () => i.files && uploadFiles(Array.from(i.files), target, askSkip);
  i.click();
}

function DropZone() {
  const target = useDropTarget();
  const [count, setCount] = useState<number | null>(null);
  const depth = useRef(0);
  useEffect(() => {
    const hasFiles = (e: DragEvent) => Array.from(e.dataTransfer?.types || []).includes("Files");
    const enter = (e: DragEvent) => { if (!hasFiles(e)) return; depth.current++; setCount(e.dataTransfer?.items?.length || 0); };
    const leave = () => { depth.current = Math.max(0, depth.current - 1); if (!depth.current) setCount(null); };
    const over = (e: DragEvent) => { if (hasFiles(e)) e.preventDefault(); };
    const drop = async (e: DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault(); depth.current = 0; setCount(null);
      const files = await filesFromDrop(e.dataTransfer!);
      if (files.length) uploadFiles(files, target, askSkip);
    };
    window.addEventListener("dragenter", enter); window.addEventListener("dragleave", leave);
    window.addEventListener("dragover", over); window.addEventListener("drop", drop);
    return () => { window.removeEventListener("dragenter", enter); window.removeEventListener("dragleave", leave); window.removeEventListener("dragover", over); window.removeEventListener("drop", drop); };
  }, [target]);
  if (count === null) return null;
  return (
    <div className="veil" role="presentation">
      <div>{count ? `Drop ${count} item${count === 1 ? "" : "s"}` : "Drop to add receipts"}
        <small>{target === "inbox" ? "Into the Inbox" : target === "auto" ? "Into the active project" : "Into this project"} · PDF, JPG, PNG, HEIC, emails (.eml), ZIP — folders too</small>
      </div>
    </div>
  );
}

function UploadDrawer() {
  const { uploads, drawer, set, clearUploads } = useUI();
  const busy = uploads.filter((u) => BUSY.includes(u.status)).length;
  const failed = uploads.some((u) => u.status === "failed");
  // tuck the drawer away a few seconds after everything has landed (failures stay until dismissed)
  useEffect(() => { if (!drawer || busy || failed || !uploads.length) return; const t = setTimeout(() => set({ drawer: false }), 5000); return () => clearTimeout(t); }, [drawer, busy, failed, uploads.length, set]);
  if (!drawer || !uploads.length) return null;
  const label: Record<string, string> = { checking: "Checking", queued: "Waiting", uploading: "Uploading", cleaning: "Cleaning", extracting: "Extracting", ready: "Ready", skipped: "Skipped — already in the ledger", failed: "Failed" };
  return (
    <aside className="drawer" aria-label="Uploads">
      <div className="drawer-head">
        <Upload size={16} />
        <span className="grow">{busy ? `Adding ${busy} file${busy === 1 ? "" : "s"}…` : `${uploads.length} file${uploads.length === 1 ? "" : "s"} added`}</span>
        <button className="btn ghost sm" onClick={clearUploads}>Clear finished</button>
        <button className="btn ghost sm icon" aria-label="Hide" onClick={() => set({ drawer: false })}><X /></button>
      </div>
      <div className="drawer-body">
        {uploads.map((u) => (
          <div key={u.key} className="upitem">
            <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{u.rec ? <b className="num">{u.rec} </b> : null}{u.name}</span>
            <span className="small" style={{ color: u.status === "failed" ? "var(--bad)" : u.status === "ready" ? "var(--ok)" : "var(--mute)" }}>{label[u.status]}{u.duplicateOf ? " · duplicate" : ""}</span>
            {u.error ? <span className="small" style={{ color: "var(--bad)", gridColumn: "1/-1" }}>{u.error}</span> : null}
            {BUSY.includes(u.status) && <Rail p={u.status === "uploading" ? u.progress : undefined} indet={u.status !== "uploading"} />}
          </div>
        ))}
      </div>
    </aside>
  );
}

function CommandPalette() {
  const { palette, set, setTheme, theme, mode, setMode } = useUI();
  const [, go] = useLocation();
  const { data: projects } = useProjects();
  const target = useDropTarget();
  const [q, setQ] = useState("");
  const [hits, setHits] = useState<Entry[]>([]);
  useEffect(() => {
    if (!palette || q.trim().length < 2) { setHits([]); return; }
    const t = setTimeout(() => api<Entry[]>(`/api/search?q=${encodeURIComponent(q)}`).then((r) => setHits(r.slice(0, 8))).catch(() => {}), 160);
    return () => clearTimeout(t);
  }, [q, palette]);
  if (!palette) return null;
  const run = (fn: () => void) => { set({ palette: false }); setQ(""); fn(); };
  return (
    <>
      <div className="overlay" onClick={() => set({ palette: false })} />
      <Command label="Command palette" loop shouldFilter={true} onKeyDown={(e) => e.key === "Escape" && set({ palette: false })}>
        <Command.Input autoFocus value={q} onValueChange={setQ} placeholder="Search lines, REC numbers, projects, or type a command…" />
        <Command.List>
          <Command.Empty>No matches.</Command.Empty>
          {hits.length > 0 && <Command.Group heading="Lines">
            {hits.map((e) => (
              <Command.Item key={e.id} value={`line ${e.rec} ${e.vendor} ${e.id}`} onSelect={() => run(() => go(e.project_id ? `/p/${e.project_id}?line=${e.id}` : `/inbox?line=${e.id}`))}>
                <Receipt /> <span className="num">{e.rec || "Inbox"}</span> {e.vendor || "Unknown"} <span className="muted small">{e.txn_date}</span>
              </Command.Item>))}
          </Command.Group>}
          <Command.Group heading="Go to">
            {NAV.map((n) => <Command.Item key={n.to} value={`go ${n.label}`} onSelect={() => run(() => go(n.to))}><n.icon /> {n.label}</Command.Item>)}
            {(projects || []).filter((p) => p.status !== "archived").slice(0, 12).map((p) => (
              <Command.Item key={p.id} value={`project ${p.title} ${p.client_name || ""}`} onSelect={() => run(() => go(`/p/${p.id}`))}><FolderKanban /> {p.title} <span className="muted small">{p.status_label}</span></Command.Item>))}
          </Command.Group>
          <Command.Group heading="Do">
            <Command.Item value="add upload receipts files" onSelect={() => run(() => pickFiles(target))}><Upload /> Add receipts… <Kbd>U</Kbd></Command.Item>
            <Command.Item value="add upload folder directory" onSelect={() => run(() => pickFiles(target, true))}><FolderKanban /> Add a whole folder…</Command.Item>
            <Command.Item value="new project" onSelect={() => run(() => go("/projects?new=1"))}><Plus /> New project</Command.Item>
            <Command.Item value="missing receipt line" onSelect={() => run(() => go(`${target.match(/^\d+$/) ? `/p/${target}` : "/inbox"}?add=missing`))}><FilePlus2 /> Add a line without a receipt</Command.Item>
            <Command.Item value="theme switch editorial glass" onSelect={() => run(() => setTheme(theme === "glass" ? "editorial" : "glass"))}><Palette /> Switch to {theme === "glass" ? "Editorial" : "Glass"} theme</Command.Item>
            <Command.Item value="dark light mode" onSelect={() => run(() => setMode(mode === "dark" ? "light" : mode === "light" ? "system" : "dark"))}>{mode === "dark" ? <Sun /> : <Moon />} Appearance: {mode} → {mode === "dark" ? "light" : mode === "light" ? "system" : "dark"}</Command.Item>
            <Command.Item value="keyboard shortcuts help" onSelect={() => run(() => set({ help: true }))}><Keyboard /> Keyboard shortcuts <Kbd>?</Kbd></Command.Item>
          </Command.Group>
        </Command.List>
      </Command>
    </>
  );
}

function Help() {
  const { help, set } = useUI();
  const keys: [string, string][] = [
    ["⌘K / Ctrl K", "Command palette and search"], ["?", "This list"], ["U", "Add receipts"], ["J / K", "Next / previous line"],
    ["Enter", "Verify the line and go to the next"], ["E", "Edit the first field"], ["Esc", "Leave a field without saving"],
    ["X", "Select the line (bulk actions)"], ["Z / 0", "Zoom in / fit the page"], ["R", "Rotate the page"], ["[ / ]", "Previous / next page"],
    ["S", "Split the line across folders"], ["Del", "Delete the line (undo for a few seconds)"], ["/", "Filter lines"],
  ];
  return (
    <Modal open={help} onOpenChange={(o) => set({ help: o })} title="Keyboard shortcuts" wide>
      <div className="keys">{keys.map(([k, v]) => <div key={k}><span>{v}</span><kbd>{k}</kbd></div>)}</div>
    </Modal>
  );
}

function Offline() {
  const { online, queue } = useUI();
  if (online) return null;
  return <div className="offline" role="status"><WifiOff size={16} /> You're offline. Edits are kept here{queue.length ? ` (${queue.length} waiting)` : ""} and sent when you reconnect.</div>;
}

function DemoBanner() {
  const { data: st } = useAppState();
  if (!st?.demo) return null;
  return (
    <div className="demo-banner" role="status">
      <Sparkles size={15} aria-hidden />
      <span>Demo mode — sample receipts loaded.</span>
      {!st.hosted && (
        <button type="button" className="btn sm" onClick={async () => {
          if (await confirm({ title: "Exit demo mode?", body: "Your database moves to backups so you can set up a real Personal or Business ledger.", ok: "Exit demo" })) {
            try { await api("/api/reset", { json: { confirm: "DELETE EVERYTHING" } }); location.href = "/"; } catch (e) { errorToast(e); }
          }
        }}>Exit demo &amp; start real ledger</button>
      )}
    </div>
  );
}

function useShortcuts() {
  const set = useUI((s) => s.set);
  const target = useDropTarget();
  useEffect(() => {
    const on = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement;
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(t?.tagName) || t?.isContentEditable;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); set({ palette: !useUI.getState().palette }); return; }
      if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "?") { e.preventDefault(); set({ help: true }); }
      else if (e.key === "u" || e.key === "U") { e.preventDefault(); pickFiles(target); }
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [target, set]);
}

function ProjectPicker() {
  const { data: st } = useAppState();
  const { data: projects } = useProjects();
  const open = (projects || []).filter((p) => ["draft", "returned"].includes(p.status));
  return (
    <div className="picker">
      <label htmlFor="active-project">New receipts go to</label>
      <select id="active-project" value={st?.active_project_id ?? ""} onChange={async (e) => {
        await api("/api/active-project", { json: { project_id: e.target.value ? Number(e.target.value) : null } });
        refreshLedger(); const { queryClient } = await import("../lib/queries"); queryClient.invalidateQueries({ queryKey: ["state"] });
      }}>
        <option value="">Inbox (no project)</option>
        {open.map((p) => <option key={p.id} value={p.id}>{p.title}</option>)}
      </select>
    </div>
  );
}

export function Shell({ title, actions, children, search, crumb, status, total, fill }: {
  title: ReactNode; actions?: ReactNode; children: ReactNode; search?: boolean; crumb?: { label: string; href: string }; status?: ReactNode; total?: ReactNode; fill?: boolean;
}) {
  const [loc] = useLocation();
  const { data: st } = useAppState();
  const { data: ov } = useOverview("all");
  const set = useUI((s) => s.set);
  useShortcuts();
  const active = (to: string) => (to === "/" ? loc === "/" : loc.startsWith(to));
  return (
    <div className="shell">
      <aside className="side">
        <Link href="/" className="brand"><Logo /> Receipt Ledger</Link>
        <nav className="nav" aria-label="Main">
          {NAV.map((n) => (
            <Link key={n.to} href={n.to} aria-current={active(n.to) ? "page" : undefined}>
              <n.icon /> {n.label}{n.count && ov && ov.review + ov.policy > 0 ? <span className="count">{ov.review + ov.policy}</span> : null}
            </Link>
          ))}
        </nav>
        <div className="side-foot">
          <ProjectPicker />
          <button className="btn pri" onClick={() => pickFiles("auto")}><Upload /> Add receipts</button>
          {st?.user && <div className="who"><span className="avatar">{st.user.name.slice(0, 1)}</span><span className="grow">{st.user.name}<br /><span className="tiny">{st.user.role}</span></span>
            {(st.mode === "business" || st.hosted) && <button className="btn ghost sm" style={{ color: "inherit" }} onClick={async () => { await api("/api/logout", { json: {} }); location.href = "/"; }}>Sign out</button>}
          </div>}
        </div>
      </aside>
      <div className="main">
        <Offline />
        <DemoBanner />
        <header className="top">
          <div className="title">
            {crumb && <><Link href={crumb.href} className="crumb">{crumb.label}</Link><span className="crumb" aria-hidden>/</span></>}
            <h1>{title}</h1>
          </div>
          {status}
          {total}
          {search !== false && !total && <div className="searchbox">
            <Search aria-hidden />
            <input aria-label="Search" placeholder="Search or jump to…" readOnly onFocus={(e) => { e.currentTarget.blur(); set({ palette: true }); }} />
            <kbd>⌘K</kbd>
          </div>}
          {actions}
        </header>
        <main className={`page ${fill ? "fill" : ""}`}>{children}</main>
      </div>
      <nav className="tabbar" aria-label="Main">
        {NAV.filter((n) => ["/", "/projects", "/review", "/settings"].includes(n.to)).map((n) => (
          <Link key={n.to} href={n.to} aria-current={active(n.to) ? "page" : undefined}><n.icon />{n.label.split(" ")[0]}</Link>
        ))}
        <Link href="/capture"><CheckCircle2 />Capture</Link>
      </nav>
      <DropZone />
      <UploadDrawer />
      <CommandPalette />
      <Help />
      <AskHost />
      <ChoiceHost />
      <Toasts />
      <LiveRegions />
    </div>
  );
}

export { Status };
