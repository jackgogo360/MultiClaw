import { useState } from "react";
import {
  imApi,
  type IMBinding,
  type IMGateway,
  type IMPairingCodeResponse,
  type IMPlatform,
  type IMTransportMode,
} from "@/lib/api";
import { KeyIcon, MessageIcon, TrashIcon } from "@/components/ui/Icons";

interface Props {
  imEnabled: boolean;
  allowedPlatforms: IMPlatform[];
  gateways: IMGateway[];
  bindings: IMBinding[];
  busy: boolean;
  setBusy: (value: boolean) => void;
  setFeedback: (value: { kind: "success" | "danger"; message: string } | null) => void;
  onGatewaysChange: (updater: (prev: IMGateway[]) => IMGateway[]) => void;
  onBindingsChange: (updater: (prev: IMBinding[]) => IMBinding[]) => void;
}

function callbackPathFor(gateway: IMGateway): string {
  if (gateway.platform === "feishu") return `/api/im/feishu/callback/${gateway.gateway_id}`;
  if (gateway.platform === "wecom") return `/api/im/wecom/callback/${gateway.gateway_id}`;
  return `/api/im/slack/events/${gateway.gateway_id}`;
}

export function IMGatewaysSection({
  imEnabled,
  allowedPlatforms,
  gateways,
  bindings,
  busy,
  setBusy,
  setFeedback,
  onGatewaysChange,
  onBindingsChange,
}: Props) {
  const defaultPlatform: IMPlatform = allowedPlatforms[0] ?? "feishu";
  const [name, setName] = useState("");
  const [platform, setPlatform] = useState<IMPlatform>(defaultPlatform);
  const [transport, setTransport] = useState<IMTransportMode>(
    defaultPlatform === "wecom" ? "webhook" : "long_conn"
  );
  const [allowGroupMentions, setAllowGroupMentions] = useState(false);

  // Feishu fields
  const [appId, setAppId] = useState("");
  const [appSecret, setAppSecret] = useState("");
  const [encryptKey, setEncryptKey] = useState("");
  const [verificationToken, setVerificationToken] = useState("");

  // Slack fields
  const [botToken, setBotToken] = useState("");
  const [appLevelToken, setAppLevelToken] = useState("");
  const [signingSecret, setSigningSecret] = useState("");

  // WeCom fields
  const [corpId, setCorpId] = useState("");
  const [agentId, setAgentId] = useState("");
  const [wecomSecret, setWecomSecret] = useState("");
  const [wecomToken, setWecomToken] = useState("");
  const [wecomAesKey, setWecomAesKey] = useState("");

  const [pairingCode, setPairingCode] = useState<IMPairingCodeResponse | null>(null);

  const handlePlatformChange = (nextPlatform: IMPlatform) => {
    setPlatform(nextPlatform);
    setTransport(nextPlatform === "wecom" ? "webhook" : "long_conn");
  };

  const resetForm = () => {
    setName("");
    setAppId("");
    setAppSecret("");
    setEncryptKey("");
    setVerificationToken("");
    setBotToken("");
    setAppLevelToken("");
    setSigningSecret("");
    setCorpId("");
    setAgentId("");
    setWecomSecret("");
    setWecomToken("");
    setWecomAesKey("");
  };

  const buildCredentials = (): Record<string, string> => {
    if (platform === "feishu") {
      return {
        app_id: appId.trim(),
        app_secret: appSecret.trim(),
        ...(encryptKey.trim() ? { encrypt_key: encryptKey.trim() } : {}),
        ...(verificationToken.trim() ? { verification_token: verificationToken.trim() } : {}),
      };
    }
    if (platform === "slack") {
      return {
        bot_token: botToken.trim(),
        ...(appLevelToken.trim() ? { app_level_token: appLevelToken.trim() } : {}),
        ...(signingSecret.trim() ? { signing_secret: signingSecret.trim() } : {}),
      };
    }
    return {
      corp_id: corpId.trim(),
      agent_id: agentId.trim(),
      secret: wecomSecret.trim(),
      token: wecomToken.trim(),
      encoding_aes_key: wecomAesKey.trim(),
    };
  };

  const handleCreate = async () => {
    setBusy(true);
    setFeedback(null);
    try {
      const created = await imApi.createGateway({
        platform,
        transport_mode: platform === "wecom" ? "webhook" : transport,
        name: name.trim(),
        enabled: true,
        allow_group_mentions: allowGroupMentions,
        credentials: buildCredentials(),
      });
      onGatewaysChange((prev) => [created, ...prev]);
      resetForm();
      setFeedback({ kind: "success", message: `Added IM gateway "${created.name}".` });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to create IM gateway.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleTest = async (gatewayId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      const res = await imApi.testGateway(gatewayId);
      setFeedback({
        kind: res.ok ? "success" : "danger",
        message: res.ok
          ? `IM connection verified (${res.preview}).`
          : `Connection check failed (${res.error_code ?? "error"}).`,
      });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to test IM gateway.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleToggleEnabled = async (gateway: IMGateway) => {
    setBusy(true);
    setFeedback(null);
    try {
      const updated = await imApi.updateGateway(gateway.gateway_id, {
        enabled: !gateway.enabled,
      });
      onGatewaysChange((prev) =>
        prev.map((item) => (item.gateway_id === gateway.gateway_id ? updated : item))
      );
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to update IM gateway.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleIssuePairingCode = async (gatewayId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      const res = await imApi.issuePairingCode(gatewayId);
      setPairingCode(res);
      setFeedback({
        kind: "success",
        message: `Generated one-time pairing code. Send "/bind ${res.code}" in your IM chat.`,
      });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to issue pairing code.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteGateway = async (gatewayId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      await imApi.deleteGateway(gatewayId);
      onGatewaysChange((prev) => prev.filter((item) => item.gateway_id !== gatewayId));
      onBindingsChange((prev) => prev.filter((item) => item.gateway_id !== gatewayId));
      if (pairingCode?.gateway_id === gatewayId) {
        setPairingCode(null);
      }
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to delete IM gateway.",
      });
    } finally {
      setBusy(false);
    }
  };

  const handleRevokeBinding = async (bindingId: string) => {
    setBusy(true);
    setFeedback(null);
    try {
      await imApi.revokeBinding(bindingId);
      onBindingsChange((prev) => prev.filter((item) => item.binding_id !== bindingId));
      setFeedback({ kind: "success", message: "Revoked IM chat binding." });
    } catch (err) {
      setFeedback({
        kind: "danger",
        message: err instanceof Error ? err.message : "Failed to revoke IM binding.",
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-4">
      {!imEnabled && (
        <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-foreground">
          IM gateway support is disabled on this server (<code>im.enabled = false</code> in{" "}
          <code>multiclaw.toml</code>).
        </div>
      )}

      {pairingCode && (
        <div className="space-y-1.5 rounded-lg border border-accent/50 bg-accent/10 p-3 text-xs">
          <div className="font-medium text-foreground">One-Time IM Pairing Command</div>
          <div className="text-muted-foreground">
            Send this exact command inside Feishu, Slack, or WeCom before it expires (
            {new Date(pairingCode.expires_at).toLocaleTimeString()}):
          </div>
          <div className="flex items-center gap-2">
            <code
              data-testid="im-pairing-command"
              className="flex-1 rounded bg-input px-2 py-1 font-mono text-foreground"
            >
              /bind {pairingCode.code}
            </code>
            <button
              type="button"
              onClick={() => setPairingCode(null)}
              className="rounded border border-border px-2 py-1 text-[11px] text-foreground"
            >
              Dismiss
            </button>
          </div>
        </div>
      )}

      <div className="secret-entry space-y-3">
        <div className="flex items-center gap-2">
          <MessageIcon size={15} className="text-accent" />
          <h3 className="text-sm font-medium text-foreground">Connect IM Bot Gateway</h3>
        </div>
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          <input
            type="text"
            aria-label="IM gateway name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="Personal Feishu Bot"
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
          />
          <select
            aria-label="IM platform"
            value={platform}
            onChange={(e) => handlePlatformChange(e.target.value as IMPlatform)}
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground"
          >
            {(allowedPlatforms.length > 0 ? allowedPlatforms : ["feishu", "wecom", "slack"]).map(
              (item) => (
                <option key={item} value={item}>
                  {item === "feishu" ? "Feishu / Lark" : item === "wecom" ? "WeCom" : "Slack"}
                </option>
              )
            )}
          </select>
          <select
            aria-label="IM transport mode"
            value={platform === "wecom" ? "webhook" : transport}
            disabled={platform === "wecom"}
            onChange={(e) => setTransport(e.target.value as IMTransportMode)}
            className="rounded-lg border border-border bg-input px-3 py-2 text-xs text-foreground disabled:opacity-60"
          >
            <option value="long_conn">Long Connection (WSS, no public IP)</option>
            <option value="webhook">HTTP Encrypted Callback</option>
          </select>
        </div>

        {platform === "feishu" && (
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <input
              type="text"
              aria-label="Feishu App ID"
              value={appId}
              onChange={(e) => setAppId(e.target.value)}
              placeholder="Feishu App ID (cli_...)"
              className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
            />
            <input
              type="password"
              aria-label="Feishu App Secret"
              value={appSecret}
              onChange={(e) => setAppSecret(e.target.value)}
              placeholder="Feishu App Secret"
              className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
            />
            <input
              type="password"
              aria-label="Feishu Encrypt Key"
              value={encryptKey}
              onChange={(e) => setEncryptKey(e.target.value)}
              placeholder="Encrypt Key (required for HTTP webhook)"
              className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
            />
            <input
              type="password"
              aria-label="Feishu Verification Token"
              value={verificationToken}
              onChange={(e) => setVerificationToken(e.target.value)}
              placeholder="Verification Token (optional)"
              className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
            />
          </div>
        )}

        {platform === "slack" && (
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <input
              type="password"
              aria-label="Slack Bot Token"
              value={botToken}
              onChange={(e) => setBotToken(e.target.value)}
              placeholder="Bot Token (xoxb-...)"
              className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
            />
            {transport === "long_conn" ? (
              <input
                type="password"
                aria-label="Slack App-Level Token"
                value={appLevelToken}
                onChange={(e) => setAppLevelToken(e.target.value)}
                placeholder="App-Level Token (xapp-...)"
                className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
              />
            ) : (
              <input
                type="password"
                aria-label="Slack Signing Secret"
                value={signingSecret}
                onChange={(e) => setSigningSecret(e.target.value)}
                placeholder="Signing Secret"
                className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
              />
            )}
          </div>
        )}

        {platform === "wecom" && (
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <input
              type="text"
              aria-label="WeCom Corp ID"
              value={corpId}
              onChange={(e) => setCorpId(e.target.value)}
              placeholder="Corp ID (ww...)"
              className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
            />
            <input
              type="text"
              aria-label="WeCom Agent ID"
              value={agentId}
              onChange={(e) => setAgentId(e.target.value)}
              placeholder="Agent ID (e.g. 1000002)"
              className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
            />
            <input
              type="password"
              aria-label="WeCom Secret"
              value={wecomSecret}
              onChange={(e) => setWecomSecret(e.target.value)}
              placeholder="App Secret"
              className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
            />
            <input
              type="password"
              aria-label="WeCom Callback Token"
              value={wecomToken}
              onChange={(e) => setWecomToken(e.target.value)}
              placeholder="Callback Token"
              className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground"
            />
            <input
              type="password"
              aria-label="WeCom EncodingAESKey"
              value={wecomAesKey}
              onChange={(e) => setWecomAesKey(e.target.value)}
              placeholder="EncodingAESKey (43 chars)"
              className="rounded-lg border border-border bg-input px-3 py-2 font-mono text-xs text-foreground sm:col-span-2"
            />
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2">
          <label className="inline-flex items-center gap-2 text-xs text-muted-foreground">
            <input
              type="checkbox"
              checked={allowGroupMentions}
              onChange={(e) => setAllowGroupMentions(e.target.checked)}
            />
            <span>Allow @Bot mentions in group chats (paired users only)</span>
          </label>
          <button
            type="button"
            disabled={busy || !imEnabled || !name.trim()}
            onClick={handleCreate}
            className="rounded-lg bg-accent px-3 py-1.5 text-xs font-medium text-accent-foreground transition-opacity disabled:opacity-45"
          >
            Add IM Gateway
          </button>
        </div>
      </div>

      <div className="space-y-2">
        <h3 className="text-xs font-medium uppercase tracking-wider text-muted-foreground">
          Configured Gateways ({gateways.length})
        </h3>
        {gateways.length === 0 ? (
          <p className="text-xs text-muted-foreground">No IM gateways configured yet.</p>
        ) : (
          gateways.map((gw) => (
            <div key={gw.gateway_id} className="secret-entry space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium text-foreground">{gw.name}</span>
                    <span className="rounded bg-input px-1.5 py-0.5 text-[10px] uppercase text-muted-foreground">
                      {gw.platform} · {gw.transport_mode}
                    </span>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] uppercase ${
                        gw.status === "connected"
                          ? "bg-emerald-500/15 text-emerald-300"
                          : gw.status === "error"
                            ? "bg-rose-500/15 text-rose-300"
                            : "bg-input text-muted-foreground"
                      }`}
                    >
                      {gw.status}
                    </span>
                    <span className="font-mono text-[11px] text-muted-foreground">
                      {gw.credential_preview}
                    </span>
                  </div>
                  {(gw.transport_mode === "webhook" || gw.platform === "slack") && (
                    <div className="mt-1 text-[11px] text-muted-foreground">
                      Callback: <code>{callbackPathFor(gw)}</code>
                    </div>
                  )}
                  {gw.last_error_code && (
                    <div className="mt-1 text-[11px] text-rose-300">
                      Last error: <code>{gw.last_error_code}</code>
                    </div>
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    disabled={busy || !imEnabled}
                    onClick={() => handleIssuePairingCode(gw.gateway_id)}
                    className="inline-flex items-center gap-1 rounded border border-border px-2 py-1 text-[11px] text-foreground hover:border-accent/60 disabled:opacity-45"
                  >
                    <KeyIcon size={12} />
                    Pair Chat
                  </button>
                  <button
                    type="button"
                    disabled={busy || !imEnabled}
                    onClick={() => handleTest(gw.gateway_id)}
                    className="rounded border border-border px-2 py-1 text-[11px] text-foreground hover:border-accent/60 disabled:opacity-45"
                  >
                    Test
                  </button>
                  <button
                    type="button"
                    disabled={busy || !imEnabled}
                    onClick={() => handleToggleEnabled(gw)}
                    className="rounded border border-border px-2 py-1 text-[11px] text-foreground hover:border-accent/60 disabled:opacity-45"
                  >
                    {gw.enabled ? "Disable" : "Enable"}
                  </button>
                  <button
                    type="button"
                    disabled={busy || !imEnabled}
                    aria-label={`Delete ${gw.name}`}
                    onClick={() => handleDeleteGateway(gw.gateway_id)}
                    className="inline-flex items-center rounded border border-border p-1 text-muted-foreground hover:border-rose-400/60 hover:text-rose-300 disabled:opacity-45"
                  >
                    <TrashIcon size={12} />
                  </button>
                </div>
              </div>
            </div>
          ))
        )}
      </div>

      <div className="space-y-2">
        <h3 className="text-xs font-medium uppercase tracking-wider text-muted-foreground">
          Paired Chats ({bindings.length})
        </h3>
        {bindings.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            No active IM chat bindings. Generate a pairing code above and send{" "}
            <code>/bind &lt;code&gt;</code> in your IM client.
          </p>
        ) : (
          bindings.map((binding) => (
            <div
              key={binding.binding_id}
              className="secret-entry flex flex-wrap items-center justify-between gap-2"
            >
              <div className="space-y-0.5 text-xs">
                <div className="flex items-center gap-2">
                  <span className="rounded bg-input px-1.5 py-0.5 text-[10px] uppercase text-muted-foreground">
                    {binding.platform} · {binding.chat_scope}
                  </span>
                  <span className="font-mono text-foreground">{binding.external_chat_id}</span>
                  <span className="text-muted-foreground">user: {binding.external_user_id}</span>
                </div>
                <div className="text-[11px] text-muted-foreground">
                  Active session:{" "}
                  <code>
                    {binding.active_session_id ? binding.active_session_id.slice(0, 8) : "auto"}
                  </code>
                </div>
              </div>
              <button
                type="button"
                disabled={busy || !imEnabled}
                onClick={() => handleRevokeBinding(binding.binding_id)}
                className="rounded border border-border px-2.5 py-1 text-[11px] text-rose-300 hover:border-rose-400/60 disabled:opacity-45"
              >
                Revoke
              </button>
            </div>
          ))
        )}
      </div>
    </div>
  );
}
