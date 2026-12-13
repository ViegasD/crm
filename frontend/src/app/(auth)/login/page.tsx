"use client";
import { useEffect, useRef, useState } from "react";
import axios from "axios";
import { useRouter } from "next/navigation";
import { Button } from "@/components/ui/button";
import { Input, Label } from "@/components/ui/form";
import api, { usersApi } from "@/lib/api";
import { clearAuthState, useAuthStore } from "@/stores/auth-store";

type LoginTokens = { access_token: string; refresh_token: string };
type LoginChallenge = { two_factor_required: true; challenge_token: string };

async function submit<T>(path: string, body: Record<string, string>) {
  // Authentication errors belong to this form, independently of any stored session.
  const response = await axios.post<T>(path, body, { baseURL: api.defaults.baseURL, timeout: 15_000 });
  return response.data;
}

export default function LoginPage() {
  const router = useRouter();
  const { setTokens, setUser } = useAuthStore();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [challenge, setChallenge] = useState<string | null>(null);
  const [code, setCode] = useState("");
  const [useRecoveryCode, setUseRecoveryCode] = useState(false);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const codeInput = useRef<HTMLInputElement>(null);
  const passwordInput = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (challenge && !loading) codeInput.current?.focus();
  }, [challenge, useRecoveryCode, loading]);

  function resetChallenge() {
    setChallenge(null);
    setCode("");
    setUseRecoveryCode(false);
    requestAnimationFrame(() => passwordInput.current?.focus());
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (loading) return;
    setError("");
    setLoading(true);
    let tokens: LoginTokens;
    try {
      if (challenge) {
        tokens = await submit<LoginTokens>("/api/v1/auth/2fa/challenge", { challenge_token: challenge, code });
        setCode("");
      } else {
        const result = await submit<LoginTokens | LoginChallenge>("/api/v1/auth/login", { email, password });
        setPassword("");
        if ("two_factor_required" in result) {
          setChallenge(result.challenge_token);
          return;
        }
        tokens = result;
      }
    } catch (failure) {
      const status = axios.isAxiosError(failure) ? failure.response?.status : undefined;
      if (challenge) setCode("");
      if (status === 410 && challenge) {
        resetChallenge();
        setError("Verification expired. Enter your password to start again.");
      } else if (status === 429) {
        if (challenge) resetChallenge();
        setError("Too many verification attempts. Wait before signing in again.");
      } else if (status === 401) {
        setError(challenge ? "That code did not work. Try a new code." : "Invalid email or password.");
      } else {
        setError("Could not sign in. Try again.");
      }
      return;
    } finally {
      // Keep the form disabled while the verified session loads its profile.
      if (typeof tokens! === "undefined") setLoading(false);
    }
    try {
      setTokens(tokens.access_token, tokens.refresh_token);
      const me = await usersApi.me();
      setUser(me.data);
      router.replace("/inbox");
    } catch {
      clearAuthState();
      resetChallenge();
      setError("Could not load your account. Sign in again.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="w-full max-w-sm">
      <div className="rounded-xl border border-border bg-white p-8 shadow-sm">
        <h1 className="text-xl font-bold text-slate-900 mb-1">{challenge ? "Verify your sign-in" : "Welcome back"}</h1>
        <p id="sign-in-instructions" className="text-sm text-muted mb-6">
          {challenge
            ? useRecoveryCode
              ? "Enter one of the recovery codes you saved."
              : "Enter the six-digit code from your authenticator app."
            : "Sign in to your CRM workspace"}
        </p>

        <form onSubmit={handleSubmit} className="flex flex-col gap-4">
          {challenge ? (
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="verification-code">{useRecoveryCode ? "Recovery code" : "Authenticator code"}</Label>
              <Input
                ref={codeInput}
                id="verification-code"
                autoComplete={useRecoveryCode ? "off" : "one-time-code"}
                inputMode={useRecoveryCode ? "text" : "numeric"}
                pattern={useRecoveryCode ? undefined : "[0-9]{6}"}
                maxLength={useRecoveryCode ? 32 : 6}
                aria-describedby={error ? "sign-in-instructions sign-in-error" : "sign-in-instructions"}
                spellCheck={false}
                required
                disabled={loading}
                value={code}
                onChange={(e) => setCode(e.target.value)}
              />
            </div>
          ) : (
            <>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="email">Email</Label>
                <Input
                  id="email"
                  type="email"
                  autoComplete="email"
                  required
                  disabled={loading}
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                />
              </div>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor="password">Password</Label>
                <Input
                  ref={passwordInput}
                  id="password"
                  type="password"
                  autoComplete="current-password"
                  required
                  disabled={loading}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                />
              </div>
            </>
          )}
          {error && <p id="sign-in-error" role="alert" className="text-sm text-danger">{error}</p>}
          <Button type="submit" loading={loading} className="w-full mt-1">
            {challenge ? "Verify and sign in" : "Sign in"}
          </Button>
          {challenge && (
            <div className="flex flex-wrap justify-between gap-x-3 gap-y-2">
              <Button variant="ghost" size="sm" type="button" disabled={loading} onClick={() => {
                setUseRecoveryCode(!useRecoveryCode);
                setCode("");
                setError("");
              }}>
                {useRecoveryCode ? "Use authenticator app" : "Use a recovery code"}
              </Button>
              <Button variant="ghost" size="sm" type="button" disabled={loading} onClick={() => {
                resetChallenge();
                setError("");
              }}>
                Back
              </Button>
            </div>
          )}
        </form>
      </div>
    </div>
  );
}

