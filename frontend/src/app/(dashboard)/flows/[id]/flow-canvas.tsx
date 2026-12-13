"use client";

import { useEffect, type RefObject } from "react";
import { Handle, Position, useNodesInitialized, useReactFlow, useUpdateNodeInternals, type Edge, type Node, type NodeProps } from "@xyflow/react";
import type { FlowGraph, FlowNodeType } from "@/types/flow";

export const nodeLabels: Partial<Record<FlowNodeType, string>> = {
  trigger: "Início",
  message: "Mensagem",
  menu: "Menu",
  question: "Pergunta",
  condition: "Condição",
  context_check: "Consultar atendimento",
  business_hours: "Horário de atendimento",
  assign_agent: "Transferir para equipe",
  request_followup: "Registrar solicitação",
  end: "Fim",
};

export type EditorNode = Node<{
  label: string;
  flowType: FlowNodeType;
  parameters: Record<string, unknown>;
}, "flow">;

export function branches(node: EditorNode["data"]) {
  switch (node.flowType) {
    case "end":
    case "assign_agent":
    case "request_followup":
      return [];
    case "condition":
    case "business_hours":
      return [{ id: "yes", label: "Sim" }, { id: "no", label: "Não" }];
    case "context_check":
      return [{ id: "yes", label: "Sim" }, { id: "no", label: "Não" }, { id: "unknown", label: "Sem dado" }];
    case "menu": {
      const options = Array.isArray(node.parameters.options) ? node.parameters.options.slice(0, 5) : [];
      return [...options.map((_, i) => ({ id: String(i + 1), label: String(i + 1) })),
        { id: "fallback", label: "Outra" }];
    }
    default:
      return [{ id: "default", label: "Próxima" }];
  }
}

function CanvasNode({ id, data, selected }: NodeProps<EditorNode>) {
  const exits = branches(data);
  const update = useUpdateNodeInternals();
  useEffect(() => update(id), [id, update, exits.length]);
  return (
    <div className={`w-48 rounded-md border bg-white px-3 py-2 text-slate-900 ${selected ? "border-primary" : "border-border"}`}>
      {data.flowType !== "trigger" && <Handle type="target" position={Position.Top} />}
      {data.label !== nodeLabels[data.flowType] && <span className="block text-xs text-slate-600">{nodeLabels[data.flowType] ?? "Etapa legada"}</span>}
      <span className="block truncate text-sm font-medium">{data.label}</span>
      {!!exits.length && (
        <div className="mt-2 flex text-xs text-slate-600">
          {exits.map((exit, i) => (
            <span className="min-w-0 flex-1 truncate text-center" key={exit.id}>
              {exit.label}
              <Handle type="source" position={Position.Bottom} id={exit.id}
                style={{ left: `${(i + 0.5) / exits.length * 100}%` }} />
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

export const nodeTypes = { flow: CanvasNode };

export function FitCanvas({ container, nodeCount }: { container: RefObject<HTMLElement | null>; nodeCount: number }) {
  const { fitView } = useReactFlow();
  const initialized = useNodesInitialized();
  useEffect(() => {
    if (!initialized || !container.current) return;
    const section = container.current;
    let frame = 0;
    const fit = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => void fitView({ padding: 0.2, maxZoom: 1.1 }));
    };
    const observer = new ResizeObserver(fit);
    observer.observe(section);
    fit();
    return () => { observer.disconnect(); cancelAnimationFrame(frame); };
  }, [container, fitView, initialized, nodeCount]);
  return null;
}

export function toCanvas(graph: FlowGraph) {
  return {
    nodes: graph.nodes.map<EditorNode>((node) => ({
      id: node.id,
      type: "flow",
      position: { x: node.position.x ?? 80, y: node.position.y ?? 80 },
      data: { label: node.label || nodeLabels[node.type] || node.type, flowType: node.type, parameters: node.parameters },
    })),
    edges: graph.edges.map<Edge>((edge) => ({ ...edge, sourceHandle: edge.sourceHandle ?? "default" })),
  };
}

export function toGraph(nodes: EditorNode[], edges: Edge[]): FlowGraph {
  return {
    version: 1,
    nodes: nodes.map((node) => ({
      id: node.id, type: node.data.flowType, position: node.position,
      parameters: node.data.parameters, label: node.data.label,
    })),
    edges: edges.map((edge) => ({
      id: edge.id, source: edge.source, sourceHandle: edge.sourceHandle ?? "default",
      target: edge.target, targetHandle: edge.targetHandle ?? undefined,
    })),
  };
}
