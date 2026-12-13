"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/form";
import { assistApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";

type Draft = { id: string; text: string; sources: { id: string; title: string }[] };

export function AssistComposer({ workspaceId, conversationId, canUse, onUse }: {
  workspaceId: string; conversationId: string; canUse: (note: boolean) => boolean;
  onUse: (text: string, note: boolean) => void;
}) {
  const [kind, setKind] = useState<"reply" | "summary">("reply");
  const [draft, setDraft] = useState<Draft | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function generate(next: typeof kind) {
    setBusy(true);
    setError("");
    setDraft(null);
    setKind(next);
    try {
      const { data } = await assistApi.draft(workspaceId, conversationId, next);
      setDraft(data);
    } catch (error) {
      setError(flowError(error, "Não foi possível gerar o rascunho."));
    } finally { setBusy(false); }
  }

  async function feedback(value: "used" | "dismissed") {
    if (!draft) return;
    if (value === "used" && !canUse(kind === "summary")) {
      setError("Conclua ou limpe o rascunho atual antes de trocar o modo de resposta.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      await assistApi.feedback(workspaceId, conversationId, draft.id, value);
      if (value === "used") onUse(draft.text, kind === "summary");
      setDraft(null);
    } catch {
      setError("Não foi possível registrar a revisão. Tente novamente.");
    } finally { setBusy(false); }
  }

  return <section aria-label="Assistente do atendimento" className="mb-2 grid max-h-72 gap-2 overflow-y-auto rounded-md border border-border p-3">
    <div className="flex flex-wrap gap-2">
      <Button variant="outline" size="sm" disabled={busy} onClick={() => generate("reply")}>Sugerir resposta</Button>
      <Button variant="outline" size="sm" disabled={busy} onClick={() => generate("summary")}>Resumir para a equipe</Button>
    </div>
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {busy && !draft && <p role="status" className="text-sm text-slate-600">Preparando rascunho…</p>}
    {draft && <>
      <label className="grid gap-1 text-sm font-medium">Revise o rascunho
        <Textarea rows={4} value={draft.text} onChange={(event) => setDraft({ ...draft, text: event.target.value })} />
      </label>
      {draft.sources.length > 0 && <p className="text-xs text-slate-600">Fontes da base aprovada · {draft.sources.map((source) => source.title).join(" · ")}</p>}
      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={busy || !draft.text.trim()} onClick={() => feedback("used")}>
          {kind === "summary" ? "Usar como nota interna" : "Usar na resposta"}
        </Button>
        <Button variant="ghost" size="sm" disabled={busy} onClick={() => feedback("dismissed")}>Descartar</Button>
      </div>
    </>}
  </section>;
}
