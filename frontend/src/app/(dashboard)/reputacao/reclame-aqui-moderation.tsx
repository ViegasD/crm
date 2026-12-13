"use client";

import { useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input, Select, Textarea } from "@/components/ui/form";
import { reputationApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import type { ModerationRequest, ProviderModeration, Review } from "@/types/reputation";
import { ModerationDestination } from "./moderation-destination";

const pendingStatus = new Set(["sending", "submitted", "uncertain"]);
const evidenceFormats = ".pdf,.png,.jpg,.jpeg,.gif,.doc,.docx,.xls,.xlsx,.csv,.mp3,.wma,.ogg,.aac";
const maxEvidenceBytes = 1_000_000;
const labels: Record<ModerationRequest["status"], string> = {
  sending: "Enviando solicitação",
  submitted: "Envio recebido pelo Reclame AQUI",
  uncertain: "Envio a confirmar",
  observed: "Solicitação localizada no Reclame AQUI",
  rejected: "Envio recusado",
  not_seen_confirmed: "Ausência confirmada pela equipe",
};
const date = new Intl.DateTimeFormat("pt-BR", {dateStyle: "short", timeStyle: "short"});

export function ReclameAquiModeration({ workspaceId, review, canReview }: {
  workspaceId: string; review: Review; canReview: boolean;
}) {
  const [local, setLocal] = useState<ModerationRequest>();
  const [provider, setProvider] = useState<ProviderModeration | null>();
  const [eligible, setEligible] = useState<boolean>();
  const [requestId, setRequestId] = useState<string>();
  const [reason, setReason] = useState("1");
  const [destinationInvalid, setDestinationInvalid] = useState(false);
  const evidenceInput = useRef<HTMLInputElement>(null);
  const [evidence, setEvidence] = useState<File>();
  const [evidenceError, setEvidenceError] = useState("");
  const [confirmAbsent, setConfirmAbsent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const current = local ?? review.moderationRequest;
  const remote = provider === undefined ? review.complaint?.moderation : provider;
  const canRequest = eligible ?? review.complaint?.canRequestModeration;
  const pending = current ? pendingStatus.has(current.status) : false;

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    try { await action(); }
    catch (error) { setError(flowError(error, "Não foi possível concluir a ação. Confira o pedido antes de repetir.")); }
    finally { setBusy(false); }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!requestId || evidenceError) return;
    const fields = new FormData(event.currentTarget);
    const destination = String(fields.get("company") ?? "");
    if (fields.get("company_query") && !destination) {
      setDestinationInvalid(true);
      return;
    }
    void run(async () => {
      const { data } = await reputationApi.requestModeration(workspaceId, review.id, {
        request_id: requestId, reason: reason === "1" ? 1 : Number(fields.get("code")),
        message: String(fields.get("message") ?? ""), migrate_to: destination || null,
      }, evidence);
      setLocal(data);
      setRequestId(undefined);
      setEvidence(undefined);
    });
  }

  function check() {
    if (!current) return;
    void run(async () => {
      const { data } = await reputationApi.checkModeration(workspaceId, review.id, current.requestId, confirmAbsent);
      setLocal(data);
      if (data.provider !== undefined) setProvider(data.provider);
      if (data.canRequest !== undefined) setEligible(data.canRequest);
      setConfirmAbsent(false);
    });
  }

  function refreshProvider() {
    if (current && canReview) {
      check();
      return;
    }
    void run(async () => {
      const { data } = await reputationApi.detail(workspaceId, review.id);
      if (!data.complaint) throw new Error("Não foi possível consultar a reclamação.");
      setProvider(data.complaint.moderation);
      setEligible(data.complaint.canRequestModeration);
    });
  }

  return <section aria-label="Moderação no Reclame AQUI" className="space-y-2 border-t border-border pt-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="text-sm font-semibold">Moderação</h3>
      {canReview && canRequest && !pending && !requestId && <Button type="button" size="sm" variant="outline"
        disabled={busy} onClick={() => { setError(""); setRequestId(crypto.randomUUID()); }}>
        Solicitar moderação
      </Button>}
    </div>
    {current && <p role="status" className="text-sm">{labels[current.status]}</p>}
    {current?.hasEvidence && <p className="text-xs text-muted">Evidência incluída no pedido.</p>}
    {current?.status === "rejected" && <p className="text-xs text-muted">
      {current.failureCode === "hugme_access_denied" ? "Confira a permissão de escrita da licença."
        : current.failureCode === "hugme_rate_limited" ? "Aguarde o limite do provedor antes de tentar novamente."
        : "Confira a disponibilidade e o motivo do pedido no provedor."}
    </p>}
    {remote && <div className="space-y-1 text-xs text-muted">
      <p className="[overflow-wrap:anywhere]">{remote.status || "Registro no Reclame AQUI"}{remote.reason ? " · " + remote.reason : ""}</p>
      {remote.respondedAt && <p>Última resposta em {date.format(new Date(remote.respondedAt))}</p>}
    </div>}
    {!current && !remote && !canRequest && <p className="text-xs text-muted">Pedido indisponível no provedor.</p>}
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {!pending && (current || remote) && <Button type="button" size="sm" variant="ghost" loading={busy}
      onClick={refreshProvider}>Atualizar andamento</Button>}
    {canReview && pending && <div className="space-y-2">
      {current?.status === "uncertain" && <label className="flex items-start gap-2 text-xs">
        <input type="checkbox" className="mt-0.5" checked={confirmAbsent} disabled={busy}
          onChange={(event) => setConfirmAbsent(event.target.checked)} />
        Conferi no portal do Reclame AQUI que este pedido não foi recebido.
      </label>}
      <Button type="button" size="sm" variant="outline" loading={busy} onClick={check}>
        {confirmAbsent ? "Registrar conferência" : "Consultar andamento"}
      </Button>
    </div>}
    {requestId && <form aria-label="Novo pedido de moderação" className="grid max-w-xl gap-3 rounded-md bg-surface-2 p-3 text-sm"
      onSubmit={submit}>
      <label className="grid gap-1">Motivo<Select value={reason} disabled={busy} onChange={(event) => {
        setReason(event.target.value); setDestinationInvalid(false);
      }}>
        <option value="1">Reclamação de outra empresa</option>
        <option value="other">Outro motivo da licença</option>
      </Select></label>
      {reason === "other" && <label className="grid gap-1">Código do motivo<Input name="code" type="number"
        min={2} max={9999} required disabled={busy} /></label>}
      {reason === "1" && <ModerationDestination workspaceId={workspaceId} reviewId={review.id} disabled={busy}
        invalid={destinationInvalid} onChange={() => setDestinationInvalid(false)} />}
      <label className="grid gap-1">Justificativa<Textarea name="message" rows={3} maxLength={2000} required disabled={busy} /></label>
      <div className="grid gap-1">
        <label className="grid gap-1">Anexo de evidência
          <Input type="file" ref={evidenceInput} accept={evidenceFormats} disabled={busy}
            className="file:mr-2 file:rounded file:border-0 file:bg-surface-2 file:px-2 file:py-1 file:text-xs file:font-medium"
            aria-invalid={Boolean(evidenceError)} aria-describedby={`evidence-hint-${review.id}`}
            onChange={(event) => {
              const file = event.target.files?.[0];
              setEvidenceError("");
              setEvidence(undefined);
              if (!file) return;
              const extension = file.name.toLowerCase().match(/\.[a-z0-9]+$/)?.[0];
              if (!file.size || file.size > maxEvidenceBytes || !extension || !evidenceFormats.split(",").includes(extension)) {
                setEvidenceError(!file.size ? "Selecione um arquivo com conteúdo."
                  : file.size > maxEvidenceBytes ? "A evidência deve ter até 1 MB." : "Selecione um formato aceito.");
                return;
              }
              setEvidence(file);
            }} />
        </label>
        <p id={`evidence-hint-${review.id}`} className="text-xs text-muted">Opcional. Um documento, imagem ou áudio de até 1 MB.</p>
        {evidenceError && <p role="alert" className="text-xs text-danger">{evidenceError}</p>}
        {(evidence || evidenceError) && <Button size="sm" type="button" variant="ghost" className="w-fit" disabled={busy}
          onClick={() => {
            if (evidenceInput.current) evidenceInput.current.value = "";
            setEvidence(undefined);
            setEvidenceError("");
          }}>Remover anexo</Button>}
      </div>
      <label className="flex items-start gap-2">
        <input type="checkbox" className="mt-1" required disabled={busy} />
        Revisei os dados e autorizo enviar o pedido ao Reclame AQUI.
      </label>
      <div className="flex flex-wrap gap-2">
        <Button size="sm" type="submit" loading={busy} disabled={Boolean(evidenceError)}>Enviar pedido</Button>
        <Button size="sm" type="button" variant="ghost" disabled={busy}
          onClick={() => {
            setError(""); setRequestId(undefined); setEvidence(undefined); setEvidenceError(""); setDestinationInvalid(false);
          }}>Cancelar</Button>
      </div>
    </form>}
  </section>;
}
