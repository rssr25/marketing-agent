"""Typed configuration.

The YAML file is read, ``${ENV_VAR}`` / ``${ENV_VAR:-default}`` references are resolved, and the result is
validated with pydantic. Blocks with ``enabled: false`` are kept verbatim so that a disabled channel does not
force you to set its secrets.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import date, time
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from marketing_agent.errors import ConfigError
from marketing_agent.languages import FOOTER_KEYS, missing_words

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
AutonomyName = Literal["auto", "auto_with_veto", "one_tap", "draft_only"]
AgentRole = Literal["planner", "writer", "checker", "scout", "analyst"]

WEEKDAYS: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")
_NAME = re.compile(r"^[a-z][a-z0-9_\-]{0,63}$")
RESERVED_CHANNELS = {"outreach", "internal"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- sections


class ProjectConfig(_Strict):
    name: str
    timezone: str = "UTC"
    languages: list[str] = Field(default_factory=lambda: ["en"])
    default_language: str | None = None
    paused: bool = False
    public_base_url: str = "http://localhost:8765"
    secret_key: str = Field(min_length=16, description="Signs approval links and sessions. Keep it secret.")
    data_dir: Path = Path("./data")
    horizon_days: int = Field(default=14, ge=1, le=120)

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone {value!r}") from exc
        return value

    @field_validator("languages")
    @classmethod
    def _langs(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("at least one language is required")
        return [v.lower() for v in value]

    @field_validator("public_base_url")
    @classmethod
    def _base_url(cls, value: str) -> str:
        return value.rstrip("/")

    @model_validator(mode="after")
    def _default_lang(self) -> ProjectConfig:
        if self.default_language is None:
            self.default_language = self.languages[0]
        elif self.default_language not in self.languages:
            raise ValueError("default_language must be one of languages")
        return self


class DatabaseConfig(_Strict):
    url: str = "sqlite:///./data/marketing-agent.db"


class PathConfig(_Strict):
    path: Path


class LLMProviderConfig(_Strict):
    type: str
    model: str | None = None
    api_key: str | None = None
    base_url: str | None = None
    max_tokens: int = Field(default=4096, ge=64)
    temperature: float | None = None
    timeout_seconds: float = 120.0
    options: dict[str, Any] = Field(default_factory=dict)


class LLMConfig(_Strict):
    default: str
    providers: dict[str, LLMProviderConfig]
    roles: dict[AgentRole, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _refs(self) -> LLMConfig:
        if self.default not in self.providers:
            raise ValueError(f"llm.default {self.default!r} is not defined in llm.providers")
        for role, name in self.roles.items():
            if name not in self.providers:
                raise ValueError(f"llm.roles.{role} refers to unknown provider {name!r}")
        return self

    def provider_for(self, role: AgentRole) -> str:
        return self.roles.get(role, self.default)


class AudienceConfig(_Strict):
    list_id: str | None = None
    segment_id: str | None = None
    language: str | None = None
    description: str = ""
    basis: Literal["consent", "service"] = Field(
        default="consent",
        description="Legal basis for mailing this audience: explicit opt-in consent, or service messages "
        "about something the recipient signed up for. Recorded in the audit log.",
    )


class ChannelConfig(_Strict):
    kind: Literal["email", "social", "product"] = Field(
        description="email and social reach people; a product channel hands approved retention message "
        "templates to the product, which sends them"
    )
    type: str
    enabled: bool = True
    description: str = ""
    language: str | None = None
    settings: dict[str, Any] = Field(default_factory=dict)
    audiences: dict[str, AudienceConfig] = Field(default_factory=dict)
    test_recipients: list[str] = Field(default_factory=list)
    utm_source: str | None = None

    @model_validator(mode="after")
    def _audiences_only_for_email(self) -> ChannelConfig:
        if self.kind != "email" and self.audiences:
            raise ValueError("audiences are only valid for email channels")
        return self


class NotifierConfig(_Strict):
    type: str
    enabled: bool = True
    settings: dict[str, Any] = Field(default_factory=dict)
    events: list[str] = Field(
        default_factory=lambda: ["pending_approval", "needs_attention", "published", "failed", "report"]
    )


class UserConfig(_Strict):
    email: str
    name: str = ""
    role: Literal["admin", "approver", "viewer"] = "approver"
    password_hash: str | None = None
    slack_user_id: str | None = None

    @field_validator("email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.strip().lower()


class AuthConfig(_Strict):
    mode: Literal["password", "header", "none"] = "password"
    header_name: str = "X-Forwarded-Email"
    users: list[UserConfig] = Field(default_factory=list)
    session_hours: int = Field(default=12, ge=1, le=24 * 30)

    def user(self, email: str) -> UserConfig | None:
        email = email.strip().lower()
        return next((u for u in self.users if u.email == email), None)


class ApprovalsConfig(_Strict):
    notifiers: dict[str, NotifierConfig] = Field(default_factory=dict)
    rota: dict[Weekday, str] = Field(default_factory=dict)
    link_ttl_hours: int = Field(default=72, ge=1)


class CapRule(_Strict):
    channel: str = "*"
    kind: str | None = None
    max_items: int = Field(ge=0)
    per_days: int = Field(ge=1)


class QuietHours(_Strict):
    start: time
    end: time


def _default_autonomy() -> dict[str, AutonomyName]:
    return {
        "email_campaign": "one_tap",
        "social_post": "one_tap",
        "outreach": "draft_only",
        "report": "auto",
        "retention_message": "one_tap",
    }


class PolicyConfig(_Strict):
    autonomy: dict[str, AutonomyName] = Field(default_factory=_default_autonomy)
    channel_autonomy: dict[str, AutonomyName] = Field(default_factory=dict)
    veto_window_minutes: int = Field(default=120, ge=5)
    caps: list[CapRule] = Field(default_factory=list)
    audience_cooldown_days: int = Field(default=3, ge=0)
    quiet_hours: QuietHours | None = None
    blocked_weekdays: dict[str, list[Weekday]] = Field(default_factory=dict)
    blackout_dates: list[date] = Field(default_factory=list)
    max_new_items_per_run: int = Field(default=10, ge=0)
    max_publish_attempts: int = Field(default=3, ge=1)


class ChecksConfig(_Strict):
    allowed_link_domains: list[str] = Field(default_factory=list)
    verify_links: bool = True
    banned_phrases: list[str] = Field(default_factory=list)
    builtin_style_rules: bool = True
    banned_phrase_severity: Literal["error", "warning"] = "warning"
    llm_review: bool = True
    max_rewrites: int = Field(default=2, ge=0, le=5)
    allow_unknown_dates: bool = False
    email_subject_max: int = Field(default=90, ge=20)


class UTMConfig(_Strict):
    enabled: bool = True
    domains: list[str] = Field(default_factory=list)
    medium_email: str = "email"
    medium_social: str = "social"


class StyleConfig(_Strict):
    skills: list[Path] = Field(default_factory=list)


_HEX_COLOUR = re.compile(r"^#(?:[0-9a-fA-F]{3}){1,2}$")


class BrandConfig(_Strict):
    """How emails look. Without it they use a neutral design with the product's name at the top."""

    name: str | None = Field(default=None, description="shown at the top when there is no logo")
    logo_url: str | None = Field(default=None, description="https URL where mail clients can load the logo")
    logo_width: int = Field(default=140, ge=40, le=560, description="pixels; the height follows")
    color: str = Field(default="#1d4ed8", description="the main colour: buttons, links, accents")
    text_color: str = "#1f2937"
    background: str = Field(default="#f3f4f6", description="around the white card")
    font: str | None = Field(default=None, description="a font family; system fonts stand in for it")
    footer: dict[str, dict[str, str]] = Field(
        default_factory=dict,
        description="your own words for the foot of an email, by language; needed for a language that is "
        "not built in",
    )

    @field_validator("color", "text_color", "background")
    @classmethod
    def _colour(cls, value: str) -> str:
        if not _HEX_COLOUR.match(value.strip()):
            raise ValueError(f"{value!r} is not a colour like #1d4ed8")
        value = value.strip().lower()
        return "#" + "".join(c * 2 for c in value[1:]) if len(value) == 4 else value

    @field_validator("footer")
    @classmethod
    def _footer(cls, value: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        for language, words in value.items():
            unknown = sorted(set(words) - set(FOOTER_KEYS))
            if unknown:
                raise ValueError(f"footer.{language} has {unknown}; it can set {list(FOOTER_KEYS)}")
            missing = missing_words(language, words)
            if missing:
                raise ValueError(f"footer.{language} also needs {missing}: this language is not built in")
        return value

    @field_validator("logo_url")
    @classmethod
    def _https(cls, value: str | None) -> str | None:
        if value and not value.startswith("https://"):
            raise ValueError("logo_url must be an https URL that mail clients can load")
        return value or None

    @field_validator("font")
    @classmethod
    def _font(cls, value: str | None) -> str | None:
        if value and not re.fullmatch(r"[\w .\-]+", value):
            raise ValueError("font is one family name, such as Inter or Source Sans 3")
        return value.strip() if value else None


class SourceConfig(_Strict):
    type: str
    enabled: bool = True
    settings: dict[str, Any] = Field(default_factory=dict)


class SignalsConfig(_Strict):
    sources: dict[str, SourceConfig] = Field(default_factory=dict)
    lookback_days: int = Field(default=28, ge=1)
    conversion_metric: str = Field(
        default="registrations",
        description="The metric that counts what the marketing is for, such as signups, orders or bookings; "
        "the reports attribute it to channels and items by UTM tags",
    )
    stats_days: int = Field(
        default=30, ge=1, le=365, description="How long after sending the email statistics are refreshed"
    )


class ScoutConfig(_Strict):
    enabled: bool = False
    search: SourceConfig | None = None
    queries: list[str] = Field(default_factory=list)
    max_results_per_query: int = Field(default=8, ge=1, le=20)


class ScheduleConfig(_Strict):
    signals: str | None = "0 2 * * *"
    plan: str | None = "30 2 * * *"
    prepare: str | None = "*/15 * * * *"
    publish: str | None = "*/5 * * * *"
    analyst: str | None = "0 8 * * mon"
    scout: str | None = None


class AppConfig(_Strict):
    project: ProjectConfig
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    knowledge: PathConfig
    season: PathConfig | None = None
    retention: PathConfig | None = None
    llm: LLMConfig
    channels: dict[str, ChannelConfig] = Field(default_factory=dict)
    approvals: ApprovalsConfig = Field(default_factory=ApprovalsConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    checks: ChecksConfig = Field(default_factory=ChecksConfig)
    utm: UTMConfig = Field(default_factory=UTMConfig)
    style: StyleConfig = Field(default_factory=StyleConfig)
    brand: BrandConfig = Field(default_factory=BrandConfig)
    signals: SignalsConfig = Field(default_factory=SignalsConfig)
    scout: ScoutConfig = Field(default_factory=ScoutConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)

    base_dir: Path = Field(default=Path("."), exclude=True)

    @model_validator(mode="after")
    def _cross_checks(self) -> AppConfig:
        langs = set(self.project.languages)
        for name, channel in self.channels.items():
            if not _NAME.match(name):
                raise ValueError(f"channel name {name!r} must be lowercase letters, digits, '-' or '_'")
            if name in RESERVED_CHANNELS:
                raise ValueError(f"channel name {name!r} is reserved")
            if channel.language and channel.language not in langs:
                raise ValueError(f"channels.{name}.language must be one of project.languages")
            for aud_name, aud in channel.audiences.items():
                if aud.language and aud.language not in langs:
                    raise ValueError(
                        f"channels.{name}.audiences.{aud_name}.language is not a project language"
                    )
        for key in self.policy.channel_autonomy:
            if key not in self.channels:
                raise ValueError(f"policy.channel_autonomy refers to unknown channel {key!r}")
        user_emails = {u.email for u in self.auth.users}
        for day, email in self.approvals.rota.items():
            if self.auth.mode == "password" and email.lower() not in user_emails:
                raise ValueError(f"approvals.rota.{day} ({email}) is not listed in auth.users")
        if self.auth.mode == "password" and not self.auth.users:
            raise ValueError("auth.mode 'password' needs at least one entry in auth.users")
        return self

    # ------------------------------------------------------------------ helpers

    def resolve(self, path: Path) -> Path:
        return path if path.is_absolute() else (self.base_dir / path).resolve()

    @property
    def data_dir(self) -> Path:
        return self.resolve(self.project.data_dir)

    @property
    def knowledge_dir(self) -> Path:
        return self.resolve(self.knowledge.path)

    @property
    def season_file(self) -> Path | None:
        return self.resolve(self.season.path) if self.season else None

    @property
    def retention_file(self) -> Path | None:
        return self.resolve(self.retention.path) if self.retention else None

    def enabled_channels(self, *kinds: str) -> dict[str, ChannelConfig]:
        """Enabled channels, only those of ``kinds`` when given."""
        return {k: v for k, v in self.channels.items() if v.enabled and (not kinds or v.kind in kinds)}

    def outbound_channels(self) -> dict[str, ChannelConfig]:
        """The enabled channels that reach people directly: email and social, which the season plans for."""
        return self.enabled_channels("email", "social")

    def database_url(self) -> str:
        url = self.database.url
        prefix = "sqlite:///"
        if url.startswith(prefix) and not url.startswith(prefix + "/") and ":memory:" not in url:
            return prefix + str(self.resolve(Path(url[len(prefix) :])))
        return url

    def link_domains(self) -> list[str]:
        return [d.lower() for d in (self.utm.domains or self.checks.allowed_link_domains)]

    def imports_signals(self) -> bool:
        """Whether the signals job has anything to do: a signal source, or email channels to get statistics
        from."""
        return any(s.enabled for s in self.signals.sources.values()) or any(
            c.enabled and c.kind == "email" for c in self.channels.values()
        )


# --------------------------------------------------------------------------- loading


def load_env_file(path: Path, *, override: bool = False) -> None:
    """Minimal ``.env`` reader: KEY=VALUE lines, ``#`` comments, optional surrounding quotes."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if override or key not in os.environ:
            os.environ[key] = value


def interpolate(value: Any, env: Mapping[str, str] | None = None, path: str = "") -> Any:
    env = os.environ if env is None else env
    if isinstance(value, dict):
        if value.get("enabled") is False:
            return value
        return {k: interpolate(v, env, f"{path}.{k}" if path else str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [interpolate(v, env, f"{path}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, str):

        def _sub(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            found = env.get(name)
            if found not in (None, ""):
                return str(found)
            if default is not None:
                return default
            raise ConfigError(f"environment variable {name} is not set (used at {path or 'top level'})")

        return _ENV_REF.sub(_sub, value)
    return value


def format_validation_error(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "(root)"
        lines.append(f"  - {loc}: {err['msg']}")
    return "invalid configuration:\n" + "\n".join(lines)


def load_config(path: str | Path, env: Mapping[str, str] | None = None) -> AppConfig:
    config_path = Path(path).expanduser().resolve()
    if not config_path.exists():
        raise ConfigError(f"config file not found: {config_path}")
    if env is None:
        load_env_file(config_path.parent / ".env")
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"cannot parse {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{config_path} must contain a mapping at the top level")
    resolved = interpolate(raw, env)
    try:
        cfg = AppConfig.model_validate(resolved)
    except ValidationError as exc:
        raise ConfigError(format_validation_error(exc)) from exc
    cfg.base_dir = config_path.parent
    return cfg
