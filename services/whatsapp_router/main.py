"""Uvicorn application factory for a secret mounted as a read-only file."""

import os
from pathlib import Path

from .service import create_app
from .settings import Settings
from .store import Store


def app_factory():
    config_path = Path(os.environ["WHATSAPP_ROUTER_SETTINGS_FILE"])
    try:
        settings = Settings.model_validate_json(config_path.read_bytes())
    except ValueError:
        raise RuntimeError("Invalid WhatsApp router configuration") from None
    return create_app(settings, Store(os.environ["WHATSAPP_ROUTER_DATABASE_URL"]))
