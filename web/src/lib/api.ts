// Fetch wrapper for the Receipt Ledger API. Writes carry the CSRF header, edits carry If-Match with the row
// version they were made against, creating calls carry an Idempotency-Key so a retry never makes a copy.
export class ApiError extends Error {
  status: number; detail: any;
  constructor(message: string, status: number, detail?: any) { super(message); this.status = status; this.detail = detail; }
}

export type Opts = { method?: string; json?: unknown; form?: FormData; ifMatch?: number; idem?: string; signal?: AbortSignal };

export async function api<T = any>(path: string, o: Opts = {}): Promise<T> {
  const method = o.method || (o.json !== undefined || o.form ? "POST" : "GET");
  const headers: Record<string, string> = {};
  if (method !== "GET") headers["x-rl"] = "1";
  if (o.json !== undefined) headers["Content-Type"] = "application/json";
  if (o.ifMatch !== undefined && o.ifMatch !== null) headers["If-Match"] = `"v${o.ifMatch}"`;
  if (o.idem) headers["Idempotency-Key"] = o.idem;
  const res = await fetch(path, { method, headers, body: o.form ?? (o.json !== undefined ? JSON.stringify(o.json) : undefined), signal: o.signal, credentials: "same-origin" });
  const type = res.headers.get("content-type") || "";
  const body = type.includes("json") ? await res.json() : await res.text();
  if (!res.ok) {
    const msg = typeof body === "object" ? body.error || body.detail || `Error ${res.status}` : `Error ${res.status}`;
    throw new ApiError(typeof msg === "string" ? msg : JSON.stringify(msg), res.status, typeof body === "object" ? body.detail : undefined);
  }
  return body as T;
}

export const qs = (o: Record<string, any>) => {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(o)) if (v !== undefined && v !== null && v !== "" && v !== false) p.set(k, String(v));
  const s = p.toString();
  return s ? `?${s}` : "";
};

export type Field = { value: string | null; confidence: number | null; page: number | null; box: [number, number, number, number] | null; source: string };
export type Allocation = { id?: number; allocation_type: "business" | "personal" | "excluded"; category_key: string; work_tag?: string | null; amount_cents: number; note?: string | null };
export type Dup = { flag_id: number; other_id: number; match_type: string; score: number; status: string; other_rec: string | null; other_vendor: string | null };
export type Entry = {
  id: number; project_id: number | null; rec_no: number | null; rec: string | null; kind: "receipt" | "mileage" | "per_diem" | "missing";
  file_sha: string | null; display_sha: string | null; vendor: string | null; txn_date: string | null; currency: string;
  subtotal_cents: number | null; tax_cents: number | null; tip_cents: number | null; fee_cents: number | null; total_cents: number;
  fx_rate: string | null; fx_date: string | null; fx_source: string | null; amount_cents: number; claim_cents: number;
  payment_method: string | null; card_last4: string | null; invoice_no: string | null; category_key: string | null; work_tag: string | null;
  purpose: string | null; attendees: string | null; note: string | null; justification: string | null; missing_reason: string | null;
  reimbursable: number; miles: string | null; rate: string | null; days: string | null; origin: string | null; destination: string | null; location: string | null;
  source: string | null; ai_state: string; ai_error: string | null; ai_model: string | null; verification_status: "unverified" | "needs_review" | "verified";
  math_status: "ok" | "mismatch" | "incomplete"; math_diff_cents: number | null; not_dup: number; deleted_at: string | null; row_version: number;
  redactions: number[][]; user_edited: string[]; ai: any; file: null | { mime: string; name: string; size: number; pages: number; thumb: boolean; channel: string; scan: string };
  pages: { file_sha: string; page: number }[]; fields: Record<string, Field>; allocations: Allocation[]; line_hash: string;
  status: "ok" | "review" | "policy" | "dup" | "deleted"; dup_of: number | null; duplicates: Dup[]; reasons: string[];
  policy: { label: string; kind: string; over_by_cents?: number }[]; low_confidence: string[]; unallocated_cents: number;
  statement_match: any; created_at: string; updated_at: string;
};
export type Folder = { key: string; name: string; color: string; sort: number; gl_code: string | null; keywords: string | null; default_reimbursable: number; archived_at: string | null };
export type Blocker = { code: string; hard: boolean; message: string; entry_id?: number; rec?: string };
export type Readiness = { ready: boolean; can_force: boolean; blockers: Blocker[]; warnings: { code: string; message: string; entry_id?: number }[]; unverified: number; lines: number; total_cents: number };
export type Version = { id: number; version: number; seal: string; total_cents: number; entry_count: number; submitted_at: string; decision: string | null; decision_note: string | null; decided_at: string | null; submitted_by_name?: string; decided_by_name?: string };
export type Packet = { id: number; version: number; status: string; pdf_sha: string | null; zip_sha: string | null; pdf_pages: number | null; total_cents: number | null; seal: string | null; error: string | null; created_at: string; finished_at: string | null };
export type Project = {
  id: number; title: string; client_name: string | null; purpose: string | null; base_currency: string; status: string; status_label: string;
  submitter: string | null; reviewer: string | null; total_cents: number; paid_cents: number; approved_total_cents: number | null; balance_cents?: number;
  short_paid?: boolean; count: number; review: number; unverified: number; period: [string, string] | null; version: number; seal: string | null;
  row_version: number; locked?: boolean; email_token?: string; lines?: Entry[]; items?: Entry[]; versions?: Version[]; payouts?: any[]; packets?: Packet[];
  voids?: { rec: string; reason: string; vendor: string | null }[]; readiness?: Readiness | null; by_category?: Record<string, number>; comments?: any[];
};
export type Overview = { total_cents: number; count: number; claimable: number; review: number; policy: number; dups: number; unverified: number; ai_pending: number; period: [string, string] | null; folders: { key: string; name: string; color: string; count: number; total_cents: number }[]; inbox: number; currency: string; jobs: any };
export type AppState = { version: string; onboarded: boolean; demo?: boolean; mode: "personal" | "business"; hosted: boolean; org_name: string; home_currency: string; user: null | { id: number; name: string; role: string; email: string | null }; needs_login: boolean; users: { id: number; name: string; role: string; has_pin: boolean }[]; local: boolean; theme: "glass" | "editorial"; ai: { configured: boolean; control: string; provider?: string }; active_project_id: number | null; rec_prefix: string; inbox_default: string | null; sso?: { enabled: boolean; provider: string } };
