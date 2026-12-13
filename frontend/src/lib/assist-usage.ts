export interface AssistUsage {
  model: string;
  kind: string;
  requests: number;
  failed: number;
  inputTokens: number | null;
  outputTokens: number | null;
  cachedInputTokens: number | null;
  audioSeconds: number | null;
  estimatedCostUsd: string | null;
  estimatedRequests: number;
  used: number;
  dismissed: number;
}

const kindLabels: Record<string, string> = {
  reply: "Respostas", summary: "Resumos", transcript: "Transcrições",
  image_summary: "Análises de imagem", document_summary: "Análises de documento",
};
const dollars = new Intl.NumberFormat("pt-BR", { style: "currency", currency: "USD", maximumFractionDigits: 4 });

export function assistKind(kind: string) {
  return kindLabels[kind] ?? kind;
}

export function assistCost(value: string | null) {
  if (value === null) return "—";
  const cost = Number(value);
  return cost > 0 && cost < 0.0001 ? `< ${dollars.format(0.0001)}` : dollars.format(cost);
}
