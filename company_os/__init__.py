"""AI Company OS contract-first persistence foundation (not an LLM runtime)."""

from .store import Actor, DomainError, Store

__all__ = ["Actor", "DomainError", "Store"]
