from __future__ import annotations

from multiclaw.im.providers.base import (
    CredentialValidationResult,
    IMProviderAdapter,
    IMProviderError,
    mask_secret_value,
    sanitize_im_text,
)
from multiclaw.im.providers.feishu import FeishuProvider
from multiclaw.im.providers.slack import SlackProvider
from multiclaw.im.providers.wecom import WeComProvider

__all__ = [
    "CredentialValidationResult",
    "FeishuProvider",
    "IMProviderAdapter",
    "IMProviderError",
    "SlackProvider",
    "WeComProvider",
    "build_provider_registry",
    "mask_secret_value",
    "sanitize_im_text",
]


def build_provider_registry(
    *,
    allow_private_networks: bool = False,
) -> dict[str, IMProviderAdapter]:
    return {
        "feishu": FeishuProvider(allow_private_networks=allow_private_networks),
        "slack": SlackProvider(allow_private_networks=allow_private_networks),
        "wecom": WeComProvider(allow_private_networks=allow_private_networks),
    }
