import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Bot, Briefcase, Database, FileOutput, Gauge, GripVertical, ListChecks, Mail, Palette, Plus, Ruler, Shield, Trash2,
  Users, Wifi,
} from "lucide-react";
import { type ReactNode, useEffect, useState } from "react";
import { Link, useLocation, useParams } from "wouter";
import { api, type Folder } from "../lib/api";
import { centsInput, fmt, toCents } from "../lib/money";
import { queryClient, refreshLedger, useAppState, useFolders, useSettings } from "../lib/queries";
import { errorToast, toast, useUI } from "../lib/store";
import { CopyButton, confirm, prompt, Status, Switch } from "../ui/kit";
import { Shell } from "./Shell";

const SECTIONS: [string, string, any][] = [
  ["organization", "Organization", Palette], ["team", "Team & Roles", Users], ["categories", "Categories & Cost Codes", Briefcase],
  ["inbound", "Inbound Email", Mail], ["packet", "Packet & Policy", FileOutput], ["rates", "Mileage & Exchange", Ruler],
  ["capture", "Capture", Wifi], ["ai", "AI", Bot], ["jobs", "Jobs & Queue", ListChecks], ["data", "Data & Backups", Database],
];
const ALIAS: Record<string, string> = { general: "organization", people: "team", folders: "categories", policy: "packet", packets: "packet" };

export function Settings() {
  const params = useParams<{ section?: string }>();
  const section = ALIAS[params.section || ""] || params.section || "organization";
  const body: Record<string, ReactNode> = {
    organization: <General />, team: <People />, categories: <Folders />, inbound: <Inbound />, packet: <><Packets /><Policy /></>,
    rates: <Rates />, capture: <Capture />, ai: <AI />, jobs: <><Jobs /><Switches /></>, data: <Data />,
  };
  return (
    <Shell title="Settings" search={false}>
      <div className="settings">
        <nav aria-label="Settings sections">
          {SECTIONS.map(([k, label, Icon]) => <Link key={k} href={`/settings/${k}`} aria-current={section === k ? "page" : undefined}><Icon /> {label}</Link>)}
        </nav>
        <div className="stack">{body[section] || <General />}</div>
      </div>
    </Shell>
  );
}

// -- shared bits
function useSave() {
  return async (patch: Record<string, any>, msg = "Saved.") => {
    try { const s = await api("/api/settings", { method: "PATCH", json: patch }); queryClient.setQueryData(["settings"], s); queryClient.invalidateQueries({ queryKey: ["state"] }); if (msg) toast(msg); return s; }
    catch (e) { errorToast(e); }
  };
}
const Card = ({ title, desc, children, right }: { title: string; desc?: ReactNode; children: ReactNode; right?: ReactNode }) => (
  <section className="panel stack">
    <div className="panel-head" style={{ marginBottom: 0 }}><h2>{title}</h2>{right}</div>
    {desc && <p className="small muted" style={{ margin: "-6px 0 0" }}>{desc}</p>}
    {children}
  </section>
);
function Toggle({ k, label, hint, s, save }: { k: string; label: string; hint?: string; s: any; save: (p: any, m?: string) => any }) {
  return (
    <div className="row" style={{ alignItems: "flex-start", flexWrap: "nowrap" }}>
      <Switch checked={!!s[k]} onChange={(v) => save({ [k]: v })} label={label} />
      <div><div style={{ fontWeight: 550 }}>{label}</div>{hint && <div className="small muted">{hint}</div>}</div>
    </div>
  );
}
function Text({ k, label, s, save, hint, type = "text", width, placeholder }: { k: string; label: string; s: any; save: (p: any, m?: string) => any; hint?: string; type?: string; width?: number; placeholder?: string }) {
  const [v, setV] = useState(s[k] ?? "");
  useEffect(() => setV(s[k] ?? ""), [s[k]]); // eslint-disable-line
  return (
    <label className="field" style={width ? { maxWidth: width } : undefined}><span>{label}</span>
      <input type={type} value={v} placeholder={placeholder} onChange={(e) => setV(e.target.value)} onBlur={() => { const val = type === "number" ? Number(v) : v; if (val !== s[k]) save({ [k]: val }); }} />
      {hint && <span className="hint">{hint}</span>}
    </label>
  );
}

// -- general
function General() {
  const { data: s } = useSettings();
  const save = useSave();
  const { theme, setTheme, mode, setMode } = useUI();
  if (!s) return null;
  return <>
    <Card title="Look" desc="Two themes share the same layout. Both follow your system's light or dark setting unless you pick one.">
      <div className="row">
        <button className="chip" aria-pressed={theme === "glass"} onClick={() => { setTheme("glass"); save({ theme: "glass" }, ""); }}>Glass</button>
        <button className="chip" aria-pressed={theme === "editorial"} onClick={() => { setTheme("editorial"); save({ theme: "editorial" }, ""); }}>Editorial</button>
        <span className="grow" />
        {(["system", "light", "dark"] as const).map((m) => <button key={m} className="chip" aria-pressed={mode === m} onClick={() => setMode(m)}>{m[0].toUpperCase() + m.slice(1)}</button>)}
      </div>
    </Card>
    <Card title="Organization" desc="Workspace name, base currency and date defaults.">
      <div className="grid2">
        <Text k="org_name" label="Name on packets" s={s} save={save} />
        <Text k="home_currency" label="Base currency" s={s} save={save} hint="New projects use this; each project can have its own" />
        <label className="field"><span>Date format on screen and in exports</span>
          <select value={s.date_format} onChange={(e) => save({ date_format: e.target.value, export_date_format: e.target.value })}>
            {["MM/DD/YYYY", "DD/MM/YYYY", "YYYY-MM-DD"].map((f) => <option key={f}>{f}</option>)}</select></label>
        <label className="field"><span>Mode</span>
          <select value={s.mode} onChange={async (e) => { const m = e.target.value; if (await confirm({ title: `Switch to ${m} mode?`, body: m === "business" ? "Sign-in with a PIN becomes required, spending rules become hard stops, and people can't approve their own projects." : "Sign-in on this computer is no longer required and you approve your own projects.", ok: "Switch" })) save({ mode: m, require_login: m === "business", allow_self_approval: m === "personal" }); }}>
            <option value="personal">Personal</option><option value="business">Business</option></select></label>
      </div>
      <Toggle k="require_login" label="Require sign-in on this computer" s={s} save={save} />
      {s.mode === "business" && <Toggle k="allow_self_approval" label="Let the owner approve their own projects" s={s} save={save} />}
      {s.mode === "business" && <label className="field"><span>What submitters can see</span>
        <select value={s.team_visibility || "own"} onChange={(e) => save({ team_visibility: e.target.value })}>
          <option value="own">Only their own projects and lines</option>
          <option value="all">Everyone's projects and lines</option>
        </select></label>}
      <Toggle k="notify" label="Desktop notifications when imports finish" s={s} save={save} />
    </Card>
  </>;
}

// -- folders (drag to reorder)
function Folders() {
  const { data } = useFolders();
  const [rows, setRows] = useState<Folder[]>([]);
  const [drag, setDrag] = useState<number | null>(null);
  const [dirty, setDirty] = useState(false);
  useEffect(() => { if (data) { setRows(data.filter((f) => !f.archived_at)); setDirty(false); } }, [data]);
  const set = (i: number, p: Partial<Folder>) => { setRows(rows.map((r, j) => j === i ? { ...r, ...p } : r)); setDirty(true); };
  const save = async () => {
    try { await api("/api/folders", { method: "PUT", json: rows }); queryClient.invalidateQueries({ queryKey: ["folders"] }); refreshLedger(); toast("Categories saved."); }
    catch (e) { errorToast(e); }
  };
  const archived = (data || []).filter((f) => f.archived_at);
  return (
    <Card title="Categories & cost codes" desc="Each category is a folder on the dashboard. Drag to reorder. Removing one archives it — it's never deleted, so old lines keep it. Keywords help sort new receipts; the cost code (GL) goes into accounting exports."
      right={<button className="btn strong sm" disabled={!dirty} onClick={save}>Save categories</button>}>
      <div className="stack tight">
        <div className="folder-edit small muted" style={{ background: "transparent" }}><span /><span>Color</span><span>Name</span><span className="opt">Cost code</span><span className="opt">Keywords</span><span className="opt">Reimbursable</span><span /></div>
        {rows.map((f, i) => (
          <div key={f.key} className={`folder-edit ${drag === i ? "drag" : ""}`} draggable onDragStart={() => setDrag(i)} onDragEnd={() => setDrag(null)}
            onDragOver={(e) => { e.preventDefault(); if (drag === null || drag === i) return; const next = rows.slice(); const [m] = next.splice(drag, 1); next.splice(i, 0, m); setRows(next); setDrag(i); setDirty(true); }}>
            <span className="grip" aria-hidden><GripVertical size={16} /></span>
            <input type="color" aria-label={`${f.name} color`} value={f.color} onChange={(e) => set(i, { color: e.target.value })} style={{ width: 40, height: 32, padding: 0, border: 0, background: "none" }} />
            <input aria-label="Name" value={f.name} onChange={(e) => set(i, { name: e.target.value })} disabled={f.key === "unsorted"} />
            <input className="opt" aria-label="GL code" value={f.gl_code || ""} onChange={(e) => set(i, { gl_code: e.target.value })} placeholder="GL code" />
            <input className="opt" aria-label="Keywords" value={f.keywords || ""} onChange={(e) => set(i, { keywords: e.target.value })} placeholder="words that point here" />
            <span className="opt" style={{ display: "grid", placeItems: "center" }}><Switch checked={!!f.default_reimbursable} onChange={(v) => set(i, { default_reimbursable: v ? 1 : 0 })} label={`${f.name} reimbursable by default`} /></span>
            <button className="btn ghost icon sm" aria-label={`Archive ${f.name}`} disabled={f.key === "unsorted"} onClick={() => { setRows(rows.filter((_, j) => j !== i)); setDirty(true); }}><Trash2 /></button>
          </div>
        ))}
      </div>
      <div className="row">
        <button className="btn sm" onClick={() => { setRows([...rows, { key: "", name: "New category", color: "#7cc6a4", sort: rows.length, gl_code: null, keywords: null, default_reimbursable: 1, archived_at: null }]); setDirty(true); }}><Plus /> Add a category</button>
        {archived.length > 0 && <span className="small muted">Archived: {archived.map((a) => a.name).join(", ")} — add one back with the same name to restore it.</span>}
      </div>
    </Card>
  );
}

// -- spending rules
function Policy() {
  const { data } = useQuery({ queryKey: ["policies"], queryFn: () => api<any>("/api/policies") });
  const { data: folders } = useFolders();
  const [rows, setRows] = useState<any[]>([]);
  useEffect(() => { if (data) setRows(data.rules.map((r: any) => ({ ...r, amount: r.amount_cents !== null ? centsInput(r.amount_cents) : "" }))); }, [data]);
  const needsFolder = (k: string) => ["cap_item", "cap_day", "cap_night", "require_purpose", "require_attendees"].includes(k);
  const needsAmount = (k: string) => ["cap_item", "cap_day", "cap_night", "receipt_required_over"].includes(k);
  const needsValue = (k: string) => ["tip_max_pct", "banned_keyword"].includes(k);
  const save = async (list = rows) => {
    try {
      await api("/api/policies", { method: "PUT", json: list.map((r) => ({ ...r, amount_cents: needsAmount(r.kind) ? toCents(r.amount) : null })) });
      queryClient.invalidateQueries({ queryKey: ["policies"] }); refreshLedger(); toast("Rules saved. Every line is checked again.");
    } catch (e) { errorToast(e); }
  };
  if (!data) return null;
  return (
    <Card title="Spending rules" desc="Lines that break a rule are marked Policy. In Business mode they need a justification, and the reviewer sees the rule next to the line."
      right={<><button className="btn sm" onClick={() => setRows([...rows, ...data.presets.business.map((p: any) => ({ ...p, enabled: 1, amount: p.amount_cents ? centsInput(p.amount_cents) : "" }))])}>Add the standard business set</button><button className="btn strong sm" onClick={() => save()}>Save rules</button></>}>
      <table className="table">
        <thead><tr><th>On</th><th>Rule</th><th>Category</th><th>Amount / value</th><th>Label on the line</th><th /></tr></thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>
              <td><input type="checkbox" aria-label="Enabled" checked={!!r.enabled} onChange={(e) => setRows(rows.map((x, j) => j === i ? { ...x, enabled: e.target.checked ? 1 : 0 } : x))} /></td>
              <td><select value={r.kind} onChange={(e) => setRows(rows.map((x, j) => j === i ? { ...x, kind: e.target.value } : x))}>{Object.entries(data.kinds).map(([k, v]) => <option key={k} value={k}>{String(v)}</option>)}</select></td>
              <td>{needsFolder(r.kind) ? <select value={r.category_key || ""} onChange={(e) => setRows(rows.map((x, j) => j === i ? { ...x, category_key: e.target.value || null } : x))}><option value="">Any category</option>{(folders || []).filter((f) => !f.archived_at).map((f) => <option key={f.key} value={f.key}>{f.name}</option>)}</select> : <span className="muted small">—</span>}</td>
              <td>{needsAmount(r.kind) ? <input className="money" style={{ width: 110 }} value={r.amount} onChange={(e) => setRows(rows.map((x, j) => j === i ? { ...x, amount: e.target.value } : x))} />
                : needsValue(r.kind) ? <input style={{ width: 200 }} value={r.value || ""} placeholder={r.kind === "tip_max_pct" ? "20" : "alcohol|liquor"} onChange={(e) => setRows(rows.map((x, j) => j === i ? { ...x, value: e.target.value } : x))} /> : <span className="muted small">—</span>}</td>
              <td><input value={r.label || ""} onChange={(e) => setRows(rows.map((x, j) => j === i ? { ...x, label: e.target.value } : x))} /></td>
              <td><button className="btn ghost icon sm" aria-label="Remove rule" onClick={() => setRows(rows.filter((_, j) => j !== i))}><Trash2 /></button></td>
            </tr>
          ))}
          {!rows.length && <tr><td colSpan={6} className="muted small" style={{ padding: 16 }}>No rules. Personal mode usually needs none.</td></tr>}
        </tbody>
      </table>
      <div><button className="btn sm" onClick={() => setRows([...rows, { kind: "cap_item", category_key: null, amount: "", value: null, label: "", enabled: 1 }])}><Plus /> Add a rule</button></div>
    </Card>
  );
}

// -- mileage & exchange rates
function Rates() {
  const { data: s } = useSettings();
  const save = useSave();
  const { data: sys, refetch } = useQuery({ queryKey: ["system"], queryFn: () => api<any>("/api/system") });
  const [rates, setRates] = useState<any[]>([]);
  const [man, setMan] = useState({ day: new Date().toLocaleDateString("en-CA"), currency: "", rate: "" });
  useEffect(() => { if (s) setRates(s.mileage_rates || []); }, [s]);
  if (!s) return null;
  const fxFile = () => { const i = document.createElement("input"); i.type = "file"; i.accept = ".zip,.csv"; i.onchange = async () => { if (!i.files?.[0]) return; const fd = new FormData(); fd.append("file", i.files[0]); try { const r = await api<any>("/api/fx/import", { form: fd }); toast(`Imported ${r.rates} rates.`); refetch(); } catch (e) { errorToast(e); } }; i.click(); };
  return <>
    <Card title="Mileage rates" desc="Each mileage line uses the rate in force on its date. Check your employer's or your tax authority's current rate."
      right={<button className="btn strong sm" onClick={() => save({ mileage_rates: rates })}>Save rates</button>}>
      <table className="table"><thead><tr><th>From</th><th>Rate per mile</th><th>Source</th><th /></tr></thead><tbody>
        {rates.map((r, i) => <tr key={i}>
          <td><input type="date" aria-label={`Rate ${i + 1}: in force from`} value={r.from} onChange={(e) => setRates(rates.map((x, j) => j === i ? { ...x, from: e.target.value } : x))} /></td>
          <td><input className="money" style={{ width: 110 }} aria-label={`Rate ${i + 1}: amount per mile`} value={r.rate} onChange={(e) => setRates(rates.map((x, j) => j === i ? { ...x, rate: e.target.value } : x))} /></td>
          <td><input aria-label={`Rate ${i + 1}: source`} value={r.note || ""} onChange={(e) => setRates(rates.map((x, j) => j === i ? { ...x, note: e.target.value } : x))} /></td>
          <td><button className="btn ghost icon sm" aria-label={`Remove rate ${i + 1}`} onClick={() => setRates(rates.filter((_, j) => j !== i))}><Trash2 /></button></td>
        </tr>)}
      </tbody></table>
      <div><button className="btn sm" onClick={() => setRates([...rates, { from: new Date().toLocaleDateString("en-CA"), rate: "", note: "" }])}><Plus /> Add a rate</button></div>
    </Card>
    <Card title="Exchange rates" desc="Foreign receipts are converted with the European Central Bank's daily reference rate for the receipt date (or the nearest earlier day within a week). A rate you type wins — use your card statement's rate when you have it.">
      <div className="row small">{sys?.fx?.rates ? <>ECB table: <b className="num">{sys.fx.rates.toLocaleString()}</b> rates from <span className="num">{sys.fx.first}</span> to <span className="num">{sys.fx.last}</span></> : "No ECB rates yet."}</div>
      <div className="row">
        <button className="btn sm" onClick={async () => { try { const r = await api<any>("/api/fx/refresh", { json: {} }); toast(`Updated: ${r.rates} rates.`); refetch(); } catch (e) { errorToast(e); } }}>Download the latest from the ECB</button>
        <button className="btn ghost sm" onClick={fxFile}>Import a downloaded ECB file</button>
      </div>
      <Toggle k="fx_auto" label="Fill in the rate automatically" hint="When a receipt's currency differs from the project's" s={s} save={save} />
      <h3 style={{ fontSize: 15 }}>Add a rate by hand</h3>
      <div className="row">
        <input type="date" style={{ width: 160 }} value={man.day} onChange={(e) => setMan({ ...man, day: e.target.value })} aria-label="Day" />
        <input style={{ width: 90, textTransform: "uppercase" }} maxLength={3} placeholder="EUR" value={man.currency} onChange={(e) => setMan({ ...man, currency: e.target.value })} aria-label="Currency" />
        <span className="small">→ {s.home_currency} at</span>
        <input className="money" style={{ width: 120 }} placeholder="1.0832" value={man.rate} onChange={(e) => setMan({ ...man, rate: e.target.value })} aria-label="Rate" />
        <button className="btn sm" onClick={async () => { try { await api("/api/fx/manual", { json: { ...man, currency: man.currency.toUpperCase() } }); toast("Rate saved."); } catch (e) { errorToast(e); } }}>Save</button>
      </div>
    </Card>
  </>;
}

// -- AI
function AI() {
  const { data: s } = useSettings();
  const save = useSave();
  const [key, setKey] = useState("");
  const [test, setTest] = useState<any>(null);
  const { data: usage } = useQuery({ queryKey: ["usage"], queryFn: () => api<any>("/api/usage") });
  const { data: spend } = useQuery({ queryKey: ["spend"], queryFn: () => api<any>("/api/spend") });
  const [ekey, setEkey] = useState("");
  if (!s) return null;
  const k = s.ai_key || {};
  const ek = s.ai_ember_key || {};
  const isEmber = s.ai_provider === "ember";
  const usd = (micros: number | null) => micros === null || micros === undefined ? "—" : `$${(micros / 1e6).toFixed(micros < 10000 ? 4 : 2)}`;
  return <>
    <Card title="AI provider" desc="Gemini is the product build. Muse Ember (Meta Model API) is the hackathon submission build. In submission mode (RL_SUBMISSION=1) Ember is forced and Gemini is disabled.">
      <div className="stack tight">
        {[["gemini", "Gemini", "Product build"], ["ember", "Muse Ember", "Meta Model API (muse-ember-1.0)"]].map(([v, l, d]) => (
          <label key={v} className="row" style={{ alignItems: "flex-start" }}><input type="radio" name="ai_provider" checked={s.ai_provider === v} onChange={() => save({ ai_provider: v })} /><span><b>{l}</b><br /><span className="small muted">{d}</span></span></label>
        ))}
      </div>
      {isEmber && <>
        <div className="row small">{ek.set ? <>Ember key is set ({ek.hint}){ek.from_env ? " from MODEL_API_KEY" : ""}.</> : "No Ember key yet. Get one at https://dev.meta.ai and set MODEL_API_KEY."}</div>
        <div className="row">
          <input className="grow" type="password" value={ekey} onChange={(e) => setEkey(e.target.value)} placeholder={ek.set ? "Paste a new Ember key to replace it" : "Paste your Ember key"} autoComplete="off" aria-label="Ember API key" />
          <button className="btn strong sm" disabled={!ekey} onClick={async () => { await save({ ai_ember_key: ekey }, "Ember key saved."); setEkey(""); }}>Save key</button>
        </div>
        <div className="grid3">
          <Text k="ai_ember_base_url" label="Ember base URL" s={s} save={save} />
          <Text k="ai_model_ember" label="Ember model" s={s} save={save} />
        </div>
        {spend && <div className="row small">
          <span>Ember spend: <b>${(spend.spent_micros / 1e6).toFixed(4)}</b> of $10.00 (soft $8.00 / hard $9.50)</span>
          {spend.soft_tripped && <span className="callout warn">{spend.reason}</span>}
          {!spend.embeddings_available && <span className="muted">{spend.embeddings_reason}</span>}
          <button className="btn sm" onClick={async () => { try { const data = await api("/api/spend/trace"); const blob = new Blob([JSON.stringify(data, null, 1)], { type: "application/json" }); const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "spend_trace.json"; a.click(); } catch (e) { errorToast(e); } }}>Export trace</button>
        </div>}
      </>}
    </Card>
    <Card title="Gemini API key" desc="Used to read receipts, find duplicates by meaning, and (if you allow it) control the app. It's stored in the system keychain when one is available, never in the database or exports.">
      <div className="row small">{k.set ? <>A key is set ({k.hint}){k.from_env ? " from the GEMINI_API_KEY environment variable" : ""}.</> : "No key yet."}</div>
      <div className="row">
        <input className="grow" type="password" value={key} onChange={(e) => setKey(e.target.value)} placeholder={k.set ? "Paste a new key to replace it" : "Paste your key"} autoComplete="off" aria-label="Gemini API key" />
        <button className="btn sm" disabled={!key && !k.set} onClick={async () => { try { setTest(await api("/api/settings/ai/test", { json: { key: key || null } })); } catch (e: any) { setTest({ ok: false, error: e.message }); } }}>Test</button>
        <button className="btn strong sm" disabled={!key} onClick={async () => { await save({ ai_key: key }, "Key saved."); setKey(""); }}>Save key</button>
        {k.set && !k.from_env && <button className="btn ghost sm" onClick={async () => { if (await confirm({ title: "Remove the key?", body: "Receipts won't be read until you add one again.", ok: "Remove", danger: true })) save({ ai_key: "" }, "Key removed."); }}>Remove</button>}
      </div>
      {test && <div className={`callout ${test.ok ? "ok" : "bad"}`}><span>{test.ok ? `Works. ${test.generate_models.length} models available; suggested: reading ${test.read}, pilot ${test.pilot}, search ${test.embed}.` : test.error}</span>
        {test.ok && <button className="btn sm" onClick={() => save({ ai_model_read: test.read, ai_model_pilot: test.pilot, ai_model_embed: test.embed }, "Models updated.")}>Use these</button>}</div>}
    </Card>
    <Card title="Reading receipts">
      <Toggle k="ai_auto_read" label="Read every new receipt automatically" s={s} save={save} />
      <Toggle k="ai_auto_embed" label="Index lines for search by meaning" hint="“dinner with the Acme team” finds the right receipt without exact words" s={s} save={save} />
      <Toggle k="split_detect" label="Spot several receipts in one file" hint="Offers to split a multi-page scan into separate lines" s={s} save={save} />
      <Toggle k="ai_no_store" label="Ask Google not to keep the documents" s={s} save={save} />
      <div className="grid3">
        <Text k="ai_model_read" label="Model for reading" s={s} save={save} />
        <Text k="ai_model_pilot" label="Model for the pilot" s={s} save={save} />
        <Text k="ai_model_embed" label="Model for search" s={s} save={save} />
        <Text k="ai_model_fallback" label="Fallback model for reading (used when the ocr_fallback switch is on)" s={s} save={save} />
        <label className="field"><span>Ask me to check fields below {Math.round(s.ai_confidence * 100)}% confidence</span><input type="range" min={0.5} max={0.99} step={0.01} value={s.ai_confidence} onChange={(e) => queryClient.setQueryData(["settings"], { ...s, ai_confidence: Number(e.target.value) })} onPointerUp={(e) => save({ ai_confidence: Number((e.target as HTMLInputElement).value) })} onKeyUp={(e) => save({ ai_confidence: Number((e.target as HTMLInputElement).value) }, "")} /></label>
        <Text k="ai_daily_page_cap" label="Pages a day, at most" type="number" s={s} save={save} hint="Reading pauses until tomorrow when it's reached" />
      </div>
    </Card>
    <Card title="AI control" desc="Let the AI work the app with the same actions you have. It can never approve, return or pay a project.">
      <div className="stack tight">
        {[["off", "Off", "Only reads receipts"], ["assist", "Assist", "Answers questions; asks before every change"], ["pilot", "Pilot", "Makes routine changes; asks before deleting, submitting or recording payments"]].map(([v, l, d]) => (
          <label key={v} className="row" style={{ alignItems: "flex-start" }}><input type="radio" name="ai_control" checked={s.ai_control === v} onChange={() => save({ ai_control: v })} /><span><b>{l}</b><br /><span className="small muted">{d}</span></span></label>
        ))}
      </div>
      <p className="small muted" style={{ margin: 0 }}>Other AI tools can use the same actions through the MCP server: <span className="mono">python rl.py mcp</span>. Each AI action is written to the audit log with the model's name.</p>
    </Card>
    <Corrections />
    <Card title="Usage this month" desc={usage ? `Since ${usage.since}. Each call is costed at Google's published price for its model on that day, or at your own price below.` : ""}>
      {usage && <>
        {usage.unpriced_calls > 0 && <div className="callout warn" role="status"><span>{usage.unpriced_calls} {usage.unpriced_calls === 1 ? "call" : "calls"} used a model with no price on file, so {usage.unpriced_calls === 1 ? "its" : "their"} cost isn't in these figures. Set a price for it below.</span></div>}
        <div className="kpis">
          <div className="kpi"><span className="label">Pages today</span><span className="value">{usage.pages_today}{usage.daily_page_cap ? <span className="small muted"> / {usage.daily_page_cap}</span> : ""}</span></div>
          <div className="kpi"><span className="label">Cost per page{usage.partial ? " (priced calls)" : ""}</span><span className="value">{usd(usage.per_page.cost_micros)}</span></div>
          <div className="kpi"><span className="label">Time per page (p50 / p95)</span><span className="value">{usage.latency?.p50_ms_per_page ? `${(usage.latency.p50_ms_per_page / 1000).toFixed(1)} / ${(usage.latency.p95_ms_per_page / 1000).toFixed(1)}s` : "—"}</span></div>
          <div className="kpi"><span className="label">Per 100 receipts</span><span className="value">{usd(usage.per_100_receipts_micros)}</span></div>
        </div>
        <table className="table"><thead><tr><th>Kind</th><th>Model</th><th className="right">Calls</th><th className="right">Failed</th><th className="right">Pages</th><th className="right">Tokens in / out</th><th className="right">Cost</th></tr></thead><tbody>
          {usage.rows.map((r: any, i: number) => <tr key={i}><td>{r.kind}</td><td className="mono">{r.model}</td><td className="amt">{r.calls}</td><td className="amt">{r.failures}</td><td className="amt">{r.pages || ""}</td><td className="amt">{(r.tokens_in || 0).toLocaleString()} / {(r.tokens_out || 0).toLocaleString()}</td><td className="amt">{usd(r.cost_micros)}</td></tr>)}
          {!usage.rows.length && <tr><td colSpan={7} className="muted small">Nothing yet.</td></tr>}
        </tbody></table>
      </>}
      {usage && <Prices prices={usage.prices} mine={s.ai_prices || {}} save={save} />}
    </Card>
  </>;
}

/** What each model costs: Google's published price (dated), or the organization's own. Never a silent $0. */
function Prices({ prices, mine, save }: { prices: any[]; mine: Record<string, any>; save: (p: any, m?: string) => any }) {
  const [edit, setEdit] = useState<{ model: string; in: string; out: string } | null>(null);
  const money = (n: number) => `$${n.toFixed(2)}`;
  const set = (model: string, v: { in: number; out: number } | null) =>
    save({ ai_prices: { ...mine, [model]: v } }, v ? "Price saved." : "Back to Google's price.");
  const ok = (x: string) => x.trim() !== "" && Number(x) >= 0;
  return (
    <table className="table" aria-label="Prices per million tokens"><thead><tr><th>Model</th><th className="right">Input / 1M tokens</th><th className="right">Output / 1M tokens</th><th>Where it comes from</th><th></th></tr></thead><tbody>
      {prices.map((p) => { const ed = edit && edit.model === p.model ? edit : null; return ed ? (
        <tr key={p.model}>
          <td className="mono">{p.model}</td>
          <td className="right"><input type="number" min={0} step="0.01" value={ed.in} onChange={(e) => { const v = e.target.value; setEdit((cur) => cur && { ...cur, in: v }); }} aria-label={`Input price for ${p.model}`} style={{ maxWidth: 110 }} /></td>
          <td className="right"><input type="number" min={0} step="0.01" value={ed.out} onChange={(e) => { const v = e.target.value; setEdit((cur) => cur && { ...cur, out: v }); }} aria-label={`Output price for ${p.model}`} style={{ maxWidth: 110 }} /></td>
          <td className="small muted">US dollars per million tokens</td>
          <td className="right nowrap">
            <button className="btn strong sm" disabled={!ok(ed.in) || !ok(ed.out)} onClick={async () => { await set(p.model, { in: Number(ed.in), out: Number(ed.out) }); setEdit(null); }}>Save</button>{" "}
            <button className="btn ghost sm" onClick={() => setEdit(null)}>Cancel</button>
          </td>
        </tr>
      ) : (
        <tr key={p.model}>
          <td className="mono nowrap">{p.model}</td>
          <td className="amt">{p.price ? money(p.price.in) : "—"}</td>
          <td className="amt">{p.price ? money(p.price.out) : "—"}</td>
          <td className="small">{!p.price ? <b>No price: its calls aren't costed</b>
            : p.price.source === "yours" ? "Your price"
            : <>Google's list (<a href={p.source_url} target="_blank" rel="noreferrer">checked {p.checked}</a>){p.next ? <>; {money(p.next.in)} / {money(p.next.out)} from {p.next.from}</> : null}</>}</td>
          <td className="right nowrap">
            {p.price?.source === "yours" && <button className="btn ghost sm" onClick={() => set(p.model, null)}>Use Google's</button>}{" "}
            <button className="btn sm" onClick={() => setEdit({ model: p.model, in: p.price ? String(p.price.in) : "", out: p.price ? String(p.price.out) : "" })}>{p.price ? "Change" : "Set price"}</button>
          </td>
        </tr>
      ); })}
    </tbody></table>
  );
}

/** Where people fixed what the reader found (spec item 94). */
function Corrections() {
  const { data } = useQuery({ queryKey: ["corrections"], queryFn: () => api<any>("/api/usage/corrections") });
  if (!data || !data.verified_lines_read_by_ai) return null;
  const label: Record<string, string> = { total_cents: "Total", tax_cents: "Tax", txn_date: "Date", vendor: "Vendor", currency: "Currency" };
  return (
    <Card title="Where reading goes wrong" desc={`Fields people corrected on ${data.verified_lines_read_by_ai} verified lines read by Gemini in the last ${data.days} days. Run \`rl corrections --promote bench/real\` to add the hardest ones to the benchmark.`}>
      <table className="table"><thead><tr><th>Field</th><th className="right">Corrected</th><th>Most common mistakes</th></tr></thead><tbody>
        {Object.entries(data.fields).filter(([, v]: any) => v.checked).map(([k, v]: any) => (
          <tr key={k}><td>{label[k] || k}</td><td className="amt">{v.corrected} / {v.checked} ({((v.rate || 0) * 100).toFixed(1)}%)</td>
            <td className="small">{Object.entries(v.patterns).sort((a: any, b: any) => b[1] - a[1]).map(([p, n]) => `${p} (${n})`).join(", ") || "—"}</td></tr>
        ))}
      </tbody></table>
      {Object.keys(data.vendors).length > 0 && <div className="small muted">Most-corrected vendors: {Object.entries(data.vendors).slice(0, 6).map(([v, n]) => `${v} (${n})`).join(", ")}</div>}
    </Card>
  );
}

// -- capture: folders, email, forwarding, phones
function Capture() {
  const { data: s } = useSettings();
  const save = useSave();
  const { data: st } = useAppState();
  const { data: sys } = useQuery({ queryKey: ["system"], queryFn: () => api<any>("/api/system") });
  const [folders, setFolders] = useState("");
  useEffect(() => { if (s) setFolders((s.watch_folders || []).join("\n")); }, [s]);
  if (!s) return null;
  const lan = sys?.lan;
  const run = async (path: string, body: any, msg: (r: any) => string) => { try { toast(msg(await api<any>(path, { json: body }))); refreshLedger(); } catch (e) { errorToast(e); } };
  return <>
    <Card title="Watched folders" desc="New files in these folders are imported on their own — point your scanner or a Downloads rule here." right={<button className="btn sm" onClick={() => run("/api/import/run", {}, (r) => `Imported ${r.folders?.new ?? 0} new file${r.folders?.new === 1 ? "" : "s"}${r.imap ? ` and ${r.imap.new ?? 0} from email` : ""}.`)}>Import now</button>}>
      <Toggle k="watch_enabled" label="Watch these folders" s={s} save={save} />
      <label className="field"><span>One folder per line</span><textarea value={folders} onChange={(e) => setFolders(e.target.value)} onBlur={() => save({ watch_folders: folders.split("\n") })} rows={3} className="mono" /></label>
      <div className="grid2">
        <Text k="watch_interval" label="Check every (seconds)" type="number" s={s} save={save} />
        <label className="field"><span>After importing a file</span><select value={s.watch_after} onChange={(e) => save({ watch_after: e.target.value })}><option value="move">Move it into a “Filed” folder by month</option><option value="leave">Leave it where it is</option></select></label>
      </div>
    </Card>
    {!st?.hosted && <Card title="Phones on your Wi-Fi" desc="Open Receipt Ledger on a phone on the same network to snap receipts. Turn it on, then restart the app. You sign in on the phone with your PIN (Team & Roles).">
      <Toggle k="lan_access" label="Allow phones on this network" s={s} save={save} />
      <Toggle k="lan_https" label="Use HTTPS (recommended — needed for the camera on most phones)" s={s} save={save} />
      {lan?.enabled && <div className="row" style={{ alignItems: "flex-start" }}>
        {lan.urls[0] && <img src={`/api/lan/qr.svg?url=${encodeURIComponent(lan.urls[0] + "/capture")}`} width={150} height={150} alt="QR code to open the phone page" style={{ background: "#fff", borderRadius: 10 }} />}
        <div className="small stack tight">
          {lan.urls.map((u: string) => <span key={u} className="mono">{u}/capture</span>)}
          {lan.https && <span>Your phone will warn about the certificate the first time. Check it matches: <span className="mono">{lan.fingerprint.slice(0, 47)}</span></span>}
          {lan.bound !== "0.0.0.0" && <span style={{ color: "var(--warn)" }}>Restart Receipt Ledger to start listening on the network.</span>}
        </div>
      </div>}
    </Card>}
  </>;
}


// -- inbound email: forwarding addresses (org + per project), the signing secret, and an IMAP mailbox
function Inbound() {
  const { data: s } = useSettings();
  const save = useSave();
  const [pw, setPw] = useState("");
  const { data: secret, refetch } = useQuery({ queryKey: ["inbound"], queryFn: () => api<any>("/api/inbound/secret") });
  const run = async (path: string, body: any, msg: (r: any) => string) => { try { toast(msg(await api<any>(path, { json: body }))); refreshLedger(); } catch (e) { errorToast(e); } };
  const rotate = async (body: any, what: string) => { if (await confirm({ title: `New ${what}?`, body: "The old one stops working straight away.", ok: "Make a new one" })) { try { await api("/api/settings/inbound/rotate", { json: body }); refetch(); toast("Done."); } catch (e) { errorToast(e); } } };
  if (!s) return null;
  const addr = (t: string) => secret?.domain ? `${t}@${secret.domain}` : `${location.origin}/api/inbound/${t}`;
  return <>
    <Card title="Forwarding addresses" desc={secret?.domain ? "Forward receipts to these addresses. Mail to the workspace address lands in the Inbox; each open project has its own address so its receipts file straight in." : "Point your mail provider's inbound webhook at these URLs (set RL_INBOUND_DOMAIN to show them as email addresses). The workspace URL files into the Inbox; each open project has its own."}>
      {secret && <div className="stack tight small">
        <div className="row"><b style={{ width: 120 }}>Workspace</b><span className="mono grow" style={{ wordBreak: "break-all" }}>{addr(secret.token)}</span><CopyButton text={addr(secret.token)} /><button className="btn ghost sm" onClick={() => rotate({ what: "org" }, "workspace address")}>Rotate</button></div>
        {(secret.projects || []).map((p: any) => <div key={p.id} className="row"><span style={{ width: 120, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }} title={p.title}>{p.title}</span><span className="mono grow" style={{ wordBreak: "break-all" }}>{addr(p.email_token)}</span><CopyButton text={addr(p.email_token)} /><button className="btn ghost sm" onClick={() => rotate({ project_id: p.id }, `address for ${p.title}`)}>Rotate</button></div>)}
        <div className="row" style={{ marginTop: 6 }}><b style={{ width: 120 }}>Signing secret</b><span className="mono grow">{secret.secret.slice(0, 6)}…</span><CopyButton text={secret.secret} label="Copy the secret" /><button className="btn ghost sm" onClick={() => rotate({ what: "secret" }, "signing secret")}>Rotate</button></div>
        <div className="faint">The provider signs <span className="mono">"&lt;unix time&gt;.&lt;raw JSON body&gt;"</span> with HMAC-SHA256 and sends <span className="mono">X-RL-Timestamp</span> and <span className="mono">X-RL-Signature: sha256=&lt;hex&gt;</span>. Requests older than five minutes, unsigned or mis-signed are refused; the same message twice is filed once.</div>
      </div>}
    </Card>
    <Card title="Email inbox (IMAP)" desc="Receipts and invoices in your mailbox are imported every 15 minutes — attachments and HTML receipts both. For Gmail, make an app password." right={<><button className="btn sm" onClick={() => run("/api/import/imap/test", {}, (r) => r.folder_ok ? "Connected, and the mailbox was found." : "Connected, but that mailbox wasn't found — check its name.")}>Test</button><button className="btn sm" onClick={() => run("/api/import/imap/sync", {}, (r) => `Imported ${r.new ?? 0}; ${r.already_imported ?? 0} were already here.${r.errors?.length ? ` ${r.errors.length} couldn't be read.` : ""}`)}>Check now</button></>}>
      <Toggle k="imap_enabled" label="Import from email" s={s} save={save} />
      <div className="grid2">
        <Text k="imap_host" label="Server" s={s} save={save} />
        <Text k="imap_port" label="Port" type="number" s={s} save={save} />
        <Text k="imap_user" label="Email address" s={s} save={save} />
        <label className="field"><span>App password {s.imap_password?.set ? `(set ${s.imap_password.hint})` : ""}</span><input type="password" value={pw} onChange={(e) => setPw(e.target.value)} onBlur={() => { if (pw) { save({ imap_password: pw }, "Password saved."); setPw(""); } }} autoComplete="off" /></label>
        <Text k="imap_folder" label="Mailbox" s={s} save={save} />
        <Text k="imap_days" label="Look back (days)" type="number" s={s} save={save} />
      </div>
      <Text k="imap_terms" label="Search for" s={s} save={save} />
    </Card>
  </>;
}

// -- people
const rank = (r?: string) => (r === "owner" ? 3 : r === "admin" ? 2 : 1);

function MetaSso() {
  const { data: s } = useSettings();
  const save = useSave();
  const [secret, setSecret] = useState("");
  if (!s) return null;
  const sec = s.meta_app_secret || {};
  return (
    <Card title="Sign in with Facebook (Meta)" desc="Hosted only. Create a Meta App at developers.facebook.com, set its Valid OAuth redirect URI to /api/auth/sso/callback, then paste the App ID and Secret. The secret is stored in the keychain, never in the database.">
      <Toggle k="sso_enabled" label="Allow Facebook sign-in" s={s} save={save} />
      <div className="grid2">
        <Text k="meta_app_id" label="Meta App ID" s={s} save={save} />
        <Text k="sso_domain" label="Allowed email domain (empty = any)" s={s} save={save} placeholder="example.com" />
      </div>
      <div className="row small">{sec.set ? <>App secret is set ({sec.hint}){sec.from_env ? " from environment" : ""}.</> : "No app secret yet."}</div>
      <div className="row">
        <input className="grow" type="password" value={secret} onChange={(e) => setSecret(e.target.value)} placeholder={sec.set ? "Paste a new secret to replace it" : "Paste the Meta App Secret"} autoComplete="off" aria-label="Meta App Secret" />
        <button className="btn strong sm" disabled={!secret} onClick={async () => { await save({ meta_app_secret: secret }, "Secret saved."); setSecret(""); }}>Save secret</button>
      </div>
    </Card>
  );
}

function People() {
  const { data: st } = useAppState();
  const { data: users, refetch } = useQuery({ queryKey: ["users"], queryFn: () => api<any[]>("/api/users") });
  const [n, setN] = useState({ name: "", email: "", role: "submitter", pin: "" });
  const [token, setToken] = useState<string | null>(null);
  const edit = async (id: number, body: any, msg = "Saved.") => { try { await api(`/api/users/${id}`, { method: "PATCH", json: body }); refetch(); toast(msg); } catch (e) { errorToast(e); } };
  return <>
    <Card title="Team & roles" desc={st?.mode === "business" ? "Submitters send projects; reviewers approve or return them; admins change settings." : "In personal mode you're the only one who signs in; add people if you switch to business mode."}>
      <table className="table"><thead><tr><th>Name</th><th>Email</th><th>Role</th><th>PIN</th><th>Active</th></tr></thead><tbody>
        {(users || []).map((u) => <tr key={u.id}>
          <td>{u.name}{u.id === st?.user?.id && <span className="muted small"> (you)</span>}</td>
          <td className="small">{u.email || "—"}</td>
          <td><select aria-label={`Role for ${u.name}`} value={u.role} disabled={u.id === st?.user?.id || (rank(st?.user?.role) <= rank(u.role) && !(st?.user?.role === "owner" && u.role === "owner"))} onChange={(e) => edit(u.id, { role: e.target.value })}>{["owner", "admin", "submitter", "reviewer"].map((r) => <option key={r}>{r}</option>)}</select></td>
          <td>{(u.id === st?.user?.id || rank(st?.user?.role) > rank(u.role)) ? <button className="btn ghost sm" aria-label={`${u.has_pin ? "Change" : "Set"} PIN for ${u.name}`} onClick={async () => {
            let current: string | null = "";
            if (u.id === st?.user?.id && (u.has_pin || u.has_password)) { current = await prompt({ title: "Your current PIN or password", input: { label: "Current PIN or password", required: true, type: "password" }, ok: "Next" }); if (!current) return; }
            const p = await prompt({ title: `New PIN for ${u.name}`, input: { label: "At least 4 digits", required: true, type: "password" }, ok: "Set PIN" });
            if (p) edit(u.id, { pin: p.trim(), current }, "PIN set."); }}>{u.has_pin ? "Change" : "Set"}</button> : <span className="muted small">{u.has_pin ? "Set" : "—"}</span>}</td>
          <td><Switch checked={u.active} onChange={(v) => edit(u.id, { active: v })} label={`${u.name} active`} /></td>
        </tr>)}
      </tbody></table>
      <form className="row" onSubmit={async (e) => { e.preventDefault(); try { await api("/api/users", { json: n }); setN({ name: "", email: "", role: "submitter", pin: "" }); refetch(); toast("Added."); } catch (x) { errorToast(x); } }}>
        <input style={{ width: 170 }} placeholder="Name" value={n.name} onChange={(e) => setN({ ...n, name: e.target.value })} aria-label="Name" />
        <input style={{ width: 200 }} placeholder="Email" value={n.email} onChange={(e) => setN({ ...n, email: e.target.value })} aria-label="Email" />
        <select style={{ width: 130 }} value={n.role} onChange={(e) => setN({ ...n, role: e.target.value })} aria-label="Role">{["submitter", "reviewer", "admin", "owner"].map((r) => <option key={r}>{r}</option>)}</select>
        <input style={{ width: 110 }} type="password" inputMode="numeric" placeholder="PIN" value={n.pin} onChange={(e) => setN({ ...n, pin: e.target.value })} aria-label="PIN" autoComplete="new-password" />
        <button className="btn sm" disabled={!n.name.trim()}><Plus /> Add</button>
      </form>
    </Card>
    <MetaSso />
    <Card title="API token" desc="For scripts and other AI tools (the MCP server uses it). Treat it like a password; making a new one doesn't revoke the old ones — revoke all to start over.">
      <div className="row">
        <button className="btn sm" onClick={async () => { try { setToken((await api<any>("/api/settings/api-token", { json: {} })).token); } catch (e) { errorToast(e); } }}>Make a token</button>
        <button className="btn ghost sm danger" onClick={async () => { if (await confirm({ title: "Revoke every API token?", ok: "Revoke", danger: true })) { await api("/api/settings/api-token", { method: "DELETE" }); setToken(null); toast("Revoked."); } }}>Revoke all</button>
      </div>
      {token && <div className="callout warn"><span className="mono grow" style={{ wordBreak: "break-all" }}>{token}</span><CopyButton text={token} /><span className="small">Shown once.</span></div>}
    </Card>
  </>;
}

// -- packets & exports
function Packets() {
  const { data: s } = useSettings();
  const save = useSave();
  if (!s) return null;
  const logo = () => { const i = document.createElement("input"); i.type = "file"; i.accept = "image/png,image/jpeg"; i.onchange = async () => { if (!i.files?.[0]) return; const fd = new FormData(); fd.append("file", i.files[0]); try { await api("/api/settings/logo", { form: fd }); queryClient.invalidateQueries({ queryKey: ["settings"] }); toast("Logo saved."); } catch (e) { errorToast(e); } }; i.click(); };
  return <>
    <Card title="Packet branding & numbering" desc="The PDF packet: a summary page, then every receipt stamped with its REC number, page count and fingerprint.">
      <div className="row">
        {s.packet_logo_sha ? <img src={`/api/files/${s.packet_logo_sha}/pages/0?dpi=72`} alt="Logo" style={{ height: 44, background: "#00463c", padding: 6, borderRadius: 8 }} /> : <span className="small muted">No logo</span>}
        <button className="btn sm" onClick={logo}>{s.packet_logo_sha ? "Change logo" : "Add a logo"}</button>
        {s.packet_logo_sha && <button className="btn ghost sm" onClick={async () => { await api("/api/settings/logo", { method: "DELETE" }); queryClient.invalidateQueries({ queryKey: ["settings"] }); }}>Remove</button>}
      </div>
      <div className="grid2">
        <Text k="rec_prefix" label="Receipt number prefix" s={s} save={save} hint={`Lines are numbered ${s.rec_prefix || "REC-"}001, ${s.rec_prefix || "REC-"}002 … in each project`} />
        <Text k="packet_footer" label="Footer on every page" s={s} save={save} placeholder="Confidential — for reimbursement only" />
      </div>
      <Toggle k="packet_show_tips" label="Tips: show the field and the packet column" s={s} save={save} />
      <Toggle k="packet_show_fees" label="Fees: show the field and the packet column" s={s} save={save} />
      <Toggle k="require_memo" label="Every line needs a business purpose (memo)" hint="Missing-receipt lines always need a written reason" s={s} save={save} />
    </Card>
    <Card title="Exports">
      <div className="grid2">
        <label className="field"><span>Default CSV layout</span><select value={s.export_preset} onChange={(e) => save({ export_preset: e.target.value })}><option value="generic">Generic</option><option value="quickbooks3">QuickBooks (3 columns)</option><option value="quickbooks4">QuickBooks (4 columns)</option><option value="xero">Xero</option></select></label>
      </div>
      <Toggle k="export_redact" label="Black out redacted areas in the packet" hint="The ZIP lists the original's fingerprint either way" s={s} save={save} />
      <Toggle k="export_include_originals" label="Put unredacted originals in the ZIP too" s={s} save={save} />
    </Card>
  </>;
}

// -- jobs & queue
function Jobs() {
  const [status, setStatus] = useState("");
  const { data, refetch } = useQuery({ queryKey: ["jobs", status], queryFn: () => api<any>(`/api/jobs${status ? `?status=${status}` : ""}`), refetchInterval: 4000 });
  const act = async (path: string, body: any = {}) => { try { await api(path, { json: body }); refetch(); refreshLedger(); } catch (e) { errorToast(e); } };
  const lanes = data?.summary?.lanes || {};
  const paused: string[] = data?.summary?.paused || [];
  return (
    <Card title="Jobs & queue" desc="Reading, page images, search indexing and packet builds run in the background, in two lanes so a big import never holds up a single receipt. Failed jobs retry with backoff; after the last try they wait here."
      right={<><button className="btn sm" onClick={() => act("/api/jobs/replay-dead")}>Retry everything that failed</button><button className="btn sm" onClick={() => act("/api/queue/drain")}>Run what's waiting now</button></>}>
      <div className="grid2">
        {["fast", "bulk"].map((l) => (
          <div key={l} className="kpi">
            <span className="label"><Gauge size={14} /> {l === "fast" ? "Fast lane" : "Bulk lane"} {paused.includes(l) && <Status s="queued" label="Paused" />}</span>
            <span className="small">{Object.entries(lanes[l] || {}).map(([k, v]) => `${v} ${k}`).join(" · ") || "Idle"}</span>
            <div><button className="btn sm" onClick={() => act(`/api/queue/${paused.includes(l) ? "resume" : "pause"}`, { lanes: [l] })}>{paused.includes(l) ? "Resume" : "Pause"}</button></div>
          </div>
        ))}
      </div>
      <div className="row">{["", "queued,running", "dead", "done"].map((s2) => <button key={s2} className="chip" aria-pressed={status === s2} onClick={() => setStatus(s2)}>{s2 === "" ? "All" : s2 === "dead" ? "Failed" : s2 === "done" ? "Done" : "Waiting"}</button>)}</div>
      <table className="table"><thead><tr><th>#</th><th>Job</th><th>Status</th><th>Tries</th><th>Line</th><th>Error</th><th /></tr></thead><tbody>
        {(data?.jobs || []).slice(0, 100).map((j: any) => <tr key={j.id}>
          <td className="num">{j.id}</td><td>{j.kind} <span className="tiny muted">{j.lane}</span></td><td><Status s={j.status} /></td><td className="num">{j.attempts}/{j.max_attempts}</td>
          <td className="num">{j.entry_id || ""}</td><td className="small" style={{ maxWidth: 320, color: "var(--bad)" }}>{j.last_error}</td>
          <td className="nowrap">{["dead", "failed", "cancelled"].includes(j.status) && <button className="btn ghost sm" onClick={() => act(`/api/jobs/${j.id}/retry`)}>Retry</button>}{j.status === "queued" && <button className="btn ghost sm" onClick={() => act(`/api/jobs/${j.id}/cancel`)}>Cancel</button>}</td>
        </tr>)}
      </tbody></table>
    </Card>
  );
}

/** Runtime switches (spec item 100). This organization's own; the rest are set by whoever runs the service. */
function Switches() {
  const qc = useQueryClient();
  const { data } = useQuery({ queryKey: ["flags"], queryFn: () => api<any[]>("/api/flags") });
  const set = async (name: string, value: boolean | null) => {
    try { qc.setQueryData(["flags"], await api<any[]>("/api/flags", { method: "PATCH", json: { [name]: value } })); } catch (e) { errorToast(e); }
  };
  if (!data) return null;
  const from: Record<string, string> = { organization: "your choice", everyone: "set by the operator", environment: "set by the operator", default: "default" };
  return (
    <Card title="Switches" desc="Turn off a part of the pipeline without losing anything: work waits and picks up again when it's back on.">
      <table className="table"><tbody>
        {data.map((f) => (
          <tr key={f.name}>
            <td>{f.label}<div className="tiny muted mono">{f.name}</div></td>
            <td className="small muted">{from[f.source] || f.source}</td>
            <td className="right nowrap">
              {f.tenant ? <>
                {f.source === "organization" && <button className="btn ghost sm" onClick={() => set(f.name, null)}>Use default</button>}
                <Switch checked={f.value} onChange={(v) => set(f.name, v)} label={f.label} />
              </> : <Status s={f.value ? "verified" : "queued"} label={f.value ? "On" : "Off"} />}
            </td>
          </tr>
        ))}
      </tbody></table>
    </Card>
  );
}

// -- data & backups
function Data() {
  const { data: s } = useSettings();
  const save = useSave();
  const { data: st } = useAppState();
  const { data: sys } = useQuery({ queryKey: ["system"], queryFn: () => api<any>("/api/system") });
  const { data: bk, refetch } = useQuery({ queryKey: ["backups"], queryFn: () => api<any>("/api/backups") });
  const { data: ret, refetch: refetchRet } = useQuery({ queryKey: ["retention"], queryFn: () => api<any>("/api/retention") });
  const [chain, setChain] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  const [, go] = useLocation();
  if (!s) return null;
  const mb = (b: number) => `${(b / 1048576).toFixed(b > 1048576 * 10 ? 0 : 1)} MB`;
  return <>
    <Card title="This ledger">
      {sys && <div className="grid2 small">
        <div>Version <b>{sys.version}</b> · {sys.dialect === "postgres" ? "PostgreSQL" : "SQLite"} schema {sys.schema} · files in {sys.storage === "s3" ? "S3" : "a local vault"}</div>
        <div>Database {mb(sys.db_bytes)} · files {mb(sys.vault_bytes)} · {sys.counts.ledger_entries} line{sys.counts.ledger_entries === 1 ? "" : "s"}, {sys.counts.source_files} file{sys.counts.source_files === 1 ? "" : "s"}, {sys.counts.audit_events} audit events</div>
        <div>PDF parsing in a sandbox: {sys.sandbox?.enabled ? `on${sys.sandbox.network_namespace ? ", no network" : ""}` : "off"} · virus scanning: {sys.scanner ? "ClamAV" : "not installed"}</div>
        <div className="mono" style={{ wordBreak: "break-all" }}>{sys.paths.data}</div>
      </div>}
      <div className="row">
        <button className="btn sm" onClick={async () => setChain(await api("/api/audit/verify", { json: {} }))}>Check the audit log</button>
        {chain && <span className="small">{chain.ok ? <Status s="ok" label={`Intact — ${chain.entries} events chained`} /> : <Status s="error" label={`Broken at event ${chain.broken_at}`} />}</span>}
      </div>
    </Card>
    <Card title="Backups" desc="A backup is the database plus, if you choose, every file. Each one is restored into a scratch copy and checked before it counts.">
      <div className="small">{bk?.last ? <>Last: {new Date(bk.last.at).toLocaleString()} — {bk.last.ok ? "checked and restorable" : "the check failed"}</> : "No backups yet."}</div>
      <div className="row">
        <button className="btn strong sm" disabled={busy} onClick={async () => { setBusy(true); try { const r = await api<any>("/api/backups", { json: {} }); toast(r.ok ? "Backed up and checked." : "Backup made, but the check failed."); refetch(); } catch (e) { errorToast(e); } finally { setBusy(false); } }}>Back up and check now</button>
        <a className="btn sm" href="/api/backup">Download the database</a>
        <a className="btn sm" href="/api/backup?full=true">Download everything (ZIP)</a>
      </div>
      <Toggle k="backup_auto" label="Back up every day" s={s} save={save} />
      <Text k="backup_keep" label="Keep this many daily backups" type="number" s={s} save={save} width={260} />
      {bk?.backups?.length > 0 && <details><summary className="small">{bk.backups.length} backup files</summary><table className="table"><tbody>{bk.backups.map((b: any) => <tr key={b.name}><td className="mono">{b.name}</td><td className="small">{new Date(b.at).toLocaleString()}</td><td className="amt">{mb(b.bytes)}</td></tr>)}</tbody></table></details>}
    </Card>
    <Card title="Keeping data" desc="Deleted lines and their files are removed for good after this many days, unless a submitted version refers to them.">
      <div className="grid3">
        <Text k="retention_deleted_days" label="Deleted lines (days)" type="number" s={s} save={save} />
        <Text k="retention_jobs_days" label="Finished jobs (days)" type="number" s={s} save={save} />
        <Text k="retention_raw_days" label="Raw AI responses (days)" type="number" s={s} save={save} />
      </div>
      {ret && <div className="row small">Due now: {ret.entries} lines, {ret.files} files, {ret.raw_extractions} raw responses.
        <button className="btn sm" disabled={!ret.entries && !ret.files && !ret.raw_extractions} onClick={async () => { if (await confirm({ title: "Remove them now?", body: "This can't be undone; backups still have them.", ok: "Remove", danger: true })) { await api("/api/retention/apply", { json: {} }); refetchRet(); toast("Done."); } }}>Remove now</button></div>}
    </Card>
    {st?.demo && <Card title="Sample data">
      <div className="row">
        <button className="btn sm" onClick={async () => { try { const r = await api<any>("/api/sample/load", { json: {} }); refreshLedger(); go(`/p/${r.project_id}`); } catch (e) { errorToast(e); } }}>Load the sample trip</button>
        <button className="btn ghost sm" onClick={async () => { try { await api("/api/sample/clear", { json: {} }); refreshLedger(); toast("Sample removed."); } catch (e) { errorToast(e); } }}>Remove it</button>
      </div>
    </Card>}
    {!st?.hosted && <Card title="Start over" desc="The database moves to the backups folder and a fresh one is made. Your files stay in the vault.">
      <div><button className="btn danger sm" onClick={async () => {
        const t = await prompt({ title: "Start over?", body: "Type DELETE EVERYTHING to confirm.", input: { label: "Confirmation", required: true }, ok: "Start over", danger: true });
        if (t) { try { await api("/api/reset", { json: { confirm: t.trim() } }); location.href = "/"; } catch (e) { errorToast(e); } }
      }}><Trash2 /> Start over…</button></div>
    </Card>}
  </>;
}

export const settingsPath = (s: string) => `/settings/${s}`;
export { fmt };
