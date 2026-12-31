import { useEffect, useState } from "react";
import { PROOF_HEADER, currentSession } from "./passkey";
import { useSender } from "./sender";

function proofHeaders(person: string): Record<string, string> {
  const session = currentSession(person);
  return session ? { [PROOF_HEADER]: session } : {};
}

export type ThemeChoice = "system" | "light" | "dark";
export type ChannelChoice = "" | "dashboard" | "email" | "teams" | "mobile";

const THEME_KEY = "partyline.theme";

export function applyTheme(theme: ThemeChoice): void {
  try {
    if (theme === "light" || theme === "dark") {
      document.documentElement.dataset.theme = theme;
      localStorage.setItem(THEME_KEY, theme);
    } else {
      delete document.documentElement.dataset.theme;
      localStorage.removeItem(THEME_KEY);
    }
  } catch {
    // Ignore storage failures in restricted browsers.
  }
}

export function readStoredTheme(): ThemeChoice {
  try {
    const t = localStorage.getItem(THEME_KEY);
    if (t === "light" || t === "dark") return t;
  } catch {
    // ignore
  }
  return "system";
}

interface ProfileData {
  theme: ThemeChoice;
  email: string;
  teams: string;
  mobile: string;
  timezone: string;
  quiet_hours_start: string;
  quiet_hours_end: string;
  preferred_channel: ChannelChoice;
}

const EMPTY: ProfileData = {
  theme: "system",
  email: "",
  teams: "",
  mobile: "",
  timezone: "",
  quiet_hours_start: "",
  quiet_hours_end: "",
  preferred_channel: "",
};

export function ProfileSettings() {
  const { me } = useSender();
  const [theme, setTheme] = useState<ThemeChoice>(() => readStoredTheme());
  const [form, setForm] = useState<ProfileData>({ ...EMPTY, theme: readStoredTheme() });
  const [status, setStatus] = useState<string>("");
  const [error, setError] = useState<string>("");

  useEffect(() => {
    if (!me) return;
    let cancelled = false;
    fetch(`/api/profiles/${encodeURIComponent(me)}?agent_id=${encodeURIComponent(me)}`, {
      headers: proofHeaders(me),
    })
      .then(async (res) => {
        if (!res.ok) return;
        const data = await res.json();
        if (cancelled) return;
        const nextTheme: ThemeChoice = data.theme === "light" || data.theme === "dark" ? data.theme : "system";
        setTheme(nextTheme);
        applyTheme(nextTheme);
        setForm({
          theme: nextTheme,
          email: data.email || "",
          teams: data.teams || "",
          mobile: data.mobile || "",
          timezone: data.timezone || "",
          quiet_hours_start: data.quiet_hours_start || "",
          quiet_hours_end: data.quiet_hours_end || "",
          preferred_channel: data.preferred_channel || "",
        });
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [me]);

  function onThemeChange(next: ThemeChoice) {
    setTheme(next);
    setForm((f) => ({ ...f, theme: next }));
    applyTheme(next);
    setStatus("Theme updated in this browser.");
    setError("");
  }

  async function onSave(e: React.FormEvent) {
    e.preventDefault();
    setError("");
    setStatus("");
    if (!me) {
      setStatus("Theme saved in this browser. Sign in to save contact details.");
      return;
    }
    const res = await fetch(`/api/profiles/${encodeURIComponent(me)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json", ...proofHeaders(me) },
      body: JSON.stringify({
        agent_id: me,
        theme,
        email: form.email || null,
        teams: form.teams || null,
        mobile: form.mobile || null,
        timezone: form.timezone || null,
        quiet_hours_start: form.quiet_hours_start || null,
        quiet_hours_end: form.quiet_hours_end || null,
        preferred_channel: form.preferred_channel || null,
      }),
    });
    if (!res.ok) {
      setError(await res.text());
      return;
    }
    setStatus("Profile saved.");
  }

  async function onDelete() {
    if (!me) return;
    setError("");
    setStatus("");
    const res = await fetch(`/api/profiles/${encodeURIComponent(me)}?agent_id=${encodeURIComponent(me)}`, {
      method: "DELETE",
      headers: proofHeaders(me),
    });
    if (!res.ok) {
      setError(await res.text());
      return;
    }
    setForm({ ...EMPTY, theme: "system" });
    setTheme("system");
    applyTheme("system");
    setStatus("Saved contact details deleted.");
  }

  return (
    <section aria-label="My settings">
      <h2>My settings</h2>
      <div className="compose" style={{ borderBottom: "none", marginBottom: 0 }}>
        <label style={{ display: "flex", gap: "0.5rem", alignItems: "center" }}>
          <span>Theme</span>
          <select aria-label="Theme" value={theme} onChange={(e) => onThemeChange(e.target.value as ThemeChoice)}>
            <option value="system">System</option>
            <option value="light">Light</option>
            <option value="dark">Dark</option>
          </select>
        </label>
        <p className="muted" style={{ margin: "0.25rem 0 0.75rem" }}>
          Theme applies immediately across every page and survives reloads.
        </p>

        <form onSubmit={onSave} style={{ display: "grid", gap: "0.5rem", maxWidth: "440px" }}>
          <label>
            <div className="muted">Email (private)</div>
            <input type="email" value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} placeholder="you@example.com" />
          </label>
          <label>
            <div className="muted">Teams (private)</div>
            <input type="text" value={form.teams} onChange={(e) => setForm({ ...form, teams: e.target.value })} placeholder="you@example.com or handle" />
          </label>
          <label>
            <div className="muted">Mobile (private)</div>
            <input type="tel" value={form.mobile} onChange={(e) => setForm({ ...form, mobile: e.target.value })} placeholder="+1 555 010 0200" />
          </label>
          <label>
            <div className="muted">Timezone</div>
            <input type="text" value={form.timezone} onChange={(e) => setForm({ ...form, timezone: e.target.value })} placeholder="America/New_York" />
          </label>
          <div style={{ display: "flex", gap: "0.5rem" }}>
            <label style={{ flex: 1 }}>
              <div className="muted">Quiet hours start (HH:MM)</div>
              <input type="text" value={form.quiet_hours_start} onChange={(e) => setForm({ ...form, quiet_hours_start: e.target.value })} placeholder="22:00" />
            </label>
            <label style={{ flex: 1 }}>
              <div className="muted">Quiet hours end (HH:MM)</div>
              <input type="text" value={form.quiet_hours_end} onChange={(e) => setForm({ ...form, quiet_hours_end: e.target.value })} placeholder="08:00" />
            </label>
          </div>
          <label>
            <div className="muted">Preferred channel</div>
            <select value={form.preferred_channel} onChange={(e) => setForm({ ...form, preferred_channel: e.target.value as ChannelChoice })}>
              <option value="">Default (dashboard)</option>
              <option value="dashboard">Dashboard</option>
              <option value="email">Email</option>
              <option value="teams">Teams</option>
              <option value="mobile">Mobile</option>
            </select>
          </label>
          <div style={{ display: "flex", gap: "0.5rem", marginTop: "0.5rem" }}>
            <button type="submit">Save settings</button>
            {me && (
              <button type="button" onClick={onDelete}>
                Delete contact details
              </button>
            )}
          </div>
          {status && <p className="muted" role="status">{status}</p>}
          {error && <p style={{ color: "#dc2626" }} role="alert">{error}</p>}
        </form>
      </div>
    </section>
  );
}
