"use client";

import { useEffect, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input, Select, Textarea } from "@/components/ui/form";
import { assistApi } from "@/lib/api";
import { assistCost, assistKind, type AssistUsage } from "@/lib/assist-usage";
import { flowError } from "@/lib/flow-errors";
import { useAuthStore } from "@/stores/auth-store";

type Article = { id: string; title: string; content: string; approved: boolean };
type Policy = { enabled: boolean; model: string; models: string[] };
const format = new Intl.NumberFormat("pt-BR");

export function AssistTab() {
  const workspace = useAuthStore((state) => state.currentWorkspace?.id);
  const [policy, setPolicy] = useState<Policy | null>(null);
  const [articles, setArticles] = useState<Article[]>([]);
  const [usage, setUsage] = useState<AssistUsage[]>([]);
  const [editor, setEditor] = useState<Article | "new" | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!workspace) return;
    let current = true;
    setPolicy(null);
    setError("");
    setNotice("");
    setEditor(null);
    Promise.all([assistApi.status(workspace), assistApi.knowledge(workspace), assistApi.usage(workspace)])
      .then(([settings, knowledge, statistics]) => {
        if (current) { setPolicy(settings.data); setArticles(knowledge.data); setUsage(statistics.data); }
      }).catch((error) => { if (current) setError(flowError(error, "A configuração exige acesso de administrador ou supervisor.")); });
    return () => { current = false; };
  }, [workspace]);

  async function savePolicy(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!workspace || !policy) return;
    setBusy(true);
    setError("");
    try {
      const { data } = await assistApi.settings(workspace, { enabled: policy.enabled, model: policy.model });
      setPolicy(data);
      setNotice("Preferências salvas.");
    } catch (error) { setError(flowError(error, "Não foi possível salvar as preferências.")); }
    finally { setBusy(false); }
  }

  async function saveArticle(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!workspace || !editor) return;
    const fields = new FormData(event.currentTarget);
    setBusy(true);
    setError("");
    try {
      const { data } = await assistApi.saveArticle(workspace, {
        title: String(fields.get("title")).trim(), content: String(fields.get("content")).trim(), approved: fields.has("approved"),
      }, editor === "new" ? undefined : editor.id);
      setArticles((current) => [data, ...current.filter((article) => article.id !== data.id)]);
      setEditor(null);
      setNotice("Artigo salvo.");
    } catch (error) { setError(flowError(error, "Não foi possível salvar o artigo.")); }
    finally { setBusy(false); }
  }

  const current = editor && editor !== "new" ? editor : null;
  return <section className="grid max-w-3xl gap-5">
    <h2 className="text-base font-semibold">Assistente do atendimento</h2>
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {notice && <p role="status" className="text-sm text-slate-700">{notice}</p>}
    {!policy && !error && <p role="status" className="text-sm">Carregando…</p>}
    {policy && <>
      <form onSubmit={savePolicy} className="grid max-w-lg gap-3 rounded-md border border-border bg-white p-4">
        <label className="flex items-start gap-2 text-sm font-medium">
          <input className="mt-1" type="checkbox" checked={policy.enabled} disabled={!policy.enabled && !policy.models.length}
            onChange={(event) => setPolicy({ ...policy, enabled: event.target.checked, model: policy.model || policy.models[0] || "" })} />
          Permitir que a equipe peça rascunhos à OpenAI
        </label>
        <p className="text-sm text-slate-600">Ao pedir um rascunho, o CRM envia trechos recentes da conversa e artigos aprovados, com mascaramento de identificadores detectados. A equipe revisa o resultado antes de usar.</p>
        {policy.models.length === 0 && <p className="text-sm text-slate-600">O provedor ainda precisa ser configurado no servidor.</p>}
        {policy.models.length > 0 && <label className="grid gap-1 text-sm font-medium">Modelo
          <Select value={policy.model} onChange={(event) => setPolicy({ ...policy, model: event.target.value })}>
            <option value="">Selecione um modelo</option>
            {policy.models.map((model) => <option key={model}>{model}</option>)}
          </Select>
        </label>}
        <Button className="justify-self-start" type="submit" size="sm" disabled={busy || (policy.enabled && !policy.model)}>Salvar preferências</Button>
      </form>
      <div className="grid gap-3 border-t border-border pt-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold">Base de conhecimento</h3>
          <Button variant="outline" size="sm" onClick={() => setEditor("new")}>Novo artigo</Button>
        </div>
        {editor && <form className="grid gap-2 rounded-md border border-border bg-white p-3" onSubmit={saveArticle} key={current?.id ?? "new"}>
          <label className="grid gap-1 text-sm font-medium">Título<Input name="title" required maxLength={160} defaultValue={current?.title} /></label>
          <label className="grid gap-1 text-sm font-medium">Conteúdo<Textarea name="content" required rows={5} maxLength={8000} defaultValue={current?.content} /></label>
          <label className="flex items-center gap-2 text-sm"><input type="checkbox" name="approved" defaultChecked={current?.approved} /> Aprovar para uso pelo assistente</label>
          <div className="flex gap-2"><Button type="submit" size="sm" disabled={busy}>Salvar artigo</Button>
            <Button type="button" variant="ghost" size="sm" onClick={() => setEditor(null)}>Cancelar</Button></div>
        </form>}
        {!articles.length && !editor && <p className="text-sm text-slate-600">A base ainda não tem artigos.</p>}
        <ul className="divide-y divide-border">
          {articles.map((article) => <li key={article.id} className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm">
            <span><strong>{article.title}</strong> <span className="text-xs text-slate-600">· {article.approved ? "Aprovado" : "Rascunho"}</span></span>
            <Button size="sm" variant="ghost" onClick={() => setEditor(article)}>Editar</Button>
          </li>)}
        </ul>
      </div>
      <div className="grid gap-2 border-t border-border pt-4">
        <h3 className="text-sm font-semibold">Uso nos últimos 30 dias</h3>
        {!usage.length && <p className="text-sm text-slate-600">Nenhum pedido registrado.</p>}
        <ul className="divide-y divide-border">{usage.map((row) => <li className="py-2 text-sm" key={`${row.model}:${row.kind}`}>
          <p className="font-medium">{row.model} · {assistKind(row.kind)}</p>
          <p className="text-slate-600">{row.requests} pedidos · {row.failed} falhas · {row.used} aproveitados · {row.dismissed} descartados</p>
          <p className="text-slate-600">{row.inputTokens === null ? "—" : format.format(row.inputTokens)} tokens de entrada · {row.outputTokens === null ? "—" : format.format(row.outputTokens)} de saída</p>
          {row.cachedInputTokens !== null && row.cachedInputTokens > 0 &&
            <p className="text-slate-600">{format.format(row.cachedInputTokens)} tokens de entrada em cache</p>}
          {row.audioSeconds !== null && <p className="text-slate-600">{format.format(row.audioSeconds)} segundos de áudio</p>}
          <p className="text-slate-600">Custo estimado {assistCost(row.estimatedCostUsd)} · {row.estimatedRequests}/{row.requests} chamadas com estimativa</p>
        </li>)}</ul>
      </div>
    </>}
  </section>;
}
