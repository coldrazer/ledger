import { MotionConfig } from "motion/react";
import { lazy, Suspense, useEffect } from "react";
import { Route, Switch } from "wouter";
import { useLiveEvents } from "./lib/events";
import { useOfflineQueue } from "./lib/offline";
import { useAppState } from "./lib/queries";
import { useUI } from "./lib/store";
import { AskHost, ChoiceHost, LiveRegions, Toasts, useSpotlight } from "./ui/kit";
import { Dashboard } from "./features/Dashboard";
import { Logo } from "./features/Shell";

// Only the dashboard is in the first download; every other screen loads when it's first opened.
const Projects = lazy(() => import("./features/Projects").then((m) => ({ default: m.Projects })));
const Workspace = lazy(() => import("./features/Workspace").then((m) => ({ default: m.Workspace })));
const Onboarding = lazy(() => import("./features/Onboarding").then((m) => ({ default: m.Onboarding })));
const Login = lazy(() => import("./features/Onboarding").then((m) => ({ default: m.Login })));
const Signup = lazy(() => import("./features/Onboarding").then((m) => ({ default: m.Signup })));
const AccountLink = lazy(() => import("./features/Onboarding").then((m) => ({ default: m.AccountLink })));
const Settings = lazy(() => import("./features/Settings").then((m) => ({ default: m.Settings })));
const Reconcile = lazy(() => import("./features/Screens").then((m) => ({ default: m.Reconcile })));
const Verify = lazy(() => import("./features/Screens").then((m) => ({ default: m.Verify })));
const Pilot = lazy(() => import("./features/Screens").then((m) => ({ default: m.Pilot })));
const Capture = lazy(() => import("./features/Screens").then((m) => ({ default: m.Capture })));
const NotFound = lazy(() => import("./features/Screens").then((m) => ({ default: m.NotFound })));

function useTheme(serverTheme?: string) {
  const { theme, mode, setTheme } = useUI();
  useEffect(() => {
    let stored = null; try { stored = localStorage.getItem("rl.theme"); } catch { /* */ }
    if (!stored && (serverTheme === "glass" || serverTheme === "editorial")) setTheme(serverTheme);
  }, [serverTheme]); // eslint-disable-line
  useEffect(() => {
    const el = document.documentElement;
    el.dataset.theme = theme;
    // the effective scheme is resolved here (not with CSS light-dark()), so a system switch repaints everything at once
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const apply = () => { el.dataset.scheme = mode === "system" ? (mq.matches ? "dark" : "light") : mode; };
    apply();
    mq.addEventListener("change", apply);
    return () => mq.removeEventListener("change", apply);
  }, [theme, mode]);
}

function Splash({ text }: { text?: string }) {
  return <div className="welcome"><div className="stack" style={{ justifyItems: "center" }}><span style={{ width: 44, height: 44, color: "var(--accent)" }}><Logo /></span>{text && <p>{text}</p>}</div></div>;
}

export function App() {
  const { data: st, isLoading, error, refetch } = useAppState();
  useTheme(st?.theme);
  useSpotlight();
  useOfflineQueue();
  useLiveEvents(!!st?.user);
  if (isLoading) return <Splash />;
  if (error || !st) return (
    <div className="welcome"><div className="panel stack" style={{ color: "var(--ink)", maxWidth: 440 }}>
      <h2>Can't reach Receipt Ledger</h2><p className="muted" style={{ margin: 0 }}>{String((error as any)?.message || "No answer from the server.")} Is it still running?</p>
      <button className="btn strong" onClick={() => refetch()}>Try again</button></div><Toasts /></div>
  );
  const linkPage = location.pathname === "/confirm-email" ? "confirm" : location.pathname === "/reset-password" ? "reset" : null;
  const gate = st.hosted ? (linkPage ? <AccountLink kind={linkPage} /> : !st.user ? <Signup /> : null) : !st.onboarded ? <Onboarding /> : (st.needs_login || !st.user) ? <Login /> : null;
  if (gate) return <MotionConfig reducedMotion="user"><Suspense fallback={<Splash />}>{gate}</Suspense><Toasts /><AskHost /><ChoiceHost /><LiveRegions /></MotionConfig>;
  return (
    <MotionConfig reducedMotion="user">
    <Suspense fallback={<Splash />}>
    <Switch>
      <Route path="/"><Dashboard /></Route>
      <Route path="/projects"><Projects /></Route>
      <Route path="/p/:id">{(p) => <Workspace key={`p${p.id}`} scope={{ project: p.id, title: "Project" }} />}</Route>
      <Route path="/lines"><Workspace key="lines" scope={{ project: "all", title: "All lines" }} /></Route>
      <Route path="/review"><Workspace key="review" scope={{ project: "all", title: "Needs review", base: "review" }} /></Route>
      <Route path="/inbox"><Workspace key="inbox" scope={{ project: "inbox", title: "Inbox" }} /></Route>
      <Route path="/reconcile"><Reconcile /></Route>
      <Route path="/verify"><Verify /></Route>
      <Route path="/pilot"><Pilot /></Route>
      <Route path="/settings/:section?"><Settings /></Route>
      <Route path="/capture"><Capture /></Route>
      <Route><NotFound /></Route>
    </Switch>
    </Suspense>
    </MotionConfig>
  );
}
