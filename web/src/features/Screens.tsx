import { useQuery } from "@tanstack/react-query";
import {
  Bot, Camera, CheckCircle2, FileCheck2, FileText, ImagePlus, Link2Off, Paperclip, Send, ShieldCheck, Sparkles, Trash2, Upload, Wand2, X, XCircle,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation } from "wouter";
import { api } from "../lib/api";
import { fmt } from "../lib/money";
import { queryClient, refreshLedger, useAppState, useProjects } from "../lib/queries";
import { errorToast, toast, useUI } from "../lib/store";
import { uploadFiles } from "../lib/upload";
import { useUrlState } from "../lib/url";
import { ChoiceHost, confirm, Money, prompt, Rail, Status, Toasts } from "../ui/kit";
import { Logo, Shell } from "./Shell";

// ------------------------------------------------------------------------------------------------ phone capture
/** The phone page (spec item 66): take a photo, it's filed in the active project. Reviewers see their queue. */
export function Capture() {
  const { data: st } = useAppState();
  const { data: projects } = useProjects();
  const uploads = useUI((s) => s.uploads);
  const cam = useRef<HTMLInputElement>(null);
  const lib = useRef<HTMLInputElement>(null);
  const active = (projects || []).find((p) => p.id === st?.active_project_id);
  const waiting = (projects || []).filter((p) => p.status === "ready_for_review");
  const canReview = st?.mode === "personal" || ["reviewer", "admin", "owner"].includes(st?.user?.role || "");
  const send = (files: FileList | null) => files && files.length && uploadFiles(Array.from(files), "auto", undefined, { source: "phone" });
  return (
    <div className="capture">
      <div className="row between"><Link href="/" className="brand" style={{ padding: 0 }}><Logo /> Receipt Ledger</Link><Link className="btn ghost sm" href="/">Full app</Link></div>
      <div className="small muted">Filing into <b style={{ color: "var(--ink)" }}>{active ? active.title : "the Inbox"}</b></div>
      <button className="shoot" onClick={() => cam.current?.click()}><Camera aria-hidden />Take a photo of a receipt<span className="small muted" style={{ fontWeight: 400 }}>Flat, in good light, the whole receipt in frame</span></button>
      <button className="btn" onClick={() => lib.current?.click()}><ImagePlus /> Choose from photos or files</button>
      <input ref={cam} type="file" accept="image/*" capture="environment" hidden onChange={(e) => { send(e.target.files); e.target.value = ""; }} />
      <input ref={lib} type="file" accept="image/*,.pdf,.heic" multiple hidden onChange={(e) => { send(e.target.files); e.target.value = ""; }} />
      {uploads.length > 0 && <section className="panel stack tight" aria-label="Sent">
        {uploads.slice().reverse().slice(0, 8).map((u) => (
          <div key={u.key} className="stack tight">
            <div className="row between small"><span>{u.rec ? <b className="num">{u.rec} </b> : null}{u.name}</span><span className="muted">{u.status === "ready" ? <CheckCircle2 size={15} color="var(--ok)" /> : u.status === "failed" ? u.error : u.status}</span></div>
            {u.status === "uploading" && <Rail p={u.progress} />}
          </div>
        ))}
      </section>}
      {canReview && waiting.length > 0 && <section className="panel stack tight">
        <h3>Waiting for review</h3>
        {waiting.map((p) => <Link key={p.id} href={`/p/${p.id}`} className="row between" style={{ textDecoration: "none", padding: "6px 0" }}><span>{p.title}<br /><span className="small muted">{p.submitter} · {p.count} lines</span></span><Money c={p.total_cents} cur={p.base_currency} /></Link>)}
      </section>}
      <Toasts />
      <ChoiceHost />
    </div>
  );
}

// ------------------------------------------------------------------------------------------------ reconcile
type SLine = { id: number; txn_date: string | null; description: string | null; amount_cents: number; status: string; entry_id: number | null; match_score: number | null; statement: string; entry?: any };

/** Card statement vs. receipts (spec item 46): every charge needs its receipt, or a declared reason why not. */
export function Reconcile() {
  const { data, refetch } = useQuery({ queryKey: ["reconcile"], queryFn: () => api<any>("/api/reconcile") });
  const { data: st } = useAppState();
  const { data: projects } = useProjects();
  const [tab, setTab] = useState<"unmatched" | "matched" | "ignored" | "no_charge">("unmatched");
  const file = useRef<HTMLInputElement>(null);
  const cur = st?.home_currency || "USD";
  const run = async (fn: () => Promise<any>, ok?: (r: any) => string) => { try { const r = await fn(); refetch(); refreshLedger(); if (ok) toast(ok(r)); } catch (e) { errorToast(e); } };
  const importFile = (f: File) => { const fd = new FormData(); fd.append("file", f); run(() => api("/api/reconcile/import", { form: fd }), (r) => `Imported ${r.lines} line${r.lines === 1 ? "" : "s"}${r.skipped_existing ? ` (${r.skipped_existing} already there)` : ""}; matched ${r.matched}.`); };
  const candidates = (l: SLine) => (data?.no_charge || [])
    .map((e: any) => ({ e, d: Math.abs((e.amount_cents || e.total_cents) - l.amount_cents), days: l.txn_date && e.txn_date ? Math.abs((+new Date(e.txn_date) - +new Date(l.txn_date)) / 864e5) : 99 }))
    .sort((a: any, b: any) => a.d - b.d || a.days - b.days).slice(0, 6);
  const declare = async (l: SLine) => {
    const reason = await prompt({ title: `No receipt for ${l.description || "this charge"}?`, body: `A missing-receipt line for ${fmt(l.amount_cents, cur)} is added with your reason, printed on a signed statement in the packet.`, input: { label: "Why there's no receipt", required: true, placeholder: "Parking machine didn't print one" }, ok: "Add the line" });
    if (reason) run(() => api(`/api/reconcile/lines/${l.id}/missing`, { json: { reason, project_id: st?.active_project_id ?? "auto" } }), () => "Added a missing-receipt line.");
  };
  const lines: SLine[] = data ? data[tab] : [];
  return (
    <Shell title="Reconcile" actions={<>
      <button className="btn" onClick={() => file.current?.click()}><Upload /> Import a card statement (CSV)</button>
      <button className="btn strong" disabled={!data?.unmatched?.length} onClick={() => run(() => api("/api/reconcile/auto", { json: {} }), (r) => `Matched ${r.matched} charge${r.matched === 1 ? "" : "s"}.`)}><Wand2 /> Match automatically</button>
      <input ref={file} type="file" accept=".csv,text/csv,.txt" hidden onChange={(e) => { const f = e.target.files?.[0]; if (f) importFile(f); e.target.value = ""; }} />
    </>}>
      {data && (
        <section className="kpis">
          <div className="kpi"><span className="label">Statement lines</span><span className="value">{data.totals.lines}</span></div>
          <div className="kpi"><span className="label">Matched</span><span className="value">{data.totals.matched}</span></div>
          <div className={`kpi ${data.unmatched.length ? "attn" : ""}`}><span className="label">Charges with no receipt</span><span className="value">{fmt(data.totals.unmatched_cents, cur)}</span></div>
          <div className="kpi"><span className="label">Receipts not on the statement</span><span className="value">{data.no_charge.length}</span></div>
        </section>
      )}
      {data && !data.statements.length && <div className="panel empty"><Upload className="big" /><h3>Import a card or bank statement</h3><p style={{ maxWidth: 520, margin: 0 }}>Export a CSV from your bank. Each charge is matched to a receipt by amount and date (within {"±"}3 days, and across currencies using the rate the card used). Charges left over need a receipt, or a missing-receipt line.</p></div>}
      {data?.statements?.length > 0 && <>
        <div className="row">
          {(["unmatched", "matched", "ignored", "no_charge"] as const).map((k) => <button key={k} className="chip" aria-pressed={tab === k} onClick={() => setTab(k)}>{{ unmatched: "Needs a receipt", matched: "Matched", ignored: "Ignored", no_charge: "Receipts not on statement" }[k]}<span className="n">{data[k].length}</span></button>)}
          <span className="grow" />
          {data.statements.map((s: any) => <span key={s.id} className="chip">{s.name}<button className="btn ghost icon sm" style={{ minHeight: 22, width: 22 }} aria-label={`Remove ${s.name}`} onClick={async () => { if (await confirm({ title: `Remove ${s.name}?`, body: "Its lines and matches are removed; receipts stay.", ok: "Remove", danger: true })) run(() => api(`/api/reconcile/statements/${s.id}`, { method: "DELETE" })); }}><Trash2 size={13} /></button></span>)}
        </div>
        <section className="panel" style={{ padding: 0, overflow: "auto" }}>
          <table className="table">
            <thead><tr><th>Date</th><th>{tab === "no_charge" ? "Receipt" : "Charge"}</th><th className="right">Amount</th><th>{tab === "unmatched" ? "Likely receipts" : tab === "no_charge" ? "Project" : "Receipt"}</th><th /></tr></thead>
            <tbody>
              {tab === "no_charge" ? data.no_charge.map((e: any) => (
                <tr key={e.id}><td className="num">{e.txn_date}</td><td><Link href={e.project_id ? `/p/${e.project_id}?line=${e.id}` : `/inbox?line=${e.id}`}>{e.rec || ""} {e.vendor}</Link></td><td className="amt">{fmt(e.amount_cents, cur)}</td><td className="small muted">{(projects || []).find((p) => p.id === e.project_id)?.title || "Inbox"}</td><td /></tr>
              )) : lines.map((l) => (
                <tr key={l.id}>
                  <td className="num nowrap">{l.txn_date}</td>
                  <td>{l.description}<div className="tiny muted">{l.statement}</div></td>
                  <td className="amt">{fmt(l.amount_cents, cur)}</td>
                  <td>
                    {tab === "unmatched" ? (
                      <div className="row" style={{ gap: 6 }}>
                        {candidates(l).slice(0, 3).map(({ e, d }: any) => <button key={e.id} className="chip" onClick={() => run(() => api(`/api/reconcile/lines/${l.id}/match`, { json: { entry_id: e.id } }), () => `Matched to ${e.rec || e.vendor}.`)} title={d ? `${fmt(d, cur)} different` : "Same amount"}>{e.rec || ""} {e.vendor} · <span className="num">{fmt(e.amount_cents, cur)}</span></button>)}
                        {!candidates(l).length && <span className="small muted">No receipts nearby</span>}
                      </div>
                    ) : l.entry ? <span className="small">{l.status === "missing" ? "Declared missing · " : ""}{l.entry.vendor} <span className="num muted">{l.entry.txn_date}</span></span> : <span className="small muted">—</span>}
                  </td>
                  <td className="nowrap right">
                    {tab === "unmatched" && <><button className="btn ghost sm" onClick={() => declare(l)}>No receipt…</button><button className="btn ghost sm" onClick={() => run(() => api(`/api/reconcile/lines/${l.id}/ignore`, { json: {} }))}>Ignore</button></>}
                    {(tab === "matched" || tab === "ignored") && <button className="btn ghost sm" onClick={() => run(() => api(`/api/reconcile/lines/${l.id}/unmatch`, { json: {} }))}><Link2Off /> Undo</button>}
                  </td>
                </tr>
              ))}
              {(tab === "no_charge" ? data.no_charge : lines).length === 0 && <tr><td colSpan={5} className="muted small" style={{ padding: 18 }}>{tab === "unmatched" ? "Every charge has its receipt." : "Nothing here."}</td></tr>}
            </tbody>
          </table>
        </section>
      </>}
    </Shell>
  );
}

// ------------------------------------------------------------------------------------------------ verify
/** Check a packet ZIP anyone sent you (spec item 40): fingerprints, the seal and the total, offline. */
export function Verify() {
  const [res, setRes] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  const [over, setOver] = useState(false);
  const check = async (f: File) => {
    setBusy(true); setRes(null);
    const fd = new FormData(); fd.append("file", f);
    try { setRes(await api("/api/verify", { form: fd })); } catch (e) { errorToast(e); } finally { setBusy(false); }
  };
  const pick = () => { const i = document.createElement("input"); i.type = "file"; i.accept = ".zip,application/zip"; i.onchange = () => i.files?.[0] && check(i.files[0]); i.click(); };
  const Mark = ({ ok }: { ok: boolean | null }) => ok === null ? <span className="muted">—</span> : ok ? <CheckCircle2 size={17} color="var(--ok)" aria-label="passes" /> : <XCircle size={17} color="var(--bad)" aria-label="fails" />;
  return (
    <Shell title="Verify a packet">
      <div className={`panel empty`} style={{ borderStyle: "dashed", borderWidth: 2, borderColor: over ? "var(--strong)" : undefined }}
        onDragOver={(e) => { e.preventDefault(); e.stopPropagation(); setOver(true); }} onDragLeave={() => setOver(false)}
        onDrop={(e) => { e.preventDefault(); e.stopPropagation(); setOver(false); const f = e.dataTransfer.files[0]; if (f) check(f); }}>
        <ShieldCheck className="big" />
        <h3>Drop a packet ZIP to check it</h3>
        <p style={{ maxWidth: 560, margin: 0 }}>Each original is hashed and compared with the fingerprint in the manifest, the seal is recomputed from the lines, and the total is re-added. Nothing is uploaded anywhere else.</p>
        <button className="btn strong" disabled={busy} onClick={pick}><FileCheck2 /> {busy ? "Checking…" : "Choose a ZIP"}</button>
      </div>
      {res && <section className="panel stack">
        <div className={`callout ${res.ok ? "ok" : "bad"}`}>{res.ok ? <CheckCircle2 /> : <XCircle />}<span className="grow"><b>{res.ok ? "Everything matches." : "Something doesn't match."}</b> {res.project?.title || ""} · {res.lines.length} lines · {fmt(res.total_cents)}</span></div>
        <div className="grid3">
          <div className="row"><Mark ok={res.seal_ok} /> Seal <span className="mono">{(res.seal || "").slice(0, 16)}…</span></div>
          <div className="row"><Mark ok={res.total_ok} /> Total adds up</div>
          <div className="row"><Mark ok={res.pdf_ok} /> Packet PDF unchanged</div>
        </div>
        {res.known_version && <div className="callout info"><span>This seal is version {res.known_version.version} of “{res.known_version.title}” in this ledger, submitted {new Date(res.known_version.submitted_at).toLocaleDateString()}{res.known_version.decision ? `, ${res.known_version.decision}` : ""}.</span></div>}
        <table className="table"><thead><tr><th>REC</th><th>Vendor</th><th>Date</th><th className="right">Amount</th><th>Checks</th></tr></thead><tbody>
          {res.lines.map((l: any, i: number) => (
            <tr key={i}><td className="num">{l.rec}</td><td>{l.vendor}</td><td className="num">{l.date}</td><td className="amt">{fmt(l.amount_cents)}</td>
              <td className="small">{l.checks.map(([s, m]: [string, string], j: number) => <div key={j} style={{ color: s === "fail" ? "var(--bad)" : s === "ok" ? "var(--ok)" : "var(--mute)" }}>{m}</div>)}</td></tr>
          ))}
        </tbody></table>
        <p className="small muted" style={{ margin: 0 }}>{res.note}</p>
      </section>}
    </Shell>
  );
}

const ATTACH_EXT = [".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif", ".pdf", ".txt", ".csv", ".eml", ".html", ".htm", ".zip"];
const ATTACH_MAX = 25 * 1024 * 1024;
const ATTACH_ACCEPT = ATTACH_EXT.join(",");

type PendingAtt = { file: File; preview?: string; id?: string; mime?: string; name: string; size: number };

function extOf(name: string) { const i = name.lastIndexOf("."); return i >= 0 ? name.slice(i).toLowerCase() : ""; }
function isImageName(n: string) { return [".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"].includes(extOf(n)); }
function fmtBytes(n: number) { return n > 1024 * 1024 ? `${(n / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`; }

// ------------------------------------------------------------------------------------------------ AI pilot
/** Talk to the ledger (spec item 98): the AI uses the same actions you do, and asks before changing anything. */
export function Pilot() {
  const { data: st } = useAppState();
  const { params, set } = useUrlState();
  const cid = params.get("c");
  const { data: recent } = useQuery({ queryKey: ["convos"], queryFn: () => api<any[]>("/api/ai/conversations"), enabled: !!st?.ai.configured });
  const { data: convo } = useQuery({ queryKey: ["convo", cid], queryFn: () => api<any>(`/api/ai/conversations/${cid}`), enabled: !!cid });
  const [local, setLocal] = useState<any>(null);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<PendingAtt[]>([]);
  const [drag, setDrag] = useState(false);
  const [uploading, setUploading] = useState(false);
  const end = useRef<HTMLDivElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const view = local && local.conversation_id === cid ? local : convo;
  useEffect(() => { end.current?.scrollIntoView({ block: "end" }); }, [view?.transcript?.length, busy]);
  useEffect(() => () => { pending.forEach(p => p.preview && URL.revokeObjectURL(p.preview)); }, [pending]);
  const addFiles = (list: FileList | File[] | null) => {
    if (!list) return;
    const arr = Array.from(list);
    for (const f of arr) {
      const ext = extOf(f.name);
      if (!ATTACH_EXT.includes(ext)) { toast(`${f.name}: type ${ext || "(none)"} isn't accepted.`, { tone: "bad" }); continue; }
      if (f.size > ATTACH_MAX) { toast(`${f.name}: over 25 MB.`, { tone: "bad" }); continue; }
      if (f.size === 0) { toast(`${f.name}: file is empty.`, { tone: "bad" }); continue; }
      setPending(prev => {
        if (prev.length + arr.length > 5) { toast("Attach at most 5 files per message.", { tone: "bad" }); return prev; }
        const preview = isImageName(f.name) ? URL.createObjectURL(f) : undefined;
        return [...prev, { file: f, preview, name: f.name, size: f.size, mime: f.type || undefined }];
      });
    }
  };
  const removePending = (idx: number) => setPending(prev => {
    const p = prev[idx]; if (p?.preview) URL.revokeObjectURL(p.preview);
    return prev.filter((_, i) => i !== idx);
  });
  const uploadPending = async (): Promise<{ id: string; name: string; mime?: string }[]> => {
    if (!pending.length) return [];
    setUploading(true);
    try {
      const out: { id: string; name: string; mime?: string }[] = [];
      for (const p of pending) {
        const form = new FormData();
        form.append("file", p.file, p.name);
        const r = await api<any>("/api/ai/attachments", { form });
        out.push({ id: r.id, name: r.name, mime: r.mime });
      }
      setPending(prev => { prev.forEach(p => p.preview && URL.revokeObjectURL(p.preview)); return []; });
      return out;
    } finally { setUploading(false); }
  };
  const send = async (msg = text) => {
    const clean = msg.trim();
    if (busy || uploading) return;
    if (!clean && !pending.length) return;
    setBusy(true); setText("");
    let atts: { id: string; name: string; mime?: string }[] = [];
    try {
      if (pending.length) atts = await uploadPending();
      setLocal({ conversation_id: cid, transcript: [...(view?.transcript || []), { role: "user", text: clean || (atts.length ? `Attached ${atts.length} file(s)` : ""), attachments: atts.length ? atts : undefined }], pending: null });
      const r = await api<any>("/api/ai/chat", { json: { message: clean, conversation_id: cid, attachments: atts } });
      setLocal(r); if (r.conversation_id !== cid) set({ c: r.conversation_id });
      refreshLedger(); queryClient.invalidateQueries({ queryKey: ["convos"] });
    } catch (e) { errorToast(e); setLocal(null); } finally { setBusy(false); }
  };
  const resolve = async (approve: boolean) => {
    setBusy(true);
    try { const r = await api<any>("/api/ai/resolve", { json: { conversation_id: cid, approve } }); setLocal(r); refreshLedger(); }
    catch (e) { errorToast(e); } finally { setBusy(false); }
  };
  const off = !st?.ai.configured || st.ai.control === "off";
  const ideas = ["What still needs review in the active project?", "Find duplicates and tell me which to keep", "Move every Uber receipt from last week into the active project", "Why doesn't REC-004 add up?"];
  return (
    <Shell title="AI pilot" search={false} actions={<button className="btn" onClick={() => { setLocal(null); set({ c: null }); }}><Sparkles /> New conversation</button>}>
      {off ? (
        <div className="panel empty"><Bot className="big" /><h3>{st?.ai.configured ? "AI control is off" : "Add a Gemini API key first"}</h3><p style={{ maxWidth: 520, margin: 0 }}>With AI control on, you can ask in plain words — “split the hotel bill 70/30 business” — and the AI does it with the same actions you have. It asks before any change in Assist mode, and before anything final in Pilot mode. It can never approve, return or pay.</p><Link className="btn strong" href="/settings/ai">Open AI settings</Link></div>
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: "minmax(0,1fr) 240px", gap: 18 }}>
          <section className={`chat panel ${drag ? "chat-drag" : ""}`} onDragEnter={(e) => { e.preventDefault(); setDrag(true); }} onDragLeave={(e) => { e.preventDefault(); setDrag(false); }} onDragOver={(e) => { e.preventDefault(); setDrag(true); }} onDrop={(e) => { e.preventDefault(); setDrag(false); addFiles(e.dataTransfer?.files || null); }} onPaste={(e) => { const files = e.clipboardData?.files; if (files?.length) { e.preventDefault(); addFiles(files); } }}>
            <input ref={fileRef} type="file" multiple accept={ATTACH_ACCEPT} hidden onChange={(e) => { addFiles(e.target.files); e.target.value = ""; }} />
            <div className="msgs" aria-live="polite">
              {!view?.transcript?.length && <div className="stack"><p className="muted">Ask about your receipts or tell it what to do. Attach a receipt with the paperclip — the AI will read it and can file it. Mode: <b>{st?.ai.control === "pilot" ? "Pilot — routine changes happen, final ones ask first" : "Assist — every change asks first"}</b>.</p>
                <div className="row">{ideas.map((i) => <button key={i} className="chip" onClick={() => send(i)}>{i}</button>)}</div></div>}
              {view?.transcript?.map((m: any, i: number) => m.role === "action" ? (
                <div key={i} className="msg action">{m.ok ? <CheckCircle2 size={14} color="var(--ok)" /> : <XCircle size={14} color="var(--bad)" />}{m.text}{m.error ? ` — ${m.error}` : ""}</div>
              ) : m.role === "pending" ? null : <div key={i} className={`msg ${m.role}`} style={m.interim ? { opacity: .75 } : undefined}>{m.text || ""}{m.attachments?.length ? <span className="msg-atts">{m.attachments.map((a: any, j: number) => isImageName(a.name || "") ? <img key={j} src={`/api/ai/attachments/${a.id}`} alt={a.name} className="msg-thumb" /> : <span key={j} className="msg-file"><FileText size={13} /> {a.name}</span>)}</span> : null}</div>)}
              {view?.pending && (
                <div className="pending" role="alertdialog" aria-label="Confirm">
                  <b>The AI wants to: {view.pending.summary}</b>
                  <div className="row"><button className="btn strong sm" disabled={busy} onClick={() => resolve(true)}>Do it</button><button className="btn sm" disabled={busy} onClick={() => resolve(false)}>Don't</button></div>
                </div>
              )}
              {busy && <div className="msg assistant muted">{uploading ? "Uploading…" : "Working…"}</div>}
              <div ref={end} />
            </div>
            {pending.length > 0 && (
              <div className="attach-bar" aria-label="Attached files">
                {pending.map((p, i) => (
                  <span key={i} className="attach-chip" title={`${p.name} (${fmtBytes(p.size)})`}>
                    {p.preview ? <img src={p.preview} alt="" className="attach-preview" /> : <FileText size={14} />}
                    <span className="attach-name">{p.name}</span><span className="attach-size">{fmtBytes(p.size)}</span>
                    <button type="button" className="btn ghost icon sm" aria-label={`Remove ${p.name}`} onClick={() => removePending(i)}><X size={13} /></button>
                  </span>
                ))}
              </div>
            )}
            <form className="chat-form" onSubmit={(e) => { e.preventDefault(); send(); }}>
              <button type="button" className="btn icon" aria-label="Attach a file" title="Attach a receipt — JPG, PNG, PDF, TXT, CSV, EML, HTML or ZIP up to 25 MB" disabled={busy || uploading || !!view?.pending} onClick={() => fileRef.current?.click()}><Paperclip size={17} /></button>
              <input className="grow" value={text} onChange={(e) => setText(e.target.value)} placeholder={view?.pending ? "Answer the question above first" : "Ask or tell the ledger…  (or drop/paste a file)"} disabled={!!view?.pending} aria-label="Message" />
              <button className="btn strong" disabled={busy || uploading || (!text.trim() && !pending.length) || !!view?.pending}><Send /> Send</button>
            </form>
          </section>
          <aside className="stack tight" aria-label="Recent conversations">
            <h3 style={{ fontSize: 14 }}>Recent</h3>
            {(recent || []).map((r) => <button key={r.id} className="chip" style={{ justifyContent: "flex-start", height: "auto", padding: "6px 10px", whiteSpace: "normal", textAlign: "left" }} aria-pressed={r.id === cid} onClick={() => { setLocal(null); set({ c: r.id }); }}>{r.title || "Conversation"}</button>)}
          </aside>
        </div>
      )}
    </Shell>
  );
}

export function NotFound() {
  const [, go] = useLocation();
  return <Shell title="Not found"><div className="panel empty"><h3>There's nothing at this address.</h3><button className="btn" onClick={() => go("/")}>Go to the dashboard</button></div></Shell>;
}

export const useNow = () => useMemo(() => new Date(), []);
