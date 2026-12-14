"""AI Company OS: trusted-host composition boundary (not a public API).

Only a trusted host process may import this package. The exports below are
the intended composition surface — Store, Workflows, the policy-enforcing
command gateway and the external-operation ledger — wired together by the
host. Nothing here authenticates network callers, serves HTTP, or accepts
identity asserted by command payloads; see docs/PROJECT_STATUS.md and
SECURITY.md for the trust model and remaining fixture limitations.
"""

from .gateway import CommandGateway, PolicyCommandGateway
from .operations import ExternalOperationManager
from .policy_store import SQLitePolicyResolver
from .store import Actor, DomainError, Store
from .webfetch import SmokeAuthorization, WebFetchConfig, WebFetchProvider
from .workflow import Workflows

__all__ = [
    "Actor",
    "CommandGateway",
    "DomainError",
    "ExternalOperationManager",
    "PolicyCommandGateway",
    "SQLitePolicyResolver",
    "SmokeAuthorization",
    "Store",
    "WebFetchConfig",
    "WebFetchProvider",
    "Workflows",
]
