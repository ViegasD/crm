"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { FileText, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import api from "@/lib/api";

type DocumentRequest = {
  id: string;
  title: string;
  status: "pending" | "received" | "revoked" | "expired";
  receivedConversationId: string | null;
};

const label: Record<DocumentRequest["status"], string> = {
  pending: "Aguardando envio", received: "Recebido", revoked: "Revogado", expired: "Expirado",
};

export function DocumentRequests({ workspaceId, conversationId }: { workspaceId: string; conversationId: string }) {
  const [items, setItems] = useState<DocumentRequest[]>([]);
  const [error, setError] = useState(false);
  const [loading, setLoading] = useState(false);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const path = `/api/v1/workspaces/${workspaceId}/conversations/${conversationId}/document-requests`;
    api.get<{ items: DocumentRequest[] }>(path, { signal: controller.signal })
      .then(({ data }) => {
        if (!Array.isArray(data?.items)) throw new Error("Lista de documentos inválida");
        if (!controller.signal.aborted) setItems(data.items);
      })
      .catch(() => { if (!controller.signal.aborted) setError(true); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [workspaceId, conversationId, revision]);

  if (!items.length && !error) return null;
  return <section className="grid gap-2 border-b border-border px-4 py-3" aria-label="Documentos solicitados">
    <div className="flex items-center justify-between gap-2">
      <h2 className="flex items-center gap-2 text-sm font-semibold">
        <FileText className="size-4" aria-hidden /> Documentos solicitados
      </h2>
      <Button type="button" variant="ghost" size="icon" aria-label="Atualizar documentos solicitados" disabled={loading}
        onClick={() => {
          setLoading(true);
          setError(false);
          setRevision((value) => value + 1);
        }}><RefreshCw className="size-4" aria-hidden /></Button>
    </div>
    {error && <p className="text-xs text-danger" role="alert">Não foi possível consultar os documentos solicitados.</p>}
    {loading && <p className="sr-only" role="status">Atualizando documentos solicitados.</p>}
    <ul className="divide-y divide-border">
      {items.map((item) => <li key={item.id} className="grid gap-1 py-2">
        <span className="text-sm [overflow-wrap:anywhere]">{item.title}</span>
        <span className="text-xs text-slate-600">{label[item.status]}</span>
        {item.receivedConversationId && <Link href={`/inbox?conv=${item.receivedConversationId}`}
          className="w-fit text-xs font-medium text-primary underline underline-offset-2">
          Abrir atendimento do anexo
        </Link>}
      </li>)}
    </ul>
  </section>;
}
