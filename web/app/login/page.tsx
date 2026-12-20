"use client";

import { cleanCode, safeNext } from "@/lib/codes";
import Link from "next/link";
import { useEffect, useState, type FormEvent } from "react";
import { Backdrop, Logo, cmsPathFor } from "@/components/Shell";
import { Button, ErrorText, Input, Spinner } from "@/components/ui";
import { api, ApiError } from "@/lib/api";
import { LanguagePicker, msg, useT } from "@/lib/i18n";
import { browserRefusal, getPasskey, passkeysSupported } from "@/lib/passkeys";

const MESSAGES: Record<string, string> = {
  invalid: msg("Wrong username or password."),
  otp_invalid: msg("Wrong or already used code. Wait for the next one."),
};

function nextPath(): string {
  return safeNext(new URLSearchParams(window.location.search).get("next"), window.location.origin);
}

export default function LoginPage() {
  const t = useT();
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [otp, setOtp] = useState("");
  const [needOtp, setNeedOtp] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [signupOpen, setSignupOpen] = useState(false);
  const [canPasskey, setCanPasskey] = useState(false);

  useEffect(() => setCanPasskey(passkeysSupported()), []);

  function enter(role: string) {
    const next = nextPath();
    window.location.href = role !== "admin" && role !== "viewer" ? cmsPathFor(next) : next;  // CMS accounts go straight to the CMS
  }

  async function withPasskey() {
    setBusy(true);
    setError("");
    try {
      const options = await api<Parameters<typeof getPasskey>[0]>("/login/passkey/options", { method: "POST" });
      let answer;
      try {
        answer = await getPasskey(options);
      } catch (err) {
        if (browserRefusal(err) !== "cancelled") setError(String((err as Error).message || err));
        return;
      }
      const s = await api<{ role: string }>("/login/passkey", { method: "POST", body: { challenge: options.challenge, ...answer } });
      enter(s.role);
    } catch (err) {
      setError((err as ApiError).detail);
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    api<{ open: boolean }>("/signup").then((r) => {
      setSignupOpen(r.open);
      if (r.open) setUsername((u) => (u === "admin" ? "" : u)); // clients sign in here too
    }).catch(() => {});
  }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const s = await api<{ role: string }>("/login", { method: "POST", body: { username, password, otp: needOtp ? otp : undefined } });
      enter(s.role);
    } catch (err) {
      const detail = (err as ApiError).detail;
      if (detail === "otp_required") {
        setNeedOtp(true);
      } else {
        setError(MESSAGES[detail] ? t(MESSAGES[detail]) : detail);
        if (detail === "otp_invalid") setOtp("");
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="relative flex min-h-screen items-center justify-center overflow-hidden p-4">
      <Backdrop />
      <div className="mas-halo pointer-events-none absolute left-1/2 top-1/2 h-[520px] w-[520px] -translate-x-1/2 -translate-y-1/2 rounded-full bg-gradient-to-tr from-indigo-600/30 via-sky-500/20 to-fuchsia-500/30 blur-3xl" />
      <form onSubmit={submit} className="glass ring-gradient relative w-full max-w-sm animate-fade-up space-y-5 rounded-3xl p-8 shadow-[0_40px_120px_-30px_rgba(99,102,241,0.6)] dark:bg-zinc-950/60">
        <div className="flex flex-col items-center gap-3 text-center">
          <Logo className="h-12 w-12" />
          <div>
            <h1 className="text-xl font-semibold tracking-tight">{needOtp ? t("Two-factor check") : <>{t("Welcome to")} <span className="text-gradient">mas</span></>}</h1>
            <p className="mt-1 text-sm text-zinc-500">{needOtp ? t("Enter the 6-digit code from your authenticator app.") : t("Your server, mapped and deployed.")}</p>
          </div>
        </div>

        {!needOtp ? (
          <div className="space-y-3">
            <Input value={username} onChange={(e) => setUsername(e.target.value)} autoComplete="username" placeholder={t("Username")} required />
            <Input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete="current-password" placeholder={t("Password")} autoFocus required />
          </div>
        ) : (
          <Input
            autoFocus
            value={otp}
            onChange={(e) => setOtp(cleanCode(e.target.value))}
            inputMode="text"
            autoComplete="one-time-code"
            aria-label={t("6-digit code or recovery code")}
            placeholder="••••••"
            className={`mono h-14 text-center text-2xl ${otp.length > 6 ? "tracking-[0.15em]" : "tracking-[0.6em]"}`}
            required
          />
        )}
        <ErrorText>{error}</ErrorText>
        <Button variant="glow" type="submit" disabled={busy} className="!h-10 w-full text-sm">
          {busy ? <Spinner /> : null}{needOtp ? t("Verify") : t("Sign in")}
        </Button>
        {!needOtp && canPasskey && (
          <Button type="button" onClick={withPasskey} disabled={busy} className="!h-10 w-full text-sm">
            {t("Sign in with a passkey")}
          </Button>
        )}
        {needOtp && (
          <button type="button" className="w-full text-xs text-zinc-500 hover:underline" onClick={() => { setNeedOtp(false); setOtp(""); setError(""); }}>
            ← {t("Back")}
          </button>
        )}
        {!needOtp && signupOpen && (
          <p className="text-center text-xs text-zinc-500">
            {t("No account yet?")} <Link href="/signup/" className="font-medium text-indigo-500 hover:underline">{t("Create one")}</Link>
          </p>
        )}
        <div className="flex justify-center"><LanguagePicker /></div>
      </form>
    </main>
  );
}
