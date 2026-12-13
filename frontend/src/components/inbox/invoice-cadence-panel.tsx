"use client";

import { useEffect, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/form";
import { customerBillingApi, messagesApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { templateFieldKey, templatePreview, variableLabel, type InvoiceTemplateBinding, type InvoiceTemplateField,
  type OfficialTemplate } from "@/lib/whatsapp-templates";

export type BillingNotice = { id: string; invoiceId: string; scheduledOn: string; status: string; reason: string | null };
type Cadence = {
  scheduled: boolean; nextOn: string | null; days: number[]; stopReason: string | null; recipientLastFour: string;
  templateId?: string; bindings?: InvoiceTemplateBinding[];
};
type Props = { workspace: string; conversation: string; invoice: string; payable: boolean };
const invoiceFields: Record<InvoiceTemplateField, string> = {
  amount: "Valor", due_date: "Vencimento", invoice_url: "Link da cobrança",
};

const state: Record<string, string> = {
  queued: "Na fila", sent: "Enviado", delivered: "Entregue", read: "Lido",
  failed: "Falhou", cancelled: "Cancelado", unknown: "Envio sem confirmação",
};
const reason: Record<string, string> = {
  payment_recorded: "Pagamento registrado", invoice_removed: "Cobrança removida",
  invoice_not_open: "Cobrança encerrada", paused: "Pausa manual", schedule_stopped: "Programação interrompida",
  identity_or_channel_changed: "Vínculo ou canal mudou", provider_unavailable: "Provedor indisponível",
  invoice_changed: "Dados da cobrança mudaram", template_unavailable: "Modelo indisponível",
};

export function billingDate(iso: string) {
  return new Date(`${iso}T12:00:00`).toLocaleDateString("pt-BR");
}

export function NoticeRows({ notices }: { notices: BillingNotice[] }) {
  return <ul className="divide-y divide-border">
    {notices.map((notice) => <li key={notice.id} className="flex flex-wrap justify-between gap-1 py-2 text-xs text-slate-700">
      <time dateTime={notice.scheduledOn}>{billingDate(notice.scheduledOn)}</time>
      <span>{state[notice.status] ?? notice.status}{notice.reason ? ` · ${reason[notice.reason] ?? notice.reason}` : ""}</span>
    </li>)}
  </ul>;
}

export function InvoiceCadencePanel({ workspace, conversation, invoice, payable }: Props) {
  const [cadence, setCadence] = useState<Cadence | null>(null);
  const [notices, setNotices] = useState<BillingNotice[]>([]);
  const [catalog, setCatalog] = useState<OfficialTemplate[] | null>(null);
  const [template, setTemplate] = useState("");
  const [bindings, setBindings] = useState(new Map<string, InvoiceTemplateField>());
  const [after, setAfter] = useState<string | undefined>();
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const selection = catalog?.find((item) => item.id === template);
  const named = selection?.parameterFormat === "NAMED";
  const variables = named ? selection?.namedVariables ?? [] : [];
  const assigned = variables.flatMap((variable) => {
    const field = bindings.get(variable.name);
    return field ? [{ ...variable, field }] : [];
  });
  const complete = !named || (assigned.length === 3 && new Set(assigned.map((item) => item.field)).size === 3);
  const preview = selection ? templatePreview(selection, new Map(named ? variables.flatMap((variable, index) => {
    const field = bindings.get(variable.name);
    return field ? [[templateFieldKey(selection, index), `[${invoiceFields[field]}]`]] : [];
  }) : Object.values(invoiceFields).map((label, index) => [String(index + 1), `[${label}]`]))) : "";

  function selectTemplate(id: string) {
    setTemplate(id);
    setBindings(new Map(id === cadence?.templateId ? cadence.bindings?.map((item) => [item.name, item.field]) : []));
  }

  useEffect(() => {
    let current = true;
    customerBillingApi.cadence(workspace, conversation, invoice).then(({ data }) => {
      if (current) { setCadence(data.cadence); setNotices(data.notices); }
    }).catch((problem) => {
      if (current) setError(flowError(problem, "Não foi possível consultar os lembretes."));
    });
    return () => { current = false; };
  }, [workspace, conversation, invoice]);

  async function loadTemplates(cursor?: string) {
    setEditing(true);
    setError("");
    setBusy(true);
    try {
      const { data } = await messagesApi.templates(workspace, conversation, cursor);
      const utility = data.items.filter((item) => item.automationEligible !== false && item.category === "UTILITY"
        && item.parameters === 3 && (item.parameterFormat !== "NAMED"
          || (item.namedVariables?.length === 3 && item.namedVariables.every((entry) => entry.component === "body"))));
      setCatalog((previous) => cursor ? [...new Map([...(previous ?? []), ...utility].map((item) => [item.id, item])).values()] : utility);
      setAfter(data.after ?? undefined);
      const previous = utility.find((item) => item.id === cadence?.templateId);
      if (!cursor || (!template && previous)) selectTemplate(previous?.id ?? "");
    } catch (problem) {
      setError(flowError(problem, "Não foi possível consultar os modelos do WhatsApp."));
    } finally { setBusy(false); }
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selection || !complete) return;
    const fields = new FormData(event.currentTarget);
    const raw = String(fields.get("days") ?? "").trim();
    const offsets = raw.split(",").map((item) => item.trim());
    if (!offsets.every((item) => /^-?\d+$/.test(item)) || offsets.length > 6 || offsets.some((item) => Number(item) < -14 || Number(item) > 30)) {
      setError("Informe até seis dias de −14 a 30, separados por vírgula.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const response = await customerBillingApi.schedule(workspace, conversation, invoice, {
        recipient: String(fields.get("recipient") ?? "").replace(/\D/g, ""),
        days: offsets.map(Number), permission_confirmed: true,
        template: { id: selection.id, name: selection.name, language: selection.language },
        bindings: named ? assigned : undefined,
      });
      setCadence(response.data);
      setEditing(false);
    } catch (problem) { setError(flowError(problem, "Não foi possível programar os lembretes.")); }
    finally { setBusy(false); }
  }

  async function pause() {
    setBusy(true);
    setError("");
    try {
      await customerBillingApi.pause(workspace, conversation, invoice);
      const { data } = await customerBillingApi.cadence(workspace, conversation, invoice);
      setCadence(data.cadence);
      setNotices(data.notices);
      setEditing(false);
    } catch (problem) { setError(flowError(problem, "Não foi possível pausar os lembretes.")); }
    finally { setBusy(false); }
  }

  return <section className="grid gap-2 border-t border-border pt-2" aria-label="Lembretes da cobrança">
    {error && <p role="alert" className="text-xs text-danger">{error}</p>}
    {cadence?.nextOn && <p className="text-xs text-slate-700">Próximo envio em {billingDate(cadence.nextOn)} · final {cadence.recipientLastFour}</p>}
    {cadence?.stopReason && <p className="text-xs text-slate-600">{reason[cadence.stopReason] ?? cadence.stopReason}</p>}
    {cadence && !cadence.stopReason && (cadence.scheduled || notices.some((notice) => notice.status === "queued")) &&
      <Button type="button" variant="outline" size="sm" disabled={busy} onClick={pause}>Pausar lembretes</Button>}
    {payable && !editing && <Button type="button" variant="ghost" size="sm" onClick={() => loadTemplates()}>
      {cadence?.scheduled ? "Alterar programação" : "Programar lembretes"}
    </Button>}
    {editing && <form className="grid gap-2 text-xs" onSubmit={save}>
      {busy && !catalog && <p role="status">Consultando modelos aprovados…</p>}
      {catalog?.length === 0 && <p>Use um modelo de utilidade aprovado com três variáveis no corpo.</p>}
      {catalog && catalog.length > 0 && <>
        <label className="grid gap-1">Modelo de utilidade
          <Select required value={template} disabled={busy} onChange={(event) => selectTemplate(event.target.value)}>
            <option value="">Selecione</option>
            {catalog.map((item) => <option value={item.id} key={item.id}>{item.name} · {item.language}</option>)}
          </Select>
        </label>
        {variables.map((variable) => <label key={variable.name} className="grid min-w-0 gap-1 break-words">
          {variableLabel(variable)}
          <Select required value={bindings.get(variable.name) ?? ""} disabled={busy} onChange={(event) => {
            const field = event.target.value as InvoiceTemplateField | "";
            setBindings((current) => {
              const next = new Map(current);
              if (field) next.set(variable.name, field);
              else next.delete(variable.name);
              return next;
            });
          }}>
            <option value="">Selecione o dado da cobrança</option>
            {Object.entries(invoiceFields).map(([field, label]) => <option key={field} value={field}
              disabled={[...bindings].some(([name, used]) => name !== variable.name && used === field)}>{label}</option>)}
          </Select>
        </label>)}
        {preview && <p className="whitespace-pre-wrap break-words bg-slate-50 p-2 text-slate-700"
          aria-label="Prévia do lembrete">{preview}</p>}
        <label className="grid gap-1">Dias em relação ao vencimento
          <Input name="days" required defaultValue={cadence?.days.join(", ") ?? "-3, 0, 3"} />
        </label>
        <p className="text-slate-600">−3 envia três dias antes, 0 no vencimento e 3 três dias depois. Envio das 9h às 18h, horário de Brasília.</p>
        <label className="grid gap-1">Número principal do contato com DDI e DDD
          <Input name="recipient" autoComplete="off" type="tel" required maxLength={24} />
        </label>
        <label className="flex items-start gap-2"><input type="checkbox" required /> O contato autorizou lembretes desta cobrança pelo WhatsApp.</label>
      </>}
      <div className="flex flex-wrap gap-2">
        {after && <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => loadTemplates(after)}>Mais modelos</Button>}
        <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={() => setEditing(false)}>Fechar</Button>
        {selection && <Button type="submit" size="sm" disabled={busy || !complete}>Programar</Button>}
      </div>
    </form>}
    {notices.length > 0 && <details className="text-xs">
      <summary className="cursor-pointer">Histórico de lembretes</summary>
      <NoticeRows notices={notices} />
    </details>}
  </section>;
}
