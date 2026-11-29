import { zodResolver } from "@hookform/resolvers/zod";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, Copy, Download, FileX2, Link2, Lock, Send, XCircle } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { api, ApiError, type Project, type Readiness } from "../lib/api";
import { centsInput, fmt, toCents } from "../lib/money";
import { refreshLedger, useAppState, useFolders, useSettings } from "../lib/queries";
import { errorToast, toast } from "../lib/store";
import { useUrlState } from "../lib/url";
import { Modal, Money, Status } from "../ui/kit";
import { pageUrl } from "./Inspector";

const today = () => new Date().toLocaleDateString("en-CA");
const num = z.string().trim().regex(/^\d*\.?\d+$/, "Enter a number");
const optNum = z.string().trim().regex(/^(\d*\.?\d+)?$/, "Enter a number").optional();
const SCHEMAS = {
  mileage: z.object({ txn_date: z.string().min(1, "Pick the date"), miles: num, rate: optNum, origin: z.string().optional(), destination: z.string().optional(), purpose: z.string().optional(), category_key: z.string().optional() }),
  per_diem: z.object({ txn_date: z.string().min(1, "Pick the date"), days: num, rate: num, location: z.string().min(1, "Where were you?"), purpose: z.string().optional(), category_key: z.string().optional() }),
  missing: z.object({ txn_date: z.string().min(1, "Pick the date"), vendor: z.string().min(1, "Who charged you?"), total: z.string().trim().refine((s) => { const c = toCents(s); return c !== null && Number.isFinite(c) && c > 0; }, "Enter the amount charged"), missing_reason: z.string().trim().min(4, "Say why there's no receipt — it's printed in the packet"), purpose: z.string().optional(), category_key: z.string().optional() }),
};
type Kind = keyof typeof SCHEMAS;
const TITLES: Record<Kind, string> = { mileage: "Add mileage", per_diem: "Add a per diem", missing: "Add an expense without a receipt" };

/** Lines with no receipt file: mileage, per diem, a declared missing receipt (spec items 13, 35). */
export function AddLineDialog({ project }: { project: string }) {
  const { params, set } = useUrlState();
  const kind = params.get("add") as Kind | null;
  if (!kind || !(kind in SCHEMAS)) return null;
  return <AddLineForm key={kind} kind={kind} project={project} close={() => set({ add: null })} onAdded={(id) => set({ add: null, line: id })} />;
}

function AddLineForm({ kind, project, close, onAdded }: { kind: Kind; project: string; close: () => void; onAdded: (id: number) => void }) {
  const { data: settings } = useSettings();
  const { data: folders } = useFolders();
  const idem = useRef(`line:${Math.random().toString(36).slice(2)}`);
  const { register, handleSubmit, formState: { errors, isSubmitting }, watch } = useForm<any>({
    resolver: zodResolver(SCHEMAS[kind] as any), defaultValues: { txn_date: today(), category_key: "" },
  });
  const date = watch("txn_date");
  const rate = useMemo(() => {
    const rates = [...(settings?.mileage_rates || [])].sort((a: any, b: any) => a.from.localeCompare(b.from));
    return rates.filter((r: any) => r.from <= (date || today())).pop();
  }, [settings, date]);
  const miles = watch("miles"), days = watch("days"), dayRate = watch("rate");
  const preview = kind === "mileage" && miles ? Math.round(Number(miles) * Number(watch("rate") || rate?.rate || 0) * 100)
    : kind === "per_diem" && days && dayRate ? Math.round(Number(days) * Number(dayRate) * 100) : null;
  const submit = async (v: any) => {
    const body: any = { kind, ...Object.fromEntries(Object.entries(v).filter(([, x]) => x !== "" && x !== undefined)) };
    if (project === "inbox") body.project_id = null; else if (/^\d+$/.test(project)) body.project_id = Number(project);
    try {
      const r = await api<any>("/api/entries", { json: body, idem: idem.current });
      refreshLedger();
      toast(`Added ${r.rec || "the line"}.`);
      onAdded(r.id ?? r.entry_id);
    } catch (e) { errorToast(e); }
  };
  const err = (k: string) => errors[k] ? <span className="err" role="alert">{String(errors[k]?.message)}</span> : null;
  return (
    <Modal open onOpenChange={(o) => !o && close()} title={TITLES[kind]}
      desc={kind === "missing" ? "The packet prints a signed statement in place of the receipt, with your reason. Use it for a lost or never-issued receipt." : kind === "mileage" ? "Worked out from the miles and the rate per mile." : "A daily allowance instead of meal receipts."}>
      <form className="stack" onSubmit={handleSubmit(submit)} noValidate>
        <div className="grid2">
          <label className="field"><span>Date</span><input type="date" {...register("txn_date")} />{err("txn_date")}</label>
          {kind === "mileage" && <>
            <label className="field"><span>Miles driven</span><input inputMode="decimal" autoFocus {...register("miles")} placeholder="42.5" />{err("miles")}</label>
            <label className="field"><span>From</span><input {...register("origin")} placeholder="Office" /></label>
            <label className="field"><span>To</span><input {...register("destination")} placeholder="Client site" /></label>
            <label className="field"><span>Rate per mile</span><input inputMode="decimal" {...register("rate")} placeholder={rate ? rate.rate : "0.70"} />
              <span className="hint">{rate ? `Leave empty to use ${rate.rate} (${rate.note || `from ${rate.from}`})` : "Set rates in Settings → Rates"}</span>{err("rate")}</label>
          </>}
          {kind === "per_diem" && <>
            <label className="field"><span>Location</span><input autoFocus {...register("location")} placeholder="Portland, OR" />{err("location")}</label>
            <label className="field"><span>Days</span><input inputMode="decimal" {...register("days")} placeholder="3" />{err("days")}</label>
            <label className="field"><span>Daily rate</span><input inputMode="decimal" {...register("rate")} placeholder="68" />{err("rate")}</label>
          </>}
          {kind === "missing" && <>
            <label className="field"><span>Merchant</span><input autoFocus {...register("vendor")} placeholder="Garage on 5th" />{err("vendor")}</label>
            <label className="field"><span>Amount charged</span><input className="money" inputMode="decimal" {...register("total")} placeholder="18.00" />{err("total")}</label>
            <label className="field wide" style={{ gridColumn: "1/-1" }}><span>Why there's no receipt</span><textarea {...register("missing_reason")} placeholder="The machine didn't print one; the charge is on my card statement." />{err("missing_reason")}</label>
          </>}
          <label className="field"><span>Category</span>
            <select {...register("category_key")}><option value="">{kind === "mileage" ? "Travel (default)" : kind === "per_diem" ? "Meals (default)" : "Unsorted"}</option>
              {(folders || []).filter((f) => !f.archived_at).map((f) => <option key={f.key} value={f.key}>{f.name}</option>)}</select></label>
          <label className="field" style={{ gridColumn: "1/-1" }}><span>Business purpose</span><input {...register("purpose")} placeholder="What it was for" /></label>
        </div>
        <div className="row between">
          <span className="small">{preview !== null && Number.isFinite(preview) ? <>Comes to <b className="num">{fmt(preview)}</b></> : ""}</span>
          <div className="row"><button type="button" className="btn ghost" onClick={close}>Cancel</button><button className="btn strong" disabled={isSubmitting}>Add line</button></div>
        </div>
      </form>
    </Modal>
  );
}

/** The gate before review (spec item 36): what has to be fixed, what can be pushed through, then submit. */
export function ReadinessGate({ p, onClose }: { p: Project; onClose: () => void }) {
  const { set } = useUrlState();
  const { data: st } = useAppState();
  const [gate, setGate] = useState<Readiness | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => { api<Readiness>(`/api/projects/${p.id}/readiness`).then(setGate).catch(errorToast); }, [p.id, p.row_version]);
  const submit = async (force: boolean) => {
    setBusy(true);
    try {
      await api(`/api/projects/${p.id}/submit`, { json: { force } });
      refreshLedger();
      toast(st?.mode === "business" ? "Sent for review. The packet is being built and the version is sealed." : "Sealed and ready. The packet is being built.");
      onClose();
    } catch (e) {
      if (e instanceof ApiError && e.detail?.blockers) setGate(e.detail); else errorToast(e);
    } finally { setBusy(false); }
  };
  const go = (id?: number) => { if (id) { set({ gate: null, line: id }); } };
  const hard = gate?.blockers.filter((b) => b.hard) || [];
  const soft = gate?.blockers.filter((b) => !b.hard) || [];
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={st?.mode === "business" ? `Send “${p.title}” for review` : `Generate the packet for “${p.title}”`} wide
      desc="Submitting seals this version: the lines lock, a fingerprint (seal) is recorded, and the packet is built from exactly what you see.">
      {!gate ? <p className="muted">Checking…</p> : (
        <div className="stack">
          <div className="kpis">
            <div className="kpi"><span className="label">Lines</span><span className="value">{gate.lines}</span></div>
            <div className="kpi"><span className="label">Total</span><span className="value">{fmt(gate.total_cents, p.base_currency)}</span></div>
            <div className={`kpi ${gate.unverified ? "attn" : ""}`}><span className="label">Not verified</span><span className="value">{gate.unverified}</span></div>
          </div>
          {gate.ready && <div className="callout ok"><CheckCircle2 /><span>Everything checks out.</span></div>}
          {hard.length > 0 && <div className="stack tight"><h3 style={{ fontSize: 15 }}>Fix these first</h3>
            {hard.map((b, i) => <button key={i} className="callout bad" style={{ textAlign: "left", cursor: b.entry_id ? "pointer" : "default", font: "inherit", color: "inherit" }} onClick={() => go(b.entry_id)}><XCircle /><span className="grow">{b.message}</span>{b.entry_id && <span className="small">Open</span>}</button>)}
          </div>}
          {soft.length > 0 && <div className="stack tight"><h3 style={{ fontSize: 15 }}>Worth a look (you can send anyway)</h3>
            {soft.map((b, i) => <button key={i} className="callout warn" style={{ textAlign: "left", cursor: b.entry_id ? "pointer" : "default", font: "inherit", color: "inherit" }} onClick={() => go(b.entry_id)}><AlertTriangle /><span className="grow">{b.message}</span>{b.entry_id && <span className="small">Open</span>}</button>)}
          </div>}
          {gate.warnings.length > 0 && <details><summary className="small">{gate.warnings.length} note{gate.warnings.length === 1 ? "" : "s"}</summary>
            <ul className="small">{gate.warnings.map((w, i) => <li key={i}>{w.message}</li>)}</ul></details>}
          <div className="row end">
            <button className="btn ghost" onClick={onClose}>Not yet</button>
            {gate.ready ? <button className="btn strong" disabled={busy} onClick={() => submit(false)}><Send /> {st?.mode === "business" ? "Seal and send for review" : "Seal and generate the packet"}</button>
              : gate.can_force ? <button className="btn strong" disabled={busy} onClick={() => submit(true)}><Send /> Send anyway</button>
                : <button className="btn strong" disabled>Fix the items above to send</button>}
          </div>
        </div>
      )}
    </Modal>
  );
}

/** Packet preview with a clickable index (spec item 37): the pages in packet order, each stamped with its REC. */
export function PacketPreview({ p, onClose }: { p: Project; onClose: () => void }) {
  const { data } = useQuery({
    queryKey: ["preview", p.id, p.row_version], queryFn: () => api<any>(`/api/projects/${p.id}/preview`),
    // while the sealed packet is still being built, check back until it's ready
    refetchInterval: (q) => ((q.state.data as any)?.packets || []).some((k: any) => k.status !== "ready" && k.status !== "failed") ? 1500 : false,
  });
  const box = useRef<HTMLDivElement>(null);
  const [at, setAt] = useState<number | null>(null);
  const jump = (id: number) => { setAt(id); box.current?.querySelector(`[data-line="${id}"]`)?.scrollIntoView({ behavior: "smooth", block: "start" }); };
  const link = async (packetId: number, kind: "pdf" | "zip") => {
    try {
      const r = await api<any>(`/api/packets/${packetId}/link`, { json: { kind } });
      const url = new URL(r.url, location.origin).toString();
      try { await navigator.clipboard.writeText(url); toast(`Link copied. It works for ${Math.round(r.expires_in / 60)} minutes.`); }
      catch { toast(url, { ms: 12000 }); }
    } catch (e) { errorToast(e); }
  };
  const ready = (data?.packets || []).find((k: any) => k.status === "ready");
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={`Packet preview · ${p.title}`} full
      desc={data ? <>{data.version ? `Version ${data.version}, sealed` : "Draft — not sealed yet"} · seal <span className="mono">{(data.seal || "").slice(0, 24)}…</span> · {data.lines.length} lines · {fmt(data.project.total_cents, data.project.base_currency)}</> : "Loading…"}>
      {data && (
        <div style={{ display: "grid", gridTemplateColumns: "300px minmax(0,1fr)", gap: 14, height: "calc(100% - 64px)" }}>
          <div className="stack" style={{ alignContent: "start", overflow: "auto" }}>
            <div className="row">
              <a className="btn sm strong" href={`/api/projects/${p.id}/export/pdf`}><Download /> PDF</a>
              <a className="btn sm" href={`/api/projects/${p.id}/export/zip`}><Download /> ZIP</a>
              <a className="btn sm" href={`/api/projects/${p.id}/export/xlsx`}><Download /> Excel</a>
            </div>
            {ready && <div className="row"><button className="btn ghost sm" onClick={() => link(ready.id, "pdf")}><Link2 /> Copy a 5-minute PDF link</button><button className="btn ghost sm" onClick={() => link(ready.id, "zip")}><Link2 /> ZIP link</button></div>}
            {(data.packets || []).filter((k: any) => k.status !== "ready").slice(0, 2).map((k: any) => <span key={k.id} className="small muted"><Status s={k.status === "failed" ? "failed" : "running"} label={`Packet v${k.version}: ${k.status}`} /> {k.error || ""}</span>)}
            <nav className="preview-index" aria-label="Packet index">
              <button onClick={() => box.current?.scrollTo({ top: 0, behavior: "smooth" })}><span className="num">p1</span><span>Summary</span><span /></button>
              {data.lines.map((l: any) => (
                <button key={l.id} aria-current={at === l.id} onClick={() => jump(l.id)}>
                  <span className="num">{l.rec}</span><span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{l.vendor || l.kind}</span><span className="num small">{fmt(l.claim_cents, data.project.base_currency)}</span>
                </button>
              ))}
            </nav>
            {data.voids?.length > 0 && <div className="small muted">Void numbers (removed after a submission): {data.voids.map((v: any) => v.rec).join(", ")}</div>}
          </div>
          <div ref={box} className="preview-pages" style={{ borderRadius: 12 }}>
            <figure>
              <div className="panel" style={{ width: "min(560px, 100%)" }}>
                <div className="tiny muted">Reimbursement packet</div>
                <h2>{data.project.title}</h2>
                <div className="num" style={{ fontSize: 28, fontWeight: 600 }}>{fmt(data.project.total_cents, data.project.base_currency)}</div>
                <table className="table" style={{ marginTop: 10 }}><tbody>
                  {data.lines.slice(0, 12).map((l: any) => <tr key={l.id}><td className="num">{l.rec}</td><td>{l.txn_date}</td><td>{l.vendor}</td><td className="amt">{fmt(l.claim_cents, data.project.base_currency)}</td><td className="num muted">{l.first_page ? `p${l.first_page}` : "—"}</td></tr>)}
                  {data.lines.length > 12 && <tr><td colSpan={5} className="muted small">…and {data.lines.length - 12} more</td></tr>}
                </tbody></table>
              </div>
              <figcaption>Page 1 · summary</figcaption>
            </figure>
            {data.lines.map((l: any) => (
              <div key={l.id} data-line={l.id} style={{ display: "grid", gap: 14 }}>
                {l.kind === "missing" && !l.pages.length ? (
                  <figure><div className="panel" style={{ width: "min(520px,100%)", display: "grid", gap: 6 }}><FileX2 /><b>Missing-receipt statement</b><span className="small muted">Printed and signed in place of the receipt.</span></div><figcaption>{l.rec} — Page 1 of 1</figcaption></figure>
                ) : l.pages.map((pg: any, i: number) => (
                  <figure key={i}><img src={pageUrl({ sha: pg.file_sha, page: pg.page }, 100)} alt={`${l.rec} page ${i + 1}`} loading="lazy" width={600} /><figcaption>{l.rec} — Page {i + 1} of {l.pages.length}</figcaption></figure>
                ))}
              </div>
            ))}
          </div>
        </div>
      )}
    </Modal>
  );
}

/** Approve or return (spec item 34). Returning needs a reason; approving locks the version for payment. */
export function DecideDialog({ p, onClose }: { p: Project; onClose: () => void }) {
  const v = p.versions?.[0];
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const { data: diff } = useQuery({ queryKey: ["diff", p.id, v?.version], queryFn: () => api<any>(`/api/projects/${p.id}/diff/${v!.version}`), enabled: !!v && v.version > 1 });
  const decide = async (decision: "approved" | "returned") => {
    if (decision === "returned" && !note.trim()) { toast("Say why it's going back.", { tone: "bad" }); return; }
    setBusy(true);
    try { await api(`/api/projects/${p.id}/decide`, { json: { decision, note } }); refreshLedger(); toast(decision === "approved" ? "Approved and locked." : "Returned to the submitter."); onClose(); }
    catch (e) { errorToast(e); } finally { setBusy(false); }
  };
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title={`Review “${p.title}”`} wide desc={v ? <>Version {v.version} · {v.entry_count} lines · {fmt(v.total_cents, p.base_currency)} · seal <span className="mono">{v.seal.slice(0, 20)}…</span></> : ""}>
      <div className="stack">
        {diff && <div className="callout info"><span className="grow small">Since version {v!.version - 1}: {diff.added.length} added, {diff.removed.length} removed, {diff.changed.length} changed.{diff.changed.slice(0, 4).map((c: any) => ` ${c.rec || ""} ${c.vendor || ""} (${Object.keys(c.changes).join(", ")})`).join(";")}</span></div>}
        {(p.readiness?.blockers || []).length > 0 && <div className="callout warn"><AlertTriangle /><span className="small">It was sent with {p.readiness!.blockers.length} open item{p.readiness!.blockers.length === 1 ? "" : "s"} (see the lines marked Policy or Needs review).</span></div>}
        <label className="field"><span>Note to the submitter (required to return)</span><textarea value={note} onChange={(e) => setNote(e.target.value)} placeholder="e.g. REC-007 needs the attendee names" /></label>
        <div className="row end">
          <button className="btn ghost" onClick={onClose}>Cancel</button>
          <button className="btn danger" disabled={busy} onClick={() => decide("returned")}>Return</button>
          <button className="btn strong" disabled={busy} onClick={() => decide("approved")}><Lock /> Approve and lock</button>
        </div>
      </div>
    </Modal>
  );
}

/** Payments against the approved amount (spec item 38): short pay stays visible until it's settled. */
export function PayoutDialog({ p, onClose }: { p: Project; onClose: () => void }) {
  const balance = (p.approved_total_cents ?? p.total_cents) - (p.paid_cents || 0);
  const [amount, setAmount] = useState(centsInput(Math.max(0, balance)));
  const [paidOn, setPaidOn] = useState(today());
  const [ref, setRef] = useState("");
  const [busy, setBusy] = useState(false);
  const save = async () => {
    const cents = toCents(amount);
    if (!cents || !Number.isFinite(cents) || cents <= 0) { toast("Enter the amount you were paid.", { tone: "bad" }); return; }
    setBusy(true);
    try {
      const got = await api<Project>(`/api/projects/${p.id}/payouts`, { json: { amount_cents: cents, paid_on: paidOn, reference: ref || null } });
      refreshLedger();
      toast(got.status === "paid" ? "Paid in full." : `Recorded. ${fmt((got.approved_total_cents ?? 0) - got.paid_cents, p.base_currency)} still owed.`);
      onClose();
    } catch (e) { errorToast(e); } finally { setBusy(false); }
  };
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title="Record a payment" desc={<>Approved {fmt(p.approved_total_cents, p.base_currency)} · paid so far {fmt(p.paid_cents, p.base_currency)} · owed <b>{fmt(balance, p.base_currency)}</b></>}>
      <div className="stack">
        {(p.payouts || []).length > 0 && <table className="table"><tbody>{p.payouts!.map((x: any) => <tr key={x.id}><td>{x.paid_on}</td><td>{x.reference || ""}</td><td className="amt">{fmt(x.amount_cents, p.base_currency)}</td></tr>)}</tbody></table>}
        <div className="grid2">
          <label className="field"><span>Amount</span><input className="money" inputMode="decimal" value={amount} onChange={(e) => setAmount(e.target.value)} /></label>
          <label className="field"><span>Paid on</span><input type="date" value={paidOn} onChange={(e) => setPaidOn(e.target.value)} /></label>
          <label className="field" style={{ gridColumn: "1/-1" }}><span>Reference</span><input value={ref} onChange={(e) => setRef(e.target.value)} placeholder="Payroll run, transfer id…" /></label>
        </div>
        <div className="row end"><button className="btn ghost" onClick={onClose}>Cancel</button><button className="btn strong" disabled={busy} onClick={save}>Record payment</button></div>
      </div>
    </Modal>
  );
}

export const copyText = async (t: string) => { try { await navigator.clipboard.writeText(t); toast("Copied"); } catch { toast(t); } };
export { Copy, Money };
