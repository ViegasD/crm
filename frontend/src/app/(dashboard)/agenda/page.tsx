"use client";

import Link from "next/link";
import { useEffect, useState, type FormEvent } from "react";
import { ArrowUpRight } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input, Label, Select } from "@/components/ui/form";
import api, { workspacesApi } from "@/lib/api";
import { useAuthStore } from "@/stores/auth-store";
import type { WorkspaceMember } from "@/types/conversation";
import { BookingSlots } from "./booking-slots";

interface Appointment {
  id: string;
  conversationId: string;
  title: string;
  agentName: string | null;
  startsAt: string;
  endsAt: string;
}

interface CalendarResult {
  items: Appointment[];
  nextOffset: number | null;
}

const dayFormat = new Intl.DateTimeFormat("pt-BR", { dateStyle: "full" });
const timeFormat = new Intl.DateTimeFormat("pt-BR", { hour: "2-digit", minute: "2-digit" });
const shortDate = new Intl.DateTimeFormat("pt-BR", { day: "2-digit", month: "2-digit" });

function localDate(date: Date) {
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${date.getFullYear()}-${month}-${day}`;
}

function initialDates() {
  const today = new Date();
  const last = new Date(today.getFullYear(), today.getMonth(), today.getDate() + 6);
  return { start: localDate(today), end: localDate(last) };
}

export default function AgendaPage() {
  const workspaceId = useAuthStore((state) => state.currentWorkspace?.id);
  return workspaceId && <Agenda key={workspaceId} workspaceId={workspaceId} />;
}

function Agenda({ workspaceId }: { workspaceId: string }) {
  const userId = useAuthStore((state) => state.user?.id);
  const [dates, setDates] = useState(initialDates);
  const [agent, setAgent] = useState("");
  const [filters, setFilters] = useState(() => ({ ...dates, agent, revision: 0 }));
  const [dateError, setDateError] = useState(false);
  const [members, setMembers] = useState<WorkspaceMember[]>([]);
  const [memberError, setMemberError] = useState(false);

  useEffect(() => {
    let current = true;
    void workspacesApi.listMembers(workspaceId).then(({ data }) => {
      if (current) setMembers(data);
    }).catch(() => {
      if (current) setMemberError(true);
    });
    return () => { current = false; };
  }, [workspaceId]);

  function applyFilters(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (dates.end < dates.start) {
      setDateError(true);
      return;
    }
    setDateError(false);
    setFilters((previous) => ({ ...dates, agent, revision: previous.revision + 1 }));
  }

  const role = members.find((member) => member.userId === userId)?.role;
  return <div className="h-full overflow-y-auto">
    <header className="border-b border-border bg-white px-4 py-3 sm:px-6">
      <h1 className="text-base font-semibold">Agenda de serviços</h1>
    </header>
    <div className="mx-auto grid max-w-6xl gap-5 p-4 sm:p-6">
      <form onSubmit={applyFilters} aria-label="Filtros da agenda"
        className="grid gap-3 rounded-lg border border-border bg-white p-4 min-[420px]:grid-cols-2 sm:grid-cols-[1fr_1fr_1.5fr_auto] sm:items-end">
        <Label className="grid min-w-0 gap-1.5">De
          <Input type="date" required value={dates.start} max="9999-12-30" className="min-w-0"
            onChange={(event) => { setDates({ ...dates, start: event.target.value }); setDateError(false); }} />
        </Label>
        <Label className="grid min-w-0 gap-1.5">Até
          <Input type="date" required value={dates.end} max="9999-12-30" className="min-w-0"
            aria-invalid={dateError} aria-describedby={dateError ? "agenda-date-error" : undefined}
            onChange={(event) => { setDates({ ...dates, end: event.target.value }); setDateError(false); }} />
        </Label>
        <Label className="col-span-full grid min-w-0 gap-1.5 sm:col-span-1">Responsável
          <Select value={agent} onChange={(event) => setAgent(event.target.value)} disabled={memberError}>
            <option value="">Todos os responsáveis</option>
            {members.map((member) => <option key={member.userId} value={member.userId}>{member.user?.name ?? member.userId}</option>)}
          </Select>
        </Label>
        <Button type="submit" className="col-span-full h-10 sm:col-span-1">Filtrar</Button>
        {dateError && <p id="agenda-date-error" role="alert" className="col-span-full text-sm text-danger">
          A data final deve ser igual ou posterior à data inicial.
        </p>}
        {memberError && <p role="status" className="col-span-full text-sm text-slate-600">Não foi possível carregar os responsáveis.</p>}
      </form>
      {(role === "admin" || role === "supervisor") && <BookingSlots workspaceId={workspaceId} members={members} />}
      <CalendarResults key={filters.revision} workspaceId={workspaceId} {...filters} />
    </div>
  </div>;
}

function CalendarResults({ workspaceId, start, end, agent }: {
  workspaceId: string; start: string; end: string; agent: string;
}) {
  const [result, setResult] = useState<CalendarResult | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const [request, setRequest] = useState({ offset: 0 });
  const firstDay = new Date(`${start}T00:00:00`);
  const nextOffset = result?.nextOffset;

  useEffect(() => {
    const controller = new AbortController();
    const lastDay = new Date(`${end}T00:00:00`);
    lastDay.setDate(lastDay.getDate() + 1);
    void api.get<CalendarResult>(`/api/v1/workspaces/${workspaceId}/service-operations/calendar`, {
      signal: controller.signal,
      params: {
        starts_at: new Date(`${start}T00:00:00`).toISOString(),
        ends_at: lastDay.toISOString(),
        agent_id: agent || undefined,
        offset: request.offset,
      },
    }).then(({ data }) => {
      if (controller.signal.aborted) return;
      setResult((previous) => ({
        items: [...(request.offset ? previous?.items ?? [] : []), ...data.items],
        nextOffset: data.nextOffset,
      }));
    }).catch((failure) => {
      if (controller.signal.aborted) return;
      const detail = failure.response?.data?.detail;
      setError(typeof detail === "string" ? detail : "Não foi possível carregar os agendamentos.");
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [agent, end, request, start, workspaceId]);

  function load(offset: number) {
    setLoading(true);
    setError("");
    setRequest({ offset });
  }

  const days = new Map<string, Appointment[]>();
  for (const item of result?.items ?? []) {
    const day = dayFormat.format(Math.max(firstDay.getTime(), Date.parse(item.startsAt)));
    const items = days.get(day) ?? [];
    items.push(item);
    days.set(day, items);
  }

  return <section aria-label="Agendamentos" className="grid gap-4">
    <p className="text-xs text-slate-600">Horários locais · {timeFormat.resolvedOptions().timeZone}</p>
    {Array.from(days, ([day, items]) => <section key={day} className="overflow-hidden rounded-lg border border-border bg-white">
      <h2 className="border-b border-border bg-surface-2 px-4 py-2.5 text-sm font-semibold first-letter:uppercase">{day}</h2>
      <ul className="divide-y divide-border">
        {items.map((item) => <li key={item.id}
          className="grid gap-1.5 px-4 py-3 text-sm md:grid-cols-[10rem_minmax(0,1fr)_auto] md:items-center md:gap-4">
          <AppointmentTime item={item} firstDay={firstDay} />
          <div className="min-w-0 break-words">
            <p className="font-medium">{item.title}</p>
            <p className="text-xs text-slate-600">{item.agentName ?? "Responsável indisponível"}</p>
          </div>
          <Link href={`/inbox?conv=${encodeURIComponent(item.conversationId)}`} prefetch={false}
            className="inline-flex min-h-8 w-fit items-center gap-1.5 rounded-md text-xs font-medium text-slate-700 underline underline-offset-4 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary">
            Protocolo {item.conversationId.slice(0, 8).toUpperCase()}<ArrowUpRight aria-hidden="true" className="size-3.5" />
          </Link>
        </li>)}
      </ul>
    </section>)}
    {loading && <p role="status" className="rounded-lg border border-border bg-white p-4 text-sm text-slate-600">Carregando agendamentos…</p>}
    {error && <div className="space-y-2 rounded-lg border border-border bg-white p-4">
      <p role="alert" className="text-sm text-danger">{error}</p>
      <Button variant="outline" onClick={() => load(request.offset)}>Tentar novamente</Button>
    </div>}
    {!loading && !error && !result?.items.length && <p role="status" className="rounded-lg border border-border bg-white p-4 text-sm text-slate-600">
      Nenhum agendamento no período selecionado.
    </p>}
    {!error && nextOffset != null && <Button variant="outline" className="justify-self-start"
      disabled={loading} onClick={() => load(nextOffset)}>Carregar mais</Button>}
  </section>;
}

function AppointmentTime({ item, firstDay }: { item: Appointment; firstDay: Date }) {
  const start = new Date(item.startsAt);
  const end = new Date(item.endsAt);
  return <p className="text-xs tabular-nums text-slate-700">
    <time dateTime={item.startsAt}>{start < firstDay && `${shortDate.format(start)} `}{timeFormat.format(start)}</time>
    {" – "}
    <time dateTime={item.endsAt}>{localDate(start) !== localDate(end) && `${shortDate.format(end)} `}{timeFormat.format(end)}</time>
  </p>;
}
