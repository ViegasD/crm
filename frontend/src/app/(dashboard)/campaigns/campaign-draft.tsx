"use client";

import { useState, type FormEvent } from "react";
import api from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { templateFieldKey, templateFieldLabel, templatePreview, templateValues, type OfficialTemplate } from "@/lib/whatsapp-templates";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/form";

export type Channel = { id: string; name: string };
export type Campaign = {
  id: string; name: string; channelId: string; recipientCount: number; status: "draft" | "queued" | "cancelled";
};
type Contact = { conversationId: string; name: string; lastFour: string; permission: "granted" | "withdrawn" | "unrecorded" };
const permissionLabels = { granted: "Autoriza campanhas", withdrawn: "Permissão retirada", unrecorded: "Sem autorização registrada" };

export function CampaignDraft({ base, channels, onSaved }: {
  base: string; channels: Channel[]; onSaved: (draft: Campaign) => void;
}) {
  const [channelId, setChannel] = useState(channels.length === 1 ? channels[0].id : "");
  return <section aria-label="Novo rascunho de campanha" className="grid gap-4 rounded-lg border border-border bg-white p-4">
    <label className="grid gap-1 text-sm font-medium">Canal oficial
      <Select value={channelId} onChange={(event) => setChannel(event.target.value)}>
        <option value="">Selecione</option>
        {channels.map((channel) => <option value={channel.id} key={channel.id}>{channel.name}</option>)}
      </Select>
    </label>
    {channelId && <DraftFields key={channelId} base={base} channelId={channelId} onSaved={onSaved} />}
  </section>;
}

function DraftFields({ base, channelId, onSaved }: {
  base: string; channelId: string; onSaved: (draft: Campaign) => void;
}) {
  const [name, setName] = useState("");
  const [templates, setTemplates] = useState<OfficialTemplate[]>([]);
  const [after, setAfter] = useState<string | null>(null);
  const [templateId, setTemplate] = useState("");
  const [values, setValues] = useState(new Map<string, string>());
  const [query, setQuery] = useState("");
  const [appliedQuery, setAppliedQuery] = useState("");
  const [matches, setMatches] = useState<Contact[] | null>(null);
  const [offset, setOffset] = useState<number | null>(null);
  const [selected, setSelected] = useState<Contact[]>([]);
  const [permission, setPermission] = useState<Contact | null>(null);
  const [source, setSource] = useState("conversation");
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const template = templates.find((item) => item.id === templateId);
  const fields = template ? Array.from({ length: template.parameters }, (_, index) => templateFieldKey(template, index)) : [];
  const preview = template ? templatePreview(template, values) : "";

  async function run<T>(operation: () => Promise<T>, failure: string): Promise<T | undefined> {
    setBusy(true);
    setError("");
    try { return await operation(); }
    catch (reason) { setError(flowError(reason, failure)); }
    finally { setBusy(false); }
  }

  async function loadTemplates(next?: string) {
    const response = await run(() => api.get<{ items: OfficialTemplate[]; after: string | null }>(base + "/templates", {
      params: { channel_id: channelId, after: next },
    }), "Não foi possível consultar os modelos.");
    if (response) {
      setTemplates((current) => next ? [...new Map([...current, ...response.data.items].map((item) => [item.id, item])).values()] : response.data.items);
      setAfter(response.data.after);
    }
  }

  async function searchAudience(term: string, skip = 0) {
    const response = await run(() => api.get<{ items: Contact[]; nextOffset: number | null }>(base + "/audience", {
      params: { channel_id: channelId, query: term, offset: skip },
    }), "Não foi possível consultar os destinatários.");
    if (response) {
      setAppliedQuery(term);
      setMatches((current) => skip
        ? [...new Map([...(current ?? []), ...response.data.items].map((item) => [item.conversationId, item])).values()]
        : response.data.items);
      setOffset(response.data.nextOffset);
    }
  }

  async function savePermission(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!permission || !confirmed) return;
    const response = await run(() => api.put<{ permission: Contact["permission"] }>(base + "/permission", {
      channel_id: channelId, conversation_id: permission.conversationId, source,
      granted: permission.permission !== "granted", confirmed,
    }), "Não foi possível registrar a permissão.");
    if (response) {
      setMatches((current) => current?.map((item) => item.conversationId === permission.conversationId
        ? { ...item, permission: response.data.permission } : item) ?? []);
      if (response.data.permission !== "granted") setSelected((current) => current.filter((item) => item.conversationId !== permission.conversationId));
      setPermission(null);
    }
  }

  async function saveDraft(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!template || !selected.length || !name.trim()) return;
    const response = await run(() => api.post<Campaign>(base, {
      name, channel_id: channelId, conversation_ids: selected.map((item) => item.conversationId),
      template: { id: template.id, name: template.name, language: template.language, ...templateValues(template, values) },
    }), "Não foi possível salvar o rascunho.");
    if (response) onSaved(response.data);
  }

  return <div className="grid min-w-0 gap-4 text-sm">
    {error && <p role="alert" className="text-danger">{error}</p>}
    <form className="grid items-end gap-2 sm:grid-cols-[1fr_auto]" aria-label="Buscar destinatários" onSubmit={(event) => {
      event.preventDefault();
      void searchAudience(query);
    }}>
      <label className="grid min-w-0 gap-1 font-medium">Destinatários<Input value={query}
        onChange={(event) => setQuery(event.target.value)} maxLength={100} placeholder="Nome do contato" /></label>
      <Button variant="outline" size="sm" disabled={busy} type="submit">Buscar contatos</Button>
    </form>
    {matches?.length === 0 && <p className="text-muted">Nenhum contato com número verificado neste canal.</p>}
    {!!matches?.length && <ul className="divide-y divide-border rounded-md border border-border">
      {matches.map((item) => {
        const checked = selected.some((selectedItem) => selectedItem.conversationId === item.conversationId);
        return <li className="flex flex-wrap items-center justify-between gap-2 p-2.5" key={item.conversationId}>
          <label className="flex min-w-0 items-center gap-2">
            <input type="checkbox" className="accent-primary" checked={checked}
              disabled={busy || item.permission !== "granted" || (!checked && selected.length >= 20)}
              onChange={() => setSelected((current) => checked ? current.filter((entry) => entry.conversationId !== item.conversationId) : [...current, item])} />
            <span className="min-w-0 break-words">{item.name} · {item.lastFour}
              <span className="block text-xs text-muted">{permissionLabels[item.permission]}</span>
            </span>
          </label>
          <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => {
            setConfirmed(false); setSource("conversation"); setPermission(item);
          }}>{item.permission === "granted" ? "Retirar permissão" : "Registrar permissão"}</Button>
        </li>;
      })}
    </ul>}
    {offset !== null && <Button size="sm" variant="outline" disabled={busy}
      onClick={() => void searchAudience(appliedQuery, offset)}>Ver mais contatos</Button>}
    {permission && <form onSubmit={savePermission} className="grid gap-2 rounded-md border border-border p-3">
      <p className="break-words font-medium">{permission.name} · {permission.lastFour}</p>
      <label className="grid gap-1">Onde a pessoa informou a decisão?
        <Select value={source} onChange={(event) => setSource(event.target.value)}>
          <option value="conversation">Em conversa</option><option value="form">No formulário</option><option value="in_person">Presencialmente</option>
        </Select>
      </label>
      <label className="flex gap-2"><input type="checkbox" className="accent-primary" checked={confirmed} required
        onChange={(event) => setConfirmed(event.target.checked)} />
        {permission.permission === "granted"
          ? "Confirmo que a pessoa pediu para parar de receber campanhas neste número."
          : "Confirmo que a pessoa autorizou receber campanhas neste número."}
      </label>
      <div className="flex flex-wrap justify-end gap-2">
        <Button type="button" variant="ghost" size="sm" disabled={busy} onClick={() => setPermission(null)}>Voltar</Button>
        <Button type="submit" size="sm" disabled={busy || !confirmed}>Salvar permissão</Button>
      </div>
    </form>}
    {!!selected.length && <div className="grid gap-2">
      <p className="font-medium">{selected.length} de 20 destinatários selecionados</p>
      <ul className="flex flex-wrap gap-1.5">{selected.map((item) => <li key={item.conversationId}>
        <Button variant="outline" size="sm" disabled={busy} onClick={() => setSelected((current) =>
          current.filter((entry) => entry.conversationId !== item.conversationId))}>
          <span className="truncate">{item.name} ({item.lastFour})</span><span aria-label="Remover">×</span>
        </Button>
      </li>)}</ul>
    </div>}
    <form onSubmit={saveDraft} className="grid gap-3 border-t border-border pt-3" aria-label="Salvar campanha como rascunho">
      <label className="grid gap-1 font-medium">Nome da campanha
        <Input value={name} onChange={(event) => setName(event.target.value)} required maxLength={100} />
      </label>
      {!templates.length && <Button size="sm" variant="outline" type="button" disabled={busy}
        onClick={() => void loadTemplates()}>Consultar modelos aprovados</Button>}
      {!!templates.length && <label className="grid min-w-0 gap-1 font-medium">Modelo de marketing
        <Select value={templateId} required disabled={busy} onChange={(event) => {
          setTemplate(event.target.value);
          setValues(new Map());
        }}>
          <option value="">Selecione um modelo</option>
          {templates.map((item) => <option key={item.id} value={item.id}>{item.name} · {item.language}</option>)}
        </Select>
      </label>}
      {after && <Button size="sm" variant="outline" type="button" disabled={busy} onClick={() => void loadTemplates(after)}>Ver mais modelos</Button>}
      {template && fields.length > 0 && <fieldset className="grid min-w-0 gap-2">
        <legend className="pb-1 font-medium">Valores para todos os destinatários</legend>
        {fields.map((field, index) => <label key={field} className="grid min-w-0 gap-1 break-words">
          {templateFieldLabel(template, index)}
          <Input value={values.get(field) ?? ""} required maxLength={300} onChange={(event) =>
            setValues((current) => new Map(current).set(field, event.target.value))} />
        </label>)}
      </fieldset>}
      {preview && <p className="whitespace-pre-wrap break-words rounded-md bg-surface-2 p-3" aria-label="Prévia do modelo">{preview}</p>}
      <Button size="sm" className="justify-self-start" type="submit"
        disabled={busy || !template || !selected.length || !name.trim() || fields.some((field) => !values.get(field)?.trim())}>Salvar rascunho</Button>
    </form>
  </div>;
}
