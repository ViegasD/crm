"use client";

import { useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/form";
import { commercialApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { useConversationStore } from "@/stores/conversation-store";
import type { Demand, DemandStatus, GroupTask } from "@/types/commercial";
import type { WorkspaceMember } from "@/types/conversation";

const statusLabels: Record<DemandStatus, string> = {
  open: "Pendente",
  in_progress: "Em andamento",
  done: "Concluída",
  cancelled: "Cancelada",
};

function participantLabel(id: string | null, name?: string | null) {
  if (id === null) return "Participante anonimizado";
  const ending = id.split("@")[0].split(":")[0].slice(-4);
  return [name || "Participante", ending].join(" · ");
}

export function GroupTasks({ workspaceId, conversationId, demand, members }: {
  workspaceId: string;
  conversationId: string;
  demand: Demand | null;
  members: WorkspaceMember[];
}) {
  const messages = useConversationStore((store) => store.messages[conversationId]);
  const sources = (messages ?? []).filter((message) => message.senderType === "contact" && message.groupParticipantId);
  const [open, setOpen] = useState(false);
  const [adding, setAdding] = useState(false);
  const [tasks, setTasks] = useState<GroupTask[] | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const attempt = useRef<{ id: string; payload: string } | null>(null);

  async function load(before?: GroupTask) {
    setBusy(true);
    setError("");
    try {
      const { data } = await commercialApi.groupTasks(workspaceId, conversationId,
        before ? { before_at: before.createdAt, before_id: before.id } : undefined);
      const page = data as GroupTask[];
      setTasks((current) => before
        ? [...(current ?? []), ...page.filter((item) => !current?.some((entry) => entry.id === item.id))]
        : page);
      setHasMore(page.length === 25);
    } catch (error) {
      setError(flowError(error, "Não foi possível carregar as tarefas."));
    } finally {
      setBusy(false);
    }
  }

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const selected = (key: string) => String(form.get(key) ?? "").trim();
    const due = selected("due");
    const fields = {
      source_message_id: selected("source"),
      title: selected("title"),
      owner_id: selected("owner") || null,
      demand_id: selected("demand") || null,
      due_at: due ? new Date(due).toISOString() : null,
    };
    const payload = JSON.stringify(fields);
    if (attempt.current && attempt.current.payload !== payload) {
      setError("Cancele e confira se a tentativa anterior foi salva antes de enviar dados diferentes.");
      return;
    }
    attempt.current ??= { id: crypto.randomUUID(), payload };
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const { data } = await commercialApi.addGroupTask(workspaceId, conversationId, {
        request_id: attempt.current.id,
        ...fields,
      });
      const task = data as GroupTask;
      setTasks((current) => [task, ...(current ?? []).filter((item) => item.id !== task.id)]);
      attempt.current = null;
      setAdding(false);
      setNotice("Tarefa criada.");
    } catch (error) {
      setError(flowError(error, "Não foi possível criar a tarefa."));
    } finally {
      setBusy(false);
    }
  }

  async function setStatus(task: GroupTask, status: DemandStatus) {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const { data } = await commercialApi.setGroupTaskStatus(workspaceId, conversationId, task.id, status);
      setTasks((current) => (current ?? []).map((item) => item.id === task.id ? data as GroupTask : item));
      setNotice("Tarefa atualizada.");
    } catch (error) {
      setError(flowError(error, "Não foi possível atualizar a tarefa."));
    } finally {
      setBusy(false);
    }
  }

  return <div className="grid gap-2 border-t border-border pt-3">
    <div className="flex items-center justify-between gap-2">
      <h2 className="text-sm font-semibold">Tarefas do grupo</h2>
      <Button variant="outline" size="sm" aria-expanded={open} onClick={() => {
        setOpen(!open);
        if (!open && !tasks && !busy) void load();
      }}>{open ? "Ocultar" : "Ver tarefas"}</Button>
    </div>
    {open && <>
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      {notice && <p role="status" className="text-sm text-slate-700">{notice}</p>}
      {!tasks && !error && <p role="status" className="text-sm text-slate-600">Carregando tarefas…</p>}
      {!tasks && error && <Button size="sm" variant="outline" onClick={() => void load()} disabled={busy}>Tentar novamente</Button>}
      {tasks && <>
        {tasks.length === 0 && <p className="text-sm text-slate-600">Nenhuma tarefa neste grupo.</p>}
        {tasks.map((task) => <div key={task.id} className="grid min-w-0 gap-1 border-b border-border pb-2 text-sm">
          <p className="font-medium break-words">{task.title}</p>
          <p className="break-words text-xs text-slate-600">
            {participantLabel(task.participantId, task.participantName)}
            {task.demandId === demand?.id ? (" · " + demand.title) : ""}
          </p>
          {task.dueAt && <time className="text-xs text-slate-600" dateTime={task.dueAt}>{new Date(task.dueAt).toLocaleString("pt-BR")}</time>}
          <Select aria-label={"Estado da tarefa " + task.title} value={task.status} disabled={busy}
            onChange={(event) => void setStatus(task, event.target.value as DemandStatus)}>
            {Object.entries(statusLabels).map(([value, label]) => <option value={value} key={value}>{label}</option>)}
          </Select>
        </div>)}
        {hasMore && <Button size="sm" variant="outline" disabled={busy} onClick={() => void load(tasks.at(-1))}>Ver mais tarefas</Button>}
        {sources.length > 0 && !adding && <Button size="sm" variant="outline" onClick={() => setAdding(true)} disabled={busy}>Criar tarefa</Button>}
        {!sources.length && !adding && <p className="text-xs text-slate-600">Para criar uma tarefa, é preciso ter uma mensagem recente com remetente identificado.</p>}
      </>}
      {adding && <form className="grid gap-2 text-sm" onSubmit={create}>
        <label className="grid min-w-0 gap-1">Mensagem de origem
          <Select name="source" required defaultValue="">
            <option value="">Escolha uma mensagem</option>
            {sources.slice().reverse().map((message) => <option key={message.id} value={message.id}>
              {participantLabel(message.groupParticipantId!, message.senderName)}{" — "}
              {message.content?.replace(/\s+/g, " ").slice(0, 65) || "Anexo"}
            </option>)}
          </Select>
        </label>
        <label className="grid gap-1">Nome da tarefa<Input name="title" required maxLength={160} /></label>
        <label className="grid gap-1">Responsável<Select name="owner" defaultValue="">
          <option value="">Sem responsável</option>
          {members.map((member) => <option key={member.userId} value={member.userId}>{member.user?.name ?? member.userId}</option>)}
        </Select></label>
        <label className="grid gap-1">Prazo<Input name="due" type="datetime-local" /></label>
        {demand && <label className="flex items-start gap-2 break-words text-sm">
          <input type="checkbox" name="demand" value={demand.id} className="mt-1 accent-primary" />
          Vincular à demanda {demand.title}
        </label>}
        <div className="flex justify-end gap-2">
          <Button size="sm" variant="ghost" type="button" disabled={busy} onClick={() => {
            const shouldRefresh = attempt.current !== null;
            attempt.current = null;
            setAdding(false);
            if (shouldRefresh) void load();
          }}>Cancelar</Button>
          <Button size="sm" type="submit" disabled={busy}>Salvar tarefa</Button>
        </div>
      </form>}
    </>}
  </div>;
}
