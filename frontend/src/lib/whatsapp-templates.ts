export type NamedTemplateVariable = {
  component: "header" | "body";
  name: string;
};

export type InvoiceTemplateField = "amount" | "due_date" | "invoice_url";
export type InvoiceTemplateBinding = NamedTemplateVariable & { field: InvoiceTemplateField };

export type OfficialTemplate = {
  id: string;
  name: string;
  language: string;
  body: string;
  category?: string;
  header?: string | null;
  footer?: string | null;
  parameters: number;
  parameterFormat?: "NAMED" | "POSITIONAL";
  namedVariables?: NamedTemplateVariable[];
  automationEligible?: boolean;
  mediaHeader?: "image" | "video" | "document" | null;
  buttons?: { index: number; kind: string; text: string; dynamic: boolean }[];
};

export type TemplateParameterPayload = {
  parameters?: string[];
  named_parameters?: (NamedTemplateVariable & { value: string })[];
};

export type TemplateValues = ReadonlyMap<string, string>;

export function templateFieldKey(template: OfficialTemplate, index: number) {
  const variable = template.namedVariables?.[index];
  return variable ? `${variable.component}:${variable.name}` : String(index + 1);
}

export function variableLabel({ name, component }: NamedTemplateVariable) {
  return `${component === "header" ? "Cabeçalho" : "Mensagem"} · ${name.replaceAll("_", " ")}`;
}

export function templateFieldLabel(template: OfficialTemplate, index: number) {
  const variable = template.namedVariables?.[index];
  return variable ? variableLabel(variable) : `Campo ${index + 1}`;
}

export function templateValues(template: OfficialTemplate, values: TemplateValues): TemplateParameterPayload {
  if (template.parameterFormat === "NAMED") {
    return { named_parameters: (template.namedVariables ?? []).map((variable, index) => ({
      ...variable, value: (values.get(templateFieldKey(template, index)) ?? "").trim(),
    })) };
  }
  return { parameters: Array.from({ length: template.parameters }, (_, index) =>
    (values.get(templateFieldKey(template, index)) ?? "").trim()) };
}

export function templatePreview(template: OfficialTemplate, values: TemplateValues) {
  function fill(text: string, component: NamedTemplateVariable["component"]) {
    if (template.parameterFormat === "NAMED") {
      return text.replace(/\{\{([a-z_]+)\}\}/g, (token, name: string) => values.get(`${component}:${name}`)?.trim() || token);
    }
    return component === "body"
      ? text.replace(/\{\{(\d+)\}\}/g, (token, position: string) => values.get(String(Number(position)))?.trim() || token)
      : text;
  }
  return [fill(template.header ?? "", "header"), fill(template.body, "body"), template.footer].filter(Boolean).join("\n\n");
}
