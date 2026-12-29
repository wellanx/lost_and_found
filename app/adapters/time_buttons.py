"""привязываем каждую кнопку к действию, участнику и личному диалогу."""

import hmac
import json
from dataclasses import dataclass
from secrets import token_hex
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr

from app.core.settings import Settings
from app.domain.events import Event, Screen


class Context(BaseModel):
    action: str = Field(min_length=1, max_length=64)
    nonce: str = Field(pattern=r"^[a-f0-9]{32}$")
    signature: str = Field(pattern=r"^[a-f0-9]{64}$")


class Click(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    channel_id: str = Field(min_length=1, max_length=128)
    post_id: str = Field(default="", max_length=128)
    context: Context


@dataclass(frozen=True)
class Buttons:
    url: str
    secret: SecretStr

    @classmethod
    def configured(cls, settings: Settings) -> "Buttons | None":
        url = settings.time_callback_url
        secret = settings.time_callback_secret
        if not url and not secret:
            return None
        address = urlsplit(url)
        if (
            address.scheme != "https"
            or not address.hostname
            or address.username is not None
            or address.path != "/time/actions"
            or address.query
            or address.fragment
            or len(secret) < 32
        ):
            raise ValueError("проверь адрес https для /time/actions и отдельный секрет кнопок")
        return cls(url, secret)

    def signature(self, actor: str, chat: str, action: str, nonce: str) -> str:
        data = json.dumps([actor, chat, action, nonce], separators=(",", ":")).encode()
        return hmac.digest(self.secret.get_secret_value().encode(), data, "sha256").hex()

    def props(self, event: Event, screen: Screen) -> dict[str, object]:
        actions = []
        for i, button in enumerate(screen.buttons):
            nonce = token_hex(16)
            ctx = Context(
                action=button.action,
                nonce=nonce,
                signature=self.signature(event.actor, event.chat, button.action, nonce),
            )
            actions.append(
                {
                    "id": f"button{i}",
                    "name": button.caption,
                    "type": "button",
                    "integration": {"url": self.url, "context": ctx.model_dump()},
                }
            )
        return {"attachments": [{"actions": actions}]} if actions else {}

    def parse(self, click: Click) -> Event | None:
        ctx = click.context
        expected = self.signature(click.user_id, click.channel_id, ctx.action, ctx.nonce)
        if not hmac.compare_digest(expected, ctx.signature):
            return None
        return Event(
            "time",
            click.user_id,
            click.channel_id,
            "button:" + ctx.nonce,
            action=ctx.action,
            interactive=True,
            message_id=click.post_id.strip(),
        )
