import { motion } from "motion/react";
import { AlertTriangle, Bot, CircleDashed, Copy, FolderOpen, Inbox, Receipt, Sparkles, Upload } from "lucide-react";
import { Link, useLocation } from "wouter";
import { api } from "../lib/api";
import { fmt } from "../lib/money";
import { queryClient, refreshLedger, useAppState, useOverview, useProjects } from "../lib/queries";
import { errorToast, toast } from "../lib/store";
import { uploadFiles } from "../lib/upload";
import { GlassFolder, Money, Skel, Status } from "../ui/kit";
import { askSkip, pickFiles, Shell } from "./Shell";

function period(p: [string, string] | null) {
  if (!p) return "";
  const f = (s: string) => new Date(s + "T12:00").toLocaleDateString(undefined, { month: "short", day: "numeric", ...(s.slice(0, 4) !== String(new Date().getFullYear()) ? { year: "numeric" } : {}) });
  return p[0] === p[1] ? f(p[0]) : `${f(p[0])} – ${f(p[1])}`;
}

export function Dashboard() {
  const { data: st } = useAppState();
  const { data: ov, isLoading } = useOverview("all");
  const { data: projects } = useProjects();
  const [, go] = useLocation();
  const cur = ov?.currency || st?.home_currency || "USD";
  const open = (projects || []).filter((p) => p.status !== "archived");
  const loadSample = async () => {
    try { await api("/api/sample/load", { json: {} }); refreshLedger(); queryClient.invalidateQueries({ queryKey: ["state"] }); toast("Sample trip loaded. Clear it any time in Settings → Data."); }
    catch (e) { errorToast(e); }
  };
  return (
    <Shell title="Dashboard" actions={<button className="btn pri" onClick={() => pickFiles("auto")}><Upload /> Add receipts</button>}>
      <section className="band" aria-label="Folders">
        <div className="band-head">
          <h2>{st?.org_name || "Your receipts"}</h2>
          <span className="small" style={{ opacity: .8 }}>{ov ? `${ov.claimable} line${ov.claimable === 1 ? "" : "s"}${ov.period ? ` · ${period(ov.period)}` : ""}` : ""}</span>
          <span className="total">{isLoading ? "…" : fmt(ov?.total_cents ?? 0, cur)}</span>
        </div>
        <div className="folders">
          {isLoading && Array.from({ length: 6 }, (_, i) => <Skel key={i} h={150} />)}
          {ov?.folders.map((f, i) => (
            <motion.div key={f.key} initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ type: "spring", stiffness: 260, damping: 24, delay: i * 0.03 }}>
              <GlassFolder name={f.name} color={f.color} count={f.count} total={f.total_cents} currency={cur}
                onClick={() => go(`/lines?folder=${f.key}`)}
                onDropFiles={(files) => uploadFiles(files, "auto", askSkip, { category: f.key })} />
            </motion.div>
          ))}
        </div>
      </section>

      {ov && ov.count === 0 ? (
        <section className="panel empty">
          <Receipt className="big" aria-hidden />
          <h3>Drop receipts anywhere to start</h3>
          <p style={{ maxWidth: 520, margin: 0 }}>Photos, PDFs, emailed invoices or a ZIP of them all. Each one gets a REC number, is checked for duplicates and{st?.ai.configured ? " read by Gemini," : ""} filed into a folder. Then you verify each line and send the project for review.</p>
          <div className="row" style={{ justifyContent: "center" }}>
            <button className="btn strong" onClick={() => pickFiles("auto")}><Upload /> Choose files</button>
            {st?.demo && <button className="btn" onClick={loadSample}><Sparkles /> Load sample receipts</button>}
          </div>
        </section>
      ) : (
        <section className="kpis" aria-label="At a glance">
          <Link href="/review" className="kpi attn" style={{ textDecoration: "none" }}><span className="label"><AlertTriangle size={14} /> Needs review</span><span className="value">{ov ? ov.review + ov.policy : "…"}</span></Link>
          <Link href="/lines?tab=unverified" className="kpi" style={{ textDecoration: "none" }}><span className="label"><CircleDashed size={14} /> Not verified</span><span className="value">{ov?.unverified ?? "…"}</span></Link>
          <Link href="/lines?tab=dup" className="kpi" style={{ textDecoration: "none" }}><span className="label"><Copy size={14} /> Duplicates left out</span><span className="value">{ov?.dups ?? "…"}</span></Link>
          <Link href="/inbox" className="kpi" style={{ textDecoration: "none" }}><span className="label"><Inbox size={14} /> In the inbox</span><span className="value">{ov?.inbox ?? "…"}</span></Link>
          <div className="kpi"><span className="label"><Bot size={14} /> Being read</span><span className="value">{ov?.ai_pending ?? "…"}</span></div>
        </section>
      )}

      <section className="panel">
        <div className="panel-head"><h2>Projects</h2><Link className="btn sm" href="/projects?new=1">New project</Link><Link className="btn ghost sm" href="/projects">All projects</Link></div>
        <div className="projects">
          {!projects && <><Skel h={58} /><Skel h={58} /></>}
          {open.slice(0, 6).map((p) => (
            <Link key={p.id} href={`/p/${p.id}`} className="proj">
              <div><h3>{p.title}</h3><div className="meta">{[p.client_name, `${p.count} lines`, period(p.period), p.review ? `${p.review} need review` : "", p.unverified ? `${p.unverified} not verified` : ""].filter(Boolean).join(" · ")}</div></div>
              <span className="c-status"><Status s={p.status} label={p.status_label} /></span>
              <Money c={p.total_cents} cur={p.base_currency} className="amt" />
            </Link>
          ))}
          {projects && !open.length && <div className="muted small">No projects yet. A project is one packet: a trip, a job, a month of expenses.</div>}
        </div>
      </section>
      {ov && ov.count > 0 && <p className="muted small" style={{ margin: 0 }}><FolderOpen size={14} style={{ verticalAlign: -2 }} /> Drop files on a folder to file them in that category; drop anywhere else and they go to the active project.</p>}
    </Shell>
  );
}
