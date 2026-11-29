import { FolderKanban, Plus, RotateCcw } from "lucide-react";
import { useRef, useState } from "react";
import { Link, useLocation } from "wouter";
import { api, type Project } from "../lib/api";
import { fmt } from "../lib/money";
import { queryClient, refreshLedger, useAny, useAppState, useProjects } from "../lib/queries";
import { errorToast, toast } from "../lib/store";
import { useUrlState } from "../lib/url";
import { Modal, Money, Skel, Status } from "../ui/kit";
import { Shell } from "./Shell";

const GROUPS: [string, string, (p: Project) => boolean][] = [
  ["open", "Open", (p) => ["draft", "returned"].includes(p.status)],
  ["review", "In review", (p) => p.status === "ready_for_review"],
  ["approved", "Approved & paid", (p) => ["approved_locked", "paid"].includes(p.status)],
  ["archived", "Archived", (p) => p.status === "archived"],
];

export function Projects() {
  const { data: projects, isLoading } = useProjects();
  const { params, set } = useUrlState();
  const show = params.get("show") || "all";
  const list = (projects || []).filter((p) => show === "all" ? p.status !== "archived" : GROUPS.find((g) => g[0] === show)?.[2](p));
  return (
    <Shell title="Projects" actions={<button className="btn strong" onClick={() => set({ new: 1 })}><Plus /> New project</button>}>
      <div className="row">
        <button className="chip" aria-pressed={show === "all"} onClick={() => set({ show: null })}>Current</button>
        {GROUPS.map(([k, label, f]) => <button key={k} className="chip" aria-pressed={show === k} onClick={() => set({ show: k })}>{label}<span className="n">{(projects || []).filter(f).length}</span></button>)}
      </div>
      <section className="projects">
        {isLoading && <><Skel h={64} /><Skel h={64} /><Skel h={64} /></>}
        {list.map((p) => (
          <div key={p.id} className="proj" style={{ gridTemplateColumns: "minmax(0,1fr) auto auto auto" }}>
            <Link href={`/p/${p.id}`} style={{ textDecoration: "none" }}>
              <h3>{p.title}</h3>
              <div className="meta">{[p.client_name, `${p.count} lines`, p.period ? `${p.period[0]} – ${p.period[1]}` : "", p.version ? `v${p.version}` : "", p.reviewer ? `reviewer ${p.reviewer}` : ""].filter(Boolean).join(" · ")}</div>
            </Link>
            <span className="c-status"><Status s={p.status} label={p.status_label} /></span>
            <span className="right"><Money c={p.total_cents} cur={p.base_currency} className="amt" />{p.paid_cents > 0 && <div className="small muted">paid {fmt(p.paid_cents, p.base_currency)}</div>}</span>
            {p.status === "archived" ? <button className="btn sm" onClick={async () => { try { await api(`/api/projects/${p.id}/unarchive`, { json: {} }); refreshLedger(); } catch (e) { errorToast(e); } }}><RotateCcw /> Unarchive</button> : <span />}
          </div>
        ))}
        {projects && !list.length && <div className="panel empty"><FolderKanban className="big" /><h3>No projects here</h3><p>A project is one packet: a trip, a client job, a month of expenses.</p><button className="btn strong" onClick={() => set({ new: 1 })}><Plus /> New project</button></div>}
      </section>
      {params.get("new") && <NewProject onClose={() => set({ new: null })} />}
    </Shell>
  );
}

export function NewProject({ onClose }: { onClose: () => void }) {
  const { data: st } = useAppState();
  const [, go] = useLocation();
  const [f, setF] = useState({ title: "", client_name: "", purpose: "", base_currency: st?.home_currency || "USD", reviewer_id: "", make_active: true });
  const [busy, setBusy] = useState(false);
  const idem = useRef(`project:${Math.random().toString(36).slice(2)}`);
  const users = (st?.users?.length ? st.users : []) as any[];
  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!f.title.trim()) { toast("Give the project a name.", { tone: "bad" }); return; }
    setBusy(true);
    try {
      const p = await api<Project>("/api/projects", { json: { ...f, reviewer_id: f.reviewer_id ? Number(f.reviewer_id) : null, base_currency: f.base_currency.toUpperCase() }, idem: idem.current });
      refreshLedger(); queryClient.invalidateQueries({ queryKey: ["state"] });
      toast(f.make_active ? `“${p.title}” is open — new receipts go there.` : `Created “${p.title}”.`);
      onClose(); go(`/p/${p.id}`);
    } catch (err) { errorToast(err); } finally { setBusy(false); }
  };
  return (
    <Modal open onOpenChange={(o) => !o && onClose()} title="New project" desc="One project becomes one packet, with its own REC numbers starting at 001.">
      <form className="stack" onSubmit={save}>
        <label className="field"><span>Name</span><input autoFocus value={f.title} onChange={(e) => setF({ ...f, title: e.target.value })} placeholder="Client onsite, Portland" /></label>
        <div className="grid2">
          <label className="field"><span>Client or cost center</span><input value={f.client_name} onChange={(e) => setF({ ...f, client_name: e.target.value })} placeholder="Northwind Studio" /></label>
          <label className="field"><span>Currency of the packet</span><input value={f.base_currency} maxLength={3} style={{ textTransform: "uppercase" }} onChange={(e) => setF({ ...f, base_currency: e.target.value })} /></label>
        </div>
        <label className="field"><span>Purpose</span><input value={f.purpose} onChange={(e) => setF({ ...f, purpose: e.target.value })} placeholder="Kickoff workshop and site survey" /></label>
        {st?.mode === "business" && <ReviewerPick value={f.reviewer_id} onChange={(v) => setF({ ...f, reviewer_id: v })} fallback={users} />}
        <label className="row small"><input type="checkbox" checked={f.make_active} onChange={(e) => setF({ ...f, make_active: e.target.checked })} /> Send new receipts here</label>
        <div className="row end"><button type="button" className="btn ghost" onClick={onClose}>Cancel</button><button className="btn strong" disabled={busy}>Create project</button></div>
      </form>
    </Modal>
  );
}

function ReviewerPick({ value, onChange, fallback }: { value: string; onChange: (v: string) => void; fallback: any[] }) {
  const { data: people } = useAny<any[]>(["users"], "/api/users");
  const reviewers = (people || fallback).filter((u) => ["reviewer", "admin", "owner"].includes(u.role) && u.active !== false);
  return (
    <label className="field"><span>Reviewer</span>
      <select value={value} onChange={(e) => onChange(e.target.value)}><option value="">Anyone who reviews</option>{reviewers.map((u) => <option key={u.id} value={u.id}>{u.name} ({u.role})</option>)}</select>
    </label>
  );
}
