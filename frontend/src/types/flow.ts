// Flow builder TypeScript types mirroring FlowGraph/FlowNode/FlowEdge models

export type FlowNodeType =
  | "trigger" | "message" | "bot" | "question" | "input_validated"
  | "menu" | "condition" | "context_check" | "switch" | "set_variable" | "action"
  | "http_request" | "wait" | "subflow" | "assign_agent" | "request_followup"
  | "tag" | "note" | "business_hours" | "end";

export type FlowTrigger = "conversation_created" | "keyword_match" | "message_received" | "campaign_reply" | "manual" | "schedule";
export type FlowContextField = "service_operational" | "appointment_scheduled" | "invoice_paid";

export interface FlowNode {
  id: string;
  type: FlowNodeType;
  position: { x: number; y: number };
  parameters: Record<string, unknown>;
  label?: string;
}

export interface FlowEdge {
  id: string;
  source: string;
  sourceHandle?: string | null;
  target: string;
  targetHandle?: string;
}

export interface FlowGraph {
  version: number;
  nodes: FlowNode[];
  edges: FlowEdge[];
}

export interface Flow {
  id: string;
  workspaceId: string;
  name: string;
  description?: string;
  active: boolean;
  triggerType: FlowTrigger;
  channelAccountId: string | null;
  graph: FlowGraph;
  createdAt: string;
  updatedAt: string;
}

export interface FlowPreview {
  status: "no_match" | "waiting_input" | "completed";
  steps: { id: string; type: FlowNodeType; text?: string; reason?: string; branch?: string; documentTitle?: string }[];
}

export interface FlowExecution {
  id: string;
  conversationId: string;
  createdAt: string;
  status: "running" | "waiting_input" | "completed" | "error" | "cancelled";
  outcome: string | null;
  followup?: {
    kind: "appointment" | "documents" | "billing";
    status: "demand_created" | "queued_for_review" | "contact_unavailable";
    demandId?: string | null;
  } | null;
  errorMessage: string | null;
}
