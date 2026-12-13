"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import Link from "next/link";
import { isAxiosError } from "axios";
import { Button } from "@/components/ui/button";
import { Input, Select, Textarea } from "@/components/ui/form";
import api, { commercialApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { GroupTasks } from "./group-tasks";
import type { ConversationDemand, DemandFields, DemandStatus, GroupTask, Lead, LeadStage } from "@/types/commercial";
import type { WorkspaceMember } from "@/types/conversation";

const statuses: Record<DemandStatus, string> = {
  open: "Pendente", in_progress: "Em andamento", done: "Concluída", cancelled: "Cancelada",
};

export function CommercialContext({ workspaceId, conversationId, members, groupTasksAvailable, webchatCaptureAvailable }: {
  workspaceId: string; conversationId: string; members: WorkspaceMember[];
  groupTasksAvailable?: boolean; webchatCaptureAvailable?: boolean;
}) {
  const [stages, setStages] = useState<LeadStage[]>([]);
  const [lead, setLead] = useState<Lead | null>(null);
  const [demands, setDemands] = useState<ConversationDemand[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [editor, setEditor] = useState<"create" | "update" | null>(null);
  const [taskVersion, setTaskVersion] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [ready, setReady] = useState(false);
  const [stage, setStage] = useState("");
  const attempt = useRef<{ id: string; payload: string } | null>(null);
  const demand = demands.find((item) => item.id === selectedId) ?? null;

  useEffect(() => {
    let current = true;
    const optional = async <T,>(request: Promise<{ data: T }>) => {
      try { return (await request).data; }
      catch (error) { if (isAxiosError(error) && error.response?.status === 404) return null; throw error; }
    };
    Promise.all([commercialApi.stages(workspaceId), optional<Lead>(commercialApi.leadInConversation(workspaceId, conversationId)),
      commercialApi.conversationDemands(workspaceId, conversationId),
    ]).then(([stageList, nextLead, demandList]) => {
      if (!current) return;
      const active = (stageList.data as LeadStage[]).filter((stage) => stage.active);
      setStages(active);
      setStage(active[0]?.id ?? "");
      setLead(nextLead);
      setDemands(demandList.data);
      setSelectedId(demandList.data[0]?.id ?? "");
      setReady(true);
    }).catch(() => {
      if (current) setError("Não foi possível carregar os vínculos desta conversa.");
    });
    return () => { current = false; };
  }, [workspaceId, conversationId]);

  async function createLead() {
    setBusy(true);
    setError("");
    try {
      const result = await commercialApi.addLead(workspaceId, conversationId, { stage_id: stage });
      setLead(result.data);
    } catch (error) {
      setError(flowError(error, "Não foi possível vincular o lead."));
    } finally { setBusy(false); }
  }

  async function saveDemand(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const value = (key: string) => String(fields.get(key) ?? "").trim() || null;
    const when = value("due");
    const body: DemandFields = {
      title: value("title") ?? "", description: value("description"), owner_id: value("owner"),
      due_at: when ? new Date(when).toISOString() : null,
    };
    const payload = JSON.stringify(body);
    if (editor === "create" && attempt.current && attempt.current.payload !== payload) {
      setError("Cancele para conferir se a tentativa anterior foi salva antes de enviar dados diferentes.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      let saved: ConversationDemand;
      if (editor === "update" && demand) {
        const { data } = await commercialApi.updateConversationDemand(workspaceId, conversationId, demand.id, {
          ...body, status: value("status") as DemandStatus,
        });
        saved = data;
      } else {
        attempt.current ??= { id: crypto.randomUUID(), payload };
        const { data } = await commercialApi.addConversationDemand(workspaceId, conversationId, {
          ...body, idempotency_key: attempt.current.id,
        });
        saved = data;
      }
      setDemands((current) => current.some((item) => item.id === saved.id)
        ? current.map((item) => item.id === saved.id ? saved : item)
        : [...current, saved]);
      setSelectedId(saved.id);
      attempt.current = null;
      setEditor(null);
    } catch (error) {
      if (isAxiosError(error) && error.response?.status === 422) attempt.current = null;
      setError(flowError(error, "Não foi possível salvar a demanda."));
    } finally { setBusy(false); }
  }

  async function cancelDemand() {
    setError("");
    if (attempt.current) {
      setBusy(true);
      try {
        const { data } = await commercialApi.conversationDemands(workspaceId, conversationId);
        setDemands(data);
        setSelectedId((current) => data.some((item) => item.id === current) ? current : data[0]?.id ?? "");
        attempt.current = null;
      } catch (error) {
        setError(flowError(error, "Não foi possível conferir a tentativa anterior. Tente cancelar novamente."));
        return;
      } finally { setBusy(false); }
    }
    setEditor(null);
  }

  const dueDate = demand?.dueAt ? new Date(demand.dueAt) : null;
  const editable = editor === "update" ? demand : null;
  const localDue = dueDate ? new Date(dueDate.getTime() - dueDate.getTimezoneOffset() * 60_000).toISOString().slice(0, 16) : "";
  return <section className="grid gap-3 border-b border-border p-4" aria-label="Vínculos da conversa">
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {!ready && !error && <p role="status" className="text-sm text-slate-600">Carregando vínculos…</p>}
    {ready && <>
      <div className="grid gap-2">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-sm font-semibold">Lead</h2>
          <Link className="text-sm text-primary hover:underline" href="/leads">Ver funil</Link>
        </div>
        {lead ? <p className="text-sm text-slate-700">
          {stages.find((stage) => stage.id === lead.stageId)?.name ?? "Etapa arquivada"}
          {lead.nextAction ? ` · ${lead.nextAction}` : ""}
        </p> : stages.length ? <div className="flex items-center gap-1.5">
          <Select aria-label="Etapa inicial do lead" className="min-w-0" value={stage} onChange={(event) => setStage(event.target.value)}>
            {stages.map((item) => <option value={item.id} key={item.id}>{item.name}</option>)}
          </Select>
          <Button variant="outline" size="sm" onClick={createLead} disabled={!stage || busy}>Criar lead</Button>
        </div> : <p className="text-sm text-slate-600">Adicione uma etapa no funil para vincular este contato.</p>}
        {lead && (webchatCaptureAvailable || lead.source === "webchat_opening") &&
          <WebchatCapture workspaceId={workspaceId} conversationId={conversationId} />}
      </div>
      <div className="grid gap-2 border-t border-border pt-3">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-sm font-semibold">Demandas internas</h2>
          {!editor && <Button variant="outline" size="sm" disabled={busy} onClick={() => {
            setError("");
            setEditor("create");
          }}>Nova demanda</Button>}
        </div>
        {demands.length > 0 && <label className="grid min-w-0 gap-1 text-sm">Demanda selecionada
          <Select value={selectedId} disabled={busy || editor !== null} onChange={(event) => {
            setError("");
            setSelectedId(event.target.value);
          }}>
            {demands.map((item) => <option value={item.id} key={item.id}>
              {item.title} · {item.isPrimary ? "Principal · " : ""}{statuses[item.status]}
            </option>)}
          </Select>
        </label>}
        {!demand && !editor && <p className="text-sm text-muted">Nenhuma demanda nesta conversa.</p>}
        {demand && !editor && <div className="grid min-w-0 gap-2 text-sm">
          {demand.description && <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{demand.description}</p>}
          {(demand.ownerId || dueDate) && <p className="text-xs text-muted [overflow-wrap:anywhere]">
            {demand.ownerId && (members.find((member) => member.userId === demand.ownerId)?.user?.name ?? "Responsável atribuído")}
            {demand.ownerId && dueDate && " · "}
            {dueDate && <time dateTime={demand.dueAt ?? undefined}>{dueDate.toLocaleString("pt-BR")}</time>}
          </p>}
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" size="sm" disabled={busy} onClick={() => {
              setError("");
              setEditor("update");
            }}>Editar demanda</Button>
          </div>
          {groupTasksAvailable && <DemandTaskLinks key={demand.id} workspaceId={workspaceId} conversationId={conversationId}
            demand={demand} demands={demands} onChange={() => setTaskVersion((version) => version + 1)} />}
        </div>}
        {editor && <form className="grid min-w-0 gap-2 text-sm" onSubmit={saveDemand}>
          <label className="grid gap-1">Nome<Input name="title" required maxLength={160} defaultValue={editable?.title} /></label>
          <label className="grid gap-1">Descrição<Textarea name="description" rows={3} maxLength={4000} defaultValue={editable?.description ?? ""} /></label>
          <label className="grid gap-1">Responsável<Select name="owner" defaultValue={editable?.ownerId ?? ""}>
            <option value="">Sem responsável</option>
            {members.map((member) => <option value={member.userId} key={member.userId}>{member.user?.name ?? member.userId}</option>)}
          </Select></label>
          <label className="grid gap-1">Prazo<Input name="due" type="datetime-local" defaultValue={editable ? localDue : ""} /></label>
          {editable && <label className="grid gap-1">Estado<Select name="status" defaultValue={editable.status}>
            {Object.entries(statuses).map(([value, label]) => <option value={value} key={value}>{label}</option>)}
          </Select></label>}
          <div className="flex flex-wrap justify-end gap-2">
            <Button size="sm" variant="ghost" type="button" disabled={busy} onClick={() => void cancelDemand()}>Cancelar</Button>
            <Button size="sm" type="submit" disabled={busy}>Salvar demanda</Button>
          </div>
        </form>}
      </div>
      {groupTasksAvailable && <GroupTasks key={`${selectedId}:${taskVersion}`} workspaceId={workspaceId}
        conversationId={conversationId} demand={demand} members={members} />}
    </>}
  </section>;
}

function DemandTaskLinks({ workspaceId, conversationId, demand, demands, onChange }: {
  workspaceId: string; conversationId: string; demand: ConversationDemand;
  demands: ConversationDemand[]; onChange: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [tasks, setTasks] = useState<GroupTask[] | null>(null);
  const [taskId, setTaskId] = useState("");
  const [hasMore, setHasMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const task = tasks?.find((item) => item.id === taskId);
  const linkedHere = task?.demandId === demand.id;

  async function load(before?: GroupTask) {
    setBusy(true);
    setError("");
    try {
      const { data } = await commercialApi.groupTasks(workspaceId, conversationId,
        before ? { before_at: before.createdAt, before_id: before.id } : undefined);
      setTasks((current) => before ? [...(current ?? []), ...data] : data);
      setHasMore(data.length === 25);
    } catch (error) {
      setError(flowError(error, "Não foi possível carregar as tarefas do grupo."));
    } finally { setBusy(false); }
  }

  async function changeLink() {
    if (!task) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const { data } = await commercialApi.setGroupTaskDemand(workspaceId, conversationId, task.id, linkedHere ? null : demand.id);
      setTasks((current) => current?.map((item) => item.id === data.id ? data : item) ?? null);
      setNotice(data.demandId === demand.id ? "Tarefa vinculada à demanda selecionada." : "Vínculo removido.");
      onChange();
    } catch (error) {
      setError(flowError(error, "Não foi possível atualizar o vínculo da tarefa."));
    } finally { setBusy(false); }
  }

  return <div className="grid min-w-0 gap-2">
    <Button variant="outline" size="sm" className="justify-self-start" aria-expanded={open} disabled={busy}
      onClick={() => {
        setOpen(!open);
        if (!open) {
          setTasks(null);
          setTaskId("");
          setNotice("");
          void load();
        }
      }}>{open ? "Ocultar vínculos" : "Vínculos das tarefas"}</Button>
    {open && <>
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      {notice && <p role="status" className="text-xs text-muted">{notice}</p>}
      {!tasks && busy && <p role="status" className="text-xs text-muted">Carregando tarefas…</p>}
      {!tasks && error && <Button variant="outline" size="sm" onClick={() => void load()} disabled={busy}>Tentar novamente</Button>}
      {tasks?.length === 0 && <p className="text-xs text-muted">Nenhuma tarefa neste grupo.</p>}
      {!!tasks?.length && <>
        <label className="grid min-w-0 gap-1">Tarefa do grupo
          <Select value={taskId} disabled={busy} onChange={(event) => {
            setTaskId(event.target.value);
            setNotice("");
            setError("");
          }}>
            <option value="">Selecione uma tarefa</option>
            {tasks.map((item) => <option key={item.id} value={item.id}>
              {item.title} · {item.demandId === demand.id ? "Vinculada a esta demanda" :
                demands.find((entry) => entry.id === item.demandId)?.title ?? "Sem demanda"}
            </option>)}
          </Select>
        </label>
        <div className="flex flex-wrap gap-2">
          {task && <Button variant="outline" size="sm" disabled={busy} onClick={() => void changeLink()}>
            {linkedHere ? "Desvincular tarefa" : task.demandId ? "Mover para esta demanda" : "Vincular a esta demanda"}
          </Button>}
          {hasMore && <Button variant="outline" size="sm" disabled={busy}
            onClick={() => void load(tasks.at(-1))}>Ver mais tarefas</Button>}
        </div>
      </>}
    </>}
  </div>;
}

function WebchatCapture({ workspaceId, conversationId }: { workspaceId: string; conversationId: string }) {
  const [fields, setFields] = useState<{ email?: string; phone?: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function reveal() {
    if (fields) {
      setFields(null);
      return;
    }
    setBusy(true);
    setError("");
    try {
      const { data } = await api.get<{ fields: { email?: string; phone?: string } }>(
        "/api/v1/workspaces/" + workspaceId + "/conversations/" + conversationId + "/webchat-lead-capture");
      setFields(data.fields);
    } catch (error) {
      setError(flowError(error, "Os dados informados no chat não estão disponíveis."));
    } finally { setBusy(false); }
  }

  return <div className="grid min-w-0 gap-1">
    <Button type="button" className="justify-self-start" variant="outline" size="sm" disabled={busy}
      aria-expanded={fields !== null} onClick={() => void reveal()}>
      {busy ? "Carregando…" : fields ? "Ocultar dados do Webchat" : "Ver dados do Webchat"}
    </Button>
    {error && <p role="alert" className="text-xs text-danger">{error}</p>}
    {fields && <div className="grid gap-1 border-l-2 border-border pl-2">
      <p className="text-xs text-muted">Dados informados pelo visitante, ainda sem verificação.</p>
      <dl className="grid gap-1 text-sm [overflow-wrap:anywhere]">
        {fields.email && <div><dt className="text-xs text-muted">E-mail</dt><dd>{fields.email}</dd></div>}
        {fields.phone && <div><dt className="text-xs text-muted">Telefone</dt><dd>{fields.phone}</dd></div>}
      </dl>
    </div>}
  </div>;
}
