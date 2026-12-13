"""Relay configuration from its own root-owned file, never from anything an agent writes."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal
from urllib.parse import urlsplit

import yaml

from zof_neutral.model_relay.core import CoreConfig
from zof_neutral.model_relay.limits import RelayLimits

UpstreamAuth = Literal["bearer", "api-key"]

_TOP_KEYS: Final = frozenset({"upstream", "credential", "models", "limits", "sockets", "token"})
_TOKEN_LIMIT_FIELDS: Final = frozenset({"token_idle_s", "token_hard_max_s"})
_ENV_NAME_RE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_PRINTABLE_RE: Final = re.compile(r"[\x21-\x7e]+\Z")
_DEFAULT_SOCKET_DIR: Final = Path("/run/zof-relay")
_DEFAULT_SOCKET_MODE: Final = 0o660


class RelayConfigError(ValueError):
    """Names the offending key and the rule only; the value may be a secret pasted by mistake."""

    def __init__(self, key: str, rule: str) -> None:
        super().__init__(f"relay config key '{key}' is invalid: {rule}")
        self.key = key


@dataclass(frozen=True)
class UpstreamConfig:
    base_url: str
    auth: UpstreamAuth


@dataclass(frozen=True)
class ImdsCredentialConfig:
    resource: str


@dataclass(frozen=True)
class EnvCredentialConfig:
    name: str


@dataclass(frozen=True)
class FileCredentialConfig:
    path: Path


CredentialConfig = ImdsCredentialConfig | EnvCredentialConfig | FileCredentialConfig


@dataclass(frozen=True)
class ModelConfig:
    name: str
    deployment: str
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class TcpAddress:
    host: str
    port: int


@dataclass(frozen=True)
class SocketsConfig:
    control: Path = _DEFAULT_SOCKET_DIR / "control.sock"
    data: Path = _DEFAULT_SOCKET_DIR / "data.sock"
    data_tcp: TcpAddress | None = None
    mode: int = _DEFAULT_SOCKET_MODE


@dataclass(frozen=True)
class RelayConfig:
    upstream: UpstreamConfig
    credential: CredentialConfig
    models: tuple[ModelConfig, ...]
    limits: RelayLimits
    sockets: SocketsConfig

    def core_config(self) -> CoreConfig:
        # Upstream names are deployments; each model's own name and aliases map onto it.
        aliases: dict[str, str] = {}
        for model in self.models:
            for exposed in (model.name, *model.aliases):
                if exposed != model.deployment:
                    aliases[exposed] = model.deployment
        return CoreConfig(
            models=frozenset(model.deployment for model in self.models),
            aliases=MappingProxyType(aliases),
            limits=self.limits,
        )


def load_relay_config(path: Path) -> RelayConfig:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise RelayConfigError("<file>", "the relay config file could not be read") from None
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError:
        # YAML errors quote the offending line, which may hold a secret.
        raise RelayConfigError("<file>", "the relay config is not valid YAML") from None
    return parse_relay_config(raw)


def parse_relay_config(raw: object) -> RelayConfig:
    top = _mapping(raw, "<root>", _TOP_KEYS)
    limits = _parse_limits(top.get("limits"), top.get("token"))
    return RelayConfig(
        upstream=_parse_upstream(_required(top, "upstream", "")),
        credential=_parse_credential(_required(top, "credential", "")),
        models=_parse_models(_required(top, "models", "")),
        limits=limits,
        sockets=_parse_sockets(top.get("sockets")),
    )


def _join(prefix: str, key: str) -> str:
    return f"{prefix}.{key}" if prefix else key


def _mapping(value: object, key: str, allowed: frozenset[str]) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise RelayConfigError(key, "must be a mapping")
    prefix = "" if key == "<root>" else key
    for item in value:
        if not isinstance(item, str):
            raise RelayConfigError(prefix or key, "keys must be strings")
        if item not in allowed:
            raise RelayConfigError(_join(prefix, item), "is not a known key")
    return value


def _required(mapping: Mapping[str, object], name: str, prefix: str) -> object:
    if name not in mapping or mapping[name] is None:
        raise RelayConfigError(_join(prefix, name), "is required")
    return mapping[name]


def _string(value: object, key: str) -> str:
    if not isinstance(value, str) or _PRINTABLE_RE.fullmatch(value) is None:
        raise RelayConfigError(key, "must be a non-empty string without spaces")
    return value


def _parse_upstream(raw: object) -> UpstreamConfig:
    upstream = _mapping(raw, "upstream", frozenset({"base_url", "auth"}))
    base_url = _string(_required(upstream, "base_url", "upstream"), "upstream.base_url")
    rule = "must be an https URL with a host and no credentials, query or fragment"
    try:
        parsed = urlsplit(base_url)
        port_ok = parsed.port is None or parsed.port > 0
    except ValueError:
        raise RelayConfigError("upstream.base_url", rule) from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "?" in base_url
        or "#" in base_url
        or not port_ok
    ):
        raise RelayConfigError("upstream.base_url", rule)
    auth = _required(upstream, "auth", "upstream")
    if auth == "bearer":
        return UpstreamConfig(base_url=base_url.rstrip("/"), auth="bearer")
    if auth == "api-key":
        return UpstreamConfig(base_url=base_url.rstrip("/"), auth="api-key")
    raise RelayConfigError("upstream.auth", "must be 'bearer' or 'api-key'")


def _parse_credential(raw: object) -> CredentialConfig:
    source = raw.get("source") if isinstance(raw, Mapping) else None
    if source == "imds":
        credential = _mapping(raw, "credential", frozenset({"source", "resource"}))
        resource = _required(credential, "resource", "credential")
        return ImdsCredentialConfig(resource=_string(resource, "credential.resource"))
    if source == "env":
        credential = _mapping(raw, "credential", frozenset({"source", "name"}))
        name = _required(credential, "name", "credential")
        if not isinstance(name, str) or _ENV_NAME_RE.fullmatch(name) is None:
            raise RelayConfigError("credential.name", "must be an environment variable name")
        return EnvCredentialConfig(name=name)
    if source == "file":
        credential = _mapping(raw, "credential", frozenset({"source", "path"}))
        path = _absolute_path(_required(credential, "path", "credential"), "credential.path")
        return FileCredentialConfig(path=path)
    _mapping(raw, "credential", frozenset({"source", "resource", "name", "path"}))
    raise RelayConfigError("credential.source", "must be 'imds', 'env' or 'file'")


def _absolute_path(value: object, key: str) -> Path:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise RelayConfigError(key, "must be an absolute path")
    path = Path(value)
    if not path.is_absolute():
        raise RelayConfigError(key, "must be an absolute path")
    return path


def _parse_models(raw: object) -> tuple[ModelConfig, ...]:
    if not isinstance(raw, list) or not raw:
        raise RelayConfigError("models", "must be a non-empty list")
    models: list[ModelConfig] = []
    exposed: dict[str, str] = {}
    for index, item in enumerate(raw):
        key = f"models[{index}]"
        entry = _mapping(item, key, frozenset({"name", "deployment", "aliases"}))
        name = _string(_required(entry, "name", key), f"{key}.name")
        deployment_raw = entry.get("deployment")
        deployment = (
            name if deployment_raw is None else _string(deployment_raw, f"{key}.deployment")
        )
        aliases_raw = entry.get("aliases", [])
        if not isinstance(aliases_raw, list):
            raise RelayConfigError(f"{key}.aliases", "must be a list of names")
        aliases = tuple(
            _string(alias, f"{key}.aliases[{position}]")
            for position, alias in enumerate(aliases_raw)
        )
        names = [(f"{key}.name", name)] + [
            (f"{key}.aliases[{position}]", alias) for position, alias in enumerate(aliases)
        ]
        for name_key, exposed_name in names:
            if exposed_name in exposed and exposed[exposed_name] != deployment:
                raise RelayConfigError(name_key, "is already used by another model")
            if exposed_name in exposed and name_key.endswith(".name"):
                raise RelayConfigError(name_key, "is already used by another model")
            exposed[exposed_name] = deployment
        models.append(ModelConfig(name=name, deployment=deployment, aliases=aliases))
    deployments = {model.deployment for model in models}
    for index, model in enumerate(models):
        # A name that is some other model's deployment would make routing ambiguous.
        for exposed_name in (model.name, *model.aliases):
            if exposed_name in deployments and exposed_name != model.deployment:
                raise RelayConfigError(f"models[{index}]", "a name or alias shadows a deployment")
    return tuple(models)


def _positive_int(value: object, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RelayConfigError(key, "must be a positive integer")
    return value


def _parse_limits(raw_limits: object, raw_token: object) -> RelayLimits:
    allowed = frozenset(spec.name for spec in fields(RelayLimits)) - _TOKEN_LIMIT_FIELDS
    values: dict[str, int] = {}
    if raw_limits is not None:
        limits = _mapping(raw_limits, "limits", allowed)
        for name, value in limits.items():
            values[name] = _positive_int(value, f"limits.{name}")
    if raw_token is not None:
        token = _mapping(raw_token, "token", frozenset({"idle_s", "max_s"}))
        if "idle_s" in token:
            values["token_idle_s"] = _positive_int(token["idle_s"], "token.idle_s")
        if "max_s" in token:
            values["token_hard_max_s"] = _positive_int(token["max_s"], "token.max_s")
    idle_s = values.get("token_idle_s", RelayLimits.token_idle_s)
    max_s = values.get("token_hard_max_s", RelayLimits.token_hard_max_s)
    if idle_s > max_s:
        # Blame the key the operator set; with only max_s set, the default idle_s is the clash.
        key = "token.idle_s" if "token_idle_s" in values else "token.max_s"
        raise RelayConfigError(key, "token.idle_s must not exceed token.max_s")
    return RelayLimits(**values)


def _parse_tcp(value: object) -> TcpAddress:
    # Loopback literals only: a hostname can resolve anywhere and 0.0.0.0 exposes the relay.
    rule = "must be host:port with a loopback IP, such as 127.0.0.1:8765 or [::1]:8765"
    if not isinstance(value, str):
        raise RelayConfigError("sockets.data_tcp", rule)
    if value.startswith("["):
        host, separator, port_text = value[1:].partition("]:")
    else:
        host, separator, port_text = value.partition(":")
        if ":" in port_text:
            separator = ""
    if not separator or not port_text.isdigit() or not 0 < int(port_text) < 65_536:
        raise RelayConfigError("sockets.data_tcp", rule)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise RelayConfigError("sockets.data_tcp", rule) from None
    if "%" in host or not address.is_loopback or (value.startswith("[") != (address.version == 6)):
        raise RelayConfigError("sockets.data_tcp", rule)
    return TcpAddress(host=str(address), port=int(port_text))


def _parse_mode(value: object) -> int:
    rule = "must be an octal mode with no bits for others, such as '0660'"
    if isinstance(value, str) and re.fullmatch(r"0?[0-7]{3}", value):
        mode = int(value, 8)
    elif isinstance(value, int) and not isinstance(value, bool):
        mode = value
    else:
        raise RelayConfigError("sockets.mode", rule)
    if mode & ~0o770 or not mode & 0o600 == 0o600:
        raise RelayConfigError("sockets.mode", rule)
    return mode


def _parse_sockets(raw: object) -> SocketsConfig:
    if raw is None:
        return SocketsConfig()
    sockets = _mapping(raw, "sockets", frozenset({"control", "data", "data_tcp", "mode"}))
    defaults = SocketsConfig()
    control = sockets.get("control")
    data = sockets.get("data")
    data_tcp = sockets.get("data_tcp")
    mode = sockets.get("mode")
    return SocketsConfig(
        control=defaults.control
        if control is None
        else _absolute_path(control, "sockets.control"),
        data=defaults.data if data is None else _absolute_path(data, "sockets.data"),
        data_tcp=None if data_tcp is None else _parse_tcp(data_tcp),
        mode=defaults.mode if mode is None else _parse_mode(mode),
    )
