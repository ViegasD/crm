"use client";

import { FileSearch, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import api from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import type { Attachment } from "@/types/conversation";

type Kind = "transcript" | "image_summary" | "document_summary";
type Availability = { available: boolean; kind: Kind; maxBytes: number };
type Analysis = { id: string; kind: Kind; model: string; text: string };

export type AssistMediaProps = {
  workspaceId: string;
  conversationId: string;
  messageId: string;
  attachmentIndex: number;
  attachment: Attachment;
};

const titles: Record<Kind, string> = {
  transcript: "Transcrição para revisão",
  image_summary: "Descrição da imagem para revisão",
  document_summary: "Resumo do documento para revisão",
};

const actions: Record<Kind, string> = {
  transcript: "Transcrever áudio",
  image_summary: "Analisar imagem",
  document_summary: "Resumir PDF",
};

export function AssistMedia(props: AssistMediaProps) {
  const { workspaceId, conversationId, messageId, attachmentIndex, attachment } = props;
  if (attachment.ready !== true || !attachment.key?.startsWith(`${workspaceId}/${messageId}/${attachmentIndex}-`) ||
      !/\.(wav|mp3|ogg|oga|opus|jpe?g|png|webp|pdf)$/i.test(attachment.key)) return null;
  const path = `/api/v1/workspaces/${workspaceId}/conversations/${conversationId}/messages/${messageId}/attachments/${attachmentIndex}/assist`;
  return <MediaReview key={path + attachment.key} path={path} />;
}

function MediaReview({ path }: { path: string }) {
  const panelId = useId();
  const headingId = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const activeRequest = useRef<AbortController | null>(null);
  const [open, setOpen] = useState(false);
  const [policy, setPolicy] = useState<Availability | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [analysis, setAnalysis] = useState<Analysis | null>(null);
  const [pending, setPending] = useState<"check" | "analyze" | null>(null);
  const [error, setError] = useState("");

  useEffect(() => () => activeRequest.current?.abort(), []);

  async function showPanel() {
    setOpen(true);
    setPending("check");
    setError("");
    const controller = new AbortController();
    activeRequest.current = controller;
    try {
      const result = await api.get<Availability>(path, { signal: controller.signal });
      if (!controller.signal.aborted) setPolicy(result.data);
    } catch (problem) {
      if (!controller.signal.aborted) setError(flowError(problem, "Não foi possível verificar este anexo."));
    } finally {
      if (!controller.signal.aborted) setPending(null);
    }
  }

  function closePanel() {
    activeRequest.current?.abort();
    setPending(null);
    setConfirmed(false);
    setPolicy(null);
    setAnalysis(null);
    setError("");
    setOpen(false);
    trigger.current?.focus();
  }

  async function requestAnalysis() {
    if (!confirmed || !policy?.available || pending) return;
    setConfirmed(false);
    setPending("analyze");
    setError("");
    const controller = new AbortController();
    activeRequest.current = controller;
    try {
      const result = await api.post<Analysis>(path, { confirm_unredacted_upload: true }, { signal: controller.signal });
      if (!controller.signal.aborted) setAnalysis(result.data);
    } catch (problem) {
      if (!controller.signal.aborted) setError(flowError(problem, "Não foi possível analisar o anexo."));
    } finally {
      if (!controller.signal.aborted) setPending(null);
    }
  }

  return (
    <div className="mt-2 min-w-0 text-slate-900">
      <Button
        ref={trigger}
        type="button"
        variant="outline"
        size="sm"
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        onClick={open ? closePanel : showPanel}
      >
        <FileSearch className="h-4 w-4" aria-hidden="true" />
        Analisar anexo
      </Button>
      {open && (
        <section id={panelId} aria-labelledby={headingId} aria-busy={pending !== null}
          className="mt-2 grid w-full max-w-md gap-3 rounded-lg border border-border bg-white p-3 text-sm">
          <div className="flex items-center justify-between gap-2">
            <h3 id={headingId} className="font-semibold">
              {analysis ? titles[analysis.kind] : "Análise do anexo"}
            </h3>
            <Button type="button" variant="ghost" size="icon" aria-label="Fechar análise" onClick={closePanel}>
              <X className="h-4 w-4" aria-hidden="true" />
            </Button>
          </div>
          {pending && <p role="status" className="text-slate-600">
            {pending === "check" ? "Verificando disponibilidade…" : "Aguardando a análise…"}
          </p>}
          {error && <p role="alert" className="text-danger">{error}</p>}
          {policy && !policy.available && (
            <p className="text-slate-700">O espaço de trabalho ainda não autorizou este tipo de mídia.</p>
          )}
          {policy?.available && !analysis && !pending && (
            <>
              <label className="flex items-start gap-2 leading-5">
                <input type="checkbox" className="mt-1 h-4 w-4 shrink-0 accent-primary"
                  checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)} />
                <span>Autorizo o envio deste anexo original à OpenAI, inclusive dados pessoais presentes no arquivo.</span>
              </label>
              <Button type="button" size="sm" disabled={!confirmed} className="justify-self-start" onClick={requestAnalysis}>
                {actions[policy.kind]}
              </Button>
            </>
          )}
          {analysis && (
            <>
              <p className="text-xs leading-5 text-slate-600">Gerado por {analysis.model}. Confira o conteúdo com o anexo original.</p>
              <div tabIndex={0} aria-label="Resultado da análise"
                className="max-h-56 overflow-auto whitespace-pre-wrap break-words rounded-md bg-slate-50 p-3 leading-6">
                {analysis.text}
              </div>
            </>
          )}
        </section>
      )}
    </div>
  );
}
