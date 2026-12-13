"use client";

import { useEffect, useState, type FormEvent } from "react";
import { ExternalLink, Copy } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input, Select, Textarea } from "@/components/ui/form";
import api, { channelsApi, commercialApi, webchatApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { useAuthStore } from "@/stores/auth-store";
import type { ChannelAccount } from "@/types/channel";
import type { LeadStage } from "@/types/commercial";

const captureFields = { email: "E-mail", phone: "Telefone" } as const;
type CaptureField = keyof typeof captureFields;
type CaptureSettings = { stage_id: string; fields: CaptureField[] } | null;
type Site = {
  id: string; displayName: string; allowedOrigins: string[]; active: boolean; widgetPath: string; channelAccountId: string;
  leadStageId?: string | null; leadCaptureFields?: CaptureField[];
};

export function WebchatTab() {
  const id = useAuthStore((state) => state.currentWorkspace?.id);
  const [sites, setSites] = useState<Site[] | null>(null);
  const [channels, setChannels] = useState<ChannelAccount[]>([]);
  const [stages, setStages] = useState<LeadStage[] | null>(null);
  const [activeChannel, setActiveChannel] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!id) return;
    let current = true;
    setSites(null);
    setStages(null);
    setError("");
    Promise.all([webchatApi.sites(id), channelsApi.list(id)]).then(([siteResult, channelResult]) => {
      if (!current) return;
      setSites(siteResult.data);
      const available = (channelResult.data as ChannelAccount[]).filter((channel) => channel.channelType === "live_chat" && channel.enabled);
      setChannels(available);
      setActiveChannel(available[0]?.id ?? "");
    }).catch((error) => {
      if (current) setError(flowError(error, "Não foi possível abrir a configuração de chat do site."));
    });
    commercialApi.stages(id).then(({ data }) => {
      if (current) setStages((data as LeadStage[]).filter((stage) => stage.active));
    }).catch(() => { /* Chat management remains available if the pipeline cannot load. */ });
    return () => { current = false; };
  }, [id]);

  async function addSite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!id) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const name = String(fields.get("name") ?? "").trim();
    const origins = String(fields.get("origins") ?? "").split("\n").map((value) => value.trim()).filter(Boolean);
    setBusy(true);
    setError("");
    try {
      let channel = activeChannel;
      if (!channel) {
        const { data } = await channelsApi.create(id, { channel_type: "live_chat", display_name: name });
        setChannels((current) => [...current, data]);
        setActiveChannel(data.id);
        channel = data.id;
      }
      const { data } = await webchatApi.addSite(id, { channel_account_id: channel, display_name: name, allowed_origins: origins });
      setSites((current) => [...(current ?? []), data]);
      form.reset();
      setNotice("Chat criado.");
    } catch (error) {
      setError(flowError(error, "Confira o nome e as origens do site e tente novamente."));
    } finally { setBusy(false); }
  }

  async function toggle(site: Site) {
    if (!id) return;
    setBusy(true);
    setError("");
    try {
      const { data } = await webchatApi.setActive(id, site.id, !site.active);
      setSites((current) => current?.map((item) => item.id === site.id ? data : item) ?? null);
    } catch (error) {
      setError(flowError(error, "Não foi possível alterar o estado do chat."));
    } finally { setBusy(false); }
  }

  async function saveCapture(site: Site, leadCapture: CaptureSettings) {
    if (!id) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const { data } = await api.patch<Site>(`/api/v1/workspaces/${id}/webchat/sites/${site.id}`, { lead_capture: leadCapture });
      setSites((current) => current?.map((item) => item.id === site.id ? data : item) ?? null);
      setNotice("Configuração comercial salva.");
    } catch (error) {
      setError(flowError(error, "Não foi possível salvar a configuração comercial."));
    } finally { setBusy(false); }
  }

  async function copy(path: string) {
    try {
      const url = new URL(path, location.origin).href;
      await navigator.clipboard.writeText(`<iframe src="${url}" title="Atendimento" width="420" height="600" style="border:0;max-width:100%" loading="lazy"></iframe>`);
      setNotice("Código de incorporação copiado.");
    } catch {
      setError("Não foi possível copiar. Abra o chat para obter o endereço.");
    }
  }

  return <section className="grid max-w-2xl gap-5">
    <div><h2 className="text-base font-semibold">Chat do site</h2>
      <p className="mt-1 text-sm text-slate-600">Receba na caixa de entrada as mensagens dos visitantes de seu site.</p></div>
    {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    {notice && <p role="status" className="text-sm text-slate-700">{notice}</p>}
    {!sites && !error && <p role="status" className="text-sm">Carregando…</p>}
    {sites && <>
      {sites.length > 0 && <ul className="divide-y divide-border rounded-md border border-border bg-white">
        {sites.map((site) => <li key={site.id} className="grid gap-2 p-3 text-sm">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <strong>{site.displayName}</strong>
            <span className="text-xs text-slate-600">{site.active ? "Ativo" : "Pausado"}</span>
          </div>
          <p className="break-words text-xs text-slate-600">{site.allowedOrigins.join(" · ")}</p>
          <div className="flex flex-wrap items-center gap-2">
            {site.active && <><a className="inline-flex items-center gap-1 text-primary hover:underline" href={site.widgetPath}
              target="_blank" rel="noreferrer">Abrir chat <ExternalLink className="size-3" /></a>
              <Button variant="outline" size="sm" onClick={() => copy(site.widgetPath)}><Copy className="size-3" /> Copiar incorporação</Button></>}
            <Button variant="ghost" size="sm" disabled={busy} onClick={() => toggle(site)}>{site.active ? "Pausar" : "Ativar"}</Button>
          </div>
          <LeadCaptureForm key={`${site.leadStageId}:${site.leadCaptureFields?.join(",")}`} site={site}
            stages={stages} busy={busy} save={(capture) => saveCapture(site, capture)} />
        </li>)}
      </ul>}
      <form className="grid max-w-md gap-3 border-t border-border pt-4" onSubmit={addSite}>
        <label className="grid gap-1 text-sm font-medium">Nome exibido<Input name="name" required maxLength={100} placeholder="Atendimento" /></label>
        <label className="grid gap-1 text-sm font-medium">Sites autorizados, um por linha
          <Textarea name="origins" required rows={3} placeholder="https://www.exemplo.com.br" />
        </label>
        {channels.length > 0 && <label className="grid gap-1 text-sm font-medium">Canal da caixa de entrada
          <select className="w-full rounded-md border border-border bg-white px-3 py-2 text-sm" value={activeChannel}
            onChange={(event) => setActiveChannel(event.target.value)}>
            {channels.map((channel) => <option key={channel.id} value={channel.id}>{channel.displayName}</option>)}
            <option value="">Criar novo canal</option>
          </select>
        </label>}
        <Button className="justify-self-start" type="submit" size="sm" disabled={busy}>Criar chat do site</Button>
      </form>
    </>}
  </section>;
}

function LeadCaptureForm({ site, stages, busy, save }: {
  site: Site; stages: LeadStage[] | null; busy: boolean; save: (capture: CaptureSettings) => void;
}) {
  const [enabled, setEnabled] = useState(Boolean(site.leadStageId));
  const [stage, setStage] = useState(site.leadStageId ?? "");
  const [fields, setFields] = useState(site.leadCaptureFields ?? []);
  const activeStage = stages?.some((item) => item.id === stage);

  return <form className="grid gap-2 border-t border-border pt-2" onSubmit={(event) => {
    event.preventDefault();
    if (!enabled) save(null);
    else if (activeStage && fields.length) save({ stage_id: stage, fields });
  }}>
    <label className="flex items-center gap-2 font-medium">
      <input className="size-4 accent-primary" type="checkbox" checked={enabled} disabled={busy}
        onChange={(event) => setEnabled(event.target.checked)} />
      Capturar leads neste chat
    </label>
    {enabled && <fieldset className="grid gap-2" disabled={busy}>
      <label className="grid gap-1">Etapa inicial no funil
        <Select value={activeStage ? stage : ""} onChange={(event) => setStage(event.target.value)}>
          <option value="">Selecione uma etapa ativa</option>
          {stages?.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </Select>
      </label>
      {stages?.length === 0 && <p className="text-xs text-slate-600">Crie ou ative uma etapa no funil para capturar leads.</p>}
      <fieldset className="flex flex-wrap gap-3">
        <legend className="mb-1">Campos opcionais para o visitante</legend>
        {(Object.keys(captureFields) as CaptureField[]).map((field) => <label key={field} className="flex items-center gap-2">
          <input className="size-4 accent-primary" type="checkbox" checked={fields.includes(field)} onChange={(event) => {
            const selected = event.target.checked;
            setFields((previous) => selected ? [...previous, field] : previous.filter((item) => item !== field));
          }} />
          {captureFields[field]}
        </label>)}
      </fieldset>
    </fieldset>}
    {(enabled || site.leadStageId) && <Button className="justify-self-start" variant="outline" size="sm" type="submit"
      disabled={busy || (enabled && (!activeStage || fields.length === 0))}>Salvar captura comercial</Button>}
  </form>;
}
