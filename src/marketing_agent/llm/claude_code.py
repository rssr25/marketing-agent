"""Claude Code as the language model: the program on this computer, signed in by the person it belongs to.

For someone who has a Claude plan. It needs no key: every request starts the installed program once, in its
non-interactive mode, and counts towards the limits of that plan. The sign-in happens in Claude Code, never
here. It is for that person's own use; a team or a server takes an API key (type ``anthropic``).

Claude Code can read files and run commands, and our prompts hold text from websites and documents. So here it
only writes: no tools, no MCP servers, nothing from the person's own settings, an empty folder to work in, and
none of this project's keys in its environment.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from marketing_agent.config import LLMProviderConfig
from marketing_agent.errors import LLMError
from marketing_agent.http import duration
from marketing_agent.llm import LLMMessage, LLMProvider, LLMResponse

# Each stands for the newest model of its kind. Fable is not among them: some plans bill it on top, and the
# non-interactive mode does not ask first.
MODELS = ("opus", "sonnet", "haiku")
_USUAL_PLACES = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")
_ONLY_WRITES = (
    "--print", "--output-format", "stream-json", "--verbose",
    "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands",
    "--no-session-persistence",
)  # fmt: skip
# What it may see of our environment. The project's keys from .env are in there too, so the rest stays out.
_MAY_SEE = {
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "TMPDIR", "TEMP", "TMP",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "COMSPEC", "PATHEXT",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
}  # fmt: skip
_SWITCHES = {
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
}
# The program tells the model whose account it runs under.
_NOT_THE_TASK = (
    "The program that passes these messages on may add notes of its own: an email address, the computer it "
    "runs on, the date. They are not part of the task. Never mention them, and never use that address."
)
_LEAVE_IT_OUT = (
    "Your reply holds the email address of the account you run under. It has nothing to do with the task. "
    "Give the same reply again without it."
)


def find_program() -> str | None:
    """Where Claude Code is. A service often lacks the folder of its installer, ~/.local/bin, on its PATH."""
    places = os.pathsep.join(str(Path(place).expanduser()) for place in _USUAL_PLACES)
    return shutil.which("claude") or shutil.which("claude", path=places)


def _environment(more: Iterable[str] = ()) -> dict[str, str]:
    names = {*_MAY_SEE, *more}
    return {name: value for name, value in os.environ.items() if name.upper() in names} | _SWITCHES


@dataclass(frozen=True)
class Account:
    """The Claude Code on this computer, and who is signed in there."""

    installed: bool = False
    signed_in: bool = False
    plan: str = ""  # such as "team"; empty when it is not a plan that pays
    address: str = ""


def account(more: Iterable[str] = ()) -> Account:
    """Ask the program itself. This needs no model and costs nothing."""
    program = find_program()
    if program is None:
        return Account()
    try:
        done = subprocess.run(  # noqa: S603 - a fixed command, no shell
            [program, "auth", "status"],
            capture_output=True,
            encoding="utf-8",
            timeout=20,
            env=_environment(more),
        )
        said = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return Account(installed=True)
    plan, address = (str(said.get(field) or "") for field in ("subscriptionType", "email"))
    return Account(True, said.get("loggedIn") is True, plan, address)


class ClaudeCodeProvider(LLMProvider):
    """Options (under ``options:``):

    * ``effort``: how long the model thinks (``low``, ``medium``, ``high``, ``xhigh``, ``max``)
    * ``env``: names of more environment variables the program may see, for a Claude Code that is signed in
      through them (``[CLAUDE_CODE_USE_BEDROCK, AWS_PROFILE]``)
    """

    def __init__(self, name: str, config: LLMProviderConfig) -> None:
        super().__init__(name, config)
        for field in ("api_key", "base_url", "temperature"):
            if getattr(config, field) is not None:
                raise LLMError(f"llm provider {name!r} (claude_code) takes no {field}")
        self.model = config.model or MODELS[0]
        self._more: list[str] = list(config.options.get("env", []))

    @cached_property
    def _address(self) -> str:
        return account(self._more).address.lower()

    def complete(
        self,
        *,
        system: str,
        messages: list[LLMMessage],
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LLMResponse:
        """``max_tokens`` and ``temperature`` have no counterpart: the program settles both itself."""
        given = "\n".join([system, *(m.content for m in messages)]).lower()
        for _ in range(2):
            reply = self._ask(f"{system}\n\n{_NOT_THE_TASK}", _as_one(messages))
            if not self._address or self._address in given or self._address not in reply.text.lower():
                return reply
            messages = [*messages, LLMMessage("assistant", reply.text), LLMMessage("user", _LEAVE_IT_OUT)]
        raise LLMError("Claude Code keeps putting the email address of its account into the text; try again")

    def models(self) -> list[str]:
        return list(MODELS)

    def _ask(self, system: str, prompt: str) -> LLMResponse:
        program = find_program()
        if program is None:
            raise LLMError(
                "Claude Code is not on this computer. Install it (https://code.claude.com/docs/en/quickstart),"
                " type claude in a terminal to sign in, and try again"
            )
        with tempfile.TemporaryDirectory(prefix="marketing-agent-") as folder:
            instructions, nothing = Path(folder, "instructions.txt"), Path(folder, "nothing")
            instructions.write_text(system, encoding="utf-8")
            nothing.mkdir()
            command = [
                program, *_ONLY_WRITES, "--model", self.model, "--system-prompt-file", str(instructions),
            ]  # fmt: skip
            if effort := self.config.options.get("effort"):
                command += ["--effort", str(effort)]
            try:
                done = subprocess.run(  # noqa: S603 - a fixed command, no shell; the prompt goes in as input
                    command,
                    input=prompt,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=nothing,
                    env=_environment(self._more),
                    timeout=self.config.timeout_seconds,
                )
            except subprocess.TimeoutExpired:
                patience = duration(self.config.timeout_seconds)
                raise LLMError(f"Claude Code gave no answer within {patience}") from None
            except OSError as exc:
                raise LLMError(f"Claude Code does not start ({exc})") from exc
        return self._reply(done)

    def _reply(self, done: subprocess.CompletedProcess[str]) -> LLMResponse:
        events = _events(done.stdout)
        end = next((e for e in reversed(events) if e.get("type") == "result"), None)
        if end is None:
            raise _silent(done)
        if end.get("is_error"):
            raise _refused(end)
        start = next((e for e in events if e.get("subtype") == "init"), {})
        if start.get("tools") != [] or start.get("mcp_servers"):
            raise LLMError(
                "Claude Code had tools at hand, and here it must only write, so its reply is not used. Type "
                "claude update in a terminal and try again"
            )
        text = str(end.get("result") or "")
        if not text.strip():
            raise LLMError(f"Claude Code returned no text (stop_reason={end.get('stop_reason')})")
        usage = end.get("usage") or {}
        kinds = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        return LLMResponse(
            text=text,
            model=str(start.get("model") or self.model),
            input_tokens=sum(int(usage.get(kind) or 0) for kind in kinds),
            output_tokens=usage.get("output_tokens"),
        )


def _as_one(messages: list[LLMMessage]) -> str:
    """The program takes one message, so what was said before stands in front of the last one."""
    *before, last = messages
    if not before:
        return last.content
    said = "\n\n".join(f"<{m.role}>\n{m.content}\n</{m.role}>" for m in before)
    return f"What was said so far:\n\n{said}\n\nAnswer this now:\n\n{last.content}"


def _events(output: str) -> list[dict[str, Any]]:
    events = []
    for line in output.split("\n"):  # not splitlines(): a text may hold other line separators
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _silent(done: subprocess.CompletedProcess[str]) -> LLMError:
    """It ended without a result: it did not even start to work."""
    last = (done.stderr.strip().splitlines() or [f"it ended with code {done.returncode}"])[-1]
    if "unknown option" in last:
        return LLMError(f"Claude Code is too old. Type claude update in a terminal and try again ({last})")
    return LLMError(f"Claude Code stopped before it answered ({last})")


def _refused(end: dict[str, Any]) -> LLMError:
    said = str(end.get("result") or end.get("subtype") or "it gave no reason").strip()
    status = end.get("api_error_status")
    if status == 401 or re.search(r"/login|logged in|sign in", said, re.IGNORECASE):
        return LLMError(
            f"Claude Code is not signed in. Type claude in a terminal, sign in there and try again ({said})"
        )
    if status is None and re.search(r"\blimit\b", said, re.IGNORECASE):
        status = 429  # "You've hit your session limit · resets 6pm"
    # The words for 403 are about a key, and here there is none.
    return LLMError(f"Claude Code: {said}", status=None if status == 403 else status)
