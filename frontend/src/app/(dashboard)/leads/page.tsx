"use client";

import { useEffect, useState, type FormEvent } from "react";
import Link from "next/link";
import { ArrowUpRight, History, Plus, Search, Settings2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input, Select, Textarea } from "@/components/ui/form";
import { commercialApi, workspacesApi } from "@/lib/api";
import { ConversionGroups } from "@/components/reports/conversion-groups";
import { flowError } from "@/lib/flow-errors";
import { useAuthStore } from "@/stores/auth-store";
import type { Lead, LeadBoardColumn, LeadConversion, LeadHistoryItem, LeadOutcome, LeadStage } from "@/types/commercial";
import type { WorkspaceMember } from "@/types/conversation";

const money = new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL" });
const percent = new Intl.NumberFormat("pt-BR", { style: "percent", maximumFractionDigits: 1 });
const outcomes: Record<LeadOutcome, string> = { open: "Em negociação", won: "Ganho", lost: "Perdido" };
const PAGE_SIZE = 20;

function columnMoney(cents: string) {
  const whole = BigInt(cents.slice(0, -2) || "0");
  const fraction = cents.slice(-2).padStart(2, "0");
  return money.formatToParts(whole).map((part) => part.type === "fraction" ? fraction : part.value).join("");
}

function localDateTime(value: string | null) {
  if (!value) return "";
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

export default function LeadsPage() {
  const workspaceId = useAuthStore((state) => state.currentWorkspace?.id);
  return workspaceId ? <CommercialBoard key={workspaceId} workspaceId={workspaceId} /> : null;
}

function CommercialBoard({ workspaceId }: { workspaceId: string }) {
  const [stages, setStages] = useState<LeadStage[]>([]);
  const [columns, setColumns] = useState<LeadBoardColumn[] | null>(null);
  const [boardVersion, setBoardVersion] = useState(0);
  const [conversionVersion, setConversionVersion] = useState(0);
  const [members, setMembers] = useState<WorkspaceMember[]>([]);
  const [filter, setFilter] = useState("open");
  const [search, setSearch] = useState("");
  const [editing, setEditing] = useState<string | null>(null);
  const [historyId, setHistoryId] = useState<string | null>(null);
  const [settings, setSettings] = useState(false);
  const [busy, setBusy] = useState(false);
  const [loadingStages, setLoadingStages] = useState(true);
  const [loadingBoard, setLoadingBoard] = useState(true);
  const [loadingStageId, setLoadingStageId] = useState<string | null>(null);
  const [boardError, setBoardError] = useState("");
  const [error, setError] = useState("");
  const [setupVersion, setSetupVersion] = useState(0);
  const [setupError, setSetupError] = useState(false);
  const outcome = filter === "all" ? undefined : filter;
  const loading = loadingStages || loadingBoard;
  const locked = busy || loadingStageId !== null;

  useEffect(() => {
    let current = true;
    Promise.all([commercialApi.stages(workspaceId), workspacesApi.listMembers(workspaceId)])
      .then(([stageResult, memberResult]) => {
        if (!current) return;
        setStages(stageResult.data);
        setMembers(memberResult.data);
      }).catch(() => {
        if (current) setSetupError(true);
      }).finally(() => { if (current) setLoadingStages(false); });
    return () => { current = false; };
  }, [workspaceId, setupVersion]);

  useEffect(() => {
    const controller = new AbortController();
    commercialApi.leadBoard(workspaceId, { outcome, q: search || undefined, limit: PAGE_SIZE }, controller.signal)
      .then(({ data }) => {
        if (!controller.signal.aborted) setColumns(data);
      }).catch(() => {
        if (!controller.signal.aborted) setBoardError("Não foi possível carregar os leads.");
      }).finally(() => {
        if (!controller.signal.aborted) setLoadingBoard(false);
      });
    return () => controller.abort();
  }, [workspaceId, outcome, search, boardVersion]);

  function refreshBoard() {
    setLoadingBoard(true);
    setColumns(null);
    setBoardError("");
    setError("");
    setEditing(null);
    setHistoryId(null);
    setBoardVersion((version) => version + 1);
  }

  async function loadMore(column: LeadBoardColumn) {
    const last = column.leads.at(-1);
    if (!last || locked) return;
    setLoadingStageId(column.stageId);
    setError("");
    try {
      const { data } = await commercialApi.stageLeads(workspaceId, {
        stage_id: column.stageId, outcome, q: search || undefined, limit: PAGE_SIZE,
        cursor_updated_at: last.updatedAt, cursor_id: last.id,
      });
      const seen = new Set(column.leads.map((lead) => lead.id));
      const additions = data.filter((lead) => !seen.has(lead.id));
      // An edit elsewhere can move a card ahead of this cursor.
      if (data.length < PAGE_SIZE && column.leads.length + additions.length < column.count) {
        refreshBoard();
        return;
      }
      setColumns((current) => current?.map((item) => item.stageId === column.stageId ? {
        ...item, leads: [...item.leads, ...additions],
      } : item) ?? null);
    } catch {
      setError("Não foi possível carregar mais leads.");
    } finally { setLoadingStageId(null); }
  }

  async function saveLead(lead: Lead, fields: Record<string, unknown>) {
    setError("");
    setBusy(true);
    try {
      await commercialApi.updateLead(workspaceId, lead.id, fields);
      refreshBoard();
      setConversionVersion((version) => version + 1);
    } catch (error) {
      setError(flowError(error, "Não foi possível atualizar este lead."));
    } finally { setBusy(false); }
  }

  async function saveStage(event: FormEvent<HTMLFormElement>, stage?: LeadStage) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    setBusy(true);
    setError("");
    try {
      const name = String(fields.get("name")).trim();
      const position = Number(fields.get("position"));
      const result = stage
        ? await commercialApi.updateStage(workspaceId, stage.id, { name, position, active: fields.has("active") })
        : await commercialApi.addStage(workspaceId, { name, position });
      setStages((current) => [...current.filter((stage) => stage.id !== result.data.id), result.data]);
    } catch (error) {
      setError(flowError(error, "Não foi possível salvar a etapa."));
    } finally { setBusy(false); }
  }

  const ordered = [...stages].sort((a, b) => a.position - b.position || a.name.localeCompare(b.name, "pt-BR"));
  const byStage = new Map(columns?.map((column) => [column.stageId, column]));
  const visible = ordered.filter((stage) => stage.active || byStage.has(stage.id));
  const nextPosition = ordered.length ? ordered[ordered.length - 1].position + 1 : 0;

  return <div className="flex h-full min-w-0 flex-col">
    <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border bg-white px-4 py-3 lg:px-6">
      <h1 className="text-base font-semibold">Funil comercial</h1>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <form className="flex min-w-0 items-center gap-1" onSubmit={(event) => {
          event.preventDefault();
          const name = String(new FormData(event.currentTarget).get("name")).trim();
          if (name !== search) {
            setSearch(name);
            refreshBoard();
          }
        }}>
          <Input type="search" name="name" maxLength={100} placeholder="Buscar contato…" aria-label="Nome do contato"
            className="min-w-0 w-44" disabled={locked} />
          <Button type="submit" size="sm" variant="outline" aria-label="Buscar no funil" disabled={locked}>
            <Search className="size-4" />
          </Button>
        </form>
        <Select aria-label="Resultado dos leads" className="w-auto" value={filter} disabled={locked} onChange={(event) => {
          setFilter(event.target.value);
          refreshBoard();
        }}>
          {Object.entries(outcomes).map(([value, title]) => <option key={value} value={value}>{title}</option>)}
          <option value="all">Todos os resultados</option>
        </Select>
        <Button variant="outline" size="sm" aria-expanded={settings} disabled={loadingStages || setupError}
          onClick={() => setSettings((value) => !value)}>
          <Settings2 className="size-4" /> Etapas
        </Button>
      </div>
    </header>
    <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto p-4 lg:p-6">
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      {(setupError || boardError) && <div className="flex flex-wrap items-center gap-2">
        <p role="alert" className="text-sm text-danger">{setupError ? "Não foi possível carregar as etapas." : boardError}</p>
        <Button size="sm" variant="outline" disabled={locked} onClick={() => {
          if (setupError) {
            setSetupError(false);
            setLoadingStages(true);
            setSetupVersion((version) => version + 1);
          }
          if (boardError) refreshBoard();
        }}>Tentar novamente</Button>
      </div>}
      {loading && <p role="status" className="text-sm text-slate-600">Carregando funil…</p>}
      {!loadingStages && !setupError && <ConversionSummary workspaceId={workspaceId} version={conversionVersion} />}
      {settings && <section aria-label="Configuração de etapas" className="grid gap-2 rounded-lg border border-border bg-white p-3">
        <h2 className="text-sm font-semibold">Etapas do funil</h2>
        {ordered.map((stage) =>
          <form className="flex flex-wrap items-center gap-2 border-b border-border pb-2" key={`${stage.id}-${stage.name}-${stage.position}-${stage.active}`}
            onSubmit={(event) => saveStage(event, stage)}>
            <Input aria-label={`Nome da etapa ${stage.name}`} className="w-44" name="name" required defaultValue={stage.name} maxLength={100} />
            <Input aria-label={`Ordem de ${stage.name}`} className="w-20" name="position" type="number" required min={0} defaultValue={stage.position} />
            <label className="flex gap-1.5 text-sm"><input type="checkbox" name="active" defaultChecked={stage.active} /> Ativa</label>
            <Button size="sm" variant="outline" type="submit" disabled={locked}>Salvar etapa</Button>
          </form>
        )}
        <form className="flex flex-wrap items-center gap-2" onSubmit={(event) => saveStage(event)}>
          <Input aria-label="Nome da nova etapa" className="w-44" name="name" placeholder="Nova etapa" required maxLength={100} />
          <Input aria-label="Ordem da nova etapa" className="w-20" name="position" type="number" required min={0} defaultValue={nextPosition} />
          <Button type="submit" size="sm" disabled={locked}><Plus className="size-4" /> Adicionar</Button>
        </form>
      </section>}
      {!loading && !setupError && columns?.length === 0 && <p role="status" className="text-sm text-slate-600">
        {filter === "all" && !search ? "Abra uma conversa da caixa de entrada para registrar o primeiro lead." : "Nenhum lead com estes filtros."}
      </p>}
      {!loading && !setupError && columns && <section className="flex min-h-0 items-start gap-3 overflow-auto pb-3" aria-label="Quadro de leads">
        {visible.map((stage) => {
          const column = byStage.get(stage.id);
          const cards = column?.leads ?? [];
          return <section key={stage.id} aria-label={stage.name}
            className="min-h-36 w-[min(18rem,79vw)] shrink-0 rounded-lg border border-border bg-slate-50">
            <header className="flex flex-wrap items-center justify-between gap-1 border-b border-border px-3 py-2.5">
              <h2 className="break-words text-sm font-semibold">{stage.name} <span className="ml-1 font-normal text-slate-600">{column?.count ?? 0}</span></h2>
              {column && column.totalCents !== "0" && <span className="text-xs tabular-nums text-slate-600">{columnMoney(column.totalCents)}</span>}
            </header>
            {cards.length === 0 && <p className="px-3 py-3 text-sm text-slate-600">Sem leads nesta etapa.</p>}
            <div className="grid gap-2 p-2">
              {cards.map((lead) => <article key={lead.id} className="min-w-0 rounded-md border border-border bg-white p-3">
                <div className="flex items-start justify-between gap-2">
                  <Link href={`/inbox?conv=${lead.conversationId}`} className="flex min-w-0 items-start gap-1 text-sm font-medium text-primary hover:underline">
                    <span className="break-words">{lead.contactName || "Abrir conversa"}</span><ArrowUpRight className="size-3.5 shrink-0" />
                  </Link>
                  <div className="flex shrink-0 items-center">
                    <Button variant="ghost" size="sm" aria-label={`Histórico de ${lead.contactName || "lead"}`} aria-expanded={historyId === lead.id}
                      onClick={() => setHistoryId(historyId === lead.id ? null : lead.id)}><History className="size-4" /></Button>
                    <Button variant="ghost" size="sm" aria-expanded={editing === lead.id}
                      onClick={() => setEditing(editing === lead.id ? null : lead.id)}>{editing === lead.id ? "Fechar" : "Editar"}</Button>
                  </div>
                </div>
                {lead.nextAction && <p className="mt-1 break-words text-sm text-slate-700">{lead.nextAction}</p>}
                {lead.nextActionDueAt && <time dateTime={lead.nextActionDueAt} className="text-xs text-slate-600">
                  {new Date(lead.nextActionDueAt).toLocaleString("pt-BR")}
                </time>}
                {lead.interestValueCents !== null && <p className="mt-1 text-sm tabular-nums">{money.format(lead.interestValueCents / 100)}</p>}
                {editing === lead.id ? <LeadFields lead={lead} stages={ordered} members={members} busy={locked}
                  onSave={(fields) => saveLead(lead, fields)} /> :
                  <Select aria-label={`Mover lead de ${lead.contactName || stage.name}`} className="mt-2 py-1.5"
                    value={lead.stageId} disabled={locked} onChange={(event) => saveLead(lead, { stage_id: event.target.value })}>
                    {ordered.filter((stage) => stage.active || stage.id === lead.stageId)
                      .map((stage) => <option key={stage.id} value={stage.id}>{stage.name}</option>)}
                  </Select>}
                {historyId === lead.id && workspaceId && <LeadHistory key={`${workspaceId}:${lead.id}:${lead.updatedAt}`}
                  workspaceId={workspaceId} leadId={lead.id} />}
              </article>)}
            </div>
            {column && cards.length < column.count && <div className="px-2 pb-2">
              <Button size="sm" variant="outline" className="w-full" disabled={locked}
                aria-label={`Carregar mais leads em ${stage.name}`} onClick={() => loadMore(column)}>
                {loadingStageId === stage.id ? "Carregando…" : "Carregar mais"}
              </Button>
            </div>}
          </section>;
        })}
      </section>}
    </div>
  </div>;
}

function ConversionSummary({ workspaceId, version }: { workspaceId: string; version: number }) {
  const [days, setDays] = useState("30");
  const [details, setDetails] = useState(false);
  const [report, setReport] = useState<{ current: LeadConversion; previous: LeadConversion | null } | null>(null);
  const [error, setError] = useState(false);

  useEffect(() => {
    let current = true;
    setError(false);
    setReport(null);
    const to = Date.now();
    const span = Number(days) * 86_400_000;
    const iso = (value: number) => new Date(value).toISOString();
    const summary = days === "all"
      ? commercialApi.conversion(workspaceId).then(({ data }) => ({ current: data, previous: null }))
      : Promise.all([
          commercialApi.conversion(workspaceId, { from: iso(to - span), to: iso(to) }),
          commercialApi.conversion(workspaceId, { from: iso(to - 2 * span), to: iso(to - span) }),
        ]).then(([latest, prior]) => ({ current: latest.data, previous: prior.data }));
    summary.then((value) => { if (current) setReport(value); })
      .catch(() => { if (current) setError(true); });
    return () => { current = false; };
  }, [workspaceId, version, days]);

  const rate = (value: number | null) => value === null ? "—" : percent.format(value);
  return <section aria-label="Conversão comercial" className="space-y-2">
    <div className="flex flex-wrap items-center gap-2 text-sm">
      <Select aria-label="Período da conversão" className="w-auto" value={days} onChange={(event) => setDays(event.target.value)}>
        <option value="7">Últimos 7 dias</option>
        <option value="30">Últimos 30 dias</option>
        <option value="90">Últimos 90 dias</option>
        <option value="all">Todo o período</option>
      </Select>
      {report && <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span><strong>{report.current.won}</strong> ganhos</span>
        <span><strong>{report.current.lost}</strong> perdidos</span>
        <span>Conversão <strong>{rate(report.current.conversionRate)}</strong></span>
        {report.previous && <span className="text-muted">{rate(report.previous.conversionRate)} no período anterior</span>}
        {report.current.closed > 0 && <Button variant="ghost" size="sm" aria-expanded={details} onClick={() => setDetails(!details)}>
          {details ? "Ocultar detalhes" : "Detalhar conversão"}
        </Button>}
      </div>}
      {!report && <p role={error ? "alert" : "status"} className={error ? "text-danger" : "text-muted"}>
        {error ? "Não foi possível carregar a conversão." : "Carregando conversão…"}
      </p>}
    </div>
    {report && details && report.current.closed > 0 && <div className="grid gap-3 rounded-md border border-border bg-white p-3 md:grid-cols-2">
      <ConversionGroups title="Etapa de fechamento" groups={report.current.byStage} />
      <ConversionGroups title="Origem confirmada pela Meta" groups={report.current.byAttribution} />
    </div>}
  </section>;
}

function LeadHistory({ workspaceId, leadId }: { workspaceId: string; leadId: string }) {
  const [items, setItems] = useState<LeadHistoryItem[]>([]);
  const [offset, setOffset] = useState<number | null>(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);

  async function load(at: number) {
    setBusy(true);
    setError(false);
    try {
      const { data } = await commercialApi.leadHistory(workspaceId, leadId, at);
      setItems((current) => at ? [...current, ...data] : data);
      setOffset(data.length === 25 ? at + 25 : null);
    } catch { setError(true); }
    finally { setBusy(false); }
  }

  useEffect(() => { void load(0); }, [workspaceId, leadId]); // eslint-disable-line react-hooks/exhaustive-deps

  return <section aria-label="Histórico do lead" className="mt-3 space-y-2 border-t border-border pt-2 text-xs">
    {error && <p role="alert" className="text-danger">Não foi possível carregar o histórico.</p>}
    {!busy && !error && !items.length && <p className="text-muted">Nenhuma mudança registrada.</p>}
    <ol className="space-y-2">
      {items.map(({ id, previous, current, createdAt, actorName }) => <li key={id}>
        {previous?.stageId !== current.stageId && <p>{previous ? `${previous.stageName} → ` : "Criado em "}{current.stageName}</p>}
        {previous && previous.outcome !== current.outcome && <p>{outcomes[previous.outcome]} → {outcomes[current.outcome]}</p>}
        <p className="text-muted">
          <time dateTime={createdAt}>{new Date(createdAt).toLocaleString("pt-BR")}</time>{actorName ? ` · ${actorName}` : ""}
        </p>
      </li>)}
    </ol>
    {offset !== null && <Button variant="ghost" size="sm" loading={busy} onClick={() => void load(offset)}>
      {error ? "Tentar novamente" : "Carregar histórico"}
    </Button>}
  </section>;
}

function LeadFields({ lead, stages, members, busy, onSave }: {
  lead: Lead; stages: LeadStage[]; members: WorkspaceMember[]; busy: boolean;
  onSave: (data: Record<string, unknown>) => void;
}) {
  const [outcome, setOutcome] = useState(lead.outcome);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const value = (key: string) => String(fields.get(key) ?? "").trim() || null;
    const due = value("due");
    const amount = value("amount");
    onSave({
      stage_id: value("stage"), owner_id: value("owner"), source: value("source"),
      interest_value_cents: amount === null ? null : Math.round(Number(amount) * 100),
      next_action: value("action"), next_action_due_at: due ? new Date(due).toISOString() : null,
      quote: value("quote"), outcome, loss_reason: outcome === "lost" ? value("loss") : null,
    });
  }

  return <form className="mt-3 grid gap-2 border-t border-border pt-3 text-sm" onSubmit={submit}>
    <label className="grid gap-1">Etapa<Select name="stage" defaultValue={lead.stageId}>
      {stages.filter((stage) => stage.active || stage.id === lead.stageId)
        .map((stage) => <option value={stage.id} key={stage.id}>{stage.name}</option>)}
    </Select></label>
    <label className="grid gap-1">Responsável<Select name="owner" defaultValue={lead.ownerId ?? ""}>
      <option value="">Sem responsável</option>
      {members.map((member) => <option value={member.userId} key={member.userId}>{member.user?.name ?? member.userId}</option>)}
    </Select></label>
    <label className="grid gap-1">Origem<Input name="source" required maxLength={100} defaultValue={lead.source} /></label>
    <label className="grid gap-1">Valor estimado em reais<Input name="amount" type="number" min={0} step="0.01"
      defaultValue={lead.interestValueCents === null ? "" : lead.interestValueCents / 100} /></label>
    <label className="grid gap-1">Próxima ação<Input name="action" maxLength={255} defaultValue={lead.nextAction ?? ""} /></label>
    <label className="grid gap-1">Prazo da próxima ação<Input name="due" type="datetime-local" defaultValue={localDateTime(lead.nextActionDueAt)} /></label>
    <label className="grid gap-1">Proposta<Textarea name="quote" rows={3} maxLength={4000} defaultValue={lead.quote ?? ""} /></label>
    <label className="grid gap-1">Resultado<Select value={outcome} onChange={(event) => setOutcome(event.target.value as LeadOutcome)}>
      {Object.entries(outcomes).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
    </Select></label>
    {outcome === "lost" && <label className="grid gap-1">Motivo da perda<Input name="loss" required maxLength={500} defaultValue={lead.lossReason ?? ""} /></label>}
    <Button type="submit" size="sm" disabled={busy}>Salvar lead</Button>
  </form>;
}
