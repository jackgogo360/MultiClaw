import { useState, useRef, useEffect } from "react";
import { useAuth } from "@/lib/auth-context-store";
import { MultiClawLogo, ShieldIcon, LayersIcon, SparklesIcon } from "@/components/ui/Icons";

function getErrorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

export function LoginOverlay() {
  const { isAuthenticated, isLoading, sendCode, login, reauthEmailHint } = useAuth();
  const [step, setStep] = useState<"email" | "code">("email");
  const [email, setEmail] = useState(() => reauthEmailHint ?? "");
  const [code, setCode] = useState(["", "", "", "", "", ""]);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const [resendSeconds, setResendSeconds] = useState(0);
  const inputRefs = useRef<(HTMLInputElement | null)[]>([]);

  useEffect(() => {
    if (resendSeconds <= 0) return;
    const t = setInterval(() => setResendSeconds((s) => s - 1), 1000);
    return () => clearInterval(t);
  }, [resendSeconds]);

  if (isLoading) return null;
  if (isAuthenticated) return null;

  const handleSendCode = async () => {
    setError("");
    if (!email.includes("@")) {
      setError("Please enter a valid email");
      return;
    }
    setSending(true);
    try {
      await sendCode(email);
      setStep("code");
      setResendSeconds(60);
      setTimeout(() => inputRefs.current[0]?.focus(), 100);
    } catch (error: unknown) {
      setError(getErrorMessage(error, "Failed to send code."));
    } finally {
      setSending(false);
    }
  };

  const handleCodeInput = (idx: number, value: string) => {
    const digit = value.replace(/\D/g, "").slice(-1);
    const next = [...code];
    next[idx] = digit;
    setCode(next);
    if (digit && idx < 5) inputRefs.current[idx + 1]?.focus();
  };

  const handleCodeKeyDown = (idx: number, e: React.KeyboardEvent) => {
    if (e.key === "Backspace" && !code[idx] && idx > 0) {
      inputRefs.current[idx - 1]?.focus();
    }
    if (e.key === "Enter") handleVerify();
  };

  const handlePaste = (e: React.ClipboardEvent) => {
    e.preventDefault();
    const pasted = e.clipboardData.getData("text").replace(/\D/g, "").slice(0, 6);
    const next = [...code];
    pasted.split("").forEach((d, i) => (next[i] = d));
    setCode(next);
    if (pasted.length === 6) {
      setTimeout(() => handleVerifyWith(next.join("")), 50);
    }
  };

  const handleVerify = () => handleVerifyWith(code.join(""));

  const handleVerifyWith = async (codeStr: string) => {
    if (codeStr.length !== 6) {
      setError("Please enter the 6-digit code");
      return;
    }
    setVerifying(true);
    setError("");
    try {
      await login(email, codeStr);
    } catch (error: unknown) {
      setError(getErrorMessage(error, "Failed to verify code."));
    } finally {
      setVerifying(false);
    }
  };

  const handleResend = async () => {
    if (resendSeconds > 0) return;
    setError("");
    try {
      await sendCode(email);
      setResendSeconds(60);
      setCode(["", "", "", "", "", ""]);
      inputRefs.current[0]?.focus();
    } catch (error: unknown) {
      setError(getErrorMessage(error, "Failed to resend code."));
    }
  };

  return (
    <div className="studio-ambient fixed inset-0 z-50 flex items-center justify-center px-4 py-8">
      <div className="w-full max-w-[430px] rounded-2xl border border-border-strong bg-surface/95 p-8 text-foreground shadow-[0_28px_90px_rgba(0,0,0,0.65)] backdrop-blur-xl">
        <div className="mb-6 flex flex-col items-center text-center">
          <div className="mb-3 flex h-12 w-12 items-center justify-center rounded-2xl border border-accent/35 bg-accent/10 shadow-[0_0_24px_rgba(223,180,92,0.14)]">
            <MultiClawLogo size={30} />
          </div>
          <h2 className="text-xl font-semibold tracking-tight text-foreground">MultiClaw</h2>
          <p className="mt-1 text-xs font-medium uppercase tracking-[0.14em] text-muted-foreground">
            Sign in to continue
          </p>
        </div>

        <div className="mb-6 flex items-center justify-center gap-2 text-[11px]">
          <span
            className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 ${
              step === "email"
                ? "border-accent/45 bg-accent/12 text-accent font-medium"
                : "border-border bg-input text-muted-foreground"
            }`}
          >
            <span>1.</span> Email
          </span>
          <span className="h-px w-5 bg-border" />
          <span
            className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 ${
              step === "code"
                ? "border-accent/45 bg-accent/12 text-accent font-medium"
                : "border-border bg-input text-muted-foreground"
            }`}
          >
            <span>2.</span> 6-Digit Code
          </span>
        </div>

        {step === "email" ? (
          <div className="space-y-3.5">
            <div>
              <label className="mb-1.5 block text-xs font-medium text-muted-foreground">
                Workspace Email
              </label>
              <input
                type="email"
                className="w-full rounded-xl border border-border-strong bg-input px-3.5 py-2.5 text-sm text-foreground placeholder:text-muted-foreground/60 outline-none transition-colors focus:border-accent"
                placeholder="hello@example.com"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && handleSendCode()}
                autoFocus
              />
            </div>
            <button
              className="w-full rounded-xl bg-accent py-2.5 text-sm font-semibold text-background shadow-sm transition-all hover:brightness-110 disabled:opacity-40"
              onClick={handleSendCode}
              disabled={sending}
            >
              {sending ? "Sending..." : "Send Code"}
            </button>
            {error && (
              <p role="alert" className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-center text-xs text-danger">
                {error}
              </p>
            )}
          </div>
        ) : (
          <div className="space-y-4">
            <p className="text-center text-sm text-muted-foreground">
              Sent to <strong className="text-foreground">{email}</strong>
            </p>
            <div className="flex justify-center gap-2" onPaste={handlePaste}>
              {code.map((d, i) => (
                <input
                  key={i}
                  ref={(el) => { inputRefs.current[i] = el; }}
                  className="h-[52px] w-[46px] rounded-xl border border-border-strong bg-input text-center font-mono text-xl font-semibold text-foreground outline-none transition-colors focus:border-accent focus:bg-elevated"
                  maxLength={1}
                  inputMode="numeric"
                  pattern="[0-9]"
                  value={d}
                  onChange={(e) => handleCodeInput(i, e.target.value)}
                  onKeyDown={(e) => handleCodeKeyDown(i, e)}
                />
              ))}
            </div>
            <button
              className="w-full rounded-xl bg-accent py-2.5 text-sm font-semibold text-background shadow-sm transition-all hover:brightness-110 disabled:opacity-40"
              onClick={handleVerify}
              disabled={verifying}
            >
              {verifying ? "Verifying..." : "Verify"}
            </button>
            {error && (
              <p role="alert" className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-center text-xs text-danger">
                {error}
              </p>
            )}
            <div className="flex items-center justify-between pt-1 text-xs text-muted-foreground">
              <button
                type="button"
                className="hover:text-accent hover:underline"
                onClick={() => { setStep("email"); setError(""); }}
              >
                &larr; Use a different email
              </button>
              <button
                type="button"
                disabled={resendSeconds > 0}
                className={resendSeconds > 0 ? "cursor-not-allowed opacity-50" : "text-accent hover:underline"}
                onClick={handleResend}
              >
                {resendSeconds > 0 ? `Resend code (${resendSeconds}s)` : "Resend code"}
              </button>
            </div>
          </div>
        )}

        <div className="mt-7 grid grid-cols-3 gap-2 border-t border-border pt-4 text-[11px] text-muted-foreground">
          <div className="flex items-center gap-1.5">
            <LayersIcon size={12} className="text-accent" />
            <span className="truncate">Durable Plans</span>
          </div>
          <div className="flex items-center gap-1.5">
            <SparklesIcon size={12} className="text-accent" />
            <span className="truncate">Hybrid RAG</span>
          </div>
          <div className="flex items-center gap-1.5">
            <ShieldIcon size={12} className="text-accent" />
            <span className="truncate">Sandboxed</span>
          </div>
        </div>
      </div>
    </div>
  );
}
