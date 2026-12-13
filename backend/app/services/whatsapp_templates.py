"""Discover and render approved Meta templates using the authorized broker binding."""

import re
from urllib.parse import urlsplit

from fastapi import HTTPException
import httpx

from app.services.shared_whatsapp import active, broker_config, enrolled, managed_signup, signup_token


PLACEHOLDER = re.compile(r"{{(\d+)}}")
NAMED_PLACEHOLDER = re.compile(r"{{([a-z_]{1,64})}}")
MEDIA_HEADERS = {"IMAGE": "image", "VIDEO": "video", "DOCUMENT": "document"}


def _template_buttons(parts):
    raw = parts.get("BUTTONS", {}).get("buttons", [])
    if not isinstance(raw, list) or len(raw) > 10:
        raise ValueError
    buttons = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip():
            raise ValueError
        kind = item.get("type")
        if kind not in ("QUICK_REPLY", "URL", "PHONE_NUMBER"):
            raise ValueError
        dynamic = False
        if kind == "URL":
            url = item.get("url")
            if not isinstance(url, str):
                raise ValueError
            dynamic = url.endswith("{{1}}")
            fixed = url[:-5] if dynamic else url
            parsed = urlsplit(fixed)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                    or parsed.password is not None or "{" in fixed or "}" in fixed or parsed.fragment):
                raise ValueError
            if dynamic and not (parsed.path and parsed.path.endswith("/") or parsed.query.endswith("=")):
                raise ValueError
        buttons.append({"index": index, "kind": kind, "text": item["text"], "dynamic": dynamic})
    return buttons


def approved_template(item):
    if not isinstance(item, dict) or item.get("status") != "APPROVED":
        return None
    parameter_format = item.get("parameter_format", "POSITIONAL")
    if parameter_format not in ("NAMED", "POSITIONAL"):
        return None
    parts = item.get("components")
    if not isinstance(parts, list) or not all(isinstance(part, dict) for part in parts):
        return None
    if any(part.get("type") not in ("BODY", "HEADER", "FOOTER", "BUTTONS") for part in parts):
        return None
    components = {part["type"]: part for part in parts}
    if len(components) != len(parts):
        return None
    text = components.get("BODY", {}).get("text")
    if not isinstance(text, str):
        return None
    header = components.get("HEADER")
    header_media = None
    header_text = None
    if header:
        format_name = header.get("format")
        if format_name == "TEXT":
            header_text = header.get("text")
            if not isinstance(header_text, str) or (parameter_format == "POSITIONAL" and "{{" in header_text):
                return None
        elif isinstance(format_name, str) and format_name in MEDIA_HEADERS:
            header_media = MEDIA_HEADERS[format_name]
        else:
            return None
    named_variables = []
    try:
        if parameter_format == "NAMED":
            for component, content in (("header", header_text or ""), ("body", text)):
                names = NAMED_PLACEHOLDER.findall(content)
                if "{{" in NAMED_PLACEHOLDER.sub("", content) or (component == "header" and len(names) > 1):
                    return None
                named_variables.extend({"component": component, "name": name} for name in dict.fromkeys(names))
            count = len(named_variables)
        else:
            tokens = PLACEHOLDER.findall(text)
            count = max(map(int, tokens), default=0)
            if count > 20 or {int(token) for token in tokens} != set(range(1, count + 1)) or "{{" in PLACEHOLDER.sub("", text):
                return None
        if count > 20:
            return None
        buttons = _template_buttons(components)
        footer = components.get("FOOTER", {}).get("text")
        if footer is not None and (not isinstance(footer, str) or "{{" in footer):
            return None
        uid, name, language = (item[key] for key in ("id", "name", "language"))
        if not all(isinstance(value, str) for value in (uid, name, language)):
            return None
    except (KeyError, ValueError):
        return None
    return {
        "id": uid, "name": name, "language": language, "category": item.get("category"),
        "body": text, "parameters": count, "parameter_format": parameter_format, "named_variables": named_variables,
        "header": header_text, "media_header": header_media, "buttons": buttons,
        "footer": footer,
        "automation_eligible": header_media is None and not buttons,
    }


async def list_approved_templates(db, channel, *, after=None, name=None):
    config = broker_config()
    if not config or not channel or not enrolled(channel) or not active(channel):
        raise HTTPException(409, "Conecte um WhatsApp oficial para consultar seus modelos.")
    base, token = config
    payload = {"workspace_id": str(channel.workspace_id), "connection_id": str(channel.id)}
    if managed_signup(channel):
        access_token = await signup_token(db, channel)
        if not access_token:
            raise HTTPException(409, "Reconecte o WhatsApp para consultar seus modelos.")
        payload["access_token"] = access_token
    if name:
        payload["name"] = name
    if after:
        payload["after"] = after
    try:
        async with httpx.AsyncClient(timeout=14, trust_env=False, follow_redirects=False) as client:
            result = await client.post(base + "/internal/v1/templates", json=payload,
                                       headers={"Authorization": f"Bearer {token}"})
        result.raise_for_status()
        catalog = result.json()
        return {
            "items": [item for raw in catalog["items"] if (item := approved_template(raw)) is not None],
            "after": catalog.get("after"),
        }
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(502, "Não foi possível consultar os modelos na Meta.") from None


async def prepare_template(db, channel, request, *, utility_only=False, campaign=False):
    catalog = await list_approved_templates(db, channel, name=request.name)
    template = next((item for item in catalog["items"] if (
        item["id"], item["name"], item["language"],
    ) == (request.id, request.name, request.language)), None)
    if template is None or (
        utility_only and (template.get("category") != "UTILITY" or template.get("automation_eligible") is False)
    ) or (campaign and (template.get("category") != "MARKETING" or not template.get("automation_eligible"))):
        raise HTTPException(422, "Confira se o modelo ainda está aprovado e preencha todas as variáveis.")
    named = template.get("parameter_format") == "NAMED"
    variables = template.get("named_variables", [])
    values = {(entry.component, entry.name): entry.value for entry in request.named_parameters}
    if named:
        expected = {(entry["component"], entry["name"]) for entry in variables}
        if request.parameters or values.keys() != expected:
            raise HTTPException(422, "Preencha as variáveis nomeadas exatamente como aparecem no modelo aprovado.")
    elif values or len(request.parameters) != template["parameters"]:
        raise HTTPException(422, "Confira a quantidade de variáveis do modelo aprovado.")
    expected_media = template.get("media_header")
    buttons = template.get("buttons", [])
    if bool(expected_media) != bool(request.media_key) or len(request.url_suffixes) != sum(button["dynamic"] for button in buttons):
        raise HTTPException(422, "Confira o anexo do cabeçalho e os campos dos botões do modelo.")
    data = {"name": request.name, "language": {"code": request.language}}
    parts = []
    attachment = None
    if expected_media:
        from app.services.shared_whatsapp import prepare_upload

        _, media_type, media, attachment = await prepare_upload(channel.workspace_id, {"key": request.media_key}, None)
        if media_type != expected_media or (media_type == "document" and attachment["mimeType"] != "application/pdf"):
            raise HTTPException(415, "Escolha o formato de arquivo indicado no cabeçalho do modelo.")
        parts.append({"type": "header", "parameters": [{"type": media_type, media_type: media}]})
    if named:
        for component in ("header", "body"):
            parameters = [
                {"type": "text", "parameter_name": entry["name"], "text": values[(component, entry["name"])]}
                for entry in variables if entry["component"] == component
            ]
            if parameters:
                parts.append({"type": component, "parameters": parameters})
    elif request.parameters:
        parts.append({"type": "body", "parameters": [{"type": "text", "text": value} for value in request.parameters]})
    suffixes = iter(request.url_suffixes)
    for button in buttons:
        if button["dynamic"]:
            subtype, value = "url", {"type": "text", "text": next(suffixes)}
        elif button["kind"] == "QUICK_REPLY":
            subtype = "quick_reply"
            value = {"type": "payload", "payload": f"crm-template:{template['id']}:{button['index']}"}
        else:
            continue
        parts.append({"type": "button", "sub_type": subtype, "index": str(button["index"]), "parameters": [value]})
    if parts:
        data["components"] = parts
    header = template["header"]
    if named:
        header = NAMED_PLACEHOLDER.sub(lambda match: values[("header", match.group(1))], header or "")
        body = NAMED_PLACEHOLDER.sub(lambda match: values[("body", match.group(1))], template["body"])
    else:
        body = PLACEHOLDER.sub(lambda match: request.parameters[int(match.group(1)) - 1], template["body"])
    content = "\n\n".join(str(part) for part in (header, body, template["footer"]) if part)
    return {"type": "template", "template": data}, content, attachment
