"""Loads protocol/ from disk and validates frames against it (AD-5: no hand-copied shapes)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

from ..core.errors import UNSUPPORTED, HubError


def default_protocol_dir() -> Path:
    """protocol/ next to hub/ in the repo, or $SPIELBERG_PROTOCOL_DIR."""
    env = os.environ.get("SPIELBERG_PROTOCOL_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[3] / "protocol"


class ProtocolSchemas:
    def __init__(self, protocol_dir: Path | None = None) -> None:
        self.dir = protocol_dir or default_protocol_dir()
        files = [self.dir / "errors.json", *sorted((self.dir / "messages").glob("*.schema.json"))]
        if len(files) < 2:
            raise FileNotFoundError(f"no protocol schemas found in {self.dir}")
        schemas: dict[str, dict[str, Any]] = {}
        resources = []
        for path in files:
            schema = json.loads(path.read_text())
            Draft202012Validator.check_schema(schema)
            resources.append((schema["$id"], Resource.from_contents(schema)))
            schemas[path.name] = schema
        self.errors_schema = schemas["errors.json"]
        registry = Registry().with_resources(resources)
        self._validators: dict[str, Draft202012Validator] = {}
        for name, schema in schemas.items():
            if name.endswith(".schema.json"):
                msg_type = name.removesuffix(".schema.json")
                self._validators[msg_type] = Draft202012Validator(schema, registry=registry)
        self._envelope = self._validators.pop("envelope")
        manifest = json.loads((self.dir / "manifest.schema.json").read_text())
        Draft202012Validator.check_schema(manifest)
        self._manifest = Draft202012Validator(manifest, registry=registry)

    @property
    def message_types(self) -> list[str]:
        return sorted(self._validators)

    def error_codes(self) -> list[str]:
        return [entry["const"] for entry in self.errors_schema["$defs"]["code"]["oneOf"]]

    def validate_envelope(self, msg: Any) -> None:
        self._raise_first(self._envelope, msg, "envelope")

    def validate(self, msg: dict[str, Any]) -> None:
        """Validate a whole message against the schema named by its type."""
        msg_type = msg.get("type")
        validator = self._validators.get(msg_type) if isinstance(msg_type, str) else None
        if validator is None:
            raise HubError(UNSUPPORTED, f"unknown message type {msg_type!r}")
        self._raise_first(validator, msg, msg_type)

    def validate_manifest(self, manifest: dict[str, Any]) -> None:
        """Raise ValueError naming the first violation of protocol/manifest.schema.json."""
        errors = sorted(self._manifest.iter_errors(manifest), key=lambda e: list(e.absolute_path))
        if errors:
            e = errors[0]
            where = "/".join(str(p) for p in e.absolute_path) or "(root)"
            raise ValueError(f"manifest schema violation at {where}: {e.message}")

    @staticmethod
    def _raise_first(validator: Draft202012Validator, msg: Any, what: str) -> None:
        errors = sorted(validator.iter_errors(msg), key=lambda e: list(e.absolute_path))
        if errors:
            e = errors[0]
            where = "/".join(str(p) for p in e.absolute_path) or "(root)"
            raise HubError(UNSUPPORTED, f"{what} schema violation at {where}: {e.message}")
