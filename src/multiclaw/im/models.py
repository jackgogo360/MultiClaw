from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from multiclaw.secrets.envelope import EncryptedSecretRecord

IMPlatform = Literal["feishu", "wecom", "slack"]
IMTransportMode = Literal["long_conn", "webhook"]
IMChatScope = Literal["dm", "group"]
IMGatewayStatus = Literal["disconnected", "connecting", "connected", "error"]

ALLOWED_IM_PLATFORMS: frozenset[str] = frozenset({"feishu", "wecom", "slack"})
ALLOWED_TRANSPORT_MODES: frozenset[str] = frozenset({"long_conn", "webhook"})
IM_SECRET_PROVIDER_KIND = "im_gateway"
IM_SECRET_NAME = "credentials"


@dataclass(frozen=True, slots=True)
class IMGatewayRecord:
    gateway_id: str
    tenant_id: str
    workspace_id: str
    platform: str
    transport_mode: str
    name: str
    enabled: bool
    allow_group_mentions: bool
    config: dict[str, Any]
    secret_id: str
    key_provider_name: str
    format_version: int
    algorithm: str
    key_version: int
    nonce: bytes
    ciphertext: bytes
    credential_preview: str
    status: str
    last_error_code: str | None
    created_at: int
    updated_at: int

    @property
    def envelope(self) -> EncryptedSecretRecord:
        return EncryptedSecretRecord(
            key_provider_name=self.key_provider_name,
            format_version=self.format_version,
            algorithm=self.algorithm,
            key_version=self.key_version,
            nonce=self.nonce,
            ciphertext=self.ciphertext,
        )


@dataclass(frozen=True, slots=True)
class PairingCodeIssueResult:
    pairing_id: str
    gateway_id: str
    code: str
    expires_at: int


@dataclass(frozen=True, slots=True)
class BindingRecord:
    binding_id: str
    tenant_id: str
    workspace_id: str
    gateway_id: str
    platform: str
    external_user_id: str
    external_chat_id: str
    chat_scope: str
    active_session_id: str | None
    status: str
    created_at: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class ShortApprovalRecord:
    challenge_id: str
    tenant_id: str
    workspace_id: str
    gateway_id: str
    binding_id: str
    short_code: str
    target_kind: str
    target_id: str
    target_version: int
    session_id: str
    run_id: str | None
    status: str
    expires_at: int
    created_at: int


@dataclass(frozen=True, slots=True)
class InboundMessageEvent:
    gateway_id: str
    platform: str
    external_event_id: str
    external_message_id: str | None
    external_chat_id: str
    external_user_id: str
    chat_scope: str
    mentioned_bot: bool
    text: str
    raw_timestamp_ms: int | None = None


@dataclass(frozen=True, slots=True)
class CardActionEvent:
    gateway_id: str
    platform: str
    external_event_id: str
    external_user_id: str
    external_chat_id: str
    external_message_id: str | None
    action_kind: str
    decision: str
    target_id: str
    version: int
    response_url: str | None = None
    action_token: str | None = None
    challenge_id: str | None = None


@dataclass(frozen=True, slots=True)
class OutboundReply:
    text: str
    message_id: str | None = None
    card: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
