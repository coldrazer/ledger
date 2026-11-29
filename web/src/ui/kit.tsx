import * as Dialog from "@radix-ui/react-dialog";
import * as RSwitch from "@radix-ui/react-switch";
import * as Tooltip from "@radix-ui/react-tooltip";
import {
  AlertTriangle, Ban, CheckCircle2, Circle, CircleDashed, Clock, Copy, Copy as CopyIcon, FileWarning, Hourglass,
  Lock, Loader2, ShieldAlert, Trash2, X, XCircle,
} from "lucide-react";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { create } from "zustand";
import { fmt } from "../lib/money";
import { toast, useUI } from "../lib/store";

// ---- status: icon + label, never colour alone (spec item 120)
const STATUS: Record<string, [string, any]> = {
  ok: ["Ready", CheckCircle2], review: ["Needs review", AlertTriangle], policy: ["Policy", ShieldAlert], dup: ["Duplicate", CopyIcon],
  deleted: ["Deleted", Trash2], verified: ["Verified", CheckCircle2], unverified: ["Not verified", CircleDashed],
  needs_review: ["Needs review", AlertTriangle], draft: ["Draft", Circle], ready_for_review: ["Ready for Review", Hourglass],
  approved_locked: ["Approved & Locked", Lock], returned: ["Returned", FileWarning], paid: ["Paid", CheckCircle2], archived: ["Archived", Ban],
  queued: ["Queued", Clock], running: ["Working", Loader2], done: ["Done", CheckCircle2], dead: ["Failed", XCircle], failed: ["Failed", XCircle],
  error: ["Error", XCircle], none: ["Not read", Circle],
};
export function Status({ s, label }: { s: string; label?: string }) {
  const [text, Icon] = STATUS[s] || [s, Circle];
  return <span className={`status ${s}`}><Icon aria-hidden className={s === "running" ? "spin" : undefined} />{label || text}</span>;
}

export const Money = ({ c, cur = "USD", className = "" }: { c: number | null | undefined; cur?: string; className?: string }) =>
  <span className={`num ${className}`}>{fmt(c, cur)}</span>;

export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  return (
    <button type="button" className="btn ghost sm icon" aria-label={`${label}: ${text}`} title={label}
      onClick={async () => { try { await navigator.clipboard.writeText(text); toast("Copied"); } catch { toast("Couldn't copy", { tone: "bad" }); } }}>
      <Copy />
    </button>
  );
}

export const Kbd = ({ children }: { children: ReactNode }) => <kbd>{children}</kbd>;

export function Tip({ text, children }: { text: string; children: ReactNode }) {
  return (
    <Tooltip.Root delayDuration={350}>
      <Tooltip.Trigger asChild>{children}</Tooltip.Trigger>
      <Tooltip.Portal><Tooltip.Content className="tip" sideOffset={6}>{text}</Tooltip.Content></Tooltip.Portal>
    </Tooltip.Root>
  );
}

export function Modal({ open, onOpenChange, title, desc, children, wide, full }: {
  open: boolean; onOpenChange: (o: boolean) => void; title: string; desc?: ReactNode; children: ReactNode; wide?: boolean; full?: boolean;
}) {
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="overlay" />
        <Dialog.Content className={`dialog ${wide ? "wide" : ""} ${full ? "full" : ""}`} aria-describedby={desc ? undefined : undefined}>
          <div className="row between" style={{ marginBottom: 4 }}>
            <Dialog.Title asChild><h2>{title}</h2></Dialog.Title>
            <Dialog.Close className="btn ghost icon sm" aria-label="Close"><X /></Dialog.Close>
          </div>
          {desc ? <Dialog.Description className="muted small" style={{ margin: "0 0 14px" }}>{desc}</Dialog.Description> : <Dialog.Description className="sr">{title}</Dialog.Description>}
          {children}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

// ---- confirm(): a promise-returning dialog used for anything destructive or final
type Ask = { title: string; body?: ReactNode; ok?: string; danger?: boolean; input?: { label: string; placeholder?: string; required?: boolean; type?: "password" | "text" } };
const useAsk = create<{ q: (Ask & { resolve: (v: any) => void }) | null; set: (q: any) => void }>((set) => ({ q: null, set: (q) => set({ q }) }));
/** A dialog with several labelled choices; dismissing it returns the `dismiss` value. */
type Choice<T> = { title: string; body?: ReactNode; options: { label: string; value: T; tone?: "strong" | "danger" | "ghost"; disabled?: boolean }[]; dismiss: T };
const useChoice = create<{ q: (Choice<any> & { resolve: (v: any) => void }) | null; set: (q: any) => void }>((set) => ({ q: null, set: (q) => set({ q }) }));
export const choose = <T,>(c: Choice<T>): Promise<T> => new Promise((resolve) => useChoice.getState().set({ ...c, resolve }));
export function ChoiceHost() {
  const { q, set } = useChoice();
  if (!q) return null;
  const done = (v: any) => { q.resolve(v); set(null); };
  return (
    <Modal open onOpenChange={(o) => !o && done(q.dismiss)} title={q.title} desc={q.body} wide>
      <div className="row end">
        {q.options.map((o, i) => <button key={i} autoFocus={i === 0} disabled={o.disabled} className={`btn ${o.tone || ""}`} onClick={() => done(o.value)}>{o.label}</button>)}
      </div>
    </Modal>
  );
}

export const confirm = (a: Ask): Promise<boolean> => new Promise((resolve) => useAsk.getState().set({ ...a, resolve }));
export const prompt = (a: Ask): Promise<string | null> => new Promise((resolve) => useAsk.getState().set({ ...a, input: a.input || { label: "" }, resolve }));
export function AskHost() {
  const { q, set } = useAsk();
  const [val, setVal] = useState("");
  useEffect(() => setVal(""), [q]);
  if (!q) return null;
  const done = (v: any) => { q.resolve(v); set(null); };
  return (
    <Modal open onOpenChange={(o) => !o && done(q.input ? null : false)} title={q.title} desc={q.body}>
      <form className="stack" onSubmit={(e) => { e.preventDefault(); if (q.input?.required && !val.trim()) return; done(q.input ? val : true); }}>
        {q.input && <label className="field"><span>{q.input.label}</span>{q.input.type === "password"
          ? <input type="password" autoFocus autoComplete="off" value={val} placeholder={q.input.placeholder} onChange={(e) => setVal(e.target.value)} />
          : <textarea autoFocus value={val} placeholder={q.input.placeholder} onChange={(e) => setVal(e.target.value)} />}</label>}
        <div className="row end">
          <button type="button" className="btn ghost" onClick={() => done(q.input ? null : false)}>Cancel</button>
          <button type="submit" autoFocus={!q.input} className={`btn ${q.danger ? "danger" : "strong"}`}>{q.ok || "OK"}</button>
        </div>
      </form>
    </Modal>
  );
}

export function Toasts() {
  const { toasts, dismiss } = useUI();
  return (
    <div className="toasts" role="status" aria-live="polite">
      {toasts.map((t) => (
        <div key={t.id} className={`toast ${t.tone === "bad" ? "bad" : ""}`}>
          <span>{t.text}</span>
          {t.action && <button onClick={() => { t.action!.run(); dismiss(t.id); }}>{t.action.label}</button>}
        </div>
      ))}
    </div>
  );
}

/** Screen-reader announcements (spec 121.7): polite for uploads and reads, assertive for math errors and conflicts. */
export function LiveRegions() {
  const live = useUI((s) => s.live);
  return <>
    <div className="sr" role="status" aria-live="polite" aria-atomic="true">{live.polite}</div>
    <div className="sr" role="alert" aria-live="assertive" aria-atomic="true">{live.assertive}</div>
  </>;
}

export function Switch({ checked, onChange, label }: { checked: boolean; onChange: (v: boolean) => void; label: string }) {
  return <RSwitch.Root className="switch" checked={checked} onCheckedChange={onChange} aria-label={label}><RSwitch.Thumb asChild><span /></RSwitch.Thumb></RSwitch.Root>;
}

export const Skel = ({ h = 14, w = "100%" }: { h?: number; w?: number | string }) => <div className="skel" style={{ height: h, width: w }} />;
export const Ring = ({ p, label }: { p: number; label?: string }) =>
  <div className="ring" style={{ ["--p" as any]: Math.round(p) }} role="img" aria-label={label || `${Math.round(p)}%`}><span>{Math.round(p) >= 100 ? <CheckCircle2 size={14} color="var(--ok-dot)" aria-hidden /> : `${Math.round(p)}%`}</span></div>;
export const Rail = ({ p, indet }: { p?: number; indet?: boolean }) => <div className={`rail ${indet ? "indet" : ""}`}><i style={{ width: `${p ?? 0}%` }} /></div>;

export function Check({ on }: { on: boolean }) {
  return (
    <svg className="check" viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      {!on && <circle cx="12" cy="12" r="9" strokeWidth="2" opacity=".5" />}
      <path d="M5 12.5l4.5 4.5L19 7.5" />
    </svg>
  );
}

/** Buttons follow the pointer with a soft highlight (the 21st.dev-style hover). */
export function useSpotlight() {
  useEffect(() => {
    const on = (e: PointerEvent) => {
      const t = (e.target as HTMLElement)?.closest?.(".btn,.folder") as HTMLElement | null;
      if (!t) return;
      const r = t.getBoundingClientRect();
      t.style.setProperty("--mx", `${e.clientX - r.left}px`);
      t.style.setProperty("--my", `${e.clientY - r.top}px`);
    };
    document.addEventListener("pointermove", on, { passive: true });
    return () => document.removeEventListener("pointermove", on);
  }, []);
}

/** A glass folder card: a storage folder with papers that lift on hover. */
export function GlassFolder({ name, color, count, total, currency, pressed, onClick, onDropFiles }: {
  name: string; color: string; count: number; total: number; currency: string; pressed?: boolean; onClick?: () => void; onDropFiles?: (f: File[]) => void;
}) {
  const [over, setOver] = useState(false);
  const ref = useRef<HTMLButtonElement>(null);
  return (
    <button ref={ref} type="button" className={`folder ${count ? "" : "none"} ${over ? "over" : ""}`} style={{ ["--c" as any]: color }}
      aria-pressed={!!pressed} onClick={onClick}
      onDragOver={(e) => { if (onDropFiles) { e.preventDefault(); e.stopPropagation(); setOver(true); } }}
      onDragLeave={() => setOver(false)}
      onDrop={(e) => { if (!onDropFiles) return; e.preventDefault(); e.stopPropagation(); setOver(false); onDropFiles(Array.from(e.dataTransfer.files)); }}>
      <div className="back" />
      <div className="paper p1" /><div className="paper p2" /><div className="paper p3" />
      <div className="front">
        {/* the button's name is its visible text, with the words a screen reader needs added between */}
        <div className="fname"><span>{name}</span><span className="sr-only">: </span><i>{count}</i><span className="sr-only"> line{count === 1 ? "" : "s"}, </span></div>
        <div className="ftotal">{fmt(total, currency)}</div>
      </div>
    </button>
  );
}
