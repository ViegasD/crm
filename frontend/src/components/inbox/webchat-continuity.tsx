"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/form";
import api from "@/lib/api";
import { flowError } from "@/lib/flow-errors";

type Site = { id: string; displayName: string };
type Related = { conversationId: string; channel: "whatsapp" | "live_chat" };

export function WebchatContinuity({ workspaceId, conversationId, mayInvite }: {
  workspaceId: string; conversationId: string; mayInvite: boolean;
}) {
  const base = `/api/v1/workspaces/${workspaceId}/conversations/${conversationId}/webchat-continuity`;
  const [sites, setSites] = useState<Site[]>([]);
  const [linked, setLinked] = useState<Related | null>(null);
  const [selected, setSelected] = useState("");
  const [show, setShow] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [queuedUntil, setQueuedUntil] = useState("");

  useEffect(() => {
    const abort = new AbortController();
    void api.get<Related | null>(base + "/linked", { signal: abort.signal })
      .then(({ data }) => { if (!abort.signal.aborted) setLinked(data); })
      .catch(() => undefined);
    return () => abort.abort();
  }, [base]);

  async function prepare() {
    setError("");
    setBusy(true);
    setShow(true);
    try {
      const { data } = await api.get<Site[]>(base + "/sites");
      setSites(data);
      setSelected(data.length === 1 ? data[0].id : "");
    } catch (reason) { setError(flowError(reason, "Não foi possível consultar os chats do site.")); }
    finally { setBusy(false); }
  }

  async function send() {
    setBusy(true);
    setError("");
    try {
      const { data } = await api.post<{ expiresAt: string }>(base, { site_id: selected });
      setQueuedUntil(data.expiresAt);
      setSites([]);
      setShow(false);
    } catch (reason) { setError(flowError(reason, "Não foi possível enfileirar o convite.")); }
    finally { setBusy(false); }
  }

  if (!mayInvite && !linked) return null;
  return <section aria-label="Continuidade do atendimento" className="space-y-2 border-b border-border p-4 text-sm">
    <h2 className="font-semibold">Continuar no chat</h2>
    {linked ? <Link className="text-primary hover:underline" href={`/inbox?conv=${linked.conversationId}`}>
      {linked.channel === "whatsapp" ? "Abrir atendimento original" : "Abrir atendimento no chat do site"}
    </Link> : queuedUntil ? <p role="status" className="text-muted">Convite na fila. Veja o envio na conversa. O convite vence às {
      new Date(queuedUntil).toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" })
    }.</p> : !show ? <Button size="sm" variant="outline" onClick={() => void prepare()}>
      Preparar convite
    </Button> : <>
      {busy && !sites.length && <p role="status" className="text-xs text-muted">Consultando chats…</p>}
      {!busy && !error && !sites.length && <p className="text-xs text-muted">Nenhum chat disponível para este atendimento. Confira a janela do WhatsApp, os chats ativos e os convites anteriores.</p>}
      {sites.length > 0 && <>
        <label className="grid gap-1">Chat de destino
          <Select value={selected} onChange={(event) => setSelected(event.target.value)}>
            <option value="">Selecione um chat</option>
            {sites.map((item) => <option key={item.id} value={item.id}>{item.displayName}</option>)}
          </Select>
        </label>
        <p className="text-xs text-muted">O cliente recebe um link de uso único. Ele começa uma sessão com as próximas mensagens.</p>
        <Button size="sm" loading={busy} disabled={!selected} onClick={() => void send()}>Enviar convite pelo WhatsApp</Button>
      </>}
      <Button size="sm" variant="ghost" disabled={busy} onClick={() => { setShow(false); setError(""); }}>Voltar</Button>
    </>}
    {error && <p role="alert" className="text-danger">{error}</p>}
  </section>;
}
