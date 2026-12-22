"""Exception hierarchy. Every error raised on purpose by this package derives from MarketingAgentError."""

from __future__ import annotations


class MarketingAgentError(Exception):
    """Base class for all errors raised by marketing-agent."""


class ConfigError(MarketingAgentError):
    """The configuration, knowledge base or season plan is invalid."""


class AdapterError(MarketingAgentError):
    """A provider (email, social, LLM, ...) call failed.

    ``transient`` errors (timeouts, 429, 5xx) may be retried; permanent ones need a person.
    """

    def __init__(self, message: str, *, transient: bool = False, status: int | None = None) -> None:
        super().__init__(message)
        self.transient = transient
        self.status = status


class TransientAdapterError(AdapterError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message, transient=True, status=status)


class PermanentAdapterError(AdapterError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message, transient=False, status=status)


class LLMError(AdapterError):
    """The language model returned an error or an answer that could not be used."""


class ReplyCutOff(LLMError):
    """The reply stopped at the token limit before it was complete."""


class PolicyViolation(MarketingAgentError):
    """An action would break a hard rule (caps, quiet hours, autonomy limits, kill switch)."""


class ApprovalError(MarketingAgentError):
    """An approval, rejection or edit is not allowed in the item's current state."""


class NotFoundError(MarketingAgentError):
    """A requested item, report or record does not exist."""


class OnboardingError(MarketingAgentError):
    """A source could not be read during onboarding, or the drafted project is not usable."""
