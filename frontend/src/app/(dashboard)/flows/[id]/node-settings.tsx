"use client";

import { Input, Label, Select, Textarea } from "@/components/ui/form";
import { branches, type EditorNode } from "./flow-canvas";
import type { Edge } from "@xyflow/react";

const days = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"];

export function NodeSettings({ node, nodes, edges, onParameters, onConnect }: {
  node: EditorNode;
  nodes: EditorNode[];
  edges: Edge[];
  onParameters: (parameters: Record<string, unknown>) => void;
  onConnect: (handle: string, target: string) => void;
}) {
  const { flowType: kind, parameters } = node.data;
  const value = (key: string, fallback = "") => String(parameters[key] ?? fallback);
  const set = (key: string, value: unknown) => onParameters({ ...parameters, [key]: value });
  function field(key: string, label: string, options?: { type?: string; placeholder?: string; maxLength?: number }) {
    return <label className="grid gap-1.5 text-sm font-medium">{label}
      <Input {...options} value={value(key)} onChange={(event) => set(key, event.target.value)} />
    </label>;
  }
  return (
    <div className="grid gap-4">
      {["message", "menu", "question"].includes(kind) && (
        <label className="grid gap-1.5 text-sm font-medium">
          {kind === "message" ? "Mensagem ao contato" : "Pergunta ao contato"}
          <Textarea rows={4} maxLength={3500} value={value(kind === "message" ? "text" : "prompt")}
            onChange={(event) => set(kind === "message" ? "text" : "prompt", event.target.value)} />
        </label>
      )}
      {kind === "menu" && (
        <label className="grid gap-1.5 text-sm font-medium">Opções do menu, uma por linha
          <Textarea rows={4} value={Array.isArray(parameters.options) ? parameters.options.join("\n") : ""}
            onChange={(event) => set("options", event.target.value.split("\n").slice(0, 5))} />
        </label>
      )}
      {kind === "question" && field("variable", "Nome da resposta", { placeholder: "Ex. assunto", maxLength: 40 })}
      {kind === "assign_agent" && field("reason", "Motivo da transferência", { maxLength: 200 })}
      {kind === "request_followup" && <div className="grid gap-2">
        <label className="grid gap-1.5 text-sm font-medium">Tipo de solicitação
          <Select value={value("request")} onChange={(event) => set("request", event.target.value)}>
            <option value="">Selecione</option>
            <option value="appointment">Agendamento</option>
            <option value="documents">Documentos</option>
            <option value="billing">Cobrança</option>
          </Select>
        </label>
        {value("request") === "documents" && field("document_title", "Documento solicitado (opcional)", {
          placeholder: "Ex. Comprovante de endereço", maxLength: 120,
        })}
        {value("request") === "appointment" && field("booking_service", "Serviço para autoagendamento (opcional)", {
          placeholder: "Use o nome publicado na agenda", maxLength: 120,
        })}
        <p className="text-xs text-muted">{value("request") === "documents"
          ? "Com o documento indicado, o cliente pode anexá-lo no Webchat verificado. O fluxo mantém o pedido para a equipe acompanhar."
          : value("request") === "appointment" && value("booking_service").trim()
          ? "O cliente pode escolher e confirmar um horário publicado no Webchat verificado."
          : "O fluxo registra o pedido e encaminha a conversa para a equipe concluir o atendimento."}</p>
      </div>}
      {kind === "condition" && (
        <>
          <label className="grid gap-1.5 text-sm font-medium">Se a mensagem recebida
            <Select value={value("operator", "contains")} onChange={(event) => set("operator", event.target.value)}>
              <option value="contains">Contém</option><option value="equals">É igual a</option>
            </Select>
          </label>
          {field("text", "Texto a comparar", { maxLength: 200 })}
        </>
      )}
      {kind === "business_hours" && (
        <>
          {field("timezone", "Fuso horário", { placeholder: "America/Sao_Paulo" })}
          <div className="grid grid-cols-2 gap-2">
            {field("start", "Abre", { type: "time" })}
            {field("end", "Fecha", { type: "time" })}
          </div>
          <fieldset>
            <legend className="mb-2 text-sm font-medium">Dias de atendimento</legend>
            <div className="flex flex-wrap gap-x-2 gap-y-1">
              {days.map((day, i) => {
                const chosen: number[] = Array.isArray(parameters.days) ? parameters.days : [];
                return <label key={day} className="flex items-center gap-1 text-sm">
                  <input type="checkbox" checked={chosen.includes(i)}
                    onChange={(event) => set("days", event.target.checked ? [...chosen, i] : chosen.filter((d) => d !== i))} />
                  {day}
                </label>;
              })}
            </div>
          </fieldset>
        </>
      )}
      {kind === "context_check" && <div className="grid gap-2">
        <label className="grid gap-1.5 text-sm font-medium">Dado a consultar
          <Select value={value("field")} onChange={(event) => set("field", event.target.value)}>
            <option value="">Selecione</option>
            <option value="service_operational">Serviço está operacional?</option>
            <option value="appointment_scheduled">Há agendamento ativo?</option>
            <option value="invoice_paid">A cobrança autorizada foi paga?</option>
          </Select>
        </label>
        <p className="text-xs text-muted">{value("field") === "invoice_paid"
          ? "Autorize uma cobrança no painel do atendimento. Conecte a saída “Sem dado” para casos sem confirmação no Asaas."
          : "A consulta usa registros internos autorizados na conversa. Ligue a saída sem dado a uma orientação ou à equipe."}</p>
      </div>}
      {branches(node.data).map((exit) => {
        const target = edges.find((edge) => edge.source === node.id && (edge.sourceHandle ?? "default") === exit.id)?.target;
        const label = kind === "menu" && exit.id !== "fallback" ? `Opção ${exit.label}` : exit.label;
        return <div className="grid gap-1.5" key={exit.id}>
          <Label htmlFor={`branch-${exit.id}`}>{label}</Label>
          <Select id={`branch-${exit.id}`} value={target ?? ""} onChange={(e) => onConnect(exit.id, e.target.value)}>
            <option value="">Selecione uma etapa</option>
            {nodes.filter((other) => other.id !== node.id && other.data.flowType !== "trigger").map((other) =>
              <option key={other.id} value={other.id}>{other.data.label}</option>)}
          </Select>
        </div>;
      })}
    </div>
  );
}
