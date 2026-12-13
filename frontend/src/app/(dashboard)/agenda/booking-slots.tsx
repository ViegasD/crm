"use client";

import { isAxiosError } from "axios";
import { useEffect, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input, Label, Select } from "@/components/ui/form";
import api from "@/lib/api";
import type { WorkspaceMember } from "@/types/conversation";

type Slot = { id: string; title: string; agentId: string; startsAt: string; endsAt: string; booked: boolean };
type Result = { items: Slot[]; nextOffset: number | null };
const dateTime = new Intl.DateTimeFormat("pt-BR", { dateStyle: "short", timeStyle: "short" });

function messageFor(error: unknown, fallback: string) {
  const detail: unknown = isAxiosError(error) ? error.response?.data?.detail : null;
  return typeof detail === "string" ? detail : fallback;
}

export function BookingSlots({ workspaceId, members }: { workspaceId: string; members: WorkspaceMember[] }) {
  const path = `/api/v1/workspaces/${workspaceId}/service-operations/booking-slots`;
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<Slot[] | null>(null);
  const [offset, setOffset] = useState<number | null>(null);
  const [page, setPage] = useState(0);
  const [revision, setRevision] = useState(0);
  const [loadError, setLoadError] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void api.get<Result>(path, { params: { offset: page }, signal: controller.signal }).then(({ data }) => {
      if (!controller.signal.aborted) {
        setItems(data.items);
        setOffset(data.nextOffset);
        setLoadError(false);
      }
    }).catch(() => {
      if (!controller.signal.aborted) setLoadError(true);
    });
    return () => controller.abort();
  }, [path, open, page, revision]);

  function refresh() {
    setItems(null);
    setOffset(null);
    setPage(0);
    setRevision((value) => value + 1);
  }

  async function publish(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const values = new FormData(form);
    const start = new Date(String(values.get("starts_at")));
    const end = new Date(String(values.get("ends_at")));
    if (!(end.getTime() > start.getTime()) || start.getTime() < Date.now()) {
      setError("Informe um horário futuro com término depois do início.");
      setMessage("");
      return;
    }
    setBusy("publish");
    setError("");
    setMessage("");
    try {
      await api.post(path, {
        title: String(values.get("title")).trim(), agent_id: values.get("agent_id"),
        starts_at: start.toISOString(), ends_at: end.toISOString(),
      });
      form.reset();
      refresh();
      setMessage("Horário publicado.");
    } catch (failure) {
      setError(messageFor(failure, "Não foi possível publicar o horário."));
    } finally {
      setBusy(null);
    }
  }

  async function withdraw(slot: Slot) {
    if (busy) return;
    setBusy(slot.id);
    setError("");
    setMessage("");
    try {
      await api.delete(`${path}/${slot.id}`);
      refresh();
      setMessage("Horário retirado.");
    } catch (failure) {
      setError(messageFor(failure, "Não foi possível retirar o horário."));
      refresh();
    } finally {
      setBusy(null);
    }
  }

  return <details className="rounded-lg border border-border bg-white" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary className="cursor-pointer rounded-lg px-4 py-3 text-sm font-semibold focus-visible:outline-2 focus-visible:outline-primary">
      Horários para autoagendamento
    </summary>
    {open && <div className="grid gap-3 border-t border-border px-4 py-4">
      <p className="text-sm text-slate-600">Clientes podem escolher estes horários no Webchat quando o fluxo usar o mesmo nome de serviço.</p>
      <form onSubmit={publish} aria-label="Publicar horário" className="grid gap-3 sm:grid-cols-2 lg:grid-cols-[1.2fr_1fr_1fr_1fr_auto] lg:items-end">
        <Label className="grid min-w-0 gap-1.5">Serviço
          <Input name="title" required maxLength={120} placeholder="Ex. Atendimento inicial" />
        </Label>
        <Label className="grid min-w-0 gap-1.5">Responsável
          <Select name="agent_id" required defaultValue="">
            <option value="" disabled>Selecione</option>
            {members.map((item) => <option key={item.userId} value={item.userId}>{item.user?.name ?? item.userId}</option>)}
          </Select>
        </Label>
        <Label className="grid min-w-0 gap-1.5">Início<Input name="starts_at" type="datetime-local" required className="min-w-0" /></Label>
        <Label className="grid min-w-0 gap-1.5">Fim<Input name="ends_at" type="datetime-local" required className="min-w-0" /></Label>
        <Button type="submit" variant="outline" className="h-10 sm:w-fit" disabled={!!busy}>
          {busy === "publish" ? "Publicando…" : "Publicar horário"}
        </Button>
      </form>
      <p className="text-xs text-slate-600">Fuso deste dispositivo · {Intl.DateTimeFormat().resolvedOptions().timeZone}</p>
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      {message && <p role="status" className="text-sm text-slate-700">{message}</p>}
      {loadError ? <div className="flex flex-wrap items-center gap-2 text-sm">
        <span role="status">Não foi possível carregar os horários.</span>
        <Button type="button" size="sm" variant="outline" onClick={refresh}>Tentar novamente</Button>
      </div> : !items ? <p role="status" className="text-sm text-slate-600">Carregando horários…</p> :
      items.length ? <ul aria-label="Horários publicados" className="divide-y divide-border border-t border-border">
        {items.map((slot) => <li key={slot.id} className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm">
          <div className="min-w-0 [overflow-wrap:anywhere]">
            <p className="font-medium">{slot.title}</p>
            <p className="text-slate-600">{dateTime.formatRange(new Date(slot.startsAt), new Date(slot.endsAt))} · {members.find((member) => member.userId === slot.agentId)?.user?.name ?? "Responsável"}</p>
          </div>
          {slot.booked ? <span className="text-xs font-medium text-slate-700">Reservado</span> :
            <Button type="button" variant="ghost" size="sm" disabled={!!busy}
              aria-label={`Retirar ${slot.title}, ${dateTime.format(new Date(slot.startsAt))}`}
              onClick={() => void withdraw(slot)}>{busy === slot.id ? "Retirando…" : "Retirar horário"}</Button>}
        </li>)}
      </ul> : <p className="text-sm text-slate-600">Sem horários publicados.</p>}
      {(page > 0 || offset !== null) && <div className="flex gap-2">
        <Button type="button" variant="outline" size="sm" disabled={page === 0 || !items}
          onClick={() => { setItems(null); setPage(page - 50); }}>Anteriores</Button>
        <Button type="button" variant="outline" size="sm" disabled={offset === null || !items}
          onClick={() => { if (offset !== null) { setItems(null); setPage(offset); } }}>Próximos</Button>
      </div>}
    </div>}
  </details>;
}
