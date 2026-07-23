"""Microsoft (Entra ID) OAuth wiring (#12) — STUBBED until Azure creds exist.

This is intentionally inert until an Azure app registration is created and
MS_OAUTH_ENABLED / MS_CLIENT_ID / MS_CLIENT_SECRET / MS_TENANT_ID are set in
`.env`. `authlib` is imported lazily inside the functions so the app boots and
the whole test suite runs even when authlib isn't installed.

Flow: /login/microsoft -> Microsoft consent -> /auth/microsoft/callback, where
we read the OIDC id-token claims and map them to a local user via
auth.service.upsert_oauth_user.
"""
from __future__ import annotations

import logging

from core.config import settings

logger = logging.getLogger(__name__)

_oauth = None  # cached authlib OAuth registry once configured


def microsoft_configured() -> bool:
    """True only when the operator has supplied real Azure app credentials."""
    return bool(settings.ms_oauth_enabled
                and settings.ms_client_id
                and settings.ms_client_secret)


def _registry():
    """Build (once) the authlib OAuth registry. Raises if authlib is missing."""
    global _oauth
    if _oauth is not None:
        return _oauth
    try:
        from authlib.integrations.starlette_client import OAuth
    except ImportError as exc:  # pragma: no cover - depends on deploy env
        raise RuntimeError(
            "Microsoft login needs the 'authlib' package (pip install authlib)."
        ) from exc
    tenant = settings.ms_tenant_id or "common"
    oauth = OAuth()
    oauth.register(
        name="microsoft",
        client_id=settings.ms_client_id,
        client_secret=settings.ms_client_secret,
        server_metadata_url=(
            f"https://login.microsoftonline.com/{tenant}/v2.0/"
            ".well-known/openid-configuration"
        ),
        client_kwargs={"scope": "openid email profile"},
    )
    _oauth = oauth
    return oauth


async def authorize_redirect(request, redirect_uri: str):
    return await _registry().microsoft.authorize_redirect(request, redirect_uri)


async def fetch_claims(request) -> dict:
    """Complete the callback and return the OIDC id-token claims."""
    token = await _registry().microsoft.authorize_access_token(request)
    return dict(token.get("userinfo") or {})
