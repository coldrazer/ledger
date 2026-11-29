// URL-backed screen state (spec item 113): filters, sort, the open line and open dialogs live in the query
// string, so a reload or a pasted link lands on exactly the same view.
import { useCallback, useMemo } from "react";
import { useLocation, useSearch } from "wouter";

export function useUrlState() {
  const search = useSearch();
  const [loc, go] = useLocation();
  const params = useMemo(() => new URLSearchParams(search), [search]);
  const set = useCallback((patch: Record<string, string | number | null | undefined>, replace = true) => {
    const p = new URLSearchParams(window.location.search);
    for (const [k, v] of Object.entries(patch)) (v === null || v === undefined || v === "") ? p.delete(k) : p.set(k, String(v));
    const s = p.toString();
    go(`${loc}${s ? `?${s}` : ""}`, { replace });
  }, [loc, go]);
  return { params, set };
}
