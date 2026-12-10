import { useCallback, useEffect, useState } from "react";
import { useAuth0 } from "@auth0/auth0-react";
import ChatPage from "./pages/ChatPage";
import SkillsPage from "./pages/SkillsPage";
import ConnectorsPage from "./pages/ConnectorsPage";
import {
  api,
  getActiveOrgId,
  registerAuth,
  setActiveOrgId,
  type MyOrg,
  type MyOrgSummary,
} from "./api/client";
import { AUTH0_CONFIGURED, GOOGLE_CLIENT_ID, GOOGLE_CONFIGURED } from "./auth/config";

const GOOGLE_ID_TOKEN_KEY = "auth_token";

type Page = "chat" | "skills" | "connectors";

export default function App() {
  // Stable mode split: Auth0 needs its provider; Google vs dev are separate trees.
  if (AUTH0_CONFIGURED) {
    return <Auth0App />;
  }
  if (GOOGLE_CONFIGURED) {
    return <GoogleApp />;
  }
  return <DevApp />;
}

// --- Auth0 Universal Login (production) --------------------------------------

function Auth0App() {
  const { isLoading, isAuthenticated, error, loginWithRedirect, logout, getAccessTokenSilently } =
    useAuth0();
  const [me, setMe] = useState<MyOrg | null>(null);
  const [orgs, setOrgs] = useState<MyOrgSummary[]>([]);
  const [bootError, setBootError] = useState("");

  // Fresh access token for every request (silent refresh; `force` bypasses
  // the SDK's token cache — used by the client's 401-retry path).
  const tokenGetter = useCallback(
    async (force?: boolean) => {
      const token = await getAccessTokenSilently(
        force ? { cacheMode: "off" } : { cacheMode: "on" },
      );
      if (!token) throw new Error("No access token available — sign in again.");
      return token;
    },
    [getAccessTokenSilently],
  );

  // Register the auth plumbing + load the org session once signed in.
  useEffect(() => {
    if (!isAuthenticated) return;

    registerAuth({
      tokenGetter,
      // 401 after one silent retry: the session is unusable — re-run
      // Universal Login to get a fresh one.
      onUnauthorized: () => {
        void loginWithRedirect({ authorizationParams: { prompt: "login" } });
      },
    });

    let cancelled = false;
    const loadSession = async () => {
      const { orgs: memberships } = await api.listMyOrgs();
      if (cancelled) return;
      // Restore the stored org switch (hint only — server verifies), or
      // start on the default (personal) org.
      const stored = getActiveOrgId();
      if (stored && !memberships.some((o) => o.id === stored)) setActiveOrgId(null);
      const myOrg = await api.getMyOrg();
      if (cancelled) return;
      setOrgs(memberships);
      setMe(myOrg);
    };

    void loadSession().catch((e: unknown) => {
      if (!cancelled) setBootError(e instanceof Error ? e.message : String(e));
    });
    return () => {
      cancelled = true;
    };
  }, [isAuthenticated, tokenGetter, loginWithRedirect]);

  if (isLoading) {
    return <Splash label="Checking sign-in…" />;
  }
  if (error) {
    return <SignInError message={error.message} onRetry={() => void loginWithRedirect()} />;
  }
  if (!isAuthenticated) {
    return <SignInScreen onSignIn={() => void loginWithRedirect()} />;
  }
  if (bootError) {
    return <SignInError message={bootError} onRetry={() => window.location.reload()} />;
  }
  if (!me) {
    return <Splash label="Loading your workspace…" />;
  }

  const switchOrg = (orgId: string) => {
    if (orgId === me.id) return;
    setActiveOrgId(orgId);
    void (async () => {
      try {
        setMe(await api.getMyOrg());
      } catch (e: unknown) {
        setBootError(e instanceof Error ? e.message : String(e));
      }
    })();
  };

  const signOut = () =>
    logout({ logoutParams: { returnTo: window.location.origin } });

  return (
    <Shell
      me={me}
      orgs={orgs}
      onSwitchOrg={switchOrg}
      onSignOut={signOut}
      activeOrgKey={me.id} // remount pages so per-org data reloads
    />
  );
}

// --- Google Sign-In (ID token) ----------------------------------------------

function GoogleApp() {
  const [token, setToken] = useState(() => sessionStorage.getItem(GOOGLE_ID_TOKEN_KEY) || "");
  const [me, setMe] = useState<MyOrg | null>(null);
  const [orgs, setOrgs] = useState<MyOrgSummary[]>([]);
  const [bootError, setBootError] = useState("");
  const [authFailed, setAuthFailed] = useState(false);
  const [gsiReady, setGsiReady] = useState(false);

  const clearGoogleSession = useCallback(() => {
    sessionStorage.removeItem(GOOGLE_ID_TOKEN_KEY);
    const g = (window as Window & { google?: { accounts?: { id: { disableAutoSelect: () => void } } } }).google;
    g?.accounts?.id.disableAutoSelect();
    setToken("");
    setMe(null);
    setOrgs([]);
  }, []);

  const tokenGetter = useCallback(async () => {
    const value = sessionStorage.getItem(GOOGLE_ID_TOKEN_KEY) || "";
    if (!value) throw new Error("No ID token — sign in again.");
    return value;
  }, []);

  useEffect(() => {
    if (token) return;

    let cancelled = false;
    const script = document.createElement("script");
    script.src = "https://accounts.google.com/gsi/client";
    script.async = true;
    script.onload = () => {
      if (cancelled) return;
      const g = (window as Window & {
        google?: {
          accounts: {
            id: {
              initialize: (cfg: {
                client_id: string;
                callback: (res: { credential?: string }) => void;
              }) => void;
              renderButton: (el: HTMLElement, opts: Record<string, unknown>) => void;
            };
          };
        };
      }).google;
      if (!g?.accounts?.id) return;
      g.accounts.id.initialize({
        client_id: GOOGLE_CLIENT_ID,
        callback: (res) => {
          if (!res.credential) return;
          sessionStorage.setItem(GOOGLE_ID_TOKEN_KEY, res.credential);
          setAuthFailed(false);
          setToken(res.credential);
        },
      });
      const el = document.getElementById("google-signin-button");
      if (el) {
        g.accounts.id.renderButton(el, { theme: "outline", size: "large", width: Math.min(360, el.clientWidth || 360) });
      }
      setGsiReady(true);
    };
    document.body.appendChild(script);
    return () => {
      cancelled = true;
      script.remove();
    };
  }, [token]);

  useEffect(() => {
    if (!token) return;

    registerAuth({
      tokenGetter,
      onUnauthorized: () => {
        clearGoogleSession();
        setAuthFailed(true);
      },
    });

    let cancelled = false;
    const loadSession = async () => {
      const { orgs: memberships } = await api.listMyOrgs();
      if (cancelled) return;
      const stored = getActiveOrgId();
      if (stored && !memberships.some((o) => o.id === stored)) setActiveOrgId(null);
      const myOrg = await api.getMyOrg();
      if (cancelled) return;
      setOrgs(memberships);
      setMe(myOrg);
    };

    void loadSession().catch((e: unknown) => {
      if (!cancelled) setBootError(e instanceof Error ? e.message : String(e));
    });
    return () => {
      cancelled = true;
    };
  }, [token, tokenGetter, clearGoogleSession]);

  if (!token) {
    return (
      <div style={{ maxWidth: 400, margin: "100px auto", textAlign: "center" }}>
        <h2>Company Brain</h2>
        <p style={{ color: "#666", marginBottom: 20 }}>
          Sign in with Google to reach your organization&apos;s workspace.
        </p>
        {authFailed && <p style={{ color: "#c00" }}>Sign-in expired or was rejected — try again.</p>}
        <div id="google-signin-button" style={{ display: "flex", justifyContent: "center", minHeight: 44 }} />
        {!gsiReady && <p style={{ color: "#888", fontSize: 14 }}>Loading Google Sign-In…</p>}
      </div>
    );
  }
  if (bootError) {
    return <SignInError message={bootError} onRetry={() => window.location.reload()} />;
  }
  if (!me) {
    return <Splash label="Loading your workspace…" />;
  }

  const switchOrg = (orgId: string) => {
    if (orgId === me.id) return;
    setActiveOrgId(orgId);
    void (async () => {
      try {
        setMe(await api.getMyOrg());
      } catch (e: unknown) {
        setBootError(e instanceof Error ? e.message : String(e));
      }
    })();
  };

  return (
    <Shell
      me={me}
      orgs={orgs}
      onSwitchOrg={switchOrg}
      onSignOut={clearGoogleSession}
      activeOrgKey={me.id}
    />
  );
}

// --- Dev mode (no VITE_AUTH0_* / VITE_GOOGLE_CLIENT_ID) ----------------------

function DevApp() {
  const [token, setToken] = useState(api.getToken());
  const [authFailed, setAuthFailed] = useState(false);

  useEffect(() => {
    if (!token) return;
    registerAuth({
      tokenGetter: async () => api.getToken(),
      // 401 after retry → back to the paste-token screen.
      onUnauthorized: () => {
        api.clearToken();
        setToken("");
        setAuthFailed(true);
      },
    });
  }, [token]);

  if (!token) {
    return <DevSignIn authFailed={authFailed} onSignIn={(value) => {
      api.setToken(value);
      setToken(value);
      setAuthFailed(false);
    }} />;
  }

  return <DevShell onSignOut={() => { api.clearToken(); setToken(""); }} />;
}

function DevShell({ onSignOut }: { onSignOut: () => void }) {
  return (
    <Shell
      me={null}
      orgs={[]} // org context requires sign-in; dev tokens resolve implicitly
      onSignOut={onSignOut}
    />
  );
}

// --- shared shell ------------------------------------------------------------

function Shell({
  me,
  orgs,
  onSwitchOrg,
  onSignOut,
  activeOrgKey,
}: {
  me: MyOrg | null;
  orgs: MyOrgSummary[];
  onSwitchOrg?: (orgId: string) => void;
  onSignOut: () => void;
  activeOrgKey?: string;
}) {
  const [page, setPage] = useState<Page>(
    // Deep-link init: the Drive OAuth callback returns the browser to
    // /connectors?drive=... and the backend serves the SPA shell at that
    // route, so navigation starts there instead of defaulting to chat.
    window.location.pathname === "/connectors" ? "connectors" : "chat",
  );
  return (
    <div style={{ maxWidth: 960, margin: "0 auto", padding: 20 }}>
      <nav style={{ marginBottom: 20, display: "flex", gap: 16, alignItems: "center" }}>
        <strong>Company Brain</strong>
        <button onClick={() => setPage("chat")} style={navBtn(page === "chat")}>Chat</button>
        <button onClick={() => setPage("skills")} style={navBtn(page === "skills")}>Skills</button>
        {me && (
          <button onClick={() => setPage("connectors")} style={navBtn(page === "connectors")}>Connectors</button>
        )}
        {me && (
          <span style={{ color: "#666", fontSize: 14 }}>
            {me.name} · {me.role}
          </span>
        )}
        {me && orgs.length > 1 && onSwitchOrg && (
          <select
            value={me.id}
            onChange={(e) => onSwitchOrg(e.target.value)}
            style={{ padding: 6, borderRadius: 6, border: "1px solid #ccc" }}
            title="Switch organization"
          >
            {orgs.map((o) => (
              <option key={o.id} value={o.id}>
                {o.name}
              </option>
            ))}
          </select>
        )}
        <button
          onClick={onSignOut}
          style={{ marginLeft: "auto", background: "#eee", border: "none", padding: "6px 12px", borderRadius: 6 }}
        >
          Sign out
        </button>
      </nav>
      <div key={activeOrgKey}>
        {page === "chat" ? (
          <ChatPage />
        ) : page === "connectors" && me ? (
          <ConnectorsPage me={me} />
        ) : (
          <SkillsPage />
        )}
      </div>
    </div>
  );
}

// --- sign-in screens -----------------------------------------------------------

/** Production sign-in: Auth0 Universal Login, one button. */
function SignInScreen({ onSignIn }: { onSignIn: () => void }) {
  return (
    <div style={{ maxWidth: 400, margin: "100px auto", textAlign: "center" }}>
      <h2>Company Brain</h2>
      <p style={{ color: "#666", marginBottom: 20 }}>
        Sign in with your work account to reach your organization's workspace.
      </p>
      <button
        onClick={onSignIn}
        style={{ width: "100%", padding: 12, background: "#007aff", color: "#fff", border: "none", borderRadius: 6 }}
      >
        Sign in
      </button>
    </div>
  );
}

/** Dev fallback (no VITE_AUTH0_* config): paste a backend-issued JWT. */
function DevSignIn(
  { onSignIn, authFailed }: { onSignIn: (value: string) => void; authFailed?: boolean },
) {
  const [value, setValue] = useState("");
  return (
    <div style={{ maxWidth: 400, margin: "100px auto", textAlign: "center" }}>
      <h2>Company Brain</h2>
      <p style={{ color: "#888", marginTop: -8 }}>Dev mode</p>
      <p style={{ color: "#666", marginBottom: 16 }}>Paste a JWT token to continue</p>
      {authFailed && <p style={{ color: "#c00" }}>That token was rejected — sign in again.</p>}
      <input
        type="password"
        value={value}
        onChange={(e) => setValue(e.target.value)}
        placeholder="Bearer token"
        style={{ width: "100%", padding: 10, border: "1px solid #ccc", borderRadius: 6, marginBottom: 12 }}
      />
      <button
        onClick={() => value && onSignIn(value)}
        disabled={!value}
        style={{ width: "100%", padding: 10, background: "#007aff", color: "#fff", border: "none", borderRadius: 6, opacity: value ? 1 : 0.6 }}
      >
        Continue
      </button>
    </div>
  );
}

function Splash({ label }: { label: string }) {
  return (
    <div style={{ maxWidth: 400, margin: "100px auto", textAlign: "center", color: "#666" }}>
      <h2>Company Brain</h2>
      <p>{label}</p>
    </div>
  );
}

function SignInError({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div style={{ maxWidth: 400, margin: "100px auto", textAlign: "center" }}>
      <h2>Company Brain</h2>
      <p style={{ color: "#c00" }}>Sign-in failed: {message}</p>
      <button
        onClick={onRetry}
        style={{ padding: 10, background: "#007aff", color: "#fff", border: "none", borderRadius: 6 }}
      >
        Try again
      </button>
    </div>
  );
}

function navBtn(active: boolean): React.CSSProperties {
  return {
    background: active ? "#007aff" : "#eee",
    color: active ? "#fff" : "#333",
    border: "none",
    padding: "6px 14px",
    borderRadius: 6,
  };
}
