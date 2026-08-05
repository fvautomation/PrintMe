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


# Tenant values that let ANY Microsoft account (personal or any organisation)
# complete the flow. Combined with user provisioning that would mean anyone on
# the internet can obtain an account here, so we refuse to enable OAuth at all
# rather than degrade quietly.
_MULTI_TENANT = {"common", "organizations", "consumers"}


def microsoft_configured() -> bool:
    """True only when the operator has supplied real, single-tenant creds."""
    tenant = (settings.ms_tenant_id or "").strip().lower()
    if not (settings.ms_oauth_enabled and settings.ms_client_id
            and settings.ms_client_secret):
        return False
    if tenant in _MULTI_TENANT or not tenant:
        logger.error(
            "Microsoft login is enabled but MS_TENANT_ID is %r — refusing to "
            "start the flow. Set it to your tenant GUID; a multi-tenant value "
            "would let any Microsoft account sign in.",
            settings.ms_tenant_id)
        return False
    return True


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
    # No fallback to "common" here: that is precisely the multi-tenant value
    # microsoft_configured() refuses (any Microsoft account on earth could
    # complete the flow), so defaulting to it inside the control the caller
    # is relying on would be a fail-open hiding behind a fail-closed check.
    # Callers must have already verified microsoft_configured() is True.
    tenant = (settings.ms_tenant_id or "").strip()
    if not tenant or tenant.lower() in _MULTI_TENANT:
        raise RuntimeError(
            "Refusing to build the Microsoft OAuth registry: MS_TENANT_ID is "
            f"{settings.ms_tenant_id!r}, which microsoft_configured() also "
            "refuses. Call microsoft_configured() before this.")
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
