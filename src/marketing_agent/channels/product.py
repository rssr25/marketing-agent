"""Product channels: how approved retention message templates reach the product.

* ``webhook`` POSTs each template as JSON to an address of the product, signed with HMAC-SHA256 in
  ``X-Marketing-Agent-Signature`` when a secret is set; the product stores it and sends it from then on.
* ``file`` writes each template to ``<path>/<program>/<message>.<language>.json``, replacing the previous
  version, for products that read their messages from a folder or a repository.
* ``console`` writes each template to ``<data_dir>/outbox`` and reaches nothing: the dry run every new
  project starts with.

docs/retention.md describes the payload and what the product does with it.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from marketing_agent.channels.base import ProductChannel
from marketing_agent.channels.social.webhook import sign
from marketing_agent.errors import ConfigError
from marketing_agent.http import json_or_empty, make_client, request
from marketing_agent.models import PublishResult


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _parts(payload: dict[str, Any]) -> list[str]:
    """``program/message/language`` as path parts, refusing anything that could leave the folder."""
    parts = str(payload["template"]).split("/")
    if len(parts) != 3 or any(not p or p in (".", "..") or "\\" in p for p in parts):
        raise ConfigError(f"unexpected template key {payload['template']!r}")
    return parts


class WebhookProductSettings(BaseModel):
    url: str = Field(description="the product's address that receives approved templates")
    secret: str | None = Field(default=None, description="signs each body; the product checks the signature")
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = 30.0


class WebhookProductChannel(ProductChannel):
    Settings = WebhookProductSettings
    settings: WebhookProductSettings

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._client = make_client(timeout=self.settings.timeout_seconds, headers=self.settings.headers)

    def hand_off(self, payload: dict[str, Any], *, item_id: str) -> PublishResult:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Idempotency-Key": f"{item_id}:{payload['version']}"}
        if self.settings.secret:
            headers["X-Marketing-Agent-Signature"] = sign(self.settings.secret, body)
        response = request(
            self._client, "POST", self.settings.url, content=body, headers=headers, service="product webhook"
        )
        data = json_or_empty(response)
        ext = data.get("id") if isinstance(data, dict) else None
        return PublishResult(external_id=str(ext) if ext else str(payload["template"]))

    def close(self) -> None:
        self._client.close()


class FileProductSettings(BaseModel):
    path: str = Field(description="the folder the product reads its templates from")


class FileProductChannel(ProductChannel):
    Settings = FileProductSettings
    settings: FileProductSettings

    def hand_off(self, payload: dict[str, Any], *, item_id: str) -> PublishResult:
        program, message, language = _parts(payload)
        folder = self.ctx.cfg.resolve(Path(self.settings.path)) / program
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{message}.{language}.json"
        # Write beside the target and rename, so the product never reads half a file.
        handle, temporary = tempfile.mkstemp(dir=folder, prefix=".", suffix=".json")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                out.write(_dump(payload))
            os.replace(temporary, target)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        return PublishResult(external_id=str(payload["template"]), url=f"file://{target}")


class ConsoleProductSettings(BaseModel):
    pass


class ConsoleProductChannel(ProductChannel):
    Settings = ConsoleProductSettings
    settings: ConsoleProductSettings

    def hand_off(self, payload: dict[str, Any], *, item_id: str) -> PublishResult:
        outbox = self.ctx.data_dir / "outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"{self.name}-{item_id}.json"
        path.write_text(_dump(payload), encoding="utf-8")
        return PublishResult(
            external_id=str(payload["template"]), url=f"file://{path}", details={"path": str(path)}
        )
