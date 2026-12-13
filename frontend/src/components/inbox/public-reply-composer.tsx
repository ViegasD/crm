"use client";

import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Globe } from "lucide-react";
import { Button } from "@/components/ui/button";
import { metaSocialApi, type MetaPublicReply } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";

const statusText = {
  draft: "Aguardando revisão",
  publishing: "Publicação em processamento ou interrompida.",
  published: "Publicado",
  failed: "Publicação recusada pela Meta",
  unknown: "Publicação sem confirmação. Confira a resposta na publicação original.",
};

const metaReplyId = /^[0-9]{1,64}(?:_[0-9]{1,64})?$/;

export function PublicReplyComposer({ workspaceId, conversationId }: {
  workspaceId: string; conversationId: string;
}) {
  const [content, setContent] = useState("");
  const [replies, setReplies] = useState<MetaPublicReply[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [reconciling, setReconciling] = useState<string | null>(null);
  const [providerReplyId, setProviderReplyId] = useState("");
  const [busy, setBusy] = useState(false);
  const [ready, setReady] = useState(false);
  const [error, setError] = useState("");
  const reviewPrompt = useRef<HTMLParagraphElement>(null);
  const replyIdInput = useRef<HTMLInputElement>(null);

  const reload = useCallback(async () => {
    try {
      setReplies((await metaSocialApi.list(workspaceId, conversationId)).data);
      setReady(true);
    } catch (reason) {
      setReady(false);
      setError(flowError(reason, "Não foi possível carregar as respostas públicas."));
    }
  }, [workspaceId, conversationId]);

  useEffect(() => { void reload(); }, [reload]);
  useEffect(() => { if (selected) reviewPrompt.current?.focus(); }, [selected]);
  useEffect(() => { if (reconciling) replyIdInput.current?.focus(); }, [reconciling]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!content.trim() || busy) return;
    setBusy(true);
    setError("");
    try {
      const { data } = await metaSocialApi.draft(workspaceId, conversationId, content);
      setReplies((previous) => [data, ...previous]);
      setContent("");
      if (!publicationBlocked) setSelected(data.id);
    } catch (reason) {
      setError(flowError(reason, "Não foi possível salvar o rascunho."));
    } finally { setBusy(false); }
  }

  async function review(reply: MetaPublicReply, publish: boolean) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      if (publish) {
        const { data } = await metaSocialApi.publish(workspaceId, conversationId, reply.id);
        setReplies((previous) => previous.map((item) => item.id === reply.id ? data : item));
      } else {
        await metaSocialApi.discard(workspaceId, conversationId, reply.id);
        setReplies((previous) => previous.filter((item) => item.id !== reply.id));
      }
    } catch (reason) {
      setError(flowError(reason, "Não foi possível confirmar a operação. Verifique o estado atualizado."));
      await reload();
    } finally { setSelected(null); setBusy(false); }
  }

  async function verify(event: FormEvent<HTMLFormElement>, reply: MetaPublicReply) {
    event.preventDefault();
    const id = providerReplyId.trim();
    if (busy || !metaReplyId.test(id)) return;
    setBusy(true);
    setError("");
    try {
      const { data } = await metaSocialApi.reconcile(workspaceId, conversationId, reply.id, id);
      setReplies((previous) => previous.map((item) => item.id === reply.id ? data : item));
      setReconciling(null);
      setProviderReplyId("");
      await reload();
    } catch (reason) {
      setError(flowError(reason, "Não foi possível verificar a resposta. Confira o ID na publicação original."));
    } finally {
      setBusy(false);
    }
  }

  const publicationBlocked = replies.some((reply) =>
    reply.publishBlocked || reply.status === "publishing" || reply.status === "unknown",
  );

  return <section aria-label="Resposta pública" className="max-h-[45dvh] shrink-0 space-y-3 overflow-y-auto border-t border-border bg-white p-3">
    <div className="flex items-center gap-2 text-sm font-medium text-slate-900">
      <Globe className="h-4 w-4 text-muted" aria-hidden /> Comentário público
    </div>
    {replies.length > 0 && <ul className="max-h-40 space-y-2 overflow-y-auto">
      {replies.map((reply) => <li key={reply.id} className="space-y-1 rounded-md border border-border p-2">
        <p className="whitespace-pre-wrap break-words text-sm">{reply.content}</p>
        <p role="status" className="text-xs text-muted">{statusText[reply.status]}</p>
        {ready && reply.canReconcile && (reconciling === reply.id
          ? <form className="space-y-2" onSubmit={(event) => void verify(event, reply)}>
              <p id={`meta-reply-help-${reply.id}`} className="text-xs text-muted">
                Confirme que a resposta está na publicação original e informe o ID da resposta na Meta.
              </p>
              <label className="grid gap-1 text-xs font-medium">
                ID da resposta na Meta
                <input ref={replyIdInput} value={providerReplyId} maxLength={129} required
                  onChange={(event) => setProviderReplyId(event.target.value)}
                  aria-describedby={`meta-reply-help-${reply.id}`}
                  className="min-w-0 w-full rounded-md border border-border px-3 py-2 text-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary" />
              </label>
              <div className="flex flex-wrap gap-2">
                <Button type="submit" size="sm" disabled={busy || !metaReplyId.test(providerReplyId.trim())}>
                  Confirmar e verificar ID
                </Button>
                <Button type="button" variant="ghost" size="sm" disabled={busy}
                  onClick={() => setReconciling(null)}>Voltar</Button>
              </div>
            </form>
          : <Button variant="outline" size="sm" disabled={busy} onClick={() => {
              setSelected(null);
              setError("");
              setProviderReplyId("");
              setReconciling(reply.id);
            }}>Verificar publicação</Button>)}
        {ready && reply.canPublish && (selected === reply.id
          ? <div className="space-y-2">
              <p ref={reviewPrompt} tabIndex={-1} className="text-xs text-muted">A resposta ficará visível na publicação original.</p>
              <div className="flex flex-wrap gap-2">
                <Button size="sm" disabled={busy || publicationBlocked} onClick={() => void review(reply, true)}>Publicar comentário</Button>
                <Button variant="ghost" size="sm" disabled={busy} onClick={() => setSelected(null)}>Voltar</Button>
              </div>
            </div>
          : <div className="flex flex-wrap gap-2">
              <Button variant="outline" size="sm" disabled={busy || publicationBlocked} onClick={() => setSelected(reply.id)}>Revisar</Button>
              <Button variant="ghost" size="sm" disabled={busy} onClick={() => void review(reply, false)}>Descartar</Button>
            </div>)}
      </li>)}
    </ul>}
    {publicationBlocked && <p className="text-xs text-muted">
      Verifique a publicação pendente deste comentário antes de publicar outra resposta.
    </p>}
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {!ready && error && <Button variant="outline" size="sm" onClick={() => void reload()}>Recarregar respostas</Button>}
    <form onSubmit={save} className="grid gap-2">
      <textarea aria-label="Texto da resposta pública" placeholder="Escreva uma resposta para revisar…" rows={2}
        maxLength={1000} value={content} onChange={(event) => setContent(event.target.value)}
        className="w-full rounded-md border border-border px-3 py-2 text-sm focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary" />
      <Button type="submit" size="sm" variant="outline" className="justify-self-end" disabled={!ready || busy || !content.trim()}>
        Salvar rascunho
      </Button>
    </form>
  </section>;
}
