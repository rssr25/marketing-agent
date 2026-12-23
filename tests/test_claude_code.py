"""Claude Code as the language model. A stand-in plays the program: it notes how it was started, and says
its lines."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from marketing_agent.config import LLMProviderConfig
from marketing_agent.errors import LLMError
from marketing_agent.llm import LLMMessage, build_provider, claude_code, plain_error
from marketing_agent.llm.claude_code import Account, account

STAND_IN = """#!{python}
import json, os, sys, time
from pathlib import Path

here = Path({here!r})
if sys.argv[1:] == ["auth", "status"]:
    print((here / "account").read_text())
    sys.exit()
done = here / "calls"
number = len(done.read_text().splitlines()) if done.exists() else 0
system = Path(sys.argv[sys.argv.index("--system-prompt-file") + 1]).read_text(encoding="utf-8")
call = {{"args": sys.argv[1:], "system": system, "prompt": sys.stdin.read(), "folder": os.listdir(),
        "environment": dict(os.environ)}}
with done.open("a") as calls:
    calls.write(json.dumps(call) + "\\n")
line = json.loads((here / "lines").read_text())[number]
time.sleep(line.get("wait", 0))
sys.stdout.write(line.get("out", ""))
sys.stderr.write(line.get("err", ""))
sys.exit(line.get("code", 0))
"""
START = {"type": "system", "subtype": "init", "tools": [], "mcp_servers": [], "model": "claude-opus-5-6"}
READ = {"input_tokens": 2, "cache_creation_input_tokens": 600, "cache_read_input_tokens": 30}


def said(text: str, start: dict[str, Any] | None = None, **end: Any) -> dict[str, Any]:
    """What the program prints: one JSON object a line, the result last."""
    usage = READ | {"output_tokens": 9}
    result = {"type": "result", "subtype": "success", "is_error": False, "result": text, "usage": usage} | end
    events = [START | (start or {}), {"type": "assistant"}, result]
    out = "\n".join(json.dumps(e, ensure_ascii=False) for e in events)
    return {"out": out, "code": int(result["is_error"])}


class Program:
    def __init__(self, home: Path) -> None:
        self.here = home
        self.path = home / ".local" / "bin" / "claude"
        self.path.parent.mkdir(parents=True)
        self.path.write_text(STAND_IN.format(python=sys.executable, here=str(home)))
        self.path.chmod(0o755)
        self.signed_in(email="me@example.org", subscriptionType="team")

    def signed_in(self, **fields: Any) -> None:
        (self.here / "account").write_text(json.dumps({"loggedIn": True, **fields}))

    def says(self, *lines: dict[str, Any]) -> None:
        (self.here / "lines").write_text(json.dumps(lines))

    @property
    def calls(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in (self.here / "calls").read_text().splitlines()]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A computer without Claude Code."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(claude_code, "_USUAL_PLACES", ("~/.local/bin",))
    return tmp_path


@pytest.fixture
def program(home: Path) -> Program:
    """It is where its installer puts it, and not on the PATH, as for a service."""
    return Program(home)


def ask(*messages: LLMMessage, system: str = "You write.", **settings: Any):
    provider = build_provider("main", LLMProviderConfig(type="claude_code", **settings))
    return provider.complete(system=system, messages=list(messages) or [LLMMessage("user", "Hello")])


def after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def test_it_only_writes_and_sees_none_of_our_keys(program: Program, monkeypatch: pytest.MonkeyPatch):
    for name in ("ANTHROPIC_API_KEY", "MAILJET_API_SECRET", "CLAUDECODE"):
        monkeypatch.setenv(name, "not for you")
    monkeypatch.setenv("https_proxy", "http://proxy.example")
    program.says(said("Line one\u2028line two"))
    reply = ask(LLMMessage("user", "Über uns"))
    assert (reply.text, reply.model) == ("Line one\u2028line two", "claude-opus-5-6")
    assert (reply.input_tokens, reply.output_tokens) == (632, 9)

    (call,) = program.calls
    args = call["args"]
    assert [after(args, flag) for flag in ("--tools", "--setting-sources", "--model")] == ["", "", "opus"]
    assert {"--print", "--strict-mcp-config", "--disable-slash-commands"} <= set(args)
    assert "--no-session-persistence" in args and call["folder"] == []
    assert call["prompt"] == "Über uns" and call["system"].startswith("You write.\n\n")
    assert "not for you" not in call["environment"].values()
    assert call["environment"]["https_proxy"] == "http://proxy.example"
    assert call["environment"]["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"
    assert not any("Über uns" in arg or "You write." in arg for arg in args)  # others can read a command line


def test_options_for_how_long_it_thinks_and_what_it_sees(program: Program, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AWS_PROFILE", "marketing")
    program.says(said("Hi"))
    ask(model="sonnet", options={"effort": "high", "env": ["AWS_PROFILE"]})
    (call,) = program.calls
    assert (after(call["args"], "--effort"), after(call["args"], "--model")) == ("high", "sonnet")
    assert call["environment"]["AWS_PROFILE"] == "marketing"


@pytest.mark.parametrize("setting", [{"api_key": "k"}, {"base_url": "https://x.org"}, {"temperature": 0.5}])
def test_settings_without_a_counterpart_are_refused(setting: dict[str, Any]):
    with pytest.raises(LLMError, match=f"takes no {next(iter(setting))}"):
        ask(**setting)


def test_what_was_said_before_goes_along(program: Program):
    program.says(said("{}"))
    ask(LLMMessage("user", "First"), LLMMessage("assistant", "Second"), LLMMessage("user", "Third"))
    prompt = program.calls[0]["prompt"]
    assert prompt.index("First") < prompt.index("Second") < prompt.index("Third") and prompt.endswith("Third")


def test_the_address_of_the_account_stays_out_of_the_texts(program: Program):
    program.says(said("Write to Me@example.org"), said("Write to us"))
    assert ask().text == "Write to us"
    assert "email address of the account" in program.calls[1]["prompt"]

    (program.here / "calls").unlink()
    program.says(said("Write to me@example.org"), said("Write to me@example.org"))
    assert "me@example.org" in ask(system="Our contact is me@example.org.").text  # the team gave it itself
    (program.here / "calls").unlink()
    with pytest.raises(LLMError, match="email address of its account"):
        ask()


@pytest.mark.parametrize(
    ("line", "words"),
    [
        (said("Not logged in · Please run /login", is_error=True), "is not signed in. Type claude in"),
        (said("Token revoked", is_error=True, api_error_status=401), "is not signed in"),
        (said("You've hit your weekly limit · resets Dec 25", is_error=True), "asks for a pause"),
        (said("Overloaded", is_error=True, api_error_status=529), "try again in a few minutes"),
        (said("Not for your team", is_error=True, api_error_status=403), "Claude Code: Not for your team"),
        (said("Hi", {"tools": ["Bash"]}), "had tools at hand"),
        (said("Hi", {"mcp_servers": [{"name": "mail"}]}), "had tools at hand"),
        (said(" "), "returned no text"),
        ({"err": "error: unknown option '--tools'\n", "code": 1}, "is too old. Type claude update"),
        ({"err": "Killed\n", "code": 137}, "stopped before it answered (Killed)"),
        ({"code": 3}, "it ended with code 3"),
    ],
)
def test_what_goes_wrong_is_said_in_plain_words(program: Program, line: dict[str, Any], words: str):
    program.says(line)
    with pytest.raises(LLMError) as caught:
        ask()
    assert words in plain_error(caught.value)


def test_an_answer_that_takes_too_long_is_given_up(program: Program):
    program.says({"wait": 30})
    with pytest.raises(LLMError, match="no answer within 1 seconds"):
        ask(timeout_seconds=1)


def test_a_computer_without_it(home: Path):
    assert account() == Account()
    with pytest.raises(LLMError, match=r"not on this computer\. Install it"):
        ask()


def test_who_is_signed_in(program: Program):
    assert account() == Account(True, True, "team", "me@example.org")
    program.signed_in(loggedIn=False)
    assert account() == Account(installed=True)
    (program.here / "account").write_text("error: unknown command")  # an old version
    assert account() == Account(installed=True)
