"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/form";

type Slot = { id: string; starts_at: string; ends_at: string };
type Booking = { id: string; title: string; status: "pending"; slots: Slot[] }
  | ({ title: string; status: "confirmed" } & Slot)
  | { id: string; title: string; status: "cancelled" };

const date = new Intl.DateTimeFormat("pt-BR", { weekday: "short", day: "numeric", month: "short", year: "numeric" });
const time = new Intl.DateTimeFormat("pt-BR", { hour: "2-digit", minute: "2-digit", timeZoneName: "short" });

function period(slot: Slot) {
  const start = new Date(slot.starts_at);
  const end = new Date(slot.ends_at);
  const endDate = date.format(end);
  const startDate = date.format(start);
  return `${startDate} · ${time.format(start)} – ${endDate === startDate ? "" : endDate + " · "}${time.format(end)}`;
}

export function BookingRequests({ base, token }: { base: string; token: string }) {
  const path = base + "/booking-requests";
  const [items, setItems] = useState<Booking[]>([]);
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState<string | null>(null);
  const [failure, setFailure] = useState<{ id: string; detail: string } | null>(null);
  const [feedback, setFeedback] = useState("");
  const [selected, setSelected] = useState<Record<string, string>>({});
  const focusConfirmation = useRef("");

  useEffect(() => {
    if (busy) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const response = await fetch(path, {
          headers: { Authorization: `Bearer ${token}` }, credentials: "omit", cache: "no-store",
          signal: controller.signal,
        });
        if (response.ok && !controller.signal.aborted) {
          const result: { items: Booking[] } = await response.json();
          if (!controller.signal.aborted) setItems(result.items);
        }
      } catch { /* The chat stays available. Retry the list at the next refresh. */ }
      if (!controller.signal.aborted) timer = setTimeout(refresh, 10000);
    }
    void refresh();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [path, token, revision, busy]);

  async function confirm(event: FormEvent<HTMLFormElement>, bookingId: string) {
    event.preventDefault();
    const slotId = new FormData(event.currentTarget).get("slot_id");
    if (!slotId || busy) return;
    setBusy(bookingId);
    setFailure(null);
    setFeedback("");
    try {
      const response = await fetch(`${path}/${bookingId}/confirm`, {
        method: "POST", credentials: "omit", cache: "no-store",
        headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
        body: JSON.stringify({ slot_id: slotId }),
      });
      if (!response.ok) {
        const result: { detail?: unknown } = await response.json().catch(() => ({}));
        const detail = response.status === 409 && typeof result.detail === "string" ? result.detail
          : response.status === 404 ? "O pedido ficou indisponível nesta sessão."
          : "Não foi possível confirmar o horário. Tente novamente.";
        setFailure({ id: bookingId, detail });
        return;
      }
      const updated: Booking = await response.json();
      setItems((current) => current.map((item) => item.id === updated.id ? updated : item));
      if (updated.status === "confirmed") {
        focusConfirmation.current = updated.id;
        setFeedback(`Horário confirmado. ${period(updated)}.`);
      }
    } catch {
      setFailure({ id: bookingId, detail: "Não foi possível verificar a confirmação. Confira o horário ou tente novamente." });
    } finally {
      setBusy(null);
    }
  }

  if (!items.length && !failure) return null;
  return <section className="max-h-64 overflow-y-auto border-t border-border px-4 py-3" aria-labelledby="booking-heading">
    <h2 id="booking-heading" className="mb-1 text-sm font-semibold">Agendamento</h2>
    <div className="divide-y divide-border">
      {items.map((item) => <div key={item.id} className="grid gap-2 py-2">
        <p className="text-sm font-medium [overflow-wrap:anywhere]">{item.title}</p>
        {item.status === "confirmed" ? <p tabIndex={-1} className="text-sm text-slate-700" ref={(node) => {
          if (node && focusConfirmation.current === item.id) {
            focusConfirmation.current = "";
            node.focus();
          }
        }}>Confirmado · {period(item)}</p> :
        item.status === "cancelled" ? <p className="text-sm text-slate-600">Horário cancelado pela equipe.</p> :
        item.slots.length ? <form className="grid gap-2 min-[400px]:grid-cols-[1fr_auto] min-[400px]:items-end"
          onSubmit={(event) => void confirm(event, item.id)}>
          <label className="grid min-w-0 gap-1 text-xs font-medium">Escolha o horário
            <Select name="slot_id" required disabled={!!busy} className="min-w-0"
              value={item.slots.some((slot) => slot.id === selected[item.id]) ? selected[item.id] : ""}
              onChange={(event) => setSelected({ ...selected, [item.id]: event.target.value })}>
              <option value="" disabled>Selecione um horário</option>
              {item.slots.map((slot) => <option key={slot.id} value={slot.id}>{period(slot)}</option>)}
            </Select>
          </label>
          <Button type="submit" variant="outline" className="h-10" disabled={!!busy}>
            {busy === item.id ? "Confirmando…" : "Confirmar horário"}
          </Button>
        </form> : <div className="flex flex-wrap items-center gap-2">
          <p className="text-sm text-slate-600">Sem horários disponíveis no momento.</p>
          <Button size="sm" type="button" variant="ghost" onClick={() => setRevision((value) => value + 1)}>Atualizar</Button>
        </div>}
      </div>)}
    </div>
    {failure && <p role="alert" className="text-sm text-danger">{failure.detail}</p>}
    <p role="status" className="sr-only">{feedback}</p>
  </section>;
}
