"use client";

import { useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/form";
import api from "@/lib/api";
import { flowError } from "@/lib/flow-errors";

const statuses = {
  unknown: "A verificar", operational: "Operacional", degraded: "Instável", unavailable: "Indisponível",
};

export interface ErpServiceLink {
  serviceName: string;
  externalRef: string;
  publishToFlow: boolean;
  status: keyof typeof statuses | null;
  observedAt: string | null;
  fresh: boolean;
}

export function ErpService({ base, link, admin, refresh }: {
  base: string;
  link: ErpServiceLink | null;
  admin: boolean;
  refresh: () => Promise<void>;
}) {
  const [mode, setMode] = useState<"edit" | "unlink" | null>(null);
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const endpoint = base.replace("/service-operations", "/service-status")
    .replace("/workspaces/", "/public/erp/");
  const apiOrigin = new URL(api.defaults.baseURL || "/", window.location.origin);
  const webhook = new URL(endpoint, apiOrigin).href;

  async function run(action: () => Promise<void>, fallback: string) {
    setBusy(true);
    setError("");
    setNotice("");
    try { await action(); }
    catch (err) { setError(flowError(err, fallback)); }
    finally { setBusy(false); }
  }

  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void run(async () => {
      const { data } = await api.put<{ token: string | null }>(base + "/erp", {
        service_name: form.get("name"), external_ref: form.get("reference"),
        publish_to_flow: form.has("publish"), rotate_token: form.has("rotate"),
      });
      setSecret(data.token ?? "");
      setMode(null);
      setNotice("Vínculo salvo.");
      await refresh();
    }, "Não foi possível atualizar o vínculo.");
  }

  return <section aria-label="Situação no ERP" className="space-y-2 border-t border-border pt-3">
    <div className="flex flex-wrap items-center justify-between gap-1">
      <h3 className="font-medium">Situação no ERP</h3>
      {admin && !mode && <Button size="sm" variant="ghost" disabled={busy}
        onClick={() => { setMode("edit"); setSecret(""); }}>{link ? "Configurar" : "Vincular ERP"}</Button>}
    </div>
    {error && <p role="alert" className="text-xs text-danger">{error}</p>}
    {notice && <p role="status" className="text-xs text-muted">{notice}</p>}
    {link && <>
      <p className="break-words">{link.serviceName} · {link.status ? statuses[link.status] : "Aguardando atualização"}</p>
      {link.observedAt && <p className="text-xs text-muted">
        {link.fresh ? "Recebido" : "Dado vencido"} · {new Date(link.observedAt).toLocaleString("pt-BR")}
      </p>}
      <p className="text-xs text-muted">{link.publishToFlow ? "Fluxos consultam dados válidos por 24 horas." : "Visível apenas para a equipe."}</p>
      {!mode && <Button size="sm" variant="outline" loading={busy} onClick={() => void run(
        refresh, "Não foi possível atualizar a situação.",
      )}>Atualizar situação</Button>}
    </>}
    {admin && mode === "edit" && <form className="grid gap-2" onSubmit={save}>
      <label className="grid gap-1">Nome do serviço<Input name="name" defaultValue={link?.serviceName}
        autoComplete="off" required maxLength={120} /></label>
      <label className="grid gap-1">ID do serviço no ERP<Input name="reference" defaultValue={link?.externalRef}
        autoComplete="off" required maxLength={100} pattern={"[A-Za-z0-9._:\\-]{1,100}"} /></label>
      <label className="flex items-start gap-2 text-xs">
        <input type="checkbox" className="mt-0.5" name="publish" defaultChecked={link?.publishToFlow} />
        Permitir consulta em fluxos deste atendimento
      </label>
      {link && <label className="flex items-start gap-2 text-xs">
        <input type="checkbox" className="mt-0.5" name="rotate" /> Gerar outro token e revogar o atual
      </label>}
      {link && <p className="text-xs text-muted">Trocar o ID também gera um novo token.</p>}
      <div className="flex flex-wrap gap-1">
        <Button type="submit" size="sm" loading={busy}>Salvar vínculo</Button>
        <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setMode(null)}>Voltar</Button>
        {link && <Button type="button" size="sm" variant="ghost" disabled={busy}
          onClick={() => setMode("unlink")}>Desvincular ERP</Button>}
      </div>
    </form>}
    {admin && mode === "unlink" && <div className="space-y-2">
      <p className="text-xs">O token será revogado. O registro manual continuará disponível.</p>
      <div className="flex flex-wrap gap-1">
        <Button size="sm" variant="danger" loading={busy} onClick={() => void run(async () => {
          await api.delete(base + "/erp");
          setSecret("");
          setMode(null);
          setNotice("ERP desvinculado.");
          await refresh();
        }, "Não foi possível desvincular o ERP.")}>Confirmar desvinculação</Button>
        <Button size="sm" variant="ghost" disabled={busy} onClick={() => setMode("edit")}>Voltar</Button>
      </div>
    </div>}
    {admin && ((mode === "edit" && link) || secret) && <div className="grid gap-2 text-xs">
      <label className="grid gap-1">URL do webhook<Input readOnly value={webhook} /></label>
      {secret && <>
        <label className="grid gap-1">Token do webhook<Input readOnly value={secret} autoComplete="off" /></label>
        <p className="text-muted">Copie o token para o ERP antes de fechar.</p>
        <Button size="sm" variant="outline" className="w-fit" onClick={() => setSecret("")}>Fechar token</Button>
      </>}
    </div>}
  </section>;
}
