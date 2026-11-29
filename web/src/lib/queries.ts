// Server state (spec item 112): TanStack Query caches every read; edits update the cache first (optimistic) and
// roll back if the server refuses. A 412 means someone else changed the line: the cache takes the server's copy.
import { QueryClient, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError, qs, type AppState, type Entry, type Overview, type Project, type Folder } from "./api";
import { announce, errorToast, toast, useUI } from "./store";

export const queryClient = new QueryClient({
  defaultOptions: { queries: { staleTime: 15_000, refetchOnWindowFocus: true, retry: (n, e: any) => n < 2 && !(e instanceof ApiError && e.status < 500) } },
});

export const useAppState = () => useQuery({ queryKey: ["state"], queryFn: () => api<AppState>("/api/state") });
export const useOverview = (project: string) => useQuery({ queryKey: ["overview", project], queryFn: () => api<Overview>(`/api/overview${qs({ project })}`) });
export type EntryFilter = { project?: string; status?: string; q?: string; category?: string; verification?: string; sort?: string; kind?: string; include_deleted?: boolean };
/** Lines come as a column table (key names once, not once per line) and are turned back into objects here. */
type Columns = { shapes: string[][]; rows: unknown[][] };
export const fromColumns = <T,>(t: Columns): T[] => t.rows.map((r) => {
  const keys = t.shapes[r[0] as number], o: Record<string, unknown> = {};
  for (let i = 0; i < keys.length; i++) o[keys[i]] = r[i + 1];
  return o as T;
});
export const useEntries = (f: EntryFilter) => useQuery({ queryKey: ["entries", f], queryFn: async () => fromColumns<Entry>(await api<Columns>(`/api/entries${qs({ ...f, view: "columns" })}`)), placeholderData: (prev) => prev });
export const useEntry = (id: number | null) => useQuery({ queryKey: ["entry", id], queryFn: () => api<Entry>(`/api/entries/${id}`), enabled: !!id });
export const useProjects = () => useQuery({ queryKey: ["projects"], queryFn: () => api<Project[]>("/api/projects") });
export const useProject = (id: number | null) => useQuery({ queryKey: ["project", id], queryFn: () => api<Project>(`/api/projects/${id}`), enabled: !!id });
export const useFolders = () => useQuery({ queryKey: ["folders"], queryFn: () => api<Folder[]>("/api/folders"), staleTime: 60_000 });
export const useSettings = () => useQuery({ queryKey: ["settings"], queryFn: () => api<any>("/api/settings") });
export const useAny = <T = any>(key: any[], path: string, enabled = true) => useQuery({ queryKey: key, queryFn: () => api<T>(path), enabled });

/** Everything that may show a line or a total. */
export function refreshLedger(qc = queryClient) {
  for (const k of ["entries", "overview", "projects", "project", "entry"]) qc.invalidateQueries({ queryKey: [k] });
}

function patchCaches(qc: QueryClient, id: number, patch: (e: Entry) => Entry) {
  qc.setQueryData<Entry>(["entry", id], (e) => (e ? patch(e) : e));
  for (const [key, list] of qc.getQueriesData<Entry[]>({ queryKey: ["entries"] }))
    if (Array.isArray(list)) qc.setQueryData(key, list.map((e) => (e.id === id ? patch(e) : e)));
}

/** Edit a line: optimistic, version-checked, queued while offline (spec items 39, 112, 119). */
export function usePatchEntry() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, version, fields }: { id: number; version: number; fields: Record<string, any> }) =>
      api<Entry>(`/api/entries/${id}`, { method: "PATCH", json: fields, ifMatch: version }),
    onMutate: async ({ id, fields }) => {
      await qc.cancelQueries({ queryKey: ["entry", id] });
      const before = qc.getQueryData<Entry>(["entry", id]);
      patchCaches(qc, id, (e) => ({ ...e, ...fields }));
      return { before };
    },
    onError: (e: any, vars, ctx) => {
      if (e instanceof ApiError && e.status === 412 && e.detail) {
        patchCaches(qc, vars.id, () => e.detail);
        toast("Someone else changed this line, so it was refreshed. Make your change again.", { tone: "bad" });
        announce("This line was changed elsewhere and has been refreshed. Your edit wasn't saved.", true);
      } else if (!navigator.onLine || e instanceof TypeError) {
        useUI.getState().enqueue({ label: `Edit ${vars.id}`, run: () => api(`/api/entries/${vars.id}`, { method: "PATCH", json: vars.fields, ifMatch: vars.version }) });
        toast("You're offline. The change is saved here and will be sent when you reconnect.");
        return;
      } else {
        if (ctx?.before) patchCaches(qc, vars.id, () => ctx.before as Entry);
        errorToast(e);
      }
    },
    onSuccess: (e, vars) => {
      patchCaches(qc, e.id, () => e);
      if (e.math_status === "mismatch" && ["total_cents", "subtotal_cents", "tax_cents", "tip_cents", "fee_cents"].some((k) => k in vars.fields))
        announce(`${e.rec || "This line"}: the parts don't add up to the total.`, true);
    },
    onSettled: () => { qc.invalidateQueries({ queryKey: ["overview"] }); qc.invalidateQueries({ queryKey: ["project"] }); },
  });
}

/** A one-off action with a toast and a ledger refresh. */
export function useAction<V = any, R = any>(fn: (v: V) => Promise<R>, ok?: string | ((r: R, v: V) => string | void)) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: fn,
    onSuccess: (r, v) => { const m = typeof ok === "function" ? ok(r, v) : ok; if (m) toast(m); refreshLedger(qc); },
    onError: (e) => errorToast(e),
  });
}

export async function verifyEntry(e: Entry, verified = true) {
  const qc = queryClient;
  patchCaches(qc, e.id, (x) => ({ ...x, verification_status: verified ? "verified" : "unverified" }));
  try {
    const got = await api<Entry>(`/api/entries/${e.id}/verify`, { json: { verified } });
    patchCaches(qc, e.id, () => got);
    qc.invalidateQueries({ queryKey: ["overview"] }); qc.invalidateQueries({ queryKey: ["project"] });
    return got;
  } catch (err) { patchCaches(qc, e.id, () => e); errorToast(err); throw err; }
}

export async function deleteEntry(e: Entry) {
  await api(`/api/entries/${e.id}`, { method: "DELETE" });
  refreshLedger();
  toast(`Deleted ${e.rec || e.vendor || "the line"}.`, {
    action: { label: "Undo", run: async () => { await api(`/api/entries/${e.id}/restore`, { json: {} }); refreshLedger(); } },
  });
}

/** The freshest copy of a line in any cache (for undo after an auto-save, which needs the new row version). */
export function cachedEntry(id: number): Entry | undefined {
  const one = queryClient.getQueryData<Entry>(["entry", id]);
  if (one) return one;
  for (const [, list] of queryClient.getQueriesData<Entry[]>({ queryKey: ["entries"] }))
    if (Array.isArray(list)) { const e = list.find((x) => x.id === id); if (e) return e; }
  return undefined;
}

/** Resolves when no edit is in flight, so a verify never races the field save it follows. */
export async function waitIdle(ms = 3000) {
  const t0 = Date.now();
  while (queryClient.isMutating() > 0 && Date.now() - t0 < ms) await new Promise((r) => setTimeout(r, 40));
}
