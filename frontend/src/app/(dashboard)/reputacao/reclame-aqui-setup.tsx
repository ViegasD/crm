"use client";

import { useEffect, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input, Label } from "@/components/ui/form";
import { reputationApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import type { ReclameAquiCompany, Review } from "@/types/reputation";

export function ReclameAquiSetup({ workspaceId, admin, onSync }: {
  workspaceId: string; admin: boolean; onSync: (consulted: Review[]) => void;
}) {
  const [companies, setCompanies] = useState<ReclameAquiCompany[] | null>(null);
  const [pages, setPages] = useState<Record<string, number | null>>({});
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let current = true;
    void reputationApi.hugmeCompanies(workspaceId).then(({ data }) => {
      if (current) setCompanies(data);
    }).catch(() => {
      if (current) setError("Não foi possível carregar as empresas conectadas.");
    });
    return () => { current = false; };
  }, [workspaceId]);

  async function run(task: () => Promise<void>, fallback: string) {
    if (busy) return;
    setBusy(true);
    setNotice("");
    setError("");
    try { await task(); }
    catch (reason) { setError(flowError(reason, fallback)); }
    finally { setBusy(false); }
  }

  function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const company = String(data.get("company") ?? "").trim();
    void run(async () => {
      const { data: connected } = await reputationApi.connectHugme(workspaceId, company, {
        username: String(data.get("username") ?? "").trim(), password: String(data.get("password") ?? ""),
      });
      form.reset();
      setCompanies((current) => [...(current ?? []).filter((item) => item.companyId !== company), connected]);
      setPages((current) => ({ ...current, [company]: null }));
      setNotice("Empresa conectada.");
    }, "Não foi possível conectar a empresa.");
  }

  function sync(company: string) {
    void run(async () => {
      const { data } = await reputationApi.syncHugme(workspaceId, company, pages[company] ?? 1);
      setPages((current) => ({ ...current, [company]: data.nextPage }));
      setNotice(data.items.length === 1 ? "1 reclamação consultada." : `${data.items.length} reclamações consultadas.`);
      onSync(data.items);
    }, "Não foi possível sincronizar as reclamações.");
  }

  function disconnect(company: string) {
    void run(async () => {
      await reputationApi.disconnectHugme(workspaceId, company);
      setCompanies((current) => current?.map((item) => item.companyId === company ? { ...item, connected: false } : item) ?? []);
      setPages((current) => ({ ...current, [company]: null }));
      setNotice("Empresa desconectada.");
    }, "Não foi possível desconectar a empresa.");
  }

  return <section aria-labelledby="hugme-heading" className="space-y-3 rounded-md border border-border bg-white p-4">
    <h2 id="hugme-heading" className="text-sm font-semibold">Empresas do Reclame AQUI</h2>
    {companies === null && !error && <p role="status" className="text-sm text-slate-600">Carregando empresas…</p>}
    {companies?.length === 0 && <p className="text-sm text-slate-600">Nenhuma empresa conectada.</p>}
    {!!companies?.length && <ul className="divide-y divide-border">
      {companies.map((item) => <li key={item.companyId} className="flex flex-wrap items-center gap-x-3 gap-y-2 py-2 text-sm">
        <div className="mr-auto min-w-0 [overflow-wrap:anywhere]">
          <p className="font-medium">{item.name ?? `Empresa ${item.companyId}`}</p>
          <p className="text-xs text-slate-600">{item.companyId} · {item.connected ? "Conectada" : "Desconectada"}</p>
        </div>
        {item.connected && <div className="flex flex-wrap gap-2">
          <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => sync(item.companyId)}>
            {pages[item.companyId] ? "Próxima página" : "Sincronizar reclamações"}
          </Button>
          {admin && <Button type="button" size="sm" variant="ghost" disabled={busy}
            onClick={() => disconnect(item.companyId)}>Desconectar</Button>}
        </div>}
      </li>)}
    </ul>}
    {admin && <form onSubmit={connect} aria-label="Conectar empresa do Reclame AQUI"
      className="grid gap-3 border-t border-border pt-3 min-[550px]:grid-cols-2 lg:grid-cols-[0.9fr_1fr_1fr_auto] lg:items-end">
      <p className="text-sm text-slate-600 min-[550px]:col-span-2 lg:col-span-4">Use as credenciais da API fornecidas para a empresa pelo Reclame AQUI.</p>
      <Label className="grid min-w-0 gap-1.5">ID da empresa
        <Input name="company" required maxLength={32} pattern="[1-9][0-9]{0,31}" inputMode="numeric" />
      </Label>
      <Label className="grid min-w-0 gap-1.5">Usuário da API
        <Input name="username" required maxLength={1024} autoComplete="off" />
      </Label>
      <Label className="grid min-w-0 gap-1.5">Senha da API
        <Input name="password" type="password" required maxLength={1024} autoComplete="new-password" />
      </Label>
      <Button type="submit" variant="outline" disabled={busy} className="h-10">Conectar empresa</Button>
    </form>}
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {notice && <p role="status" className="text-sm text-slate-700">{notice}</p>}
  </section>;
}
