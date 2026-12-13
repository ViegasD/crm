"use client";

import { useState, type FormEvent } from "react";
import { customerBillingApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/form";
import { InvoiceCadencePanel } from "./invoice-cadence-panel";

type Charge = { id: string; status: string; method: string; amountCents: number; dueOn: string; checkedAt: string };
type Payment = Charge & { pix: string | null; boletoLine: string | null; invoiceUrl: string | null; boletoUrl: string | null };
const money = new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL" });
const debtState: Record<string, string> = {
  PENDING: "Pendente", OVERDUE: "Vencida", RECEIVED: "Recebida", CONFIRMED: "Confirmada", RECEIVED_IN_CASH: "Recebida",
  REFUNDED: "Estornada", REFUND_REQUESTED: "Estorno solicitado", REFUND_IN_PROGRESS: "Estorno em andamento",
  DUNNING_REQUESTED: "Em cobrança", DUNNING_RECEIVED: "Recebida em cobrança", AWAITING_RISK_ANALYSIS: "Em análise",
  CHARGEBACK_REQUESTED: "Contestada", CHARGEBACK_DISPUTE: "Contestada",
};

function formatDueDate(date: string) {
  return new Date(`${date}T00:00:00`).toLocaleDateString("pt-BR");
}

export function CustomerBillingContext({ workspace, conversation }: { workspace: string; conversation: string }) {
  const [open, setOpen] = useState(false);
  const [linked, setLinked] = useState<boolean | null>(null);
  const [items, setItems] = useState<Charge[]>([]);
  const [selected, setSelected] = useState<Payment | null>(null);
  const [flowInvoiceId, setFlowInvoiceId] = useState<string | null>(null);
  const [flowChoice, setFlowChoice] = useState("");
  const [flowConfirmed, setFlowConfirmed] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function reload() {
    const { data } = await customerBillingApi.list(workspace, conversation);
    if (typeof data?.linked !== "boolean" || !Array.isArray(data.items)) {
      throw new Error("O CRM retornou uma lista de cobranças inválida.");
    }
    setLinked(data.linked);
    setItems(data.items);
    setFlowInvoiceId(data.flowPaymentInvoiceId ?? null);
    setFlowChoice(data.flowPaymentInvoiceId ?? "");
    setFlowConfirmed(false);
  }

  async function run(action: () => Promise<void>) {
    setError("");
    setBusy(true);
    try { await action(); }
    catch (error) { setError(flowError(error, "Não foi possível concluir a consulta de cobrança.")); }
    finally { setBusy(false); }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const id = String(new FormData(form).get("id") ?? "").trim();
    await run(async () => {
      if (linked) await customerBillingApi.invoice(workspace, conversation, id);
      else await customerBillingApi.link(workspace, conversation, id);
      await reload();
      form.reset();
    });
  }

  async function authorizeFlow(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!flowChoice || !flowConfirmed || flowChoice === flowInvoiceId) return;
    await run(async () => {
      const { data } = await customerBillingApi.authorizeFlowPayment(workspace, conversation, flowChoice);
      setFlowInvoiceId(data.invoiceId);
      setFlowConfirmed(false);
    });
  }

  return <section className="grid gap-2 border-b border-border p-4">
    <div className="flex items-center justify-between gap-2">
      <h2 className="text-sm font-semibold">Cobranças</h2>
      <Button variant="outline" size="sm" aria-expanded={open} onClick={() => {
        setOpen(!open);
        if (!open) void run(reload);
        else setSelected(null);
      }}>{open ? "Fechar" : "Consultar"}</Button>
    </div>
    {open && <>
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      {busy && <p role="status" className="text-xs text-slate-600">Consultando cobranças…</p>}
      {linked !== null && <form className="grid gap-2 text-sm" onSubmit={submit} key={String(linked)}>
        <label className="grid gap-1">{linked ? "Identificador da cobrança" : "Identificador do cliente no Asaas"}
          <Input name="id" required maxLength={80} placeholder={linked ? "pay_…" : "cus_…"} />
        </label>
        <Button size="sm" type="submit" disabled={busy}>{linked ? "Consultar cobrança" : "Verificar cliente"}</Button>
      </form>}
      <ul className="divide-y divide-border">{items.map((charge) => <li key={charge.id} className="grid gap-1 py-2 text-sm">
        <strong>{money.format(charge.amountCents / 100)}</strong>
        <span className="text-xs text-slate-600">{debtState[charge.status] ?? charge.status} · {formatDueDate(charge.dueOn)}</span>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => run(async () => {
          setSelected(null);
          const { data } = await customerBillingApi.payment(workspace, conversation, charge.id);
          setSelected(data);
          setItems((current) => current.map((item) => item.id === charge.id ? data : item));
        })}>Atualizar e ver segunda via</Button>
        {selected?.id === charge.id && <div className="grid gap-2 border border-border p-2 text-xs">
          {!selected.invoiceUrl && !selected.pix && !selected.boletoLine && <p>O Asaas não retornou meios de pagamento para esta cobrança.</p>}
          {selected.invoiceUrl && <a className="text-primary underline" href={selected.invoiceUrl} target="_blank" rel="noreferrer">Abrir cobrança no Asaas</a>}
          {selected.boletoUrl && <a className="text-primary underline" href={selected.boletoUrl} target="_blank" rel="noreferrer">Abrir boleto</a>}
          {selected.pix && <label className="grid gap-1">Pix copia e cola<Input readOnly value={selected.pix} onFocus={(event) => event.currentTarget.select()} /></label>}
          {selected.boletoLine && <label className="grid gap-1">Linha digitável<Input readOnly value={selected.boletoLine} onFocus={(event) => event.currentTarget.select()} /></label>}
          <InvoiceCadencePanel key={charge.id} workspace={workspace} conversation={conversation} invoice={charge.id}
            payable={["PENDING", "OVERDUE"].includes(selected.status) && !!selected.invoiceUrl} />
        </div>}
      </li>)}</ul>
      {linked && (items.length > 0 || flowInvoiceId) && <form className="grid gap-2 border-t border-border pt-3" onSubmit={authorizeFlow}>
        <label className="grid gap-1.5 text-sm font-semibold">
          Pagamento no fluxo
          <Select className="font-normal" value={flowChoice} onChange={(event) => {
            setFlowChoice(event.target.value);
            setFlowConfirmed(false);
          }} disabled={busy}>
            <option value="">Selecione uma cobrança</option>
            {items.map((item) => <option key={item.id} value={item.id}>
              {money.format(item.amountCents / 100)} · {formatDueDate(item.dueOn)} · {item.id.slice(0, 8)}
            </option>)}
            {flowInvoiceId && !items.some((item) => item.id === flowInvoiceId) &&
              <option value={flowInvoiceId}>Cobrança autorizada · {flowInvoiceId.slice(0, 8)}</option>}
          </Select>
        </label>
        <p className="text-xs text-slate-600">
          A condição do fluxo consulta o estado desta cobrança no Asaas para o destinatário vinculado.
        </p>
        {flowInvoiceId && <p className="text-xs font-medium" role="status">
          Cobrança autorizada · {flowInvoiceId.slice(0, 8)}
        </p>}
        {flowChoice && flowChoice !== flowInvoiceId && <>
          <label className="flex items-start gap-2 text-xs">
            <input type="checkbox" className="mt-0.5" checked={flowConfirmed} disabled={busy}
              onChange={(event) => setFlowConfirmed(event.target.checked)} />
            Confirmo que este destinatário pode receber o estado do pagamento desta cobrança.
          </label>
          <Button type="submit" size="sm" variant="outline" disabled={busy || !flowConfirmed}>Autorizar consulta</Button>
        </>}
        {flowInvoiceId && <Button type="button" size="sm" variant="ghost" className="justify-self-start" disabled={busy}
          onClick={() => void run(async () => {
            await customerBillingApi.revokeFlowPayment(workspace, conversation);
            setFlowInvoiceId(null);
            setFlowChoice("");
            setFlowConfirmed(false);
          })}>Revogar autorização</Button>}
      </form>}
    </>}
  </section>;
}
