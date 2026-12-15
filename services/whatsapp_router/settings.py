"""Server-side routing configuration. Values are provisioned by the operator."""

import hmac
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, SecretStr, StringConstraints, field_validator, model_validator
from typing_extensions import Annotated


ProductName = Literal["guto", "crm", "agencia"]
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_.:-]{1,128}$")]
MetaId = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,32}$")]


def matches(provided: str, expected: SecretStr) -> bool:
    return hmac.compare_digest(provided.encode(), expected.get_secret_value().encode())


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("*")
    @classmethod
    def require_secret(cls, value):
        if isinstance(value, SecretStr) and not value.get_secret_value().strip():
            raise ValueError("Empty secret")
        return value


class MetaApp(Config):
    id: MetaId
    secret: SecretStr
    verify_token: SecretStr


class Product(Config):
    token: SecretStr
    delivery_url: str
    delivery_token: SecretStr

    @field_validator("delivery_url")
    @classmethod
    def trusted_url(cls, value):
        url = urlsplit(value)
        if (
            not url.hostname or url.username or url.password or url.query or url.fragment
            or (url.scheme != "https" and not (
                url.scheme == "http" and url.hostname in {"app", "guto", "crm", "agenciador", "localhost", "127.0.0.1"}
            ))
        ):
            raise ValueError("Expected HTTPS or an explicit Docker service URL")
        return value


class Binding(Config):
    product: ProductName
    workspace_id: Identifier
    connection_id: Identifier
    can_send: bool = False


class Route(Config):
    app: Identifier
    waba_id: MetaId
    phone_number_id: MetaId
    automation_product: ProductName | None = None
    bindings: tuple[Binding, ...]


class Number(Route):
    access_token: SecretStr


class Settings(Config):
    apps: dict[Identifier, MetaApp]
    products: dict[ProductName, Product]
    numbers: tuple[Number, ...]
    graph_version: str = "v26.0"
    public_base_url: str | None = None

    @model_validator(mode="after")
    def check_bindings(self):
        if not re.fullmatch(r"v[0-9]+\.[0-9]+", self.graph_version):
            raise ValueError("Invalid Graph API version")
        if len({app.id for app in self.apps.values()}) != len(self.apps):
            raise ValueError("Repeated Meta app ID")
        if self.public_base_url:
            url = urlsplit(self.public_base_url)
            if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError("Expected a public HTTPS base URL")
        credentials = [value.get_secret_value() for item in self.products.values() for value in (item.token, item.delivery_token)]
        if len(set(credentials)) != len(credentials):
            raise ValueError("Each product and direction needs its own credential")
        channels = set()
        connection_keys = set()
        for number in self.numbers:
            channel = (number.app, number.waba_id, number.phone_number_id)
            if number.app not in self.apps or channel in channels or not number.bindings:
                raise ValueError("Missing or duplicated number configuration")
            channels.add(channel)
            target_products = set()
            for binding in number.bindings:
                key = (binding.product, binding.connection_id)
                if binding.product not in self.products or key in connection_keys or binding.product in target_products:
                    raise ValueError("Unknown or duplicated product binding")
                target_products.add(binding.product)
                connection_keys.add(key)
            if number.automation_product and not any(
                binding.product == number.automation_product and binding.can_send for binding in number.bindings
            ):
                raise ValueError("The automation owner needs send permission")
        return self

    def by_channel(self, app, waba, phone):
        return next((n for n in self.numbers if (n.app, n.waba_id, n.phone_number_id) == (app, waba, phone)), None)

    def by_binding(self, product, workspace, connection):
        for number in self.numbers:
            for binding in number.bindings:
                if (binding.product, binding.workspace_id, binding.connection_id) == (product, workspace, connection):
                    return number, binding
        return None
