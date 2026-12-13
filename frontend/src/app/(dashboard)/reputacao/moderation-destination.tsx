"use client";

import { useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/form";
import { reputationApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import type { ModerationCompany } from "@/types/reputation";

export function ModerationDestination({ workspaceId, reviewId, disabled, invalid, onChange }: {
  workspaceId: string; reviewId: string; disabled: boolean; invalid: boolean; onChange: () => void;
}) {
  const fieldId = useId();
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<ModerationCompany[]>();
  const [company, setCompany] = useState<ModerationCompany>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const text = query.trim();
  const explicitId = /^[1-9][0-9]{0,31}$/.test(text);

  async function find() {
    if (!text || busy || disabled) return;
    setError("");
    if (explicitId) {
      setResults(undefined);
      setCompany({ id: text, name: "Empresa informada" });
      onChange();
      return;
    }
    if (text.length < 2) return;
    setBusy(true);
    try {
      const { data } = await reputationApi.moderationCompanies(workspaceId, reviewId, text);
      setResults(data);
    } catch (reason) {
      setResults(undefined);
      setError(flowError(reason, "Não foi possível buscar empresas. Tente novamente ou informe o ID."));
    } finally {
      setBusy(false);
    }
  }

  return <div className="grid min-w-0 gap-2">
    {company ? <>
      <p>Empresa de destino</p>
      <div className="flex flex-wrap items-center justify-between gap-1 text-xs">
        <p className="[overflow-wrap:anywhere]">{company.name} · ID {company.id}</p>
        <Button type="button" variant="ghost" size="sm" disabled={disabled}
          onClick={() => { setCompany(undefined); setQuery(""); onChange(); }}>Remover empresa</Button>
      </div>
      <input type="hidden" name="company" value={company.id} />
    </> : <>
      <label htmlFor={fieldId}>Empresa de destino (opcional)</label>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <Input id={fieldId} value={query} placeholder="Nome ou ID no Reclame AQUI" maxLength={120} disabled={busy || disabled}
          aria-invalid={invalid} aria-describedby={invalid ? `${fieldId}-error` : undefined}
          className="min-w-0 flex-1 basis-40" onChange={(event) => {
            setQuery(event.target.value);
            setResults(undefined);
            setError("");
            onChange();
          }}
          onKeyDown={(event) => {
            if (event.key === "Enter") { event.preventDefault(); void find(); }
          }} />
        <Button type="button" size="sm" variant="outline" loading={busy} disabled={disabled || (!explicitId && text.length < 2)}
          onClick={() => void find()}>{explicitId ? "Usar ID" : "Buscar empresa"}</Button>
      </div>
      <input type="hidden" name="company_query" value={text} />
    </>}
    {invalid && <p id={`${fieldId}-error`} role="alert" className="text-xs text-danger">
      Selecione a empresa de destino ou apague a busca.
    </p>}
    {error && <p role="alert" className="text-xs text-danger">{error}</p>}
    {results && results.length === 0 && <p role="status" className="text-xs text-muted">Nenhuma empresa encontrada.</p>}
    {!!results?.length && <ul aria-label="Empresas encontradas" className="max-h-36 divide-y divide-border overflow-y-auto rounded-md border border-border bg-white">
      {results.map((result) => <li key={result.id}>
        <button type="button" className="grid w-full gap-0.5 px-3 py-2 text-left text-xs hover:bg-surface-2 focus-visible:outline-primary"
          disabled={disabled} onClick={() => { setCompany(result); setResults(undefined); onChange(); }}>
          <span className="[overflow-wrap:anywhere]">{result.name}</span>
          <span className="text-muted">ID {result.id}</span>
        </button>
      </li>)}
    </ul>}
  </div>;
}
