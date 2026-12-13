"use client";

import { useEffect, useState } from "react";
import { isAxiosError } from "axios";
import { Button } from "@/components/ui/button";
import api from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { useAuthStore } from "@/stores/auth-store";
import { CampaignDraft, type Campaign, type Channel } from "./campaign-draft";

interface CampaignDetail extends Campaign {
  templateName: string;
  approvedMessage: string;
  recipients: { id: string; name: string; lastFour: string; status: string; error?: string | null }[];
}

const campaignStatus: Record<Campaign["status"], string> = {
  draft: "Rascunho", queued: "Envio confirmado", cancelled: "Cancelada",
};

const status: Record<string, string> = {
  draft: "Rascunho", queued: "Na fila", cancelled: "Cancelada", sent: "Enviada",
  delivered: "Entregue", read: "Lida", failed: "Falhou", unknown: "Envio sem confirmação",
};

export default function CampaignsPage() {
  const workspace = useAuthStore((state) => state.currentWorkspace?.id);
  return workspace ? <Campaigns key={workspace} base={"/api/v1/workspaces/" + workspace + "/campaigns"} /> : null;
}

function Campaigns({ base }: { base: string }) {
  const [channels, setChannels] = useState<Channel[]>([]);
  const [campaigns, setCampaigns] = useState<Campaign[] | null>(null);
  const [creating, setCreating] = useState(false);
  const [detail, setDetail] = useState<CampaignDetail | null>(null);
  const [confirm, setConfirm] = useState<"launch" | "cancel" | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    Promise.all([api.get<Channel[]>(base + "/channels", options), api.get<Campaign[]>(base, options)])
      .then(([channels, campaigns]) => { setChannels(channels.data); setCampaigns(campaigns.data); })
      .catch((error) => {
        if (controller.signal.aborted) return;
        setError(isAxiosError(error) && error.response?.status === 403
          ? "Campanhas estão disponíveis para administradores e supervisores."
          : "Não foi possível carregar as campanhas.");
      });
    return () => controller.abort();
  }, [base]);

  async function loadDetail(id: string) {
    setBusy(true);
    setError("");
    setConfirm(null);
    try {
      const { data } = await api.get<CampaignDetail>(base + "/" + id);
      setDetail(data);
    } catch (error) {
      setError(flowError(error, "Não foi possível carregar a campanha."));
    } finally { setBusy(false); }
  }

  async function act() {
    if (!detail || !confirm) return;
    setBusy(true);
    setError("");
    try {
      const { data } = await api.post<Campaign>(base + "/" + detail.id + "/" + confirm, { confirmed: true });
      setCampaigns((current) => current?.map((row) => row.id === data.id ? data : row) ?? []);
      await loadDetail(data.id);
    } catch (error) {
      setError(flowError(error, "Não foi possível atualizar a campanha."));
    } finally { setBusy(false); }
  }

  return <div className="flex h-full min-w-0 flex-col">
    <header className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-white px-4 py-3 sm:px-6">
      <h1 className="text-base font-semibold">Campanhas WhatsApp</h1>
      {!!channels.length && <Button size="sm" variant="outline" aria-expanded={creating} onClick={() => {
        setCreating(!creating);
        setDetail(null);
        setConfirm(null);
      }}>{creating ? "Ver campanhas" : "Nova campanha"}</Button>}
    </header>
    <div className="flex-1 overflow-y-auto px-4 py-5 sm:px-6">
      <div className="mx-auto grid max-w-5xl gap-4">
        {error && <p role="alert" className="text-sm text-danger">{error}</p>}
        {!campaigns && !error && <p role="status" className="text-sm text-muted">Carregando campanhas…</p>}
        {campaigns && !channels.length && <p className="text-sm text-muted">Conecte um WhatsApp oficial para criar campanhas.</p>}
        {creating ? <CampaignDraft base={base} channels={channels} onSaved={(draft) => {
          setCampaigns((current) => [draft, ...(current ?? [])]);
          setCreating(false);
          void loadDetail(draft.id);
        }} /> : <>
          {campaigns?.length === 0 && !!channels.length && <p className="text-sm text-muted">Nenhuma campanha criada.</p>}
          {!!campaigns?.length && <ul className="divide-y divide-border rounded-lg border border-border bg-white">
            {campaigns.map((row) => <li key={row.id}>
              <button type="button" disabled={busy} onClick={() => void loadDetail(row.id)}
                aria-expanded={detail?.id === row.id} className="flex w-full flex-wrap justify-between gap-2 px-3 py-2.5 text-left text-sm hover:bg-surface-2">
                <span className="break-words font-medium">{row.name}</span>
                <span className="text-muted">{campaignStatus[row.status]} · {row.recipientCount}</span>
              </button>
            </li>)}
          </ul>}
          {detail && <section className="grid gap-3 rounded-lg border border-border bg-white p-4" aria-label="Detalhes da campanha">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0 space-y-1">
                <h2 className="break-words text-sm font-semibold">{detail.name}</h2>
                <p className="break-words text-xs text-muted">
                  {detail.templateName} · {detail.recipientCount} {detail.recipientCount === 1 ? "destinatário" : "destinatários"}
                </p>
              </div>
              <Button size="sm" variant="outline" disabled={busy} onClick={() => void loadDetail(detail.id)}>Atualizar status</Button>
            </div>
            <p aria-label="Mensagem da campanha" className="whitespace-pre-wrap break-words rounded-md bg-surface-2 p-3 text-sm">{detail.approvedMessage}</p>
            <ul className="divide-y divide-border border-y border-border">
              {detail.recipients.map((recipient) => <li key={recipient.id} className="flex flex-wrap justify-between gap-1 py-2 text-sm">
                <span className="break-words">{recipient.name} · {recipient.lastFour}</span>
                <span className="text-muted">
                  {status[recipient.status] ?? "A verificar"}
                  {recipient.error && <span className="block text-xs">{recipient.error}</span>}
                </span>
              </li>)}
            </ul>
            {!confirm && detail.status !== "cancelled" &&
              <div className="flex flex-wrap gap-2">
                {detail.status === "draft" && <Button size="sm" disabled={busy || detail.recipients.length !== detail.recipientCount}
                  onClick={() => setConfirm("launch")}>Revisar envio</Button>}
                <Button size="sm" variant="outline" disabled={busy} onClick={() => setConfirm("cancel")}>Cancelar campanha</Button>
              </div>}
            {confirm && <div className="grid gap-2 rounded-md bg-surface-2 p-3 text-sm">
              <p>{confirm === "launch"
                ? "Colocar este modelo na fila para os destinatários listados?"
                : "Interromper os próximos envios desta campanha? Mensagens já aceitas pelo WhatsApp continuam no histórico."}</p>
              <div className="flex flex-wrap gap-2">
                <Button size="sm" variant="outline" disabled={busy} onClick={() => setConfirm(null)}>Voltar</Button>
                <Button size="sm" disabled={busy} onClick={() => void act()}>
                  {confirm === "launch" ? "Confirmar e enfileirar" : "Confirmar cancelamento"}
                </Button>
              </div>
            </div>}
          </section>}
        </>}
      </div>
    </div>
  </div>;
}
