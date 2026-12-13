"use client";

import { useEffect, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/form";
import { securityApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";

export function SecurityTab() {
  const [status, setStatus] = useState<{ enabled: boolean; recoveryCodesRemaining: number } | null>(null);
  const [setup, setSetup] = useState<{ secret: string; expiresIn: number } | null>(null);
  const [codes, setCodes] = useState<string[]>([]);
  const [action, setAction] = useState<"regenerate" | "disable" | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let current = true;
    securityApi.status().then(({ data }) => { if (current) setStatus(data); })
      .catch(() => { if (current) setError("Não foi possível carregar a segurança da conta."); });
    return () => { current = false; };
  }, []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    const password = String(fields.get("password") ?? "");
    const code = String(fields.get("code") ?? "").trim();
    setBusy(true);
    setError("");
    try {
      if (status?.enabled && action === "disable") {
        await securityApi.disable(password, code);
        setCodes([]);
        setAction(null);
        setStatus({ enabled: false, recoveryCodesRemaining: 0 });
      } else if (status?.enabled && action === "regenerate") {
        const { data } = await securityApi.regenerate(password, code);
        setCodes(data.recoveryCodes);
        setStatus({ enabled: true, recoveryCodesRemaining: data.recoveryCodes.length });
        setAction(null);
      } else if (setup) {
        const { data } = await securityApi.enable(code);
        setSetup(null);
        setCodes(data.recoveryCodes);
        setStatus({ enabled: true, recoveryCodesRemaining: data.recoveryCodes.length });
      } else {
        const { data } = await securityApi.setup(password);
        setSetup(data);
      }
      form.reset();
    } catch (error) {
      setError(flowError(error, "Não foi possível concluir esta alteração."));
    } finally { setBusy(false); }
  }

  return <section className="grid max-w-lg gap-4">
    <div>
      <h2 className="text-base font-semibold">Verificação em duas etapas</h2>
      <p className="mt-1 text-sm text-slate-600">Proteja esta conta com um código do aplicativo autenticador.</p>
    </div>
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {!status && !error && <p role="status" className="text-sm text-slate-600">Carregando…</p>}
    {status?.enabled && <>
      <p className="text-sm" role="status">Ativa · {status.recoveryCodesRemaining} códigos de recuperação disponíveis</p>
      {!action && <div className="flex flex-wrap gap-2">
        <Button variant="outline" size="sm" onClick={() => { setAction("regenerate"); setCodes([]); }}>Gerar novos códigos</Button>
        <Button variant="outline" size="sm" onClick={() => { setAction("disable"); setCodes([]); }}>Desativar</Button>
      </div>}
    </>}
    {codes.length > 0 && <div className="grid gap-3 rounded-md border border-border bg-white p-4">
      <p className="text-sm font-medium" role="status">Guarde estes códigos. Cada um só pode ser usado uma vez.</p>
      <ul className="grid grid-cols-2 gap-2 text-sm">{codes.map((code) => <li key={code}><code>{code}</code></li>)}</ul>
      <Button variant="outline" size="sm" className="justify-self-start" onClick={() => setCodes([])}>Já guardei os códigos</Button>
    </div>}
    {status && (!status.enabled || action) && <form className="grid gap-3" onSubmit={submit} key={setup ? "confirm" : action ?? "start"}>
      {setup ? <>
        <p className="text-sm text-slate-700">Cadastre esta chave no autenticador como uma conta baseada em tempo e confirme com o código gerado.</p>
        <label className="grid gap-1 text-sm font-medium">Chave para o autenticador
          <Input readOnly value={setup.secret} autoComplete="off" onFocus={(event) => event.currentTarget.select()} />
        </label>
      </> : <label className="grid gap-1 text-sm font-medium">Senha atual
        <Input name="password" required type="password" autoComplete="current-password" />
      </label>}
      {(setup || action) && <label className="grid gap-1 text-sm font-medium">Código do autenticador
        <Input name="code" required autoComplete="one-time-code" inputMode="numeric" pattern="[0-9]{6}" maxLength={6} />
      </label>}
      {action === "regenerate" && <p className="text-sm text-slate-600">A geração substitui os códigos anteriores.</p>}
      <div className="flex flex-wrap gap-2">
        <Button type="submit" size="sm" disabled={busy}>
          {setup ? "Ativar verificação" : action === "disable" ? "Confirmar desativação" : action ? "Gerar códigos" : "Configurar autenticador"}
        </Button>
        {(setup || action) && <Button type="button" variant="outline" size="sm" disabled={busy}
          onClick={() => { setSetup(null); setAction(null); setError(""); }}>Cancelar</Button>}
      </div>
    </form>}
  </section>;
}
