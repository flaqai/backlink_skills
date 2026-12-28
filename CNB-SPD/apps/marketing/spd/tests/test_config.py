"""Tests for unified env.json validation, chmod 600 enforcement, and zero secret leakage."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.config import (
    EnvConfig,
    SecretRedactor,
    load_env,
    public_brand_payload,
    resolve_secret_placeholder,
)


def _sample_env_dict() -> dict:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["brands"]["ExampleBrand"]["secrets"].update(
        {
            "login_email": "secret-login@example.org",
            "register_password": "Sup3r!Secret#Password",
            "password_options": ["AltPass#111", "AltPass#222"],
            "phone": "+44 7900 123456",
        }
    )
    return data


def test_env_permissions_and_schema(tmp_path: Path) -> None:
    env_file = tmp_path / "env.json"
    env_file.write_text(json.dumps(_sample_env_dict()), encoding="utf-8")
    os.chmod(env_file, 0o644)
    with pytest.raises(PermissionError):
        load_env(env_file, base=tmp_path, strict_permissions=True)

    os.chmod(env_file, 0o600)
    env = load_env(env_file, base=tmp_path, strict_permissions=True)
    assert env.schema_version == 2
    assert "ExampleBrand" in env.brands


def test_duplicate_bitbrowser_seq_rejected() -> None:
    data = _sample_env_dict()
    data["brands"]["BrandTwo"] = json.loads(json.dumps(data["brands"]["ExampleBrand"]))
    with pytest.raises(ValueError, match="Duplicate bitbrowser_seq"):
        EnvConfig.model_validate(data)


def test_public_payload_never_leaks_secrets(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_sample_env_dict())
    payload = public_brand_payload(env, "ExampleBrand", base=tmp_path)
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ("Sup3r!Secret#Password", "secret-login@example.org", "AltPass#111", "+44 7900 123456"):
        assert forbidden not in serialized
    assert "@secret:register_password" in payload["secret_placeholders"]
    assert "@secret:login_email" in payload["secret_placeholders"]


def test_secret_placeholder_resolution_and_redactor() -> None:
    env = EnvConfig.model_validate(_sample_env_dict())
    brand = env.brands["ExampleBrand"]
    assert resolve_secret_placeholder(brand, "@secret:register_password") == "Sup3r!Secret#Password"
    assert resolve_secret_placeholder(brand, "@secret:password_options.1") == "AltPass#222"
    assert resolve_secret_placeholder(brand, "Plain Title") == "Plain Title"
    with pytest.raises(ValueError):
        resolve_secret_placeholder(brand, "@secret:does_not_exist")

    redactor = SecretRedactor.from_env(env)
    scrubbed = redactor.scrub("failed login for secret-login@example.org using Sup3r!Secret#Password")
    assert "Sup3r!Secret#Password" not in scrubbed
    assert "secret-login@example.org" not in scrubbed
