import * as Popover from "@radix-ui/react-popover";
import { useQuery } from "@tanstack/react-query";
import {
  Bot, Car, ChevronLeft, ChevronRight, Eraser, FileText, FileX2, History, Maximize, MessageSquare, Plane, Plus,
  RotateCw, Scissors, Split, Trash2, ZoomIn, ZoomOut,
} from "lucide-react";
import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { create } from "zustand";
import { api, type Allocation, type Entry } from "../lib/api";
import { centsInput, fmt, splitEvenly, toCents } from "../lib/money";
import {
  cachedEntry, deleteEntry, queryClient, refreshLedger, useAppState, useFolders, usePatchEntry, useProject, useProjects,
  useSettings,
} from "../lib/queries";
import { errorToast, toast } from "../lib/store";
import { useUrlState } from "../lib/url";
import { Check, Modal, Money, Status, Tip } from "../ui/kit";

type Box = [number, number, number, number];
type PageRef = { sha: string; page: number };
export const pageList = (e: Entry): PageRef[] =>
  e.display_sha ? [{ sha: e.display_sha, page: 0 }] : e.pages.map((p) => ({ sha: p.file_sha, page: p.page }));
export const pageUrl = (p: PageRef, dpi = 144, bust = 0) => `/api/files/${p.sha}/pages/${p.page}?dpi=${dpi}${bust ? `&v=${bust}` : ""}`;
const typing = (t: EventTarget | null) => /^(INPUT|TEXTAREA|SELECT)$/.test((t as HTMLElement)?.tagName || "");
const MONEY = ["total_cents", "subtotal_cents", "tax_cents", "tip_cents", "fee_cents"];

/** The field being edited, shared by the form (which sets it) and the viewer (which locks on to its box). */
type Lock = { field: string; box: Box; page: number; n: number } | null;
const useLock = create<{ lock: Lock; n: number; focus: (field: string, e: Entry) => void; clear: () => void }>((set, get) => ({
  lock: null, n: 0,
  focus: (field, e) => { const f = e.fields[field]; if (f?.box) { const n = get().n + 1; set({ n, lock: { field, box: f.box, page: f.page ?? 0, n } }); } else set({ lock: null }); },
  clear: () => set({ lock: null }),
}));

/** Field states (spec 121.5): low confidence, and math error / missing required. */
function fieldState(e: Entry, name: string): "low" | "err" | null {
  if (["receipt", "missing"].includes(e.kind)) {
    if (name === "vendor" && !(e.vendor || "").trim()) return "err";
    if (name === "txn_date" && !e.txn_date) return "err";
    if (name === "total_cents" && !e.total_cents) return "err";
  }
  if (name === "total_cents" && e.math_status === "mismatch") return "err";
  if (e.low_confidence.includes(name)) return "low";
  return null;
}

// ------------------------------------------------------------------------------------------------ the viewer
export function Viewer({ entry, locked, next, after }: { entry: Entry; locked: boolean; next?: Entry; after?: Entry }) {
  const list = pageList(entry);
  const lock = useLock((s) => s.lock);
  const clear = useLock((s) => s.clear);
  const patch = usePatchEntry();
  const [idx, setIdx] = useState(0);
  const [bust, setBust] = useState(0);
  const [nat, setNat] = useState<{ w: number; h: number } | null>(null);
  const [v, setV] = useState({ s: 1, x: 0, y: 0 });
  const [anim, setAnim] = useState(false);
  const [panning, setPanning] = useState(false);
  const [redact, setRedact] = useState(false);
  const [draft, setDraft] = useState<Box | null>(null);
  const stage = useRef<HTMLDivElement>(null);
  const vref = useRef(v); vref.current = v;
  const cur = list[Math.min(idx, list.length - 1)];
  const firstSha = list[0]?.sha;
  const { data: desc } = useQuery({ queryKey: ["pages", firstSha], queryFn: () => api<any[]>(`/api/files/${firstSha}/pages`), enabled: !!firstSha, staleTime: 300_000 });
  const textMode = !!entry.file_sha && !!desc && desc.length === 0;
  const { data: text } = useQuery({ queryKey: ["text", entry.file_sha], queryFn: () => api<{ text: string }>(`/api/files/${entry.file_sha}/text`), enabled: textMode });
  useEffect(() => clear, [clear]);

  // preload the next two documents so J feels instant (spec 28)
  useEffect(() => {
    for (const x of [next, after]) { const p = x && pageList(x)[0]; if (p) { const i = new Image(); i.src = pageUrl(p); } }
  }, [next?.id, after?.id]); // eslint-disable-line

  const fitView = useCallback((n = nat) => {
    const el = stage.current;
    if (!el || !n) return;
    const W = el.clientWidth, H = el.clientHeight;
    const s = Math.min((W - 32) / n.w, (H - 32) / n.h);
    setAnim(false);
    setV({ s, x: (W - n.w * s) / 2, y: (H - n.h * s) / 2 });
  }, [nat]);

  const zoomAt = (f: number, px?: number, py?: number) => {
    const el = stage.current; if (!el) return;
    const { s, x, y } = vref.current;
    const cx = px ?? el.clientWidth / 2, cy = py ?? el.clientHeight / 2;
    const s2 = Math.min(8, Math.max(0.05, s * f));
    setV({ s: s2, x: cx - (cx - x) * (s2 / s), y: cy - (cy - y) * (s2 / s) });
  };

  const rotate = async () => {
    if (locked || !cur) return;
    try { await api(`/api/files/${cur.sha}/pages/${cur.page}/rotate`, { json: { degrees: 90 } }); setBust((b) => b + 1); toast("Rotated. The packet uses the new orientation."); }
    catch (e) { errorToast(e); }
  };

  useEffect(() => {
    const el = stage.current; if (!el) return;
    const on = (e: WheelEvent) => {
      e.preventDefault();
      const r = el.getBoundingClientRect();
      if (e.ctrlKey || Math.abs(e.deltaY) >= Math.abs(e.deltaX)) zoomAt(Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0022)), e.clientX - r.left, e.clientY - r.top);
      else setV((q) => ({ ...q, x: q.x - e.deltaX }));
    };
    el.addEventListener("wheel", on, { passive: false });
    return () => el.removeEventListener("wheel", on);
  }, [textMode]);

  useEffect(() => {
    const on = (e: KeyboardEvent) => {
      if (typing(e.target) || e.metaKey || e.ctrlKey || e.altKey || document.querySelector(".dialog")) return;
      if (e.key === "r" || e.key === "R") { e.preventDefault(); rotate(); }
      else if (e.key === "0") { e.preventDefault(); fitView(); }
      else if (e.key === "z") { e.preventDefault(); zoomAt(1.4); }
      else if (e.key === "Z") { e.preventDefault(); zoomAt(1 / 1.4); }
      else if (e.key === "]") { e.preventDefault(); setIdx((i) => Math.min(list.length - 1, i + 1)); }
      else if (e.key === "[") { e.preventDefault(); setIdx((i) => Math.max(0, i - 1)); }
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  });

  useEffect(() => { const ro = new ResizeObserver(() => { if (!useLock.getState().lock) fitView(); }); if (stage.current) ro.observe(stage.current); return () => ro.disconnect(); }, [fitView]);

  // Optical lock-on (spec 27, 72): pan and zoom to the box of the field being edited.
  useEffect(() => {
    if (!lock) { if (nat) fitView(); return; }
    if (lock.page !== idx && lock.page < list.length) { setIdx(lock.page); return; }
    const el = stage.current; if (!el || !nat) return;
    const [bx, by, bw, bh] = lock.box;
    const W = el.clientWidth, H = el.clientHeight;
    const fit = Math.min((W - 32) / nat.w, (H - 32) / nat.h);
    const s = Math.max(fit, Math.min(3.2, (W * 0.6) / Math.max(1, bw * nat.w), (H * 0.4) / Math.max(1, bh * nat.h)));
    setAnim(true);
    setV({ s, x: W / 2 - (bx + bw / 2) * nat.w * s, y: H / 2 - (by + bh / 2) * nat.h * s });
    const t = setTimeout(() => setAnim(false), 380);
    return () => clearTimeout(t);
  }, [lock?.n, lock === null, nat, idx]); // eslint-disable-line

  const toSheet = (cx: number, cy: number) => {
    const r = stage.current!.getBoundingClientRect(); const { s, x, y } = vref.current;
    return [Math.min(1, Math.max(0, (cx - r.left - x) / s / nat!.w)), Math.min(1, Math.max(0, (cy - r.top - y) / s / nat!.h))];
  };
  const setRedactions = (boxes: number[][]) => patch.mutate({ id: entry.id, version: entry.row_version, fields: { redactions: boxes } });
  const down = (e: React.PointerEvent) => {
    if ((e.target as HTMLElement).closest("button,a")) return;
    if (redact && nat && !locked) {
      const [sx, sy] = toSheet(e.clientX, e.clientY);
      const mv = (ev: PointerEvent) => { const [mx, my] = toSheet(ev.clientX, ev.clientY); setDraft([Math.min(sx, mx), Math.min(sy, my), Math.abs(mx - sx), Math.abs(my - sy)]); };
      const up = (ev: PointerEvent) => {
        window.removeEventListener("pointermove", mv); window.removeEventListener("pointerup", up);
        const [mx, my] = toSheet(ev.clientX, ev.clientY);
        const b: Box = [Math.min(sx, mx), Math.min(sy, my), Math.abs(mx - sx), Math.abs(my - sy)];
        setDraft(null);
        if (b[2] > 0.008 && b[3] > 0.006) setRedactions([...entry.redactions, [...b.map((n) => Math.round(n * 10000) / 10000), idx]]);
      };
      window.addEventListener("pointermove", mv); window.addEventListener("pointerup", up);
      return;
    }
    const start = { x: e.clientX, y: e.clientY, vx: vref.current.x, vy: vref.current.y };
    setPanning(true); setAnim(false);
    const mv = (ev: PointerEvent) => setV((q) => ({ ...q, x: start.vx + ev.clientX - start.x, y: start.vy + ev.clientY - start.y }));
    const up = () => { setPanning(false); window.removeEventListener("pointermove", mv); window.removeEventListener("pointerup", up); };
    window.addEventListener("pointermove", mv); window.addEventListener("pointerup", up);
  };

  if (!entry.file_sha && !entry.display_sha) {
    const Icon = entry.kind === "mileage" ? Car : entry.kind === "per_diem" ? Plane : FileX2;
    return (
      <div className="stage" style={{ display: "grid", placeItems: "center", cursor: "default" }}>
        <div className="panel empty" style={{ maxWidth: 380, boxShadow: "var(--sh-paper)" }}>
          <Icon className="big" />
          <h3>{entry.kind === "mileage" ? "Mileage" : entry.kind === "per_diem" ? "Per diem" : "No receipt"}</h3>
          <p style={{ margin: 0 }}>{entry.kind === "missing" ? "The packet prints a signed missing-receipt statement in this line's place, with the reason given." : "Worked out from the rate, so there's no document to show."}</p>
          {entry.kind === "mileage" && entry.miles && <p className="num" style={{ margin: 0 }}>{entry.miles} mi × {entry.rate} = {fmt(entry.total_cents, entry.currency)}</p>}
          {entry.kind === "per_diem" && entry.days && <p className="num" style={{ margin: 0 }}>{entry.days} days × {fmt(toCents(entry.rate), entry.currency)} = {fmt(entry.total_cents, entry.currency)}</p>}
        </div>
      </div>
    );
  }
  if (textMode) return <div className="stage" style={{ cursor: "default" }}><div className="stage-text" tabIndex={0} aria-label="Document text">{text?.text ?? "Loading…"}</div><span className="stage-note">Email or web receipt — shown as text</span></div>;
  const fieldBoxes = Object.entries(entry.fields).filter(([, f]) => f.box && (f.page ?? 0) === idx);
  const red = entry.redactions.filter((b) => (b[4] ?? 0) === idx);
  return (
    <div ref={stage} className={`stage ${panning ? "panning" : ""}`} onPointerDown={down} onDoubleClick={(e) => { if (redact) return; const r = stage.current!.getBoundingClientRect(); zoomAt(2, e.clientX - r.left, e.clientY - r.top); }}
      style={redact ? { cursor: "crosshair" } : undefined}>
      {cur && (
        <div className="sheet" style={{ transform: `translate3d(${v.x}px, ${v.y}px, 0) scale(${v.s})`, transition: anim ? "transform .34s var(--ease-out)" : "none", width: nat?.w, height: nat?.h }}>
          <img src={pageUrl(cur, 144, bust)} alt={`Page ${idx + 1} of ${list.length}: ${entry.vendor || "document"}`} draggable={false} onLoad={(e) => { const n = { w: e.currentTarget.naturalWidth, h: e.currentTarget.naturalHeight }; setNat(n); if (!useLock.getState().lock) fitView(n); }} />
          {fieldBoxes.map(([name, f]) => {
            const s = fieldState(entry, name);
            const on = lock?.field === name;
            return <div key={on ? `${name}-${lock!.n}` : name} className={`bbox ${on ? "on" : s === "low" ? "warn" : s === "err" ? "err" : ""}`} style={{ left: `${f.box![0] * 100}%`, top: `${f.box![1] * 100}%`, width: `${f.box![2] * 100}%`, height: `${f.box![3] * 100}%` }} />;
          })}
          {red.map((b, i) => (
            <div key={`r${i}`} className="bbox redact" style={{ left: `${b[0] * 100}%`, top: `${b[1] * 100}%`, width: `${b[2] * 100}%`, height: `${b[3] * 100}%`, pointerEvents: redact && !locked ? "auto" : "none", cursor: "pointer" }}
              title={redact ? "Click to remove" : "Blacked out in the packet"} onPointerDown={(e) => { if (!redact || locked) return; e.stopPropagation(); setRedactions(entry.redactions.filter((x) => x !== b)); }} />
          ))}
          {draft && <div className="bbox redact" style={{ left: `${draft[0] * 100}%`, top: `${draft[1] * 100}%`, width: `${draft[2] * 100}%`, height: `${draft[3] * 100}%`, opacity: .6 }} />}
        </div>
      )}
      <div className="stage-tools" role="toolbar" aria-label="Page tools">
        <Tip text="Zoom in (Z)"><button className="btn icon sm" aria-label="Zoom in" onClick={() => zoomAt(1.4)}><ZoomIn /></button></Tip>
        <Tip text="Zoom out (Shift Z)"><button className="btn icon sm" aria-label="Zoom out" onClick={() => zoomAt(1 / 1.4)}><ZoomOut /></button></Tip>
        <Tip text="Fit the page (0)"><button className="btn icon sm" aria-label="Fit" onClick={() => { clear(); fitView(); }}><Maximize /></button></Tip>
        {!locked && <Tip text="Rotate 90° (R)"><button className="btn icon sm" aria-label="Rotate" onClick={rotate}><RotateCw /></button></Tip>}
        {!locked && <Tip text={redact ? "Done blacking out" : "Black out part of the page — drag a box"}><button className="btn icon sm" aria-pressed={redact} aria-label="Redact" onClick={() => setRedact(!redact)}><Eraser /></button></Tip>}
        <Tip text="Download the original file"><a className="btn icon sm" aria-label="Download the original" href={`/api/files/${entry.file_sha}`}><FileText /></a></Tip>
      </div>
      {redact && <span className="stage-note">Drag to black out; click a black box to remove it.</span>}
      {list.length > 1 && (
        <div className="stage-pages">
          <button className="btn icon sm" aria-label="Previous page ([)" disabled={idx === 0} onClick={() => setIdx(idx - 1)}><ChevronLeft /></button>
          <span className="num" aria-live="polite" style={{ padding: "0 6px" }}>{idx + 1} / {list.length}</span>
          <button className="btn icon sm" aria-label="Next page (])" disabled={idx >= list.length - 1} onClick={() => setIdx(idx + 1)}><ChevronRight /></button>
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------------------------------------ fields
type Kind = "text" | "area" | "money" | "date" | "cur" | "rate" | "qty";
const FIELD_KEY: Record<string, string> = { fx_rate: "fx_rate", miles: "miles", rate: "rate", days: "days" };

function valueOf(e: Entry, name: string, kind: Kind): string {
  const v = (e as any)[name];
  if (kind === "money") return centsInput(v);
  return v === null || v === undefined ? "" : String(v);
}

function payloadFor(name: string, kind: Kind, val: string): Record<string, any> | string {
  const t = val.trim();
  if (kind === "money") {
    const c = toCents(t);
    if (c !== null && (!Number.isFinite(c) || c < 0)) return "Enter an amount like 12.50";
    return { [name]: c };
  }
  if (kind === "cur") { if (t && !/^[A-Za-z]{3}$/.test(t)) return "Use a 3-letter code like EUR"; return { currency: t.toUpperCase() || null }; }
  if (kind === "rate" || kind === "qty") { if (t && !/^\d*\.?\d+$/.test(t)) return "Enter a number"; return { [FIELD_KEY[name] || name]: t || null }; }
  if (kind === "date") return { txn_date: t || null };
  return { [name]: t || null };
}

function FieldInput({ e, name, label, kind, locked, wide, hint, placeholder, conf }: {
  e: Entry; name: string; label: string; kind: Kind; locked: boolean; wide?: boolean; hint?: ReactNode; placeholder?: string; conf: number;
}) {
  const shown = valueOf(e, name, kind);
  const [val, setVal] = useState(shown);
  const [err, setErr] = useState<string | null>(null);
  const focus = useLock((s) => s.focus);
  useEffect(() => { setVal(shown); setErr(null); }, [shown, e.row_version]);
  const patch = usePatchEntry();
  const f = e.fields[name];
  const state = fieldState(e, name);
  const save = () => {
    if (val === shown) return;
    const body = payloadFor(name, kind, val);
    if (typeof body === "string") { setErr(body); return; }
    setErr(null);
    const before = payloadFor(name, kind, shown) as Record<string, any>;
    patch.mutate({ id: e.id, version: e.row_version, fields: body }, {
      onSuccess: () => toast(`Saved ${label.toLowerCase()}`, { ms: 3500, action: { label: "Undo", run: () => { const now = cachedEntry(e.id); if (now) patch.mutate({ id: e.id, version: now.row_version, fields: before }); } } }),
    });
  };
  const props = {
    id: `f-${name}`, value: val, disabled: locked, placeholder, "aria-invalid": state === "err" || !!err || undefined,
    onChange: (ev: any) => setVal(ev.target.value), onBlur: save, onFocus: () => focus(name, e),
    onKeyDown: (ev: React.KeyboardEvent) => {
      if (ev.key === "Escape") { setVal(shown); setErr(null); (ev.target as HTMLElement).blur(); ev.stopPropagation(); }
      if (ev.key === "Enter" && kind !== "area" && !ev.metaKey && !ev.ctrlKey) (ev.target as HTMLElement).blur();
    },
  };
  const delta = name === "total_cents" && e.math_status === "mismatch" && e.math_diff_cents ? e.math_diff_cents : null;
  return (
    <label className={`field ${wide || kind === "area" ? "wide" : ""} ${state ? `state-${state}` : ""}`} htmlFor={`f-${name}`}>
      <span>{label}
        {f && f.source === "ai" && f.confidence !== null && <Tip text={`Gemini is ${Math.round(f.confidence * 100)}% sure${f.box ? " — focus the field to see where it read this" : ""}`}><span className={`conf ${f.confidence >= conf ? "hi" : ""}`}>{Math.round(f.confidence * 100)}%</span></Tip>}
        {f && f.source === "user" && <span className="tiny faint">edited</span>}
        {delta !== null && <span className="delta">Off by {fmt(delta, e.currency)}</span>}
      </span>
      <span className="fwrap">
        {kind === "area" ? <textarea {...props} rows={2} /> :
          <input {...props} type={kind === "date" ? "date" : "text"} inputMode={kind === "money" || kind === "rate" || kind === "qty" ? "decimal" : undefined} className={kind === "money" ? "money" : undefined} maxLength={kind === "cur" ? 3 : undefined} style={kind === "cur" ? { textTransform: "uppercase" } : undefined} />}
      </span>
      {err ? <span className="err" role="alert">{err}</span> : state === "err" && !shown ? <span className="err">Required</span> : hint ? <span className="hint">{hint}</span> : null}
    </label>
  );
}

function MathBanner({ e, locked }: { e: Entry; locked: boolean }) {
  const patch = usePatchEntry();
  if (e.kind !== "receipt" || e.subtotal_cents === null) return null;
  const parts = e.subtotal_cents + (e.tax_cents || 0) + (e.tip_cents || 0) + (e.fee_cents || 0);
  const ok = e.math_status === "ok";
  return (
    <div className={`math ${ok ? "ok" : e.math_status === "mismatch" ? "bad" : ""}`} role={e.math_status === "mismatch" ? "alert" : "status"}>
      <div className="eq">{fmt(e.subtotal_cents, e.currency)}{e.tax_cents ? ` + ${fmt(e.tax_cents, e.currency)} tax` : ""}{e.tip_cents ? ` + ${fmt(e.tip_cents, e.currency)} tip` : ""}{e.fee_cents ? ` + ${fmt(e.fee_cents, e.currency)} fees` : ""} = <b>{fmt(parts, e.currency)}</b></div>
      {ok ? <span className="small">Matches the total.</span> : e.math_status === "mismatch" ? (
        <div className="row small"><span className="grow">The total is {fmt(e.total_cents, e.currency)} — off by {fmt(e.math_diff_cents, e.currency)}.</span>
          {!locked && <button className="btn sm" onClick={() => patch.mutate({ id: e.id, version: e.row_version, fields: { total_cents: parts } })}>Use {fmt(parts, e.currency)}</button>}</div>
      ) : <span className="small muted">Add the parts to check the total.</span>}
    </div>
  );
}

function FxRow({ e, base, locked }: { e: Entry; base: string; locked: boolean }) {
  const patch = usePatchEntry();
  if (!e.currency || e.currency === base) return null;
  const look = async () => {
    try {
      const r = await api<any>(`/api/fx?currency=${e.currency}&base=${base}&day=${e.txn_date || ""}`);
      if (!r.rate) { toast(`No ${e.currency}→${base} rate within a week of ${e.txn_date}. Type the rate from your card statement.`, { tone: "bad" }); return; }
      patch.mutate({ id: e.id, version: e.row_version, fields: { fx_rate: r.rate, fx_date: r.day || e.txn_date, fx_source: r.source || "ecb" } });
    } catch (err) { errorToast(err); }
  };
  return (
    <div className={`math ${e.fx_rate ? "" : "bad"}`}>
      <div className="row between"><b>{e.currency} → {base}</b>{!locked && <button className="btn sm" onClick={look}>Look up the rate</button>}</div>
      <div className="small">{e.fx_rate ? <>1 {e.currency} = <span className="num">{e.fx_rate}</span> {base}{e.fx_source ? ` (${e.fx_source}${e.fx_date ? `, ${e.fx_date}` : ""})` : ""} → counts as <b className="num">{fmt(e.amount_cents, base)}</b></> : "Needs an exchange rate before it can be sent."}</div>
    </div>
  );
}

function Allocations({ e, base, locked }: { e: Entry; base: string; locked: boolean }) {
  const { data: folders } = useFolders();
  const live = (folders || []).filter((f) => !f.archived_at);
  const [open, setOpen] = useState(e.allocations.length > 0);
  const init = () => e.allocations.length ? e.allocations.map((a) => ({ ...a })) : [{ allocation_type: "business" as const, category_key: e.category_key || "unsorted", amount_cents: e.amount_cents }];
  const [rows, setRows] = useState<Allocation[]>(init);
  const [texts, setTexts] = useState<string[]>(() => init().map((r) => centsInput(r.amount_cents)));
  useEffect(() => { const r = init(); setRows(r); setTexts(r.map((x) => centsInput(x.amount_cents))); }, [e.row_version]); // eslint-disable-line
  const sum = texts.reduce((s, t) => s + (toCents(t) || 0), 0);
  const left = e.amount_cents - sum;
  const save = async (items: Allocation[]) => {
    try {
      const got = await api<Entry>(`/api/entries/${e.id}/allocations`, { method: "PUT", json: { allocations: items }, ifMatch: e.row_version });
      queryClient.setQueryData(["entry", e.id], got); refreshLedger();
      toast(items.length ? "Split saved." : "Split removed.");
      if (!items.length) setOpen(false);
    } catch (err) { errorToast(err); }
  };
  const even = () => { const parts = splitEvenly(e.amount_cents, rows.length); setTexts(parts.map(centsInput)); };
  const colors = Object.fromEntries(live.map((f) => [f.key, f.color]));
  if (!open) return <div className="row"><button className="btn sm" disabled={locked || e.amount_cents <= 0} onClick={() => setOpen(true)}><Split /> Split across categories or mark part personal</button></div>;
  return (
    <section className="stack tight" aria-label="Split">
      <div className="row between"><h3>Split · <span className="num">{fmt(e.amount_cents, base)}</span></h3>{!e.allocations.length && <button className="btn ghost sm" onClick={() => setOpen(false)}>Cancel</button>}</div>
      <div className="bar" aria-hidden>{rows.map((r, i) => <i key={i} style={{ width: `${Math.max(0, (toCents(texts[i]) || 0) / Math.max(1, e.amount_cents) * 100)}%`, background: r.allocation_type === "business" ? colors[r.category_key] || "var(--strong)" : r.allocation_type === "personal" ? "var(--mute2)" : "var(--bad-dot)" }} />)}</div>
      {rows.map((r, i) => (
        <div key={i} className="alloc">
          <select aria-label="Type" value={r.allocation_type} disabled={locked} onChange={(ev) => setRows(rows.map((x, j) => j === i ? { ...x, allocation_type: ev.target.value as any } : x))}>
            <option value="business">Business</option><option value="personal">Personal</option><option value="excluded">Excluded</option>
          </select>
          <select aria-label="Category" value={r.category_key} disabled={locked} onChange={(ev) => setRows(rows.map((x, j) => j === i ? { ...x, category_key: ev.target.value } : x))}>
            {live.map((f) => <option key={f.key} value={f.key}>{f.name}</option>)}
          </select>
          <input className="money" aria-label="Amount" inputMode="decimal" value={texts[i]} disabled={locked} onChange={(ev) => setTexts(texts.map((t, j) => j === i ? ev.target.value : t))} />
          <button className="btn ghost icon sm" aria-label="Remove part" disabled={locked || rows.length < 2} onClick={() => { setRows(rows.filter((_, j) => j !== i)); setTexts(texts.filter((_, j) => j !== i)); }}><Trash2 /></button>
        </div>
      ))}
      <div className="row">
        <button className="btn sm" disabled={locked} onClick={() => { setRows([...rows, { allocation_type: "business", category_key: e.category_key || "unsorted", amount_cents: 0 }]); setTexts([...texts, centsInput(Math.max(0, left))]); }}><Plus /> Add a part</button>
        <button className="btn ghost sm" disabled={locked} onClick={even}>Split evenly</button>
        <span className="small grow right" style={{ color: left ? "var(--bad)" : "var(--mute)" }}>{left === 0 ? "Every cent is assigned" : left > 0 ? `${fmt(left, base)} left to assign` : `${fmt(-left, base)} too much`}</span>
      </div>
      {!locked && <div className="row end">
        {e.allocations.length > 0 && <button className="btn ghost sm" onClick={() => save([])}>Remove split</button>}
        <button className="btn strong sm" disabled={left !== 0} onClick={() => save(rows.map((r, i) => ({ ...r, amount_cents: toCents(texts[i]) || 0 })))}>Save split</button>
      </div>}
    </section>
  );
}

function Duplicates({ e, locked }: { e: Entry; locked: boolean }) {
  const { set } = useUrlState();
  const open = e.duplicates.filter((d) => d.status === "open" || d.status === "confirmed");
  if (!open.length) return null;
  const decide = async (flag: number, decision: "dismissed" | "confirmed") => {
    try { const got = await api<Entry>(`/api/duplicates/${flag}`, { json: { decision } }); queryClient.setQueryData(["entry", e.id], got); refreshLedger(); }
    catch (err) { errorToast(err); }
  };
  const label: Record<string, string> = { same_file: "the same file", same_details: "the same vendor, date and amount", look_alike: "a near-identical photo", similar: "very similar details" };
  return (
    <div className="stack tight">
      {open.map((d) => (
        <div key={d.flag_id} className="callout dup">
          <Status s="dup" label={d.status === "confirmed" ? "Duplicate" : "Possible duplicate"} />
          <div className="grow small">
            {d.status === "confirmed" ? "Confirmed as a copy of" : "Has"} {label[d.match_type] || d.match_type} as <button className="btn ghost sm" style={{ padding: "0 6px", minHeight: 22 }} onClick={() => set({ line: d.other_id })}>{d.other_rec || "a line"} {d.other_vendor || ""}</button>. Duplicates are left out of the total.
          </div>
          {!locked && d.status === "open" && <div className="row" style={{ gap: 6 }}>
            <button className="btn sm" onClick={() => decide(d.flag_id, "dismissed")}>Not a duplicate</button>
            <button className="btn sm" onClick={() => decide(d.flag_id, "confirmed")}>Keep the other</button>
            <button className="btn sm" title={`Delete ${d.other_rec || "the other line"} and keep this one`} onClick={async () => {
              try { await api(`/api/entries/${d.other_id}`, { method: "DELETE" }); refreshLedger(); toast(`Kept this one; ${d.other_rec || "the other line"} was deleted (undo from the deleted view).`); }
              catch (err) { errorToast(err); }
            }}>Replace it</button>
          </div>}
          {!locked && d.status === "confirmed" && <button className="btn ghost sm" onClick={() => decide(d.flag_id, "dismissed")}>Count it after all</button>}
        </div>
      ))}
    </div>
  );
}

function HistoryPop({ e }: { e: Entry }) {
  const [open, setOpen] = useState(false);
  const { data } = useQuery({ queryKey: ["history", e.id, e.row_version], queryFn: () => api<any[]>(`/api/entries/${e.id}/history`), enabled: open });
  return (
    <Popover.Root open={open} onOpenChange={setOpen}>
      <Popover.Trigger asChild><button className="btn ghost icon sm" aria-label="History"><History /></button></Popover.Trigger>
      <Popover.Portal><Popover.Content className="pop" align="end" sideOffset={6}>
        <h3 style={{ marginBottom: 8 }}>History of {e.rec || "this line"}</h3>
        <div className="hist">
          {!data && <span className="muted">Loading…</span>}
          {data?.map((h) => (
            <div key={h.id}>
              <span className="tiny faint">{new Date(h.ts).toLocaleString()} · {h.actor}</span>
              <b style={{ fontSize: 12.5 }}>{h.action.replace(/^(entry|receipt)\./, "").replace(/_/g, " ")}</b>
              {h.data && Object.keys(h.data).length > 0 && <span className="mono" style={{ wordBreak: "break-word" }}>{Object.entries(h.data).slice(0, 6).map(([k, v]) => `${k}: ${Array.isArray(v) && v.length === 2 && h.action.endsWith("update") ? `${JSON.stringify(v[0])} → ${JSON.stringify(v[1])}` : JSON.stringify(v)}`).join(" · ")}</span>}
            </div>
          ))}
        </div>
        <p className="tiny faint" style={{ marginBottom: 0 }}>The audit log is append-only and hash-chained; Settings → Data checks it end to end.</p>
      </Popover.Content></Popover.Portal>
    </Popover.Root>
  );
}

function Comments({ e }: { e: Entry }) {
  const { data: p } = useProject(e.project_id);
  const [text, setText] = useState("");
  const mine = (p?.comments || []).filter((c: any) => c.entry_id === e.id);
  if (!e.project_id) return null;
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["project", e.project_id] });
  const add = async () => {
    if (!text.trim()) return;
    try { await api(`/api/projects/${e.project_id}/comments`, { json: { body: text, entry_id: e.id } }); setText(""); refresh(); }
    catch (err) { errorToast(err); }
  };
  return (
    <section className="stack tight" aria-label="Comments">
      <h3 style={{ display: "flex", gap: 6, alignItems: "center" }}><MessageSquare size={14} /> Comments</h3>
      {mine.map((c: any) => (
        <div key={c.id} className="small" style={{ opacity: c.resolved ? .55 : 1 }}>
          <b>{c.author || "Someone"}</b> <span className="tiny faint">{new Date(c.created_at).toLocaleString()}</span>
          <div>{c.body}</div>
          {!c.resolved && <button className="btn ghost sm" onClick={async () => { await api(`/api/comments/${c.id}/resolve`, { json: {} }); refresh(); }}>Resolve</button>}
        </div>
      ))}
      <div className="row" style={{ flexWrap: "nowrap" }}><input placeholder="Ask the submitter or note a decision…" value={text} onChange={(ev) => setText(ev.target.value)} onKeyDown={(ev) => ev.key === "Enter" && add()} /><button className="btn sm" onClick={add}>Post</button></div>
    </section>
  );
}

// ------------------------------------------------------------------------------------------------ slicer
export function Slicer({ e, onClose }: { e: Entry; onClose: () => void }) {
  const list = pageList(e);
  const { data: sug } = useQuery({ queryKey: ["split", e.id], queryFn: () => api<any>(`/api/entries/${e.id}/split`) });
  const [cuts, setCuts] = useState<Set<number>>(new Set());
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (!sug) return;
    const groups: number[][] = sug.groups || [];
    const pos = e.pages.map((p) => p.page);
    const s = new Set<number>();
    let acc = 0;
    for (const g of groups.slice(0, -1)) { acc += g.length; s.add(acc); }
    if (groups.flat().every((n: number) => pos.includes(n))) setCuts(s);
  }, [sug]); // eslint-disable-line
  const groups = useMemo(() => {
    const out: number[][] = []; let cur: number[] = [];
    e.pages.forEach((p, i) => { if (i && cuts.has(i)) { out.push(cur); cur = []; } cur.push(p.page); });
    if (cur.length) out.push(cur);
    return out;
  }, [cuts, e.pages]);
  const go = async () => {
    setBusy(true);
    try { const r = await api<any>(`/api/entries/${e.id}/split`, { json: { groups } }); refreshLedger(); toast(`Split into ${r.created.length + 1} lines, each with its own REC number.`); onClose(); }
    catch (err) { errorToast(err); } finally { setBusy(false); }
  };
  const src: Record<string, string> = { text: "from the page text", ai: "by Gemini", pages: "one per page", single: "" };
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title="Split into separate receipts" wide
      desc={<>Click between two pages to cut there. {sug && sug.groups?.length > 1 ? `Suggested ${src[sug.source] || ""}: ${sug.groups.length} receipts.` : ""} Nothing is uploaded or re-rendered again; each part becomes its own line.</>}>
      <div className="slicer" role="group" aria-label="Pages">
        {list.map((p, i) => (
          <div key={`${p.sha}-${p.page}`} style={{ display: "contents" }}>
            {i > 0 && <button className={`cut ${cuts.has(i) ? "on" : ""}`} aria-pressed={cuts.has(i)} aria-label={`Cut between page ${i} and ${i + 1}`} onClick={() => setCuts((s) => { const n = new Set(s); n.has(i) ? n.delete(i) : n.add(i); return n; })}><Scissors size={14} aria-hidden /></button>}
            <div className="pg"><img src={pageUrl(p, 60)} alt={`Page ${i + 1}`} loading="lazy" />Page {i + 1}</div>
          </div>
        ))}
      </div>
      <div className="row between">
        <span className="small muted">{groups.length} receipt{groups.length === 1 ? "" : "s"}: {groups.map((g) => g.length === 1 ? `p${g[0] + 1}` : `p${g[0] + 1}–${g[g.length - 1] + 1}`).join(", ")}</span>
        <div className="row"><button className="btn ghost" onClick={onClose}>Cancel</button><button className="btn strong" disabled={groups.length < 2 || busy} onClick={go}><Scissors /> Split into {groups.length}</button></div>
      </div>
    </Modal>
  );
}

// ------------------------------------------------------------------------------------------------ the inspector panel
export function InspectorPanel({ entry: e, locked, cur, onVerify, onGone }: { entry: Entry; locked: boolean; cur: string; onVerify: () => void; onGone: () => void }) {
  const { data: st } = useAppState();
  const { data: settings } = useSettings();
  const { data: folders } = useFolders();
  const { data: projects } = useProjects();
  const [slice, setSlice] = useState(false);
  const patch = usePatchEntry();
  const conf = Number(settings?.ai_confidence ?? 0.9);
  const base = e.project_id ? (projects || []).find((p) => p.id === e.project_id)?.base_currency || cur : cur;
  const verified = e.verification_status === "verified";
  const read = async () => { try { await api(`/api/entries/${e.id}/read`, { json: {} }); toast("Reading with Gemini…"); refreshLedger(); } catch (err) { errorToast(err); } };
  const suggestRedactions = async () => {
    try {
      const r = await api<{ boxes: { label: string; box: number[] }[] }>(`/api/entries/${e.id}/redactions/suggest`, { json: { page: 0 } });
      if (!r.boxes.length) { toast("Nothing sensitive found on the first page."); return; }
      patch.mutate({ id: e.id, version: e.row_version, fields: { redactions: [...e.redactions, ...r.boxes.map((b) => b.box)] } });
      toast(`Blacked out ${r.boxes.length}: ${r.boxes.map((b) => b.label).join(", ")}. Check them on the page.`);
    } catch (err) { errorToast(err); }
  };
  const F = (name: string, label: string, kind: Kind, extra: Partial<Parameters<typeof FieldInput>[0]> = {}) =>
    <FieldInput key={name} e={e} name={name} label={label} kind={kind} locked={locked} conf={conf} {...extra} />;
  const editableProjects = (projects || []).filter((p) => ["draft", "returned"].includes(p.status) || p.id === e.project_id);
  const pages = pageList(e).length;
  return (
    <>
      <div className="inspector-bar">
        <span className="rec">{e.rec || "Inbox"}</span>
        {e.status !== "ok" ? <Status s={e.status} /> : <Status s={verified ? "verified" : "unverified"} />}
        {(e.ai_state === "queued" || e.ai_state === "running") && <Status s="running" label="Reading…" />}
        {e.ai_state === "error" && <Tip text={e.ai_error || ""}><span><Status s="error" label="Couldn't read" /></span></Tip>}
        <span className="grow" />
        {!locked && e.file_sha && st?.ai.configured && <Tip text={e.ai_state === "error" ? "Try reading again" : "Read again with Gemini"}><button className="btn ghost icon sm" aria-label="Read with AI" onClick={read}><Bot /></button></Tip>}
        {!locked && pages > 1 && <Tip text="Split pages into separate receipts"><button className="btn ghost icon sm" aria-label="Split pages" onClick={() => setSlice(true)}><Scissors /></button></Tip>}
        <HistoryPop e={e} />
        {!locked && e.status !== "deleted" && <Tip text="Delete (Del) — undo for a few seconds"><button className="btn ghost icon sm" aria-label="Delete" onClick={async () => { await deleteEntry(e); onGone(); }}><Trash2 /></button></Tip>}
        {!locked && e.status !== "deleted" && (
          <Tip text="Verify and go to the next (Enter, or ⌘/Ctrl Enter from a field)">
            <button className="btn sm verify-btn strong" data-on={verified} onClick={onVerify} style={verified ? { background: "var(--ok-bg)", borderColor: "var(--ok-line)", color: "var(--ok)" } : undefined}>
              <Check on={verified} /> {verified ? "Verified" : "Verify"}
            </button>
          </Tip>
        )}
      </div>
      <div className="fields" role="region" aria-label="Line details" tabIndex={0}>
        {e.status === "deleted" && <div className="callout bad"><Trash2 /><span className="grow">Deleted — it isn't counted.</span><button className="btn sm" onClick={async () => { await api(`/api/entries/${e.id}/restore`, { json: {} }); refreshLedger(); }}>Restore</button></div>}
        {e.ai_state === "error" && !locked && <div className="callout bad"><span className="grow">Gemini couldn't read this: {e.ai_error}. Try again, or type the details in below.</span>{st?.ai.configured && <button className="btn sm" onClick={read}>Retry</button>}</div>}
        {e.reasons.length > 0 && e.status !== "deleted" && <div className="callout warn"><span className="grow">{e.reasons.join(" · ")}</span></div>}
        {e.policy.length > 0 && <div className="callout bad"><span className="grow">{e.policy.map((p) => p.label + (p.over_by_cents ? ` (over by ${fmt(p.over_by_cents, base)})` : "")).join(" · ")}. Add a justification below{st?.mode === "business" ? " — the reviewer sees it next to the rule" : ""}.</span></div>}
        {e.ai?.split_suggestion?.length > 1 && !locked && <div className="callout info"><Scissors /><span className="grow">This looks like {e.ai.split_suggestion.length} receipts in one file.</span><button className="btn sm" onClick={() => setSlice(true)}>Review the split</button></div>}
        <Duplicates e={e} locked={locked} />
        <div className="fieldgrid">
          {e.kind === "receipt" && <>
            {F("vendor", "Vendor", "text", { wide: true })}
            {F("txn_date", "Date", "date")}
            {F("currency", "Currency", "cur")}
            {F("total_cents", "Total", "money", { hint: e.currency !== base && e.fx_rate ? `Counts as ${fmt(e.amount_cents, base)}` : undefined })}
            {F("subtotal_cents", "Subtotal", "money")}
            {F("tax_cents", "Tax", "money")}
            {(settings?.packet_show_tips !== false || e.tip_cents) && F("tip_cents", "Tip", "money")}
            {(settings?.packet_show_fees !== false || e.fee_cents) && F("fee_cents", "Fees", "money")}
          </>}
          {e.kind === "mileage" && <>
            {F("txn_date", "Date", "date")}
            {F("miles", "Miles", "qty", { hint: e.rate ? `× ${e.rate} a mile = ${fmt(e.total_cents, base)}` : undefined })}
            {F("rate", "Rate per mile", "rate", { hint: "Empty uses the rate in Settings for that date" })}
            {F("origin", "From", "text")}
            {F("destination", "To", "text")}
          </>}
          {e.kind === "per_diem" && <>
            {F("txn_date", "Date", "date")}
            {F("location", "Location", "text")}
            {F("days", "Days", "qty", { hint: e.rate ? `× ${fmt(toCents(e.rate), base)} a day = ${fmt(e.total_cents, base)}` : undefined })}
            {F("rate", "Daily rate", "rate")}
          </>}
          {e.kind === "missing" && <>
            {F("vendor", "Merchant", "text")}
            {F("txn_date", "Date", "date")}
            {F("total_cents", "Amount charged", "money")}
            {F("missing_reason", "Why there's no receipt", "area", { wide: true, hint: "Printed on the signed statement in the packet" })}
          </>}
          <label className="field">
            <span>Category</span>
            <select value={e.category_key || "unsorted"} disabled={locked || e.allocations.length > 0} onFocus={() => useLock.getState().focus("category_key", e)}
              onChange={(ev) => patch.mutate({ id: e.id, version: e.row_version, fields: { category_key: ev.target.value } })}>
              {(folders || []).filter((f) => !f.archived_at || f.key === e.category_key).map((f) => <option key={f.key} value={f.key}>{f.name}</option>)}
            </select>
            {e.allocations.length > 0 && <span className="hint">Split — see below</span>}
          </label>
          <label className="field">
            <span>Project</span>
            <select value={e.project_id ?? ""} disabled={locked} onChange={(ev) => patch.mutate({ id: e.id, version: e.row_version, fields: { project_id: ev.target.value ? Number(ev.target.value) : null } })}>
              <option value="">Inbox (no project)</option>
              {editableProjects.map((p) => <option key={p.id} value={p.id}>{p.title}</option>)}
            </select>
          </label>
          {e.kind === "receipt" && <>
            {F("payment_method", "Paid with", "text", { placeholder: "Visa, cash, …" })}
            {F("card_last4", "Card, last 4", "text", { placeholder: "1234" })}
            {F("invoice_no", "Invoice or receipt no.", "text", { wide: true })}
          </>}
          {F("purpose", "Business purpose", "area", { wide: true, placeholder: settings?.require_memo ? "Required for every line" : "What this was for" })}
          {(e.category_key === "client" || e.category_key === "meals" || e.attendees) && F("attendees", "Attendees", "text", { wide: true, placeholder: "Names, and their companies" })}
          {F("note", "Note", "area", { wide: true })}
          {(e.policy.length > 0 || e.justification) && F("justification", "Justification", "area", { wide: true, hint: "Why the policy exception is fine" })}
          <label className="row small wide" style={{ gap: 8 }}>
            <input type="checkbox" checked={!!e.reimbursable} disabled={locked} onChange={(ev) => patch.mutate({ id: e.id, version: e.row_version, fields: { reimbursable: ev.target.checked } })} />
            Reimbursable {!e.reimbursable && <span className="faint">— excluded from the total</span>}
          </label>
        </div>
        <MathBanner e={e} locked={locked} />
        <FxRow e={e} base={base} locked={locked} />
        {e.kind === "receipt" && <Allocations e={e} base={base} locked={locked} />}
        {!locked && e.file_sha && st?.ai.configured && <div><button className="btn ghost sm" onClick={suggestRedactions}><Eraser /> Find card and account numbers to black out</button></div>}
        {e.statement_match && <div className="small muted">On the card statement: {e.statement_match.txn_date} · {e.statement_match.description} · <Money c={e.statement_match.amount_cents} cur={base} /></div>}
        {st?.mode === "business" && <Comments e={e} />}
        <div className="tiny faint">{e.file ? `${e.file.name} · ${(e.file.size / 1024).toFixed(0)} KB · ${e.file.channel}${e.file.scan && e.file.scan !== "skipped" ? ` · scan ${e.file.scan}` : ""} · ` : ""}line fingerprint <span className="mono">{e.line_hash.slice(0, 16)}…</span>{e.ai_model ? ` · read by ${e.ai_model}` : ""}</div>
      </div>
      {slice && <Slicer e={e} onClose={() => setSlice(false)} />}
    </>
  );
}
