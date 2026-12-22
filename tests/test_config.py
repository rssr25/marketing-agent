from __future__ import annotations

import pytest

from marketing_agent.config import interpolate, load_config
from marketing_agent.errors import ConfigError


def test_quickstart_loads(make_project):
    cfg = load_config(make_project())
    assert cfg.project.name == "Example Science Outreach"
    assert cfg.project.default_language == "en"
    assert set(cfg.enabled_channels()) == {"newsletter", "linkedin", "bluesky", "product"}
    assert set(cfg.outbound_channels()) == {"newsletter", "linkedin", "bluesky"}
    assert cfg.database_url().startswith("sqlite:////")


def test_interpolation_defaults_and_errors():
    env = {"A": "1"}
    assert interpolate({"x": "${A}", "y": "${B:-two}"}, env) == {"x": "1", "y": "two"}
    with pytest.raises(ConfigError, match="B is not set"):
        interpolate({"x": "${B}"}, env)


def test_disabled_blocks_are_not_interpolated():
    raw = {"channels": {"mj": {"enabled": False, "settings": {"api_key": "${MISSING}"}}}}
    assert interpolate(raw, {}) == raw


def test_missing_env_var_is_reported(make_project, monkeypatch):
    monkeypatch.delenv("MA_SECRET_KEY")
    with pytest.raises(ConfigError, match="MA_SECRET_KEY"):
        load_config(make_project())


def test_rota_must_reference_users_in_password_mode(make_project):
    path = make_project(
        {
            "auth": {"mode": "password", "users": [{"email": "a@x.org", "password_hash": "h"}]},
            "approvals": {"rota": {"mon": "b@x.org"}},
        }
    )
    with pytest.raises(ConfigError, match=r"rota\.mon"):
        load_config(path)


def test_audiences_only_on_email(make_project):
    path = make_project({"channels": {"linkedin": {"audiences": {"x": {"list_id": "1"}}}}})
    with pytest.raises(ConfigError, match="audiences are only valid"):
        load_config(path)


def test_bad_timezone(make_project):
    with pytest.raises(ConfigError, match="unknown timezone"):
        load_config(make_project({"project": {"timezone": "Mars/Base"}}))


def test_reserved_channel_name(make_project):
    with pytest.raises(ConfigError, match="reserved"):
        load_config(make_project({"channels": {"outreach": {"kind": "social", "type": "console"}}}))
