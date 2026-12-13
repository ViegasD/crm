"use client";

import { useEffect, useState, type FormEvent } from "react";
import Link from "next/link";
import { CalendarClock, ChevronDown } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input, Select, Textarea } from "@/components/ui/form";
import api from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import type { WorkspaceMember } from "@/types/conversation";
import { ErpService, type ErpServiceLink } from "./erp-service";

const statusLabels = {
  unknown: "A verificar", operational: "Operacional", degraded: "Instável", unavailable: "Indisponível",
};
const dateFormat = new Intl.DateTimeFormat("pt-BR", { dateStyle: "short", timeStyle: "short" });

interface ServiceStatus {
  serviceName: string;
  status: keyof typeof statusLabels;
  note: string | null;
  publishToFlow: boolean;
  updatedAt: string;
}

interface Appointment {
  id: string;
  title: string;
  agentId: string;
  startsAt: string;
  endsAt: string;
  publishToFlow: boolean;
  revision: number;
}

interface Context {
  serviceStatus: ServiceStatus | null;
  erpService: ErpServiceLink | null;
  activeAppointments: Appointment[];
}

type History = { id: string; actorId?: string; action: string; occurredAt: string;
  result: { title?: string; serviceName?: string } };

const actionLabels: Record<string, string> = {
  service_status_created: "Status registrado",
  service_status_updated: "Status atualizado",
  erp_service_linked: "Serviço vinculado ao ERP",
  erp_service_configured: "Vínculo com o ERP ajustado",
  erp_service_observed: "Situação recebida do ERP",
  erp_service_unlinked: "Serviço desvinculado do ERP",
  appointment_created: "Agendamento criado",
  appointment_updated: "Agendamento alterado",
  appointment_cancelled: "Agendamento cancelado",
  flow_request_appointment: "Agendamento solicitado no fluxo",
  flow_request_documents: "Documentos solicitados no fluxo",
  flow_request_billing: "Cobrança solicitada no fluxo",
};

function localInput(value?: string) {
  if (!value) return "";
  const date = new Date(value);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}

export function ServiceOperations({ workspaceId, conversationId, members, admin }: {
  workspaceId: string; conversationId: string; members: WorkspaceMember[]; admin: boolean;
}) {
  const [open, setOpen] = useState(false);
  return <section aria-label="Serviço e agenda" className="border-b border-border">
    <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}
      className="flex w-full items-center gap-2 px-4 py-3 text-left text-sm font-semibold hover:bg-surface-2">
      <CalendarClock className="size-4" aria-hidden /> Serviço e agenda
      <ChevronDown className={`ml-auto size-4 text-muted ${open ? "rotate-180" : ""}`} aria-hidden />
    </button>
    {open && <OperationsPanel workspaceId={workspaceId} conversationId={conversationId} members={members} admin={admin} />}
  </section>;
}

function OperationsPanel({ workspaceId, conversationId, members, admin }: {
  workspaceId: string; conversationId: string; members: WorkspaceMember[]; admin: boolean;
}) {
  const base = `/api/v1/workspaces/${workspaceId}/conversations/${conversationId}/service-operations`;
  const [data, setData] = useState<Context | null>(null);
  const [editingStatus, setEditingStatus] = useState(false);
  const [appointment, setAppointment] = useState<Appointment | "new" | null>(null);
  const [cancel, setCancel] = useState<Appointment | null>(null);
  const [history, setHistory] = useState<History[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  async function load() {
    const { data } = await api.get<Context>(base);
    setData(data);
  }

  useEffect(() => {
    const abort = new AbortController();
    void api.get<Context>(base, { signal: abort.signal }).then(({ data }) => {
      if (!abort.signal.aborted) setData(data);
    }).catch((reason) => {
      if (!abort.signal.aborted) setError(flowError(reason, "Não foi possível abrir o contexto de serviço."));
    });
    return () => abort.abort();
  }, [base]);

  async function run(work: () => Promise<void>, fallback: string) {
    setBusy(true);
    setError("");
    setNotice("");
    try { await work(); }
    catch (reason) { setError(flowError(reason, fallback)); }
    finally { setBusy(false); }
  }

  async function refreshAfterChange(message: string) {
    setNotice(message);
    await load();
    if (history) setHistory((await api.get<History[]>(base + "/history")).data);
  }

  function saveStatus(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void run(async () => {
      await api.put(base + "/status", {
        service_name: form.get("name"), status: form.get("status"), note: String(form.get("note") ?? "").trim() || null,
        publish_to_flow: form.has("publish"),
      });
      setEditingStatus(false);
      await refreshAfterChange("Status salvo.");
    }, "Não foi possível salvar o status.");
  }

  function saveAppointment(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void run(async () => {
      const body = {
        title: form.get("title"), agent_id: form.get("agent"), publish_to_flow: form.has("publish"),
        starts_at: new Date(String(form.get("start"))).toISOString(), ends_at: new Date(String(form.get("end"))).toISOString(),
      };
      if (appointment && appointment !== "new") {
        await api.patch(`${base}/appointments/${appointment.id}`, { ...body, revision: appointment.revision });
      } else {
        await api.post(base + "/appointments", body);
      }
      setAppointment(null);
      await refreshAfterChange("Agendamento salvo.");
    }, "Não foi possível salvar o agendamento.");
  }

  const record = data?.serviceStatus;
  const existing = appointment !== "new" ? appointment : null;
  return <div className="space-y-4 px-4 pb-4 text-sm">
    {!data && !error && <p role="status" className="text-muted">Carregando…</p>}
    {error && <p role="alert" className="text-danger">{error}</p>}
    {!data && error && <Button size="sm" variant="outline" loading={busy}
      onClick={() => void run(load, "Não foi possível carregar o serviço e a agenda.")}>Tentar novamente</Button>}
    {notice && <p role="status" className="text-muted">{notice}</p>}
    {data && <>
      <section className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-1">
          <h3 className="font-medium">Status do serviço</h3>
          {!editingStatus && <Button variant="ghost" size="sm" onClick={() => setEditingStatus(true)}>{record ? "Editar" : "Registrar"}</Button>}
        </div>
        {!editingStatus && (record ? <>
          <p className="break-words">{record.serviceName} · {statusLabels[record.status]}</p>
          <p className="text-xs text-muted">Registro interno · {dateFormat.format(new Date(record.updatedAt))}</p>
          {record.note && <p className="whitespace-pre-wrap break-words text-xs">{record.note}</p>}
        </> : <p className="text-xs text-muted">Sem status registrado.</p>)}
        {editingStatus && <form onSubmit={saveStatus} className="grid gap-2">
          <label className="grid gap-1">Serviço<Input name="name" required defaultValue={record?.serviceName} maxLength={120} /></label>
          <label className="grid gap-1">Status<Select name="status" defaultValue={record?.status ?? "unknown"}>
            {Object.entries(statusLabels).map(([key, value]) => <option key={key} value={key}>{value}</option>)}
          </Select></label>
          <label className="grid gap-1">Observação interna<Textarea name="note" defaultValue={record?.note ?? ""} maxLength={500} rows={2} /></label>
          <label className="flex items-start gap-2 text-xs">
            <input className="mt-0.5" type="checkbox" name="publish" defaultChecked={record?.publishToFlow} /> Permitir consulta deste status em fluxos
          </label>
          <div className="flex gap-1">
            <Button type="submit" size="sm" loading={busy}>Salvar status</Button>
            <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={() => setEditingStatus(false)}>Voltar</Button>
          </div>
        </form>}
      </section>
      {(admin || data.erpService) && <ErpService base={base} link={data.erpService} admin={admin} refresh={load} />}
      <section className="space-y-2 border-t border-border pt-3">
        <div className="flex flex-wrap items-center justify-between gap-1">
          <h3 className="font-medium">Agenda interna</h3>
          {!appointment && <Button variant="ghost" size="sm" onClick={() => { setAppointment("new"); setCancel(null); }}>Agendar</Button>}
        </div>
        <Link href="/agenda" className="inline-flex min-h-7 items-center rounded-md text-xs font-medium text-slate-700 underline underline-offset-4 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary">
          Ver agenda da equipe
        </Link>
        {!data.activeAppointments.length && !appointment && <p className="text-xs text-muted">Nenhum agendamento futuro.</p>}
        {data.activeAppointments.map((item) => <div key={item.id} className="rounded-md border border-border p-2">
          <p className="break-words font-medium">{item.title}</p>
          <p className="text-xs text-muted">{dateFormat.format(new Date(item.startsAt))} · {members.find((m) => m.userId === item.agentId)?.user?.name ?? "Responsável"}</p>
          <div className="flex flex-wrap gap-1">
            <Button size="sm" variant="ghost" onClick={() => { setAppointment(item); setCancel(null); }}>Editar</Button>
            <Button size="sm" variant="ghost" onClick={() => { setCancel(item); setAppointment(null); }}>Cancelar agendamento</Button>
          </div>
          {cancel?.id === item.id && <div className="space-y-1">
            <p className="text-xs">O horário ficará disponível na agenda.</p>
            <Button size="sm" variant="outline" loading={busy} onClick={() => void run(async () => {
              await api.delete(`${base}/appointments/${item.id}`, { params: { revision: item.revision } });
              setCancel(null);
              await refreshAfterChange("Agendamento cancelado.");
            }, "Não foi possível cancelar o agendamento.")}>Confirmar cancelamento</Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => setCancel(null)}>Voltar</Button>
          </div>}
        </div>)}
        {appointment && <form key={existing?.id ?? "new"} onSubmit={saveAppointment} className="grid gap-2">
          <label className="grid gap-1">Assunto<Input name="title" required maxLength={120} defaultValue={existing?.title} /></label>
          <label className="grid gap-1">Responsável<Select name="agent" required defaultValue={existing?.agentId ?? ""}>
            <option value="">Selecione</option>
            {members.map((m) => <option key={m.userId} value={m.userId}>{m.user?.name ?? m.userId}</option>)}
          </Select></label>
          <label className="grid gap-1">Início<Input name="start" type="datetime-local" required defaultValue={localInput(existing?.startsAt)} /></label>
          <label className="grid gap-1">Fim<Input name="end" type="datetime-local" required defaultValue={localInput(existing?.endsAt)} /></label>
          <label className="flex items-start gap-2 text-xs"><input className="mt-0.5" type="checkbox" name="publish"
            defaultChecked={existing?.publishToFlow} /> Permitir consulta do horário em fluxos</label>
          <div className="flex flex-wrap gap-1">
            <Button type="submit" size="sm" loading={busy}>Salvar agendamento</Button>
            <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={() => setAppointment(null)}>Voltar</Button>
          </div>
        </form>}
      </section>
      <Button size="sm" variant="ghost" aria-expanded={history !== null} disabled={busy} onClick={() => {
        if (history) setHistory(null);
        else void run(async () => setHistory((await api.get<History[]>(base + "/history", { params: { limit: 10 } })).data),
          "Não foi possível abrir o histórico.");
      }}>{history ? "Fechar histórico" : "Últimas alterações"}</Button>
      {history && <ul className="space-y-2 text-xs" aria-label="Últimas alterações">
        {!history.length && <li className="text-muted">Nenhuma alteração registrada.</li>}
        {history.map((item) => <li key={item.id}>
          <p>{actionLabels[item.action] ?? item.action}{item.result.title || item.result.serviceName ? ` · ${item.result.title ?? item.result.serviceName}` : ""}</p>
          <p className="text-muted">{dateFormat.format(new Date(item.occurredAt))}{members.find((m) => m.userId === item.actorId)?.user?.name
            ? ` · ${members.find((m) => m.userId === item.actorId)?.user?.name}` : ""}</p>
        </li>)}
      </ul>}
    </>}
  </div>;
}
