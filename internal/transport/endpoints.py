"""Bounded LAN endpoint candidates shared by discovery, config and transport."""

import ipaddress
import socket
from dataclasses import dataclass, replace

MAX_PEER_ENDPOINTS = 10


@dataclass(frozen=True, slots=True)
class PeerEndpoint:
    address: str
    port: int = 0
    scope_id: int | None = None
    source: str = ""
    last_seen: float = 0.0

    def __post_init__(self):
        address, scope_id = _split_scope(self.address)
        parsed = ipaddress.ip_address(address)
        object.__setattr__(self, "address", str(parsed))
        if (
            not isinstance(self.port, int)
            or isinstance(self.port, bool)
            or not 0 <= self.port <= 65535
        ):
            raise ValueError("invalid endpoint port")
        if parsed.version == 6:
            if scope_id is None:
                scope_id = self.scope_id
            if scope_id is not None and (
                not isinstance(scope_id, int) or isinstance(scope_id, bool) or scope_id < 0
            ):
                raise ValueError("invalid IPv6 scope id")
            object.__setattr__(self, "scope_id", scope_id or None)
        else:
            if scope_id is not None or self.scope_id is not None:
                raise ValueError("IPv4 endpoints cannot have a scope id")
            object.__setattr__(self, "scope_id", None)

    @property
    def family(self) -> int:
        return socket.AF_INET6 if ":" in self.address else socket.AF_INET

    @property
    def host(self) -> str:
        if self.family == socket.AF_INET6 and self.scope_id is not None:
            return f"{self.address}%{self.scope_id}"
        return self.address

    @property
    def sockaddr(self) -> tuple:
        return (self.host, self.port)

    @property
    def label(self) -> str:
        if self.family == socket.AF_INET6:
            return f"[{self.host}]:{self.port}"
        return f"{self.address}:{self.port}"

    @property
    def identity(self) -> tuple[str, int, int | None]:
        return self.address, self.port, self.scope_id

    def to_dict(self) -> dict:
        return {
            "address": self.address,
            "port": self.port,
            "scope_id": self.scope_id,
        }

    @classmethod
    def from_dict(cls, value, *, port: int = 0, source: str = "", last_seen: float = 0.0):
        if isinstance(value, cls):
            return replace(
                value,
                source=source or value.source,
                last_seen=last_seen or value.last_seen,
            )
        if not isinstance(value, dict):
            return None
        address = value.get("address")
        endpoint_port = value.get("port", port)
        if (
            not isinstance(address, str)
            or not isinstance(endpoint_port, int)
            or isinstance(endpoint_port, bool)
        ):
            return None
        try:
            return cls(
                address,
                endpoint_port,
                value.get("scope_id"),
                source=str(value.get("source") or source),
                last_seen=float(value.get("last_seen") or last_seen),
            )
        except (TypeError, ValueError, OverflowError):
            return None


def _split_scope(value: str) -> tuple[str, int | None]:
    text = str(value or "").strip()
    if text.startswith("["):
        closing = text.find("]")
        if closing < 0:
            raise ValueError("unterminated IPv6 address")
        suffix = text[closing + 1 :]
        if suffix and not suffix.startswith("%"):
            raise ValueError("unexpected text after IPv6 address")
        text = text[1:closing] + suffix
    scope_id = None
    if "%" in text:
        text, raw_scope = text.rsplit("%", 1)
        if not raw_scope.isdigit():
            raise ValueError("IPv6 scope must be an interface index")
        scope_id = int(raw_scope)
    return text, scope_id


def parse_endpoint(value, port: int = 0, *, source: str = "", last_seen: float = 0.0):
    if isinstance(value, PeerEndpoint):
        return replace(
            value,
            source=source or value.source,
            last_seen=last_seen or value.last_seen,
        )
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    endpoint_port = port
    if text.startswith("["):
        closing = text.find("]")
        if closing < 0:
            return None
        suffix = text[closing + 1 :]
        if suffix.startswith(":") and suffix[1:].isdigit():
            endpoint_port = int(suffix[1:])
        elif suffix:
            return None
        text = text[1:closing]
    elif text.count(":") == 1:
        host, raw_port = text.rsplit(":", 1)
        if raw_port.isdigit():
            text, endpoint_port = host, int(raw_port)
    try:
        return PeerEndpoint(text, endpoint_port, source=source, last_seen=last_seen)
    except (TypeError, ValueError, OverflowError):
        return None


def normalize_endpoints(values, *, port: int = 0, source: str = "") -> list[PeerEndpoint]:
    if not isinstance(values, (list, tuple)):
        return []
    result: list[PeerEndpoint] = []
    seen: set[tuple[str, int, int | None]] = set()
    for value in values:
        endpoint = (
            PeerEndpoint.from_dict(value, port=port, source=source)
            if isinstance(value, dict)
            else parse_endpoint(value, port, source=source)
        )
        if endpoint is None or endpoint.identity in seen:
            continue
        seen.add(endpoint.identity)
        result.append(endpoint)
        if len(result) >= MAX_PEER_ENDPOINTS:
            break
    return result


def merge_endpoints(
    existing: list[PeerEndpoint], incoming: list[PeerEndpoint]
) -> list[PeerEndpoint]:
    result: list[PeerEndpoint] = []
    seen: set[tuple[str, int, int | None]] = set()
    for endpoint in [*incoming, *existing]:
        if endpoint.identity in seen:
            continue
        seen.add(endpoint.identity)
        result.append(endpoint)
        if len(result) >= MAX_PEER_ENDPOINTS:
            break
    return result
