"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { Button } from "@/components/ui/button";
import { Input, Select } from "@/components/ui/form";
import { mediaApi, messagesApi } from "@/lib/api";
import { flowError } from "@/lib/flow-errors";
import { templateFieldKey, templateFieldLabel, templatePreview, templateValues, type OfficialTemplate } from "@/lib/whatsapp-templates";
import type { Message } from "@/types/conversation";

const files = {
  image: { accept: "image/png,image/jpeg", label: "Imagem PNG ou JPEG" },
  video: { accept: "video/mp4", label: "Vídeo MP4" },
  document: { accept: "application/pdf", label: "Documento PDF" },
};

export function TemplateComposer({ workspaceId, conversationId, complete }: {
  workspaceId: string; conversationId: string; complete: (message: Message) => void;
}) {
  const [templates, setTemplates] = useState<OfficialTemplate[]>([]);
  const [selection, setSelection] = useState("");
  const [after, setAfter] = useState<string | undefined>();
  const [values, setValues] = useState(new Map<string, string>());
  const [suffixes, setSuffixes] = useState<string[]>([]);
  const [file, setFile] = useState<File | null>(null);
  const uploaded = useRef<{ source: File; key: string } | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const retry = useRef<{ body: string; id: string } | null>(null);
  const template = templates.find((item) => item.id === selection);
  const media = template?.mediaHeader ? files[template.mediaHeader] : null;
  const dynamicButtons = template?.buttons?.filter((button) => button.dynamic) ?? [];
  const fields = template ? Array.from({ length: template.parameters }, (_, index) => templateFieldKey(template, index)) : [];

  useEffect(() => {
    let current = true;
    messagesApi.templates(workspaceId, conversationId).then(({ data }) => {
      if (!current) return;
      setTemplates(data.items);
      setAfter(data.after ?? undefined);
    }).catch((error) => {
      if (current) setError(flowError(error, "Não foi possível consultar os modelos aprovados."));
    }).finally(() => { if (current) setBusy(false); });
    return () => { current = false; };
  }, [workspaceId, conversationId]);

  async function loadMore() {
    setBusy(true);
    setError("");
    try {
      const { data } = await messagesApi.templates(workspaceId, conversationId, after);
      setTemplates((current) => [...new Map([...current, ...data.items].map((item) => [item.id, item])).values()]);
      setAfter(data.after ?? undefined);
    } catch (error) {
      setError(flowError(error, "Não foi possível carregar mais modelos."));
    } finally { setBusy(false); }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!template) return;
    setBusy(true);
    setError("");
    try {
      if (file && uploaded.current?.source !== file) {
        const upload = await mediaApi.upload(workspaceId, file);
        uploaded.current = { source: file, key: upload.data.key };
      }
      const body = {
        id: template.id, name: template.name, language: template.language,
        ...templateValues(template, values),
        media_key: file ? uploaded.current?.key : undefined,
        url_suffixes: suffixes,
      };
      const fingerprint = JSON.stringify(body);
      if (retry.current?.body !== fingerprint) {
        retry.current = { body: fingerprint, id: crypto.randomUUID() };
      }
      const { data } = await messagesApi.send(workspaceId, conversationId, { template: body }, retry.current.id);
      complete(data);
    } catch (error) {
      setError(flowError(error, "Não foi possível enfileirar o modelo."));
    } finally { setBusy(false); }
  }

  return <form onSubmit={submit} aria-label="Enviar modelo oficial do WhatsApp" className="mb-2 grid max-h-72 gap-2 overflow-y-auto rounded-md border border-border p-3 text-sm">
    {error && <p role="alert" className="text-danger">{error}</p>}
    {busy && !templates.length && <p role="status" className="text-slate-600">Consultando modelos na Meta…</p>}
    {!busy && !templates.length && !error && <p className="text-slate-600">Nenhum modelo compatível nesta página.</p>}
    {!!templates.length && <label className="grid gap-1 font-medium">Modelo aprovado
      <Select value={selection} disabled={busy} onChange={(event) => {
        const selected = templates.find((item) => item.id === event.target.value);
        setSelection(event.target.value);
        setValues(new Map());
        setSuffixes((selected?.buttons ?? []).filter((button) => button.dynamic).map(() => ""));
        setFile(null);
        uploaded.current = null;
      }}>
        <option value="">Selecione um modelo</option>
        {templates.map((item) => <option value={item.id} key={item.id}>{item.name} · {item.language}</option>)}
      </Select>
    </label>}
    {after && <Button variant="outline" size="sm" type="button" onClick={loadMore} disabled={busy}>Ver mais modelos</Button>}
    {template && <>
      {media && <label className="grid min-w-0 gap-1">{media.label} para o cabeçalho
        <Input key={template.id} type="file" accept={media.accept} required disabled={busy}
          onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
      </label>}
      {fields.map((field, index) => <label key={field} className="grid min-w-0 gap-1 break-words">{templateFieldLabel(template, index)}
        <Input value={values.get(field) ?? ""} required maxLength={300} onChange={(event) =>
          setValues((current) => new Map(current).set(field, event.target.value))} />
      </label>)}
      {dynamicButtons.map((button, index) => <label key={button.index} className="grid gap-1">
        Final do link de “{button.text}”
        <Input value={suffixes[index] ?? ""} required maxLength={200} pattern="[A-Za-z0-9_\-][A-Za-z0-9_.~\-]{0,199}"
          title="Use letras sem acento, números, hífen, ponto ou sublinhado, sem espaços."
          onChange={(event) => setSuffixes((current) => current.map((item, position) => position === index ? event.target.value : item))} />
      </label>)}
      <p className="whitespace-pre-wrap break-words rounded-md bg-surface-2 p-2 text-slate-800" aria-label="Prévia da mensagem">
        {templatePreview(template, values)}
      </p>
      {!!template.buttons?.length && <ul className="flex flex-wrap gap-2" aria-label="Botões do modelo">
        {template.buttons.map((button) => <li key={button.index} className="rounded border border-border px-2 py-1 text-xs">
          {button.text}
        </li>)}
      </ul>}
      <Button type="submit" size="sm" disabled={busy || Boolean(media && !file)
        || fields.some((field) => !values.get(field)?.trim()) || suffixes.some((value) => !value.trim())}>
        Enviar pelo WhatsApp
      </Button>
    </>}
  </form>;
}
