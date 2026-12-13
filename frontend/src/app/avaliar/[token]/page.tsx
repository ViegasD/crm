"use client";

import { useParams } from "next/navigation";
import { useEffect, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/form";

const apiBase = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8001";

export default function SurveyPage() {
  const { token } = useParams<{ token: string }>();
  const endpoint = `${apiBase}/api/v1/public/csat/${encodeURIComponent(token)}`;
  const [phase, setPhase] = useState<"loading" | "ready" | "done" | "expired" | "error">("loading");
  const [score, setScore] = useState(0);
  const [feedback, setFeedback] = useState("");
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const abort = new AbortController();
    if (!/^[A-Za-z0-9_-]{32}$/.test(token)) {
      setPhase("expired");
      return;
    }
    void fetch(endpoint, { cache: "no-store", signal: abort.signal })
      .then(async (response) => {
        if (response.status === 404) {
          setPhase("expired");
        } else if (!response.ok) {
          setPhase("error");
        } else {
          const state = await response.json();
          setPhase(state.already_responded ? "done" : "ready");
        }
      }).catch(() => { if (!abort.signal.aborted) setPhase("error"); });
    return () => abort.abort();
  }, [endpoint, token]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !score) return;
    setBusy(true);
    setFailed(false);
    try {
      const response = await fetch(endpoint, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ score, feedback: feedback.trim() || null }),
      });
      if (response.ok) setPhase("done");
      else if (response.status === 400) setPhase("expired");
      else setFailed(true);
    } catch { setFailed(true); }
    finally { setBusy(false); }
  }

  return <main className="mx-auto flex min-h-dvh max-w-lg flex-col justify-center gap-5 px-5 py-8">
    <section className="space-y-5 rounded-xl border border-border bg-white p-5 sm:p-7">
      <h1 className="text-xl font-semibold text-slate-900">Avalie seu atendimento</h1>
      {phase === "loading" && <p role="status" className="text-sm text-muted">Carregando avaliação…</p>}
      {phase === "expired" && <p className="text-sm text-muted">Este link de avaliação está indisponível.</p>}
      {phase === "error" && <div className="space-y-3">
        <p role="alert" className="text-sm text-danger">Não foi possível carregar a avaliação.</p>
        <Button variant="outline" size="sm" onClick={() => window.location.reload()}>Tentar novamente</Button>
      </div>}
      {phase === "done" && <p role="status" className="text-sm">Sua avaliação foi registrada. Obrigado!</p>}
      {phase === "ready" && <form onSubmit={submit} className="grid gap-5">
        <fieldset className="space-y-2">
          <legend className="text-sm font-medium">Que nota você dá ao atendimento?</legend>
          <div className="grid grid-cols-5 gap-2">
            {[1, 2, 3, 4, 5].map((value) => <label key={value} className="cursor-pointer">
              <input type="radio" name="score" value={value} checked={score === value} onChange={() => setScore(value)}
                className="peer sr-only" required />
              <span className="flex min-h-11 items-center justify-center rounded-md border border-border text-sm
                peer-checked:border-primary peer-checked:text-primary peer-focus-visible:outline peer-focus-visible:outline-2 peer-focus-visible:outline-primary">
                {value}
              </span>
            </label>)}
          </div>
          <div className="flex justify-between gap-2 text-xs text-muted"><span>Muito ruim</span><span>Muito bom</span></div>
        </fieldset>
        <label className="grid gap-2 text-sm">Comentário (opcional)
          <Textarea rows={3} maxLength={1200} value={feedback} onChange={(event) => setFeedback(event.target.value)} />
        </label>
        {failed && <p role="alert" className="text-sm text-danger">Não foi possível registrar sua avaliação. Tente novamente.</p>}
        <Button type="submit" loading={busy} disabled={!score}>Enviar avaliação</Button>
      </form>}
    </section>
  </main>;
}
