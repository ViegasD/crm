"use client";

import { useEffect, useRef, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import { ArrowLeft, Plus, Save } from "lucide-react";
import { Background, Controls, ReactFlow, useEdgesState, useNodesState, type Connection, type Edge } from "@xyflow/react";
import { useAuthStore } from "@/stores/auth-store";
import { channelsApi, flowsApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { Button } from "@/components/ui/button";
import { Input, Select, Textarea } from "@/components/ui/form";
import type { ChannelAccount } from "@/types/channel";
import type { Flow, FlowExecution, FlowNodeType, FlowPreview, FlowTrigger } from "@/types/flow";
import { FitCanvas, nodeLabels, nodeTypes, toCanvas, toGraph, type EditorNode } from "./flow-canvas";
import { NodeSettings } from "./node-settings";
import "@xyflow/react/dist/style.css";

const triggers: Partial<Record<FlowTrigger, string>> = {
  conversation_created: "Primeira mensagem",
  keyword_match: "Palavra-chave",
  message_received: "Mensagem recebida",
};
const statusLabel = {
  running: "Em execução", waiting_input: "Aguardando resposta", completed: "Concluído",
  error: "Com falha", cancelled: "Cancelado", no_match: "Gatilho não acionado",
};
const requestResult = {
  demand_created: "Demanda registrada",
  queued_for_review: "Pedido registrado no histórico da conversa",
  contact_unavailable: "Cadastro sem acesso para abrir demanda",
};
const outcomeLabel: Record<string, string> = {
  awaiting_agent: "Na fila da equipe", agent_assigned: "Encaminhado ao responsável",
  human_took_over: "Assumido pela equipe", answer_timed_out: "Tempo de resposta encerrado",
};
const panelLabels = { configure: "Configurar", preview: "Simular", history: "Histórico" } as const;
type Panel = keyof typeof panelLabels;

export default function FlowEditorPage() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const workspaceId = useAuthStore((state) => state.currentWorkspace?.id);
  const [flow, setFlow] = useState<Flow | null>(null);
  const [channels, setChannels] = useState<ChannelAccount[]>([]);
  const [nodes, setNodes, onNodesChange] = useNodesState<EditorNode>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
  const [selected, setSelected] = useState("");
  const [panel, setPanel] = useState<Panel>("configure");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [dirty, setDirty] = useState(false);
  const [message, setMessage] = useState("");
  const [replies, setReplies] = useState("");
  const [firstMessage, setFirstMessage] = useState(true);
  const [context, setContext] = useState({ service_operational: "", appointment_scheduled: "", invoice_paid: "" });
  const [preview, setPreview] = useState<FlowPreview | null>(null);
  const [executions, setExecutions] = useState<FlowExecution[]>([]);
  const canvas = useRef<HTMLElement>(null);
  const selectedNode = nodes.find((node) => node.id === selected);
  const editable = !!flow && !flow.active && !busy;

  useEffect(() => {
    if (!workspaceId || !id) return;
    let current = true;
    setFlow(null);
    setChannels([]);
    setPreview(null);
    setExecutions([]);
    setError("");
    setNotice("");
    setDirty(false);
    Promise.all([flowsApi.get(workspaceId, id), channelsApi.list(workspaceId)]).then(([response, channelResponse]) => {
      if (!current) return;
      const loaded = response.data as Flow;
      const canvas = toCanvas(loaded.graph);
      setFlow(loaded);
      setChannels(channelResponse.data);
      setNodes(canvas.nodes);
      setEdges(canvas.edges);
      setSelected(canvas.nodes.find((node) => node.data.flowType === "trigger")?.id ?? "");
    }).catch(() => {
      if (current) setError("Não foi possível abrir o fluxo.");
    });
    return () => { current = false; };
  }, [id, workspaceId, setEdges, setNodes]);

  async function run(action: () => Promise<void>, fallback: string) {
    setBusy(true);
    setError("");
    setNotice("");
    try { await action(); }
    catch (error) { setError(flowError(error, fallback)); }
    finally { setBusy(false); }
  }

  async function save() {
    if (!flow || !workspaceId) return;
    const response = await flowsApi.update(workspaceId, id, {
      graph: toGraph(nodes, edges), trigger_type: flow.triggerType, channel_account_id: flow.channelAccountId,
    });
    setFlow(response.data);
    setDirty(false);
    setNotice("Rascunho salvo.");
  }

  function publish() {
    if (!flow || !workspaceId) return;
    void run(async () => {
      if (!flow.active && dirty) await save();
      const action = flow.active ? flowsApi.deactivate : flowsApi.activate;
      setFlow((await action(workspaceId, id)).data);
      setNotice(flow.active ? "Fluxo desativado." : "Fluxo ativo.");
    }, "Não foi possível alterar o estado do fluxo.");
  }

  function openPanel(next: Panel) {
    setPanel(next);
    if (next === "history" && workspaceId) void run(async () => {
      setExecutions((await flowsApi.executions(workspaceId, id)).data);
    }, "Não foi possível carregar o histórico.");
  }

  function simulate() {
    if (!workspaceId) return;
    void run(async () => {
      setPreview(null);
      setPreview((await flowsApi.preview(workspaceId, id, {
        message, replies: replies.split("\n").filter((line) => line.trim()), first_message: firstMessage,
        context: {
          service_operational: context.service_operational ? context.service_operational === "yes" : null,
          appointment_scheduled: context.appointment_scheduled ? context.appointment_scheduled === "yes" : null,
          invoice_paid: context.invoice_paid ? context.invoice_paid === "yes" : null,
        },
      })).data);
    }, "Não foi possível simular o fluxo.");
  }

  function connect(source: string, handle: string, target: string) {
    if (!editable || source === target) return;
    setEdges((current) => {
      const rest = current.filter((edge) => edge.source !== source || edge.sourceHandle !== handle);
      return target ? [...rest, { id: crypto.randomUUID(), source, sourceHandle: handle, target }] : rest;
    });
    setDirty(true);
  }

  function addNode(type: FlowNodeType | "") {
    if (!editable || !type || !nodeLabels[type] || nodes.length >= 50) return;
    const id = crypto.randomUUID();
    const label = nodeLabels[type]!;
    const parameters = type === "condition" ? { operator: "contains" }
      : type === "business_hours" ? { timezone: "America/Sao_Paulo", start: "08:00", end: "18:00", days: [0, 1, 2, 3, 4] } : {};
    setNodes((current) => [...current, {
      id, type: "flow", position: { x: 80 + (current.length % 3) * 220, y: 80 + Math.floor(current.length / 3) * 130 },
      data: { label, flowType: type, parameters },
    }]);
    setSelected(id);
    setDirty(true);
  }

  function updateNode(data: Partial<EditorNode["data"]>) {
    setNodes((current) => current.map((node) => node.id === selected ? { ...node, data: { ...node.data, ...data } } : node));
    setDirty(true);
  }

  function removeNode() {
    if (selectedNode?.data.flowType === "trigger") return;
    setNodes((current) => current.filter((node) => node.id !== selected));
    setEdges((current) => current.filter((edge) => edge.source !== selected && edge.target !== selected));
    setSelected(nodes.find((node) => node.data.flowType === "trigger")?.id ?? "");
    setDirty(true);
  }

  return (
    <div className="flex h-full min-w-0 flex-col overflow-auto">
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border bg-white px-4 py-3">
        <div className="flex min-w-0 items-center gap-2">
          <Button variant="ghost" size="sm" aria-label="Voltar aos fluxos" onClick={() => router.push("/flows")}>
            <ArrowLeft className="size-4" />
          </Button>
          <h1 className="truncate text-base font-semibold">{flow?.name ?? "Editar fluxo"}</h1>
          {flow && <span className="text-xs text-slate-600">{flow.active ? "Ativo" : "Rascunho"}</span>}
        </div>
        {flow && <div className="flex flex-wrap items-center gap-2">
          {!flow.active && <Button variant="outline" size="sm" disabled={!editable || !dirty}
            onClick={() => run(save, "Não foi possível salvar o rascunho.")}>
            <Save className="size-4" /> Salvar
          </Button>}
          <Button size="sm" disabled={busy} onClick={publish}>{flow.active ? "Desativar" : "Ativar fluxo"}</Button>
        </div>}
      </header>
      {(error || notice) && <p role={error ? "alert" : "status"} className={`border-b border-border px-4 py-2 text-sm ${error ? "text-danger" : "text-slate-700"}`}>{error || notice}</p>}
      {!flow && !error && <p role="status" className="p-4 text-sm">Carregando fluxo…</p>}
      {flow && <div className="grid min-h-0 flex-1 lg:grid-cols-[minmax(0,1fr)_21rem]">
        <section ref={canvas} aria-label="Mapa do fluxo" className="relative min-h-80 bg-slate-50 lg:min-h-0">
          <ReactFlow
            nodes={nodes} edges={edges} nodeTypes={nodeTypes}
            nodesDraggable={editable} nodesConnectable={editable} deleteKeyCode={null}
            onNodeClick={(_, node) => { setSelected(node.id); setPanel("configure"); }}
            onNodesChange={(changes) => {
              onNodesChange(changes);
              if (changes.some((change) => change.type === "position")) setDirty(true);
            }}
            onEdgesChange={onEdgesChange}
            onConnect={(connection: Connection) => connect(connection.source, connection.sourceHandle ?? "default", connection.target)}
          >
            <FitCanvas container={canvas} nodeCount={nodes.length} />
            <Background /><Controls showInteractive={false} />
          </ReactFlow>
        </section>
        <aside className="min-h-0 border-border bg-white lg:overflow-y-auto lg:border-l">
          <nav aria-label="Painéis do fluxo" className="flex gap-1 border-b border-border p-2">
            {(Object.keys(panelLabels) as Panel[]).map((value) =>
              <Button variant={panel === value ? "outline" : "ghost"} size="sm" key={value}
                aria-pressed={panel === value} onClick={() => openPanel(value)} disabled={busy}>
                {panelLabels[value]}
              </Button>)}
          </nav>
          {panel === "configure" && <fieldset disabled={!editable} className="grid min-w-0 gap-4 p-4">
            <label className="grid gap-1.5 text-sm font-medium">Canal
              <Select value={flow.channelAccountId ?? ""} onChange={(e) => {
                setFlow({ ...flow, channelAccountId: e.target.value || null }); setDirty(true);
              }}>
                <option value="">Selecione um canal</option>
                {channels.map((channel) => <option value={channel.id} key={channel.id} disabled={!channel.enabled}>{channel.displayName}</option>)}
              </Select>
            </label>
            <label className="grid gap-1.5 text-sm font-medium">Iniciar quando receber
              <Select value={flow.triggerType} onChange={(e) => {
                setFlow({ ...flow, triggerType: e.target.value as FlowTrigger }); setDirty(true);
              }}>
                {!triggers[flow.triggerType] && <option value={flow.triggerType}>Gatilho legado</option>}
                {Object.entries(triggers).map(([value, label]) => <option value={value} key={value}>{label}</option>)}
              </Select>
            </label>
            <div className="flex items-center gap-2 border-t border-border pt-4">
              <Plus className="size-4 shrink-0 text-slate-600" />
              <Select aria-label="Adicionar etapa" value="" onChange={(e) => addNode(e.target.value as FlowNodeType)}>
                <option value="">Adicionar etapa</option>
                {Object.entries(nodeLabels).filter(([value]) => value !== "trigger").map(([value, label]) =>
                  <option key={value} value={value}>{label}</option>)}
              </Select>
            </div>
            <label className="grid gap-1.5 text-sm font-medium">Etapa selecionada
              <Select value={selected} onChange={(e) => setSelected(e.target.value)}>
                {!selected && <option value="">Selecione uma etapa</option>}
                {nodes.map((node) => <option key={node.id} value={node.id}>{node.data.label}</option>)}
              </Select>
            </label>
            {selectedNode && <>
              {selectedNode.data.flowType !== "trigger" && <label className="grid gap-1.5 text-sm font-medium">Nome da etapa
                <Input maxLength={100} value={selectedNode.data.label} onChange={(e) => updateNode({ label: e.target.value })} />
              </label>}
              {selectedNode.data.flowType === "trigger" && flow.triggerType === "keyword_match" &&
                <label className="grid gap-1.5 text-sm font-medium">Palavra ou expressão
                  <Input maxLength={100} value={String(selectedNode.data.parameters.keyword ?? "")}
                    onChange={(e) => updateNode({ parameters: { ...selectedNode.data.parameters, keyword: e.target.value } })} />
                </label>}
              <NodeSettings node={selectedNode} nodes={nodes} edges={edges}
                onParameters={(parameters) => updateNode({ parameters })}
                onConnect={(handle, target) => connect(selectedNode.id, handle, target)} />
              {selectedNode.data.flowType !== "trigger" &&
                <Button variant="ghost" size="sm" type="button" onClick={removeNode}>Remover etapa</Button>}
            </>}
          </fieldset>}
          {panel === "preview" && <div className="grid gap-3 p-4">
            <p className="text-sm text-slate-600">Use mensagens fictícias para conferir o caminho do atendimento.</p>
            <label className="grid gap-1.5 text-sm font-medium">Mensagem recebida
              <Input value={message} maxLength={4096} onChange={(e) => setMessage(e.target.value)} />
            </label>
            <label className="grid gap-1.5 text-sm font-medium">Respostas do contato, uma por linha
              <Textarea value={replies} rows={3} onChange={(e) => setReplies(e.target.value)} />
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input type="checkbox" checked={firstMessage} onChange={(e) => setFirstMessage(e.target.checked)} /> Primeira mensagem do atendimento
            </label>
            {nodes.some((node) => node.data.flowType === "context_check") &&
              <fieldset className="grid gap-2 rounded-md border border-border p-2">
                <legend className="px-1 text-sm font-medium">Contexto fictício</legend>
                {([
                  ["service_operational", "Serviço está operacional?"],
                  ["appointment_scheduled", "Há agendamento ativo?"],
                  ["invoice_paid", "A cobrança autorizada foi paga?"],
                ] as const).filter(([field]) => nodes.some((node) => node.data.flowType === "context_check" &&
                  node.data.parameters.field === field)).map(([field, label]) =>
                  <label key={field} className="grid gap-1 text-sm">{label}
                    <Select value={context[field]} onChange={(event) => setContext({ ...context, [field]: event.target.value })}>
                      <option value="">Sem dado</option><option value="yes">Sim</option><option value="no">Não</option>
                    </Select>
                  </label>
                )}
              </fieldset>}
            {dirty && <p className="text-sm text-slate-600">Salve o rascunho para simular as alterações.</p>}
            <Button size="sm" disabled={busy || dirty} onClick={simulate}>Executar simulação</Button>
            {preview && <div role="status" className="grid gap-2">
              <strong className="text-sm">{statusLabel[preview.status]}</strong>
              <ol className="divide-y divide-border">
                {preview.steps.map((step, index) => <li className="py-2 text-sm" key={`${step.id}-${index}`}>
                  <span className="font-medium">{nodes.find((node) => node.id === step.id)?.data.label || nodeLabels[step.type]}</span>
                  {step.type === "context_check" && <span className="ml-2 text-xs text-muted">
                    {step.branch === "yes" ? "Sim" : step.branch === "no" ? "Não" : "Sem dado"}
                  </span>}
                  {(step.text || step.reason) && <p className="mt-1 whitespace-pre-wrap break-words text-slate-700">{step.text || step.reason}</p>}
                  {step.documentTitle && <p className="text-sm text-slate-600">Solicitar {step.documentTitle}</p>}
                </li>)}
              </ol>
            </div>}
          </div>}
          {panel === "history" && <div className="p-4">
            {busy ? <p role="status" className="text-sm">Carregando execuções…</p> :
              !executions.length ? <p className="text-sm text-slate-600">Nenhuma execução registrada.</p> :
              <ul className="divide-y divide-border">
                {executions.map((execution) => <li key={execution.id} className="grid gap-1 py-2 text-sm">
                  <strong>{statusLabel[execution.status]}</strong>
                  <time dateTime={execution.createdAt} className="text-xs text-slate-600">{new Date(execution.createdAt).toLocaleString("pt-BR")}</time>
                  {execution.outcome && outcomeLabel[execution.outcome] && <span>{outcomeLabel[execution.outcome]}</span>}
                  {execution.followup && <span className="text-xs text-slate-600">{requestResult[execution.followup.status]}</span>}
                  {execution.errorMessage && <span className="text-danger">{execution.errorMessage}</span>}
                </li>)}
              </ul>}
          </div>}
        </aside>
      </div>}
    </div>
  );
}
