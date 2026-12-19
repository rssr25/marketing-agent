"""Where onboarding keeps its state between steps: ``<project>/.onboarding/``.

It holds the interview state, the text read from the sources, uploaded documents and the brand kit until the
project is created. API keys never go there: they go to the project's ``.env``, readable only by its owner.
The folder carries its own ``.gitignore`` so that a project kept in git does not pick it up.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict
from pathlib import Path, PurePosixPath

from marketing_agent.errors import OnboardingError
from marketing_agent.onboarding.models import OnboardingState
from marketing_agent.onboarding.sources import SourceText

_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_SAFE_FILE = re.compile(r"[^A-Za-z0-9._-]+")


def _atomic_write(path: Path, data: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def safe_filename(name: str) -> str:
    """A plain file name for an upload: no folders or leading dots; letters, digits, '.', '_' and '-'."""
    base = PurePosixPath(name.replace("\\", "/")).name
    cleaned = _SAFE_FILE.sub("-", base).strip(".-") or "upload"
    return cleaned[:120]


def set_env_values(path: Path, values: dict[str, str]) -> None:
    """Set KEY=VALUE lines in a .env file, keeping its other lines; the file is readable by its owner only."""
    for key, value in values.items():
        if not _ENV_NAME.match(key):
            raise OnboardingError(f"{key!r} is not a valid environment variable name")
        if "\n" in value or "\r" in value:
            raise OnboardingError(f"the value for {key} must be a single line")
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    remaining = dict(values)
    out = []
    for line in lines:
        key = line.split("=", 1)[0].strip().removeprefix("export ").strip()
        if "=" in line and key in remaining:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(line)
    out.extend(f"{key}={value}" for key, value in remaining.items())
    _atomic_write(path, "\n".join(out) + "\n", mode=0o600)


def env_values(path: Path) -> dict[str, str]:
    """The KEY=VALUE pairs of a .env file, read like ``load_env_file`` does, without touching os.environ."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip().removeprefix("export ").strip()] = value
    return values


class OnboardingStore:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.dir = self.root / ".onboarding"

    @property
    def env_file(self) -> Path:
        return self.root / ".env"

    @property
    def uploads(self) -> Path:
        return self.dir / "uploads"

    @property
    def brand(self) -> Path:
        return self.dir / "brand"

    @property
    def workdir(self) -> Path:
        return self.dir / "work"

    def _prepare(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        ignore = self.dir / ".gitignore"
        if not ignore.exists():
            ignore.write_text("# Onboarding state: source texts, uploads and drafts. Not for git.\n*\n")

    def load(self) -> OnboardingState:
        path = self.dir / "state.json"
        if not path.exists():
            return OnboardingState()
        try:
            return OnboardingState.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise OnboardingError(f"cannot read {path}: {exc}") from exc

    def save(self, state: OnboardingState) -> None:
        self._prepare()
        _atomic_write(self.dir / "state.json", state.model_dump_json(indent=2))

    def save_sources(self, texts: list[SourceText]) -> None:
        self._prepare()
        payload = json.dumps([asdict(t) for t in texts], ensure_ascii=False, indent=1)
        _atomic_write(self.dir / "sources.json", payload)

    def load_sources(self) -> list[SourceText]:
        path = self.dir / "sources.json"
        if not path.exists():
            return []
        return [SourceText(**entry) for entry in json.loads(path.read_text(encoding="utf-8"))]

    def save_upload(self, folder: Path, name: str, data: bytes) -> str:
        self._prepare()
        folder.mkdir(parents=True, exist_ok=True)
        filename = safe_filename(name)
        (folder / filename).write_bytes(data)
        return filename
