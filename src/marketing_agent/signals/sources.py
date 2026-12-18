"""Built-in signal sources: CSV files, JSON over HTTP, and SQL queries against your platform's database."""

from __future__ import annotations

import csv
from collections.abc import Iterable, Iterator
from datetime import date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import create_engine, text

from marketing_agent.errors import ConfigError
from marketing_agent.http import make_client, request
from marketing_agent.models import SignalPoint
from marketing_agent.signals import SignalSource


def _parse_day(value: Any, fmt: str | None) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    raw = str(value).strip()
    if fmt:
        return datetime.strptime(raw, fmt).date()
    return date.fromisoformat(raw[:10])


def _dig(data: Any, path: str) -> Any:
    for part in [p for p in path.split(".") if p]:
        if isinstance(data, list):
            data = data[int(part)]
        elif isinstance(data, dict):
            data = data.get(part)
        else:
            return None
    return data


class _Mapping(BaseModel):
    date_field: str = "date"
    value_field: str = "value"
    metric_field: str | None = None
    metric: str | None = None
    dimension_fields: list[str] = Field(default_factory=list)
    date_format: str | None = None

    @model_validator(mode="after")
    def _metric(self) -> _Mapping:
        if not (self.metric or self.metric_field):
            raise ValueError("set metric (fixed name) or metric_field (column holding the name)")
        return self

    def to_point(self, row: dict[str, Any]) -> SignalPoint | None:
        raw_value = row.get(self.value_field)
        if raw_value in (None, ""):
            return None
        metric = str(row.get(self.metric_field)) if self.metric_field else str(self.metric)
        dims = {f: str(row.get(f)) for f in self.dimension_fields if row.get(f) not in (None, "")}
        return SignalPoint(
            metric=metric,
            day=_parse_day(row.get(self.date_field), self.date_format),
            value=float(raw_value),
            dims=dims,
        )


class CSVSettings(_Mapping):
    path: str
    delimiter: str = ","
    encoding: str = "utf-8"


class CSVSource(SignalSource):
    Settings = CSVSettings
    settings: CSVSettings

    def fetch(self, since: date) -> Iterable[SignalPoint]:
        path = self.cfg.resolve(Path(self.settings.path))
        if not path.exists():
            raise ConfigError(f"signals source {self.name}: {path} not found")
        with path.open(encoding=self.settings.encoding, newline="") as fh:
            for row in csv.DictReader(fh, delimiter=self.settings.delimiter):
                point = self.settings.to_point(row)
                if point and point.day >= since:
                    yield point


class HTTPJSONSettings(_Mapping):
    url: str
    method: str = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    params: dict[str, str] = Field(default_factory=dict)
    bearer_token: str | None = None
    items_path: str = ""
    since_param: str | None = Field(default=None, description="Query parameter that receives the start date")
    timeout_seconds: float = 30.0


class HTTPJSONSource(SignalSource):
    Settings = HTTPJSONSettings
    settings: HTTPJSONSettings

    def fetch(self, since: date) -> Iterator[SignalPoint]:
        s = self.settings
        headers = dict(s.headers)
        if s.bearer_token:
            headers["Authorization"] = f"Bearer {s.bearer_token}"
        params = dict(s.params)
        if s.since_param:
            params[s.since_param] = since.isoformat()
        with make_client(timeout=s.timeout_seconds, headers=headers) as client:
            data = request(client, s.method, s.url, params=params, service=f"signals:{self.name}").json()
        items = _dig(data, s.items_path) if s.items_path else data
        if not isinstance(items, list):
            raise ConfigError(f"signals source {self.name}: items_path did not lead to a list")
        for row in items:
            if isinstance(row, dict):
                point = s.to_point(row)
                if point and point.day >= since:
                    yield point


class SQLSettings(BaseModel):
    url: str
    query: str = Field(
        description="Must return columns day, metric, value; any other columns become dimensions"
    )
    params: dict[str, Any] = Field(default_factory=dict)


class SQLSource(SignalSource):
    """Use a read-only database user. ``:since`` in the query is bound to the start date."""

    Settings = SQLSettings
    settings: SQLSettings

    def fetch(self, since: date) -> Iterator[SignalPoint]:
        engine = create_engine(self.settings.url, future=True)
        try:
            with engine.connect() as conn:
                result = conn.execute(text(self.settings.query), {"since": since, **self.settings.params})
                for row in result.mappings():
                    record = dict(row)
                    day = _parse_day(record.pop("day"), None)
                    metric = str(record.pop("metric"))
                    value = record.pop("value")
                    if value is None or day < since:
                        continue
                    dims = {k: str(v) for k, v in record.items() if v is not None}
                    yield SignalPoint(metric=metric, day=day, value=float(value), dims=dims)
        finally:
            engine.dispose()
