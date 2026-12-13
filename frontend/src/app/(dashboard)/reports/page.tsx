"use client";

import { useEffect, useState } from "react";
import { isAxiosError } from "axios";
import { RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/form";
import { commercialApi, reportsApi } from "@/lib/api";
import { ConversionGroups } from "@/components/reports/conversion-groups";
import type { LeadConversion } from "@/types/commercial";
import { assistCost, assistKind, type AssistUsage } from "@/lib/assist-usage";
import { useAuthStore } from "@/stores/auth-store";

interface Count { id: string | null; label: string; count: number }
interface Attendance {
  since: string; until: string; timezone: string;
  opened: number; resolvedEvents: number; reopenEvents: number;
  humanResponses: number; firstHumanResponseSeconds: number | null;
  firstResolutions: number; firstResolutionSeconds: number | null;
  csat: { responses: number; average: number | null };
  slaBreaches: number; handoffs: number;
  channels: Count[]; sectors: Count[]; reasons: Count[]; agents: Count[];
  hours: number[];
  flows: { name: string; status: string; count: number }[];
  assistant: AssistUsage[];
  connectorIssues?: { provider: string; failed: number; deadLetter: number }[];
}

const number = new Intl.NumberFormat("pt-BR");
const percent = new Intl.NumberFormat("pt-BR", { style: "percent", maximumFractionDigits: 1 });
const providerNames: Record<string, string> = {
  evolution: "Evolution", meta: "Meta", meta_cloud: "WhatsApp oficial",
  telegram: "Telegram", meta_social: "Instagram e Facebook", whatsapp_router: "Roteador WhatsApp",
};
const flowStatuses: Record<string, string> = {
  running: "Em execução", waiting_input: "Aguardando resposta", completed: "Concluído",
  error: "Com falha", cancelled: "Cancelado",
};

function duration(seconds: number | null) {
  if (seconds === null) return "—";
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

function CountTable({ title, label, rows }: { title: string; label: string; rows: Count[] }) {
  return <section className="min-w-0 rounded-lg border border-border bg-white">
    <h2 className="border-b border-border px-4 py-3 text-sm font-semibold">{title}</h2>
    {!rows.length ? <p className="px-4 py-3 text-sm text-slate-600">Sem registros no período.</p> :
      <table className="w-full table-fixed text-sm">
        <thead className="sr-only"><tr><th scope="col">Nome</th><th scope="col">{label}</th></tr></thead>
        <tbody className="divide-y divide-border">{rows.map((row) => <tr key={row.id ?? row.label}>
          <th scope="row" className="break-words py-2 pl-4 text-left font-normal">{row.label}</th>
          <td className="w-20 py-2 pr-4 text-right tabular-nums">{number.format(row.count)}</td>
        </tr>)}</tbody>
      </table>}
  </section>;
}

export default function ReportsPage() {
  const workspaceId = useAuthStore((state) => state.currentWorkspace?.id);
  const [days, setDays] = useState(30);
  const [reload, setReload] = useState(0);
  const [result, setResult] = useState<Attendance | null>(null);
  const [conversion, setConversion] = useState<LeadConversion | null>(null);
  const [conversionError, setConversionError] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    setResult(null);
    setConversion(null);
    setConversionError(false);
    setError("");
    if (!workspaceId) return;
    const controller = new AbortController();
    reportsApi.attendance(workspaceId, days, controller.signal)
      .then(({ data }) => {
        if (controller.signal.aborted) return;
        setResult(data);
        void commercialApi.conversion(workspaceId, { from: data.since, to: data.until }, controller.signal)
          .then(({ data: summary }) => {
            if (!controller.signal.aborted) setConversion(summary);
          })
          .catch(() => {
            if (!controller.signal.aborted) setConversionError(true);
          });
      })
      .catch((reason: unknown) => {
        if (controller.signal.aborted) return;
        setError(isAxiosError(reason) && reason.response?.status === 403
          ? "O relatório está disponível para administradores e supervisores."
          : "Não foi possível carregar o relatório.");
      });
    return () => controller.abort();
  }, [days, reload, workspaceId]);

  const loading = !result && !error;
  const cards = result && [
    { label: "Conversas abertas", value: number.format(result.opened), detail: `${result.resolvedEvents} encerramentos · ${result.reopenEvents} reaberturas` },
    { label: "Primeira resposta humana", value: duration(result.firstHumanResponseSeconds), detail: `${result.humanResponses} conversas respondidas` },
    { label: "Até o primeiro encerramento", value: duration(result.firstResolutionSeconds), detail: `${result.firstResolutions} conversas encerradas` },
    { label: "Satisfação", value: result.csat.average === null ? "—" : `${number.format(result.csat.average)} / 5`, detail: `${result.csat.responses} avaliações` },
  ];
  const hourScale = Math.max(1, ...(result?.hours ?? []));

  return <div className="flex h-full min-w-0 flex-col">
    <header className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-white px-4 py-3 sm:px-6">
      <h1 className="text-base font-semibold">Relatório de atendimento</h1>
      <div className="flex items-center gap-2">
        <Select aria-label="Período" className="w-auto" value={days} onChange={(e) => setDays(Number(e.target.value))}>
          <option value={7}>Últimos 7 dias</option><option value={30}>Últimos 30 dias</option><option value={90}>Últimos 90 dias</option>
        </Select>
        <Button variant="outline" size="sm" aria-label="Atualizar relatório" title="Atualizar relatório"
          onClick={() => setReload((current) => current + 1)} disabled={loading}>
          <RefreshCw className="size-4" />
        </Button>
      </div>
    </header>
    <div className="flex-1 overflow-y-auto px-4 py-5 sm:px-6">
      {loading && <p role="status" className="text-sm text-slate-600">Carregando relatório…</p>}
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
      {result && cards && <div className="mx-auto grid max-w-7xl gap-5">
        <dl className="grid gap-px rounded-lg border border-border bg-border sm:grid-cols-2 xl:grid-cols-4">
          {cards.map((card) => <div className="bg-white px-4 py-3" key={card.label}>
            <dt className="text-sm text-slate-700">{card.label}</dt>
            <dd className="mt-1 text-xl font-semibold tabular-nums">{card.value}</dd>
            <dd className="mt-1 text-xs text-slate-600">{card.detail}</dd>
          </div>)}
        </dl>
        <section className="rounded-lg border border-border bg-white p-4">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="text-sm font-semibold">Conversas abertas por hora</h2>
            <span className="text-xs text-slate-600">Horário de Brasília</span>
          </div>
          {result.opened === 0 ? <p className="mt-3 text-sm text-slate-600">Nenhuma conversa aberta no período.</p> : <>
            <div className="mt-4 grid h-24 grid-cols-[repeat(24,minmax(0,1fr))] items-end gap-0.5 sm:gap-1" aria-hidden="true">
              {result.hours.map((count, hour) => <div key={hour} title={`${hour}h · ${count}`}
                className={count ? "rounded-t bg-primary" : "bg-slate-200"}
                style={{ height: `max(2px, ${count / hourScale * 100}%)` }} />)}
            </div>
            <div className="mt-1 flex justify-between text-xs text-slate-600" aria-hidden="true">
              <span>0h</span><span>6h</span><span>12h</span><span>18h</span><span>23h</span>
            </div>
            <details className="mt-3 text-sm">
              <summary className="cursor-pointer font-medium">Ver valores por hora</summary>
              <dl className="mt-2 grid grid-cols-3 gap-2 sm:grid-cols-6">
                {result.hours.map((count, hour) => <div className="flex items-center justify-between gap-1 border-b border-border py-1" key={hour}>
                  <dt className="text-slate-600">{hour}h</dt><dd className="tabular-nums">{count}</dd>
                </div>)}
              </dl>
            </details>
          </>}
        </section>
        <div className="grid items-start gap-4 md:grid-cols-2">
          <CountTable title="Conversas abertas por canal" label="Conversas" rows={result.channels} />
          <CountTable title="Conversas abertas por setor" label="Conversas" rows={result.sectors} />
          <CountTable title="Motivos de encerramento" label="Encerramentos" rows={result.reasons} />
          <CountTable title="Atribuições por agente" label="Atribuições" rows={result.agents} />
        </div>
        <section className="rounded-lg border border-border bg-white p-4">
          <h2 className="text-sm font-semibold">Automações e SLA</h2>
          <p className="mt-2 text-sm text-slate-700">{result.handoffs} encaminhamentos para equipe · {result.slaBreaches} violações de SLA</p>
          {result.flows.length > 0 && <table className="mt-4 w-full border-t border-border text-sm">
            <thead className="text-left text-xs text-slate-600"><tr>
              <th scope="col" className="py-2">Fluxo</th><th scope="col">Estado</th><th scope="col" className="text-right">Execuções</th>
            </tr></thead>
            <tbody className="divide-y divide-border">{result.flows.map((flow, index) =>
              <tr key={`${flow.name}-${flow.status}-${index}`}><th scope="row" className="py-2 text-left font-normal">{flow.name}</th>
                <td>{flowStatuses[flow.status] ?? flow.status}</td><td className="text-right tabular-nums">{flow.count}</td></tr>)}</tbody>
          </table>}
        </section>
        <section className="grid gap-3 rounded-lg border border-border bg-white p-4">
          <h2 className="text-sm font-semibold">Conversão comercial</h2>
          {conversionError && <p role="alert" className="text-sm text-danger">Não foi possível carregar a conversão.</p>}
          {!conversion && !conversionError && <p role="status" className="text-sm text-slate-600">Carregando conversão…</p>}
          {conversion && (conversion.closed === 0
            ? <p className="text-sm text-slate-600">Nenhum lead fechado no período.</p>
            : <>
              <p className="text-sm text-slate-700">
                {number.format(conversion.won)} ganhos · {number.format(conversion.lost)} perdidos
                {conversion.conversionRate !== null && " · " + percent.format(conversion.conversionRate) + " de conversão"}
              </p>
              <div className="grid gap-3 border-t border-border pt-3 md:grid-cols-2">
                <ConversionGroups title="Etapa de fechamento" groups={conversion.byStage} />
                <ConversionGroups title="Origem confirmada pela Meta" groups={conversion.byAttribution} />
              </div>
            </>)}
        </section>
        {result.connectorIssues !== undefined && <section className="rounded-lg border border-border bg-white p-4">
          <h2 className="text-sm font-semibold">Ocorrências dos conectores</h2>
          {result.connectorIssues.length === 0
            ? <p className="mt-2 text-sm text-slate-600">Nenhum evento com falha registrado no período.</p>
            : <table className="mt-2 w-full table-fixed text-sm">
              <thead className="text-left text-xs text-muted"><tr>
                <th scope="col" className="py-2">Conector</th>
                <th scope="col" className="text-right">Com falha</th>
                <th scope="col" className="text-right">Tentativas encerradas</th>
              </tr></thead>
              <tbody className="divide-y divide-border">{result.connectorIssues.map((row) => <tr key={row.provider}>
                <th scope="row" className="break-words py-2 text-left font-normal">{providerNames[row.provider] ?? row.provider}</th>
                <td className="text-right tabular-nums">{number.format(row.failed)}</td>
                <td className="text-right tabular-nums">{number.format(row.deadLetter)}</td>
              </tr>)}</tbody>
            </table>}
        </section>}
        {result.assistant?.length > 0 && <section className="rounded-lg border border-border bg-white p-4">
          <h2 className="text-sm font-semibold">Uso da IA</h2>
          <div className="mt-2 overflow-x-auto">
            <table className="w-full min-w-[29rem] text-sm">
              <thead className="text-left text-xs text-muted"><tr>
                <th scope="col" className="py-2">Recurso</th><th scope="col">Pedidos</th>
                <th scope="col">Falhas</th><th scope="col">Aproveitados</th><th scope="col">Custo estimado</th>
              </tr></thead>
              <tbody className="divide-y divide-border">{result.assistant.map((row) => <tr key={`${row.model}:${row.kind}`}>
                <th scope="row" className="py-2 pr-3 text-left font-normal">
                  {assistKind(row.kind)} <span className="block text-xs text-muted">{row.model}</span>
                </th>
                <td>{number.format(row.requests)}</td><td>{number.format(row.failed)}</td><td>{number.format(row.used)}</td>
                <td>{assistCost(row.estimatedCostUsd)}
                  <span className="block whitespace-nowrap text-xs text-muted">{row.estimatedRequests}/{row.requests} com estimativa</span>
                </td>
              </tr>)}</tbody>
            </table>
          </div>
        </section>}
      </div>}
    </div>
  </div>;
}
