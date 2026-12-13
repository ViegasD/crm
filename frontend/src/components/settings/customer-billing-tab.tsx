"use client";

import { useEffect, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/form";
import api, { customerBillingApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { useAuthStore } from "@/stores/auth-store";
import { NoticeRows, type BillingNotice } from "@/components/inbox/invoice-cadence-panel";

type BillingState = { configured: boolean; mode: string | null; webhookPath: string | null };
const reconciliationErrors = {
  busy: "Cobrança em atualização. Tente novamente.",
  timeout: "A consulta ao Asaas demorou demais.",
  not_found: "Registro vinculado não encontrado no Asaas.",
  identity_mismatch: "O vínculo financeiro precisa ser revisto.",
  provider_unavailable: "O Asaas não confirmou a consulta.",
};
type ReconciliationBatch = {
  items: { invoiceId: string; outcome: "updated" | "unchanged" | "failed"; reason: keyof typeof reconciliationErrors | null }[];
  hasMore: boolean;
  nextAfter: string | null;
};
type PaymentReport = {
  mode: string;
  stages: { stageDays: number | null; paymentCount: number; verifiedAmountCount: number; paidAmountCents: string | null }[];
};

const reais = new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL" });

function formatPaidAmount(value: string) {
  const cents = BigInt(value);
  const scale = BigInt(100);
  return reais.formatToParts(cents / scale).map((part) =>
    part.type === "fraction" ? String(cents % scale).padStart(2, "0") : part.value,
  ).join("");
}

function stageLabel(days: number | null) {
  if (days === null) return "Desconhecida";
  if (days === 0) return "No vencimento";
  return `D${days > 0 ? "+" : ""}${days}`;
}

export function CustomerBillingTab() {
  const workspace = useAuthStore((state) => state.currentWorkspace?.id);
  return <CustomerBillingSettings key={workspace} workspace={workspace} />;
}

function CustomerBillingSettings({ workspace }: { workspace?: string }) {
  const [state, setState] = useState<BillingState | null>(null);
  const [webhookToken, setWebhookToken] = useState<{ path: string; token: string } | null>(null);
  const [notices, setNotices] = useState<BillingNotice[] | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [reconciling, setReconciling] = useState(false);
  const [reconciliation, setReconciliation] = useState<{ after: string | null; batch: ReconciliationBatch } | null>(null);
  const [paymentReport, setPaymentReport] = useState<PaymentReport | null>(null);
  const [reportLoading, setReportLoading] = useState(false);
  const [reportError, setReportError] = useState("");
  useEffect(() => {
    if (!workspace) return;
    let current = true;
    setError("");
    setState(null);
    setWebhookToken(null);
    setNotices(null);
    customerBillingApi.status(workspace).then(({ data }) => { if (current) setState(data); })
      .catch((error) => { if (current) setError(flowError(error, "A cobrança de clientes exige acesso administrativo.")); });
    return () => { current = false; };
  }, [workspace]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!workspace) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    setBusy(true);
    setError("");
    try {
      await customerBillingApi.configure(workspace, String(fields.get("mode")), String(fields.get("token")));
      const { data } = await customerBillingApi.status(workspace);
      setState(data);
      setWebhookToken(null);
      setReconciliation(null);
      setPaymentReport(null);
      setReportError("");
      form.reset();
    } catch (error) { setError(flowError(error, "Não foi possível verificar a conexão com o Asaas.")); }
    finally { setBusy(false); }
  }

  async function generateWebhook() {
    if (!workspace) return;
    setError("");
    setBusy(true);
    try {
      const { data } = await customerBillingApi.webhookToken(workspace);
      setWebhookToken(data);
    } catch (error) { setError(flowError(error, "Não foi possível gerar o token do webhook.")); }
    finally { setBusy(false); }
  }

  async function loadNotices(offset: number) {
    if (!workspace) return;
    setBusy(true);
    setError("");
    try {
      const { data } = await customerBillingApi.notices(workspace, offset);
      setNotices((current) => offset ? [...(current ?? []), ...data] : data);
      setHasMore(data.length === 100);
    } catch (error) { setError(flowError(error, "Não foi possível consultar os lembretes.")); }
    finally { setBusy(false); }
  }

  async function reconcile(after: string | null) {
    if (!workspace || busy) return;
    setBusy(true);
    setReconciling(true);
    setError("");
    try {
      const { data: batch } = await api.post<ReconciliationBatch>(
        `/api/v1/workspaces/${workspace}/customer-billing/reconcile`, undefined, { params: after ? { after } : undefined },
      );
      setReconciliation({ after, batch });
    } catch (error) { setError(flowError(error, "Não foi possível conciliar as cobranças.")); }
    finally {
      setBusy(false);
      setReconciling(false);
    }
  }

  async function loadPaymentReport() {
    if (!workspace || busy) return;
    setBusy(true);
    setReportLoading(true);
    setPaymentReport(null);
    setReportError("");
    try {
      const { data } = await api.get<PaymentReport>(`/api/v1/workspaces/${workspace}/customer-billing/cadence-payment-report`);
      if (data.mode !== state?.mode) {
        setReportError("O ambiente do Asaas mudou. Recarregue as configurações.");
      } else {
        setPaymentReport(data);
      }
    } catch (error) {
      setReportError(flowError(error, "Não foi possível consultar os pagamentos por etapa."));
    } finally {
      setBusy(false);
      setReportLoading(false);
    }
  }

  const batch = reconciliation?.batch;
  const failures = batch?.items.filter((item) => item.outcome === "failed") ?? [];
  const updated = batch?.items.filter((item) => item.outcome === "updated").length ?? 0;

  return <section className="grid max-w-md gap-3">
    <div>
      <h2 className="text-base font-semibold">Cobranças dos clientes</h2>
      <p className="mt-1 text-sm text-slate-600">Conecte o Asaas da sua empresa para consultar cobranças e emitir segunda via durante o atendimento.</p>
    </div>
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {state && <>
      <p className="text-sm" role="status">{state.configured ? `Conectado · ${state.mode === "sandbox" ? "Teste" : "Produção"}` : "Asaas ainda sem conexão."}</p>
      <form className="grid gap-3" onSubmit={save} key={state.mode ?? "initial"}>
        <label className="grid gap-1 text-sm font-medium">Ambiente
          <Select name="mode" defaultValue={state.mode ?? "sandbox"}>
            <option value="sandbox">Teste (sandbox)</option><option value="production">Produção</option>
          </Select>
        </label>
        <label className="grid gap-1 text-sm font-medium">Chave de API do Asaas
          <Input type="password" name="token" required minLength={12} maxLength={1024} autoComplete="off" />
        </label>
        <Button type="submit" size="sm" className="justify-self-start" disabled={busy}>{state.configured ? "Atualizar conexão" : "Conectar Asaas"}</Button>
      </form>
      {state.configured && state.webhookPath && <section className="grid gap-2 border-t border-border pt-3">
        <h3 className="text-sm font-semibold">Receber atualização de pagamento</h3>
        <p className="text-sm text-slate-600">Cadastre este endereço no Asaas para pausar lembretes quando o pagamento for confirmado. Gerar outro token invalida o anterior.</p>
        <label className="grid gap-1 text-sm">URL do webhook
          <Input readOnly value={new URL(state.webhookPath, process.env.NEXT_PUBLIC_API_URL || window.location.origin).href}
            onFocus={(event) => event.currentTarget.select()} />
        </label>
        {!webhookToken && <Button variant="outline" type="button" size="sm" className="justify-self-start" disabled={busy}
          onClick={generateWebhook}>Gerar token do webhook</Button>}
        {webhookToken && <>
          <label className="grid gap-1 text-sm">Token para cadastrar no Asaas
            <Input readOnly value={webhookToken.token} onFocus={(event) => event.currentTarget.select()} />
          </label>
          <Button variant="ghost" type="button" size="sm" className="justify-self-start" onClick={() => setWebhookToken(null)}>Ocultar token</Button>
        </>}
      </section>}
      {state.configured && <section className="grid gap-2 border-t border-border pt-3">
        <h3 className="text-sm font-semibold">Conciliação de cobranças</h3>
        <p className="text-sm text-slate-600">Confira no Asaas a situação das cobranças já vinculadas, em lotes de até cinco.</p>
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" type="button" size="sm" disabled={busy} className="motion-reduce:transition-none"
            onClick={() => reconcile(batch?.hasMore ? batch.nextAfter ?? reconciliation?.after ?? null : null)}>
            {batch?.hasMore ? "Verificar próximo lote" : "Verificar cobranças"}
          </Button>
          {reconciliation && failures.length > 0 && (batch?.hasMore || reconciliation.after) &&
            <Button variant="ghost" type="button" size="sm" disabled={busy} className="motion-reduce:transition-none"
              onClick={() => reconcile(reconciliation.after)}>Repetir lote</Button>}
        </div>
        <div role="status" className="text-sm">
          {reconciling ? "Consultando o Asaas…" : batch && (batch.items.length ?
            `${updated} ${updated === 1 ? "atualizada" : "atualizadas"} · ${batch.items.length - updated - failures.length} sem alteração · ${failures.length} com falha` :
            "Nenhuma cobrança disponível neste lote.")}
        </div>
        {!reconciling && failures.length > 0 && <ul aria-label="Cobranças com falha" className="divide-y divide-border text-sm">
          {failures.map(({ invoiceId, reason }) => <li key={invoiceId} className="grid gap-0.5 py-1.5">
            <span className="font-medium" title={invoiceId}>Cobrança {invoiceId.slice(0, 8)}</span>
            <span className="text-slate-600">{reason ? reconciliationErrors[reason] : "Não foi possível conferir esta cobrança."}</span>
          </li>)}
        </ul>}
      </section>}
      {state.configured && <section className="grid gap-2 border-t border-border pt-3" aria-labelledby="cadence-payment-title">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 id="cadence-payment-title" className="text-sm font-semibold">Pagamentos por etapa da régua</h3>
          <Button variant="outline" size="sm" type="button" disabled={busy} onClick={loadPaymentReport}
            className="motion-reduce:transition-none">
            {paymentReport ? "Atualizar relatório" : "Consultar relatório"}
          </Button>
        </div>
        <p className="text-sm text-slate-600">A etapa indica o último lembrete com envio confirmado antes do pagamento.
          D− e D+ indicam dias antes e depois do vencimento. A ordem dos eventos não comprova efeito do lembrete.</p>
        <div role="status" className="text-sm">
          {reportLoading && "Consultando pagamentos registrados…"}
          {paymentReport?.stages.length === 0 && "Nenhum pagamento registrado nas cobranças visíveis."}
        </div>
        {reportError && <p role="alert" className="text-sm text-danger">{reportError}</p>}
        {!!paymentReport?.stages.length && <>
          <table aria-labelledby="cadence-payment-title" className="w-full text-sm tabular-nums">
            <thead className="border-b border-border">
              <tr>
                <th scope="col" className="py-2 pr-2 text-left font-medium">Etapa</th>
                <th scope="col" className="py-2 pr-2 text-right font-medium">Pagamentos</th>
                <th scope="col" className="py-2 text-right font-medium">Valor bruto</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {paymentReport.stages.map((stage) => <tr key={stage.stageDays ?? "unknown"}>
                <th scope="row" className="py-2 pr-2 text-left font-medium">{stageLabel(stage.stageDays)}</th>
                <td className="py-2 pr-2 text-right">{stage.paymentCount}</td>
                <td className="py-2 text-right">
                  {stage.paidAmountCents === null ? "Indisponível" : formatPaidAmount(stage.paidAmountCents)}
                  {stage.verifiedAmountCount < stage.paymentCount && stage.verifiedAmountCount > 0 &&
                    <span className="block text-xs text-slate-600">{stage.verifiedAmountCount} com valor verificado</span>}
                </td>
              </tr>)}
            </tbody>
          </table>
          <p className="text-xs text-slate-600">Valores informados pelo Asaas, antes de taxas e ajustes de estorno.</p>
        </>}
      </section>}
      {state.configured && <section className="grid gap-2 border-t border-border pt-3">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-sm font-semibold">Histórico de lembretes</h3>
          <Button variant="outline" size="sm" type="button" disabled={busy} onClick={() => loadNotices(0)}>
            {notices ? "Atualizar" : "Consultar"}
          </Button>
        </div>
        {notices?.length === 0 && <p className="text-sm text-slate-600">Nenhum lembrete registrado.</p>}
        {!!notices?.length && <NoticeRows notices={notices} />}
        {hasMore && notices && <Button variant="ghost" size="sm" type="button" disabled={busy}
          onClick={() => loadNotices(notices.length)}>Carregar mais</Button>}
      </section>}
    </>}
  </section>;
}
