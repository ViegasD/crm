"use client";

import { useId, useState, type FormEvent } from "react";
import { ChevronDown, Copy, Link2, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/form";
import api from "@/lib/api";
import { flowError } from "@/lib/flow-errors";

type Candidate = { conversationId: string; name: string; channel: string; channelName: string };
type Link = {
  id: string;
  targetName: string;
  targetChannel: string;
  status: "pending" | "verified" | "expired";
  sourceConfirmed: boolean;
  targetConfirmed: boolean;
  expiresAt: string;
};

const channelNames: Record<string, string> = {
  whatsapp: "WhatsApp", telegram: "Telegram", facebook: "Messenger",
  instagram: "Instagram", live_chat: "Webchat", other: "Outro canal",
};

export function channelLabel(value?: string) {
  return value ? channelNames[value] ?? value : "Canal";
}

export function IdentityLinks({ workspaceId, conversationId, resolved }: {
  workspaceId: string;
  conversationId: string;
  resolved: boolean;
}) {
  const regionId = useId();
  const path = `/api/v1/workspaces/${workspaceId}/conversations/${conversationId}/identity-links`;
  const [open, setOpen] = useState(false);
  const [links, setLinks] = useState<Link[]>([]);
  const [selection, setSelection] = useState("");
  const [query, setQuery] = useState("");
  const [candidates, setCandidates] = useState<Candidate[] | null>(null);
  const [challenge, setChallenge] = useState<{ id: string; command: string; expiresAt: string } | null>(null);
  const [revokeId, setRevokeId] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState("");

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    setFeedback("");
    try {
      await action();
    } catch (failure) {
      setError(flowError(failure, "Não foi possível consultar ou alterar os vínculos."));
    } finally {
      setBusy(false);
    }
  }

  async function refresh() {
    const { data } = await api.get<Link[]>(path);
    setLinks(data);
    setChallenge((current) => data.some((link) => link.id === current?.id && link.status === "pending") ? current : null);
  }

  async function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSelection("");
    setCandidates(null);
    await run(async () => {
      const { data } = await api.get<Candidate[]>(`${path}/candidates`, { params: { query: query.trim() } });
      setCandidates(data);
    });
  }

  async function issue() {
    const { data } = await api.post<Link & { command: string | null }>(path, { target_conversation_id: selection });
    setChallenge(data.command ? { id: data.id, command: data.command, expiresAt: data.expiresAt } : null);
    setSelection("");
    setCandidates(null);
    setQuery("");
    await refresh();
  }

  return (
    <section className="border-b border-border px-4 py-3">
      <Button type="button" variant="ghost" size="sm" aria-expanded={open} aria-controls={regionId}
        className="w-full justify-start px-0" onClick={() => {
          setOpen(!open);
          if (!open && !busy) void run(refresh);
        }}>
        <Link2 className="size-4" aria-hidden /> Vincular canais
        <ChevronDown className={`ml-auto size-4 ${open ? "rotate-180" : ""}`} aria-hidden />
      </Button>
      <div id={regionId} hidden={!open}>
        <div className="space-y-3 pt-2 text-sm">
          {!resolved && (
            <>
              <form onSubmit={search} className="space-y-2">
                <label htmlFor={`${regionId}-search`} className="text-xs text-muted">Contato no outro canal</label>
                <div className="flex gap-2">
                  <Input id={`${regionId}-search`} placeholder="Buscar por nome" value={query} maxLength={100}
                    disabled={busy} onChange={(event) => {
                      setQuery(event.target.value);
                      setSelection("");
                      setCandidates(null);
                    }} />
                  <Button size="sm" type="submit" variant="outline" disabled={busy || query.trim().length < 2}>Buscar</Button>
                </div>
              </form>
              {candidates?.length === 0 && <p className="text-xs text-muted">Nenhum atendimento individual encontrado.</p>}
              {!!candidates?.length && (
                <fieldset className="space-y-1">
                  <legend className="text-xs text-muted">Escolha o atendimento</legend>
                  <div className="max-h-44 space-y-1 overflow-y-auto">
                    {candidates.map((candidate) => (
                      <label key={candidate.conversationId} className="flex cursor-pointer items-start gap-2 rounded-md p-2 hover:bg-slate-50">
                        <input type="radio" name={`${regionId}-target`} className="mt-0.5" disabled={busy}
                          checked={selection === candidate.conversationId} onChange={() => setSelection(candidate.conversationId)} />
                        <span className="min-w-0 break-words">
                          {candidate.name}
                          <small className="block text-xs text-muted">
                            {channelLabel(candidate.channel)} · {candidate.channelName} · {candidate.conversationId.slice(0, 8)}
                          </small>
                        </span>
                      </label>
                    ))}
                  </div>
                  <Button type="button" size="sm" variant="outline" disabled={busy || !selection} onClick={() => void run(issue)}>
                    Gerar código
                  </Button>
                </fieldset>
              )}
            </>
          )}
          {challenge && (
            <div className="space-y-2 rounded-md border border-border p-2">
              <p className="text-xs">Peça ao contato para responder com este código nos dois atendimentos. O histórico se reúne após as duas confirmações.</p>
              <code className="block select-all break-all text-xs">{challenge.command}</code>
              <div className="flex items-center justify-between gap-1">
                <span className="text-xs text-muted">Válido até {new Date(challenge.expiresAt).toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" })}</span>
                <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => void run(async () => {
                  await navigator.clipboard.writeText(challenge.command);
                  setFeedback("Código copiado.");
                })}>
                  <Copy className="size-3.5" aria-hidden /> Copiar
                </Button>
              </div>
            </div>
          )}
          <div className="flex items-center justify-between">
            <span className="text-xs font-medium">Vínculos</span>
            <Button type="button" size="icon" variant="ghost" disabled={busy} aria-label="Atualizar confirmações" onClick={() => void run(refresh)}>
              <RefreshCw className="size-4" aria-hidden />
            </Button>
          </div>
          {links.length === 0 && !busy && <p className="text-xs text-muted">Nenhum vínculo registrado.</p>}
          {!!links.length && (
            <ul className="space-y-2">
              {links.map((link) => (
                <li key={link.id} className="space-y-1 rounded-md border border-border p-2">
                  <p className="break-words text-xs font-medium">{link.targetName} · {channelLabel(link.targetChannel)}</p>
                  <p className="text-xs text-muted">
                    {link.status === "verified" ? "Histórico vinculado" : link.status === "expired" ? "Código expirado" :
                      `Este canal ${link.sourceConfirmed ? "confirmado" : "pendente"} · Outro canal ${link.targetConfirmed ? "confirmado" : "pendente"}`}
                  </p>
                  {revokeId === link.id ? (
                    <div className="flex flex-wrap gap-1">
                      <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => void run(async () => {
                        await api.delete(`${path}/${link.id}`);
                        setRevokeId("");
                        await refresh();
                        setFeedback("Vínculo removido.");
                      })}>Confirmar remoção</Button>
                      <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setRevokeId("")}>Voltar</Button>
                    </div>
                  ) : (
                    <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setRevokeId(link.id)}>
                      Remover vínculo
                    </Button>
                  )}
                </li>
              ))}
            </ul>
          )}
          {error && <p className="text-xs text-danger" role="alert">{error}</p>}
          <p className="text-xs text-muted empty:hidden" role="status">{busy ? "Aguarde…" : feedback}</p>
        </div>
      </div>
    </section>
  );
}
