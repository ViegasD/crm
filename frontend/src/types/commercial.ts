export type LeadOutcome = "open" | "won" | "lost";
export type DemandStatus = "open" | "in_progress" | "done" | "cancelled";

export interface LeadStage {
  id: string;
  name: string;
  position: number;
  active: boolean;
}

interface LinkedRecord {
  id: string;
  conversationId: string;
  contactId: string;
  contactName?: string;
  ownerId: string | null;
  updatedAt: string;
}

export interface Lead extends LinkedRecord {
  stageId: string;
  interestValueCents: number | null;
  source: string;
  nextAction: string | null;
  nextActionDueAt: string | null;
  quote: string | null;
  outcome: LeadOutcome;
  outcomeAt: string | null;
  lossReason: string | null;
}

export interface LeadBoardColumn {
  stageId: string;
  count: number;
  totalCents: string;
  leads: Lead[];
}

export interface LeadConversion {
  won: number;
  lost: number;
  closed: number;
  conversionRate: number | null;
  byStage: ConversionGroup[];
  byAttribution: ConversionGroup[];
}

export interface ConversionGroup {
  id: string | null;
  label: string;
  won: number;
  lost: number;
}

interface LeadState {
  stageId: string;
  stageName: string;
  outcome: LeadOutcome;
}

export interface LeadHistoryItem {
  id: string;
  previous: LeadState | null;
  current: LeadState;
  createdAt: string;
  actorName: string | null;
}

export interface Demand extends LinkedRecord {
  title: string;
  description: string | null;
  dueAt: string | null;
  status: DemandStatus;
}

export interface ConversationDemand extends Demand {
  isPrimary: boolean;
}

export interface DemandFields {
  title: string;
  description: string | null;
  owner_id: string | null;
  due_at: string | null;
}

export interface GroupTask {
  id: string;
  sourceMessageId: string;
  participantId: string | null;
  participantName: string | null;
  title: string;
  status: DemandStatus;
  demandId: string | null;
  ownerId: string | null;
  dueAt: string | null;
  createdAt: string;
}
