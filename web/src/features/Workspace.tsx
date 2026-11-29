import * as Menu from "@radix-ui/react-dropdown-menu";
import { type ColumnDef, flexRender, getCoreRowModel, type SortingState, useReactTable } from "@tanstack/react-table";
import { useVirtualizer } from "@tanstack/react-virtual";
import { motion } from "motion/react";
import {
  ArrowDownUp, Car, CheckCheck, ChevronDown, Download, Eye, FilePlus2, FileX2, Lock, MoreHorizontal, PackageCheck, Plane,
  Plus, RotateCcw, Send, Trash2, Wallet,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useLocation } from "wouter";
import { api, type Entry, type Project } from "../lib/api";
import { fmt } from "../lib/money";
import {
  deleteEntry, refreshLedger, useAction, useAppState, useEntries, useFolders, useProject, useProjects, verifyEntry, waitIdle,
} from "../lib/queries";
import { toast, useUI } from "../lib/store";
import { useUrlState } from "../lib/url";
import { confirm, Money, prompt, Ring, Skel, Status } from "../ui/kit";
import { InspectorPanel, Viewer } from "./Inspector";
import { AddLineDialog, DecideDialog, PacketPreview, PayoutDialog, ReadinessGate } from "./ProjectDialogs";
import { Shell } from "./Shell";

export type Scope = { project: string; title: string; base?: string };
export { useUrlState };

const excluded = (e: Entry) => !e.reimbursable || (e.allocations.length > 0 && e.allocations.every((a) => a.allocation_type !== "business"));
/** The triage tabs (spec 121.5), all counted from one list so switching is instant. */
const TABS: [string, string, (e: Entry) => boolean][] = [
  ["all", "All", () => true],
  ["review", "Needs review", (e) => e.status === "review" || e.status === "policy"],
  ["unverified", "Not verified", (e) => e.verification_status !== "verified" && e.status !== "dup" && e.status !== "deleted"],
  ["math", "Math errors", (e) => e.math_status === "mismatch"],
  ["dup", "Duplicates", (e) => e.status === "dup" || e.duplicates.some((d) => d.status === "open")],
  ["verified", "Verified", (e) => e.verification_status === "verified"],
  ["excluded", "Excluded", excluded],
];
const HARD = /^(No vendor|No date|No amount|Needs an exchange|Totals don't|Split doesn't)/;

export function Workspace({ scope }: { scope: Scope }) {
  const { params, set } = useUrlState();
  const projectId = /^\d+$/.test(scope.project) ? Number(scope.project) : null;
  const { data: project } = useProject(projectId);
  const { data: st } = useAppState();
  const sort = params.get("sort") || (projectId ? "rec" : "date");
  const { data: entries, isLoading } = useEntries({
    project: scope.project, q: params.get("q") || undefined, category: params.get("folder") || undefined, sort,
    include_deleted: params.get("deleted") === "1",
  });
  const tab = scope.base || params.get("tab") || "all";
  const all = useMemo(() => entries || [], [entries]);
  const list = useMemo(() => all.filter(TABS.find((t) => t[0] === tab)?.[2] || (() => true)), [all, tab]);
  const counts = useMemo(() => Object.fromEntries(TABS.map(([k, , f]) => [k, all.filter(f).length])), [all]);
  const lineId = Number(params.get("line")) || null;
  const selected = all.find((e) => e.id === lineId) || null;
  const [picked, setPicked] = useState<Set<number>>(new Set());
  useEffect(() => { if (!lineId && list.length && window.innerWidth > 900) set({ line: list[0].id }); }, [list.length, lineId]); // eslint-disable-line
  const locked = !!project?.locked;
  const cur = project?.base_currency || st?.home_currency || "USD";
  const idx = list.findIndex((e) => e.id === selected?.id);

  const move = useCallback((d: number) => {
    if (!list.length) return;
    const i = Math.max(0, list.findIndex((e) => e.id === lineId));
    const n = list[Math.min(list.length - 1, Math.max(0, i + d))];
    if (n) set({ line: n.id });
  }, [list, lineId, set]);
  const nextUnverified = useCallback(() => {
    const i = list.findIndex((e) => e.id === lineId);
    const n = list.slice(i + 1).find((e) => e.verification_status !== "verified" && e.status !== "dup") || list[i + 1];
    if (n) set({ line: n.id });
  }, [list, lineId, set]);

  const verify = useCallback(async (e: Entry) => {
    await waitIdle();
    const fresh = all.find((x) => x.id === e.id) || e;
    const on = fresh.verification_status !== "verified";
    const hard = fresh.reasons.find((r) => HARD.test(r));
    if (on && hard) { toast(`Fix first: ${hard}`, { tone: "bad" }); return; }
    await verifyEntry(fresh, on);
    if (on) nextUnverified();
  }, [all, nextUnverified]);

  // The keyboard verification loop (spec 29): J/K move, Enter or ⌘/Ctrl+Enter verifies and moves on.
  useEffect(() => {
    const on = async (e: KeyboardEvent) => {
      const t = e.target as HTMLElement;
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(t?.tagName) || t?.isContentEditable;
      if (useUI.getState().palette || useUI.getState().help) return;
      if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && selected && !locked) { e.preventDefault(); if (typing) t.blur(); verify(selected); return; }
      if (typing || e.metaKey || e.ctrlKey || e.altKey || document.querySelector(".dialog")) return;
      if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); move(1); }
      else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); move(-1); }
      else if (e.key === "/") { e.preventDefault(); document.getElementById("triage-q")?.focus(); }
      else if (!selected || locked) return;
      else if (e.key === "Enter") { e.preventDefault(); verify(selected); }
      else if (e.key === "x") { e.preventDefault(); setPicked((s) => { const n = new Set(s); n.has(selected.id) ? n.delete(selected.id) : n.add(selected.id); return n; }); }
      else if (e.key === "Delete" || e.key === "Backspace") { e.preventDefault(); const i = list.findIndex((x) => x.id === selected.id); await deleteEntry(selected); const n = list[i + 1] || list[i - 1]; set({ line: n?.id ?? null }); }
      else if (e.key === "e") { e.preventDefault(); (document.querySelector(".fields input:not([type=checkbox]), .fields textarea") as HTMLElement)?.focus(); }
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [move, selected, locked, list, set, verify]);

  const { leftPct, setLeft, ledgerPct, setLedger } = useUI();
  const grid = useRef<HTMLDivElement>(null);
  const right = useRef<HTMLElement>(null);
  const dragCol = (e: React.PointerEvent) => {
    const box = grid.current!.getBoundingClientRect();
    const mv = (ev: PointerEvent) => setLeft(((ev.clientX - box.left) / box.width) * 100);
    const up = () => { window.removeEventListener("pointermove", mv); window.removeEventListener("pointerup", up); };
    window.addEventListener("pointermove", mv); window.addEventListener("pointerup", up); e.preventDefault();
  };
  const dragRow = (e: React.PointerEvent) => {
    const box = right.current!.getBoundingClientRect();
    const mv = (ev: PointerEvent) => setLedger(((ev.clientY - box.top - 80) / (box.height - 80)) * 100);
    const up = () => { window.removeEventListener("pointermove", mv); window.removeEventListener("pointerup", up); };
    window.addEventListener("pointermove", mv); window.addEventListener("pointerup", up); e.preventDefault();
  };
  const counted = list.reduce((s, e) => s + (e.status === "dup" || e.status === "deleted" ? 0 : e.claim_cents), 0);

  return (
    <Shell fill title={project ? project.title : scope.title} crumb={project ? { label: "Projects", href: "/projects" } : undefined}
      status={project ? <Status s={project.status} label={project.status_label} /> : undefined}
      total={project ? <Money c={project.total_cents} cur={project.base_currency} className="kpi-total" /> : undefined}
      actions={project ? <ProjectActions p={project} /> : <AddMenu />}>
      {project ? <ProjectStrip p={project} /> : <div />}
      <div className={`workspace ${selected ? "" : "noline"}`} ref={grid} style={{ ["--left" as any]: `${leftPct}%` }}>
        <section className="pane left" aria-label="Document">
          {selected ? <Viewer key={selected.id} entry={selected} locked={locked} next={list[idx + 1]} after={list[idx + 2]} />
            : <div className="stage" style={{ display: "grid", placeItems: "center", cursor: "default" }}><div className="empty"><Eye className="big" /><h3>Pick a line</h3><p style={{ margin: 0 }}>Its receipt opens here.</p></div></div>}
        </section>
        <div className="handle" role="separator" aria-label="Resize the document" aria-orientation="vertical" aria-valuenow={Math.round(leftPct)} aria-valuemin={28} aria-valuemax={70} tabIndex={0}
          onPointerDown={dragCol} onKeyDown={(e) => { if (e.key === "ArrowLeft") setLeft(leftPct - 2); if (e.key === "ArrowRight") setLeft(leftPct + 2); }} />
        <section ref={right} className={`pane right ${selected ? "" : "solo"}`} aria-label="Ledger" style={{ ["--ledger-h" as any]: `${ledgerPct}%` }}>
          <div className="triage" role="tablist" aria-label="Filter lines">
            {(scope.base ? TABS.filter((t) => t[0] === scope.base) : TABS).map(([k, label]) => (
              <button key={k} role="tab" className="tab" aria-selected={tab === k} onClick={() => set({ tab: k === "all" ? null : k, line: null })}>
                {label}<span className="n">{counts[k] ?? 0}</span>
                {tab === k && <motion.span layoutId="rl-triage-tab-underline" className="bar-under" transition={{ type: "spring", stiffness: 520, damping: 38, mass: 0.8 }} />}
              </button>
            ))}
          </div>
          <div className="toolbar">
            {picked.size > 0 ? <BulkBar ids={[...picked]} clear={() => setPicked(new Set())} /> : <>
              <input id="triage-q" type="search" className="grow" style={{ maxWidth: 280 }} placeholder="Filter lines  ( / )" defaultValue={params.get("q") || ""} aria-label="Filter lines"
                onKeyDown={(e) => { if (e.key === "Escape") (e.target as HTMLInputElement).blur(); }}
                onChange={(e) => { const v = e.target.value; clearTimeout((window as any).__qt); (window as any).__qt = setTimeout(() => set({ q: v, line: null }), 220); }} />
              <FolderFilter value={params.get("folder")} onChange={(v) => set({ folder: v, line: null })} />
              <label className="row small muted" style={{ gap: 6 }}><input type="checkbox" checked={params.get("deleted") === "1"} onChange={(e) => set({ deleted: e.target.checked ? 1 : null })} /> Deleted</label>
              <span className="grow" />
              <span className="small muted nowrap">{list.length} line{list.length === 1 ? "" : "s"} · <b className="num" style={{ color: "var(--ink)" }}>{fmt(counted, cur)}</b></span>
            </>}
          </div>
          {isLoading ? <div className="stack" style={{ padding: 12 }}>{Array.from({ length: 8 }, (_, i) => <Skel key={i} h={26} />)}</div>
            : <Ledger rows={list} selected={lineId} picked={picked} setPicked={setPicked} onSelect={(id) => set({ line: id })} cur={cur} sort={sort} onSort={(s) => set({ sort: s })} />}
          {selected && <>
            <div className="handle h" role="separator" aria-label="Resize the ledger" aria-orientation="horizontal" aria-valuenow={Math.round(ledgerPct)} aria-valuemin={18} aria-valuemax={75} tabIndex={0} onPointerDown={dragRow}
              onKeyDown={(e) => { if (e.key === "ArrowUp") setLedger(ledgerPct - 3); if (e.key === "ArrowDown") setLedger(ledgerPct + 3); }} />
            <InspectorPanel key={selected.id} entry={selected} locked={locked} cur={cur} onVerify={() => verify(selected)} onGone={() => move(1)} />
          </>}
        </section>
      </div>
      <AddLineDialog project={scope.project} />
    </Shell>
  );
}

function FolderFilter({ value, onChange }: { value: string | null; onChange: (v: string | null) => void }) {
  const { data: folders } = useFolders();
  return (
    <select aria-label="Category" value={value || ""} onChange={(e) => onChange(e.target.value || null)} style={{ width: 160 }}>
      <option value="">All categories</option>
      {(folders || []).filter((f) => !f.archived_at).map((f) => <option key={f.key} value={f.key}>{f.name}</option>)}
    </select>
  );
}

function Ledger({ rows, selected, picked, setPicked, onSelect, cur, sort, onSort }: {
  rows: Entry[]; selected: number | null; picked: Set<number>; setPicked: (s: Set<number>) => void; onSelect: (id: number) => void; cur: string; sort: string; onSort: (s: string) => void;
}) {
  const { data: folders } = useFolders();
  const fname = useMemo(() => Object.fromEntries((folders || []).map((f) => [f.key, f.name])), [folders]);
  const columns = useMemo<ColumnDef<Entry>[]>(() => [
    { id: "pick", header: "", cell: ({ row }) => <input type="checkbox" aria-label={`Select ${row.original.rec || row.original.vendor}`} checked={picked.has(row.original.id)} onClick={(e) => e.stopPropagation()} onChange={() => { const n = new Set(picked); n.has(row.original.id) ? n.delete(row.original.id) : n.add(row.original.id); setPicked(n); }} /> },
    { id: "rec", header: "REC", cell: ({ row }) => <span className="rec">{row.original.rec || "—"}</span> },
    { id: "date", header: "Date", cell: ({ row }) => <span className="num small">{row.original.txn_date || "—"}</span> },
    { id: "vendor", header: "Vendor", cell: ({ row }) => { const e = row.original; const kind = e.kind === "mileage" ? "Mileage" : e.kind === "per_diem" ? "Per diem" : null;
      const sub = e.ai_state === "running" || e.ai_state === "queued" ? "Reading…" : e.reasons[0] || (e.kind === "mileage" && (e.origin || e.destination) ? `${e.origin || "?"} → ${e.destination || "?"}` : "") || (e.kind === "per_diem" ? e.location : "") || e.purpose || e.note || "";
      return <span className="vendor">{e.vendor || kind || <span className="muted">Unknown</span>}{e.kind === "missing" && <span className="muted"> · no receipt</span>}<small>{sub}</small></span>; } },
    { id: "folder", header: "Category", cell: ({ row }) => <span className="small muted" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", display: "block" }}>{row.original.allocations.length ? "Split" : fname[row.original.category_key || ""] || row.original.category_key}</span> },
    { id: "amount", header: "Amount", cell: ({ row }) => { const e = row.original; return <span className="amt" style={{ display: "block" }}>{fmt(e.total_cents, e.currency)}{e.currency !== cur && <small className="muted" style={{ display: "block", fontSize: 11, lineHeight: "13px" }}>{fmt(e.amount_cents, cur)}</small>}</span>; } },
    { id: "status", header: "Status", cell: ({ row }) => { const e = row.original; return e.status === "ok" ? (excluded(e) ? <Status s="excluded" label="Excluded" /> : <Status s={e.verification_status === "verified" ? "verified" : "unverified"} />) : e.math_status === "mismatch" && e.status === "review" ? <Status s="math" label="Math" /> : <Status s={e.status} />; } },
  ], [picked, setPicked, fname, cur]);
  const sorting: SortingState = sort ? [{ id: sort.replace("-", ""), desc: sort.startsWith("-") }] : [];
  const table = useReactTable({ data: rows, columns, getCoreRowModel: getCoreRowModel(), state: { sorting }, manualSorting: true });
  const parent = useRef<HTMLDivElement>(null);
  const rowH = parseInt(getComputedStyle(document.documentElement).getPropertyValue("--row")) || 40;
  const v = useVirtualizer({ count: rows.length, getScrollElement: () => parent.current, estimateSize: () => rowH, overscan: 14 });
  useEffect(() => { const i = rows.findIndex((r) => r.id === selected); if (i >= 0) v.scrollToIndex(i, { align: "auto" }); }, [selected]); // eslint-disable-line
  const head = table.getHeaderGroups()[0];
  const sortable = ["rec", "date", "vendor", "amount", "status"];
  const sortBy = (id: string) => onSort(sort === id ? `-${id}` : id);
  return (
    <div className="ledger" ref={parent} role="grid" aria-rowcount={rows.length} aria-label="Ledger lines">
      <div className="lrow head" role="row">
        {head.headers.map((h) => (
          <div key={h.id} role="columnheader" className={`c-${h.id} ${h.id === "amount" ? "right" : ""}`} aria-sort={sort.replace("-", "") === h.id ? (sort.startsWith("-") ? "descending" : "ascending") : undefined}>
            {sortable.includes(h.id) ? <button onClick={() => sortBy(h.id)}>{flexRender(h.column.columnDef.header, h.getContext())}{sort.replace("-", "") === h.id && <ArrowDownUp size={11} />}</button> : flexRender(h.column.columnDef.header, h.getContext())}
          </div>
        ))}
      </div>
      <div role="rowgroup" style={{ height: v.getTotalSize(), position: "relative" }}>
        {v.getVirtualItems().map((vi) => {
          const row = table.getRowModel().rows[vi.index];
          const e = row.original;
          return (
            <div key={e.id} role="row" aria-selected={e.id === selected} className={`lrow ${e.deleted_at ? "deleted" : ""} ${e.status === "dup" ? "dupe" : ""} ${excluded(e) ? "excluded" : ""}`}
              style={{ transform: `translateY(${vi.start}px)` }} onClick={() => onSelect(e.id)}>
              {row.getVisibleCells().map((c) => <div key={c.id} role="gridcell" className={`c-${c.column.id}`}>{flexRender(c.column.columnDef.cell, c.getContext())}</div>)}
            </div>
          );
        })}
      </div>
      {!rows.length && <div role="row" className="empty" style={{ position: "absolute", inset: "32px 0 0" }}><div role="gridcell"><h3>Nothing here</h3><p style={{ margin: 0 }}>Change the filter, or drop receipts on the window.</p></div></div>}
    </div>
  );
}

function BulkBar({ ids, clear }: { ids: number[]; clear: () => void }) {
  const { data: projects } = useProjects();
  const { data: folders } = useFolders();
  const run = useAction((b: { action: string; value?: any }) => api<any>("/api/entries/bulk", { json: { ids, ...b } }),
    (r: any) => `${r.done} line${r.done === 1 ? "" : "s"} updated${r.errors.length ? `; ${r.errors.length} couldn't be: ${r.errors[0].error}` : ""}`);
  return (
    <div className="row" style={{ gap: 6, flexWrap: "nowrap", overflowX: "auto", width: "100%" }} role="toolbar" aria-label="Selected lines">
      <b className="small nowrap">{ids.length} selected</b>
      <button className="btn sm" onClick={() => run.mutate({ action: "verify" })}><CheckCheck /> Verify</button>
      <select aria-label="Move to project" style={{ width: 150 }} value="" onChange={(e) => e.target.value && run.mutate({ action: "move", value: e.target.value === "inbox" ? null : Number(e.target.value) })}>
        <option value="">Move to…</option><option value="inbox">Inbox</option>
        {(projects || []).filter((p) => ["draft", "returned"].includes(p.status)).map((p) => <option key={p.id} value={p.id}>{p.title}</option>)}
      </select>
      <select aria-label="Category" style={{ width: 140 }} value="" onChange={(e) => e.target.value && run.mutate({ action: "category", value: e.target.value })}>
        <option value="">Category…</option>{(folders || []).filter((f) => !f.archived_at).map((f) => <option key={f.key} value={f.key}>{f.name}</option>)}
      </select>
      <button className="btn sm" onClick={() => run.mutate({ action: "read" })}>Read with AI</button>
      <button className="btn sm danger" onClick={async () => { if (await confirm({ title: `Delete ${ids.length} lines?`, body: "They can be restored from the deleted view.", ok: "Delete", danger: true })) { run.mutate({ action: "delete" }); clear(); } }}><Trash2 /> Delete</button>
      <button className="btn ghost sm" onClick={clear}>Clear</button>
    </div>
  );
}

export function AddMenu() {
  const { set } = useUrlState();
  return (
    <Menu.Root>
      <Menu.Trigger asChild><button className="btn"><Plus /> Add line <ChevronDown size={14} /></button></Menu.Trigger>
      <Menu.Portal><Menu.Content className="menu" align="end" sideOffset={6}>
        <Menu.Item onSelect={() => set({ add: "mileage" })}><Car /> Mileage</Menu.Item>
        <Menu.Item onSelect={() => set({ add: "per_diem" })}><Plane /> Per diem</Menu.Item>
        <Menu.Item onSelect={() => set({ add: "missing" })}><FileX2 /> Expense without a receipt</Menu.Item>
      </Menu.Content></Menu.Portal>
    </Menu.Root>
  );
}

function ProjectStrip({ p }: { p: Project }) {
  const { set } = useUrlState();
  const r = p.readiness;
  const live = (p.lines || []).filter((l) => l.status !== "dup").length;
  const verified = (p.lines || []).filter((l) => l.verification_status === "verified").length;
  if (p.locked) {
    const v = p.versions?.[0];
    return (
      <div className="lockbar" role="status">
        <Lock aria-hidden />
        <span className="grow"><b>{p.status_label}.</b> {p.status === "ready_for_review" ? "Lines are locked while the reviewer decides." : "Lines are locked; this version is sealed."}{v ? <> Version {v.version} · seal <span className="mono">{v.seal.slice(0, 16)}…</span></> : null}
          {p.status === "approved_locked" && p.short_paid ? <> · <b>{fmt(p.balance_cents ?? 0, p.base_currency)} still owed</b></> : null}</span>
        <button className="btn ghost sm" onClick={() => set({ preview: 1 })}><Eye /> Packet</button>
      </div>
    );
  }
  const blockers = r?.blockers.length || 0;
  return (
    <div className="strip">
      <Ring p={live ? (verified / live) * 100 : 0} label={`${verified} of ${live} verified`} />
      <span><b>{verified} of {live}</b> verified</span>
      {blockers ? <span className="reason">{blockers} thing{blockers === 1 ? "" : "s"} to fix before review</span> : live ? <span style={{ color: "var(--ok)" }}>Ready for review</span> : null}
      {p.status === "returned" && p.versions?.[0]?.decision_note && <span className="small muted">Returned: “{p.versions[0].decision_note}”</span>}
      {(p.voids || []).length > 0 && <span className="small muted">{p.voids!.length} void number{p.voids!.length === 1 ? "" : "s"}</span>}
      {p.client_name && <span className="small muted">{p.client_name}</span>}
      <span className="grow" />
      <button className="btn ghost sm" onClick={() => set({ preview: 1 })}><Eye /> Preview packet</button>
    </div>
  );
}

function ProjectActions({ p }: { p: Project }) {
  const { set, params } = useUrlState();
  const { data: st } = useAppState();
  const [, go] = useLocation();
  const reopen = useAction(() => api(`/api/projects/${p.id}/reopen`, { json: {} }), "Reopened — it's editable again (as Returned).");
  const archive = useAction(() => api(`/api/projects/${p.id}/archive`, { json: {} }), "Archived.");
  const complete = useAction(() => api(`/api/projects/${p.id}/complete`, { json: {} }), "Marked paid.");
  const editable = ["draft", "returned"].includes(p.status);
  const canDecide = p.status === "ready_for_review" && (st?.mode === "personal" || ["reviewer", "admin", "owner"].includes(st?.user?.role || ""));
  const exp = (f: string) => { window.location.href = `/api/projects/${p.id}/export/${f}`; };
  return (
    <div className="row" style={{ flexWrap: "nowrap" }}>
      {editable && <AddMenu />}
      {editable && <button className="btn strong" onClick={() => set({ gate: 1 })}><Send /> {st?.mode === "business" ? "Send for review" : "Generate packet"}</button>}
      {canDecide && <button className="btn strong" onClick={() => set({ decide: 1 })}><PackageCheck /> Approve or return</button>}
      {p.status === "approved_locked" && <button className="btn strong" onClick={() => set({ payout: 1 })}><Wallet /> Record payment</button>}
      <Menu.Root>
        <Menu.Trigger asChild><button className="btn icon" aria-label="More project actions"><MoreHorizontal /></button></Menu.Trigger>
        <Menu.Portal><Menu.Content className="menu" align="end" sideOffset={6}>
          <Menu.Item onSelect={() => set({ preview: 1 })}><Eye /> Preview packet</Menu.Item>
          <Menu.Item onSelect={() => exp("pdf")}><Download /> Packet PDF</Menu.Item>
          <Menu.Item onSelect={() => exp("zip")}><Download /> Evidence ZIP (originals, manifest, seal)</Menu.Item>
          <Menu.Item onSelect={() => exp("xlsx")}><Download /> Excel workbook</Menu.Item>
          <Menu.Item onSelect={() => exp("generic")}><Download /> CSV</Menu.Item>
          <Menu.Item onSelect={() => exp("quickbooks3")}><Download /> CSV for QuickBooks</Menu.Item>
          <Menu.Item onSelect={() => exp("xero")}><Download /> CSV for Xero</Menu.Item>
          <div className="menu-sep" />
          {editable && <Menu.Item onSelect={async () => { const t = await prompt({ title: "Rename project", input: { label: "Name", required: true }, ok: "Rename" }); if (t) { try { await api(`/api/projects/${p.id}`, { method: "PATCH", json: { title: t }, ifMatch: p.row_version }); refreshLedger(); } catch (e: any) { toast(e.message, { tone: "bad" }); } } }}><FilePlus2 /> Rename</Menu.Item>}
          {["ready_for_review", "approved_locked"].includes(p.status) && <Menu.Item onSelect={async () => { if (await confirm({ title: "Reopen this project?", body: "It becomes Returned and editable. Its sealed version stays on record; the next submission is a new version.", ok: "Reopen" })) reopen.mutate(undefined); }}><RotateCcw /> Reopen</Menu.Item>}
          {p.status === "approved_locked" && <Menu.Item onSelect={() => complete.mutate(undefined)}><Wallet /> Mark paid (a short pay stays flagged)</Menu.Item>}
          {p.status !== "ready_for_review" && p.status !== "archived" && <Menu.Item onSelect={async () => { if (await confirm({ title: "Archive this project?", ok: "Archive" })) { archive.mutate(undefined); go("/projects"); } }}><Trash2 /> Archive</Menu.Item>}
        </Menu.Content></Menu.Portal>
      </Menu.Root>
      {params.get("gate") && <ReadinessGate p={p} onClose={() => set({ gate: null })} />}
      {params.get("preview") && <PacketPreview p={p} onClose={() => set({ preview: null })} />}
      {params.get("decide") && <DecideDialog p={p} onClose={() => set({ decide: null })} />}
      {params.get("payout") && <PayoutDialog p={p} onClose={() => set({ payout: null })} />}
    </div>
  );
}
