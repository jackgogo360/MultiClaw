# MultiClaw Mobile

MultiClaw 的 iOS / Android 原生客户端，基于 Expo SDK 58（React Native、Expo Router）。与 Web 前端 `frontend/` 相互独立，通过共享包 `packages/multiclaw-client` 复用类型、SSE 解析与 API 客户端。

## 功能

- 冷启动隐私政策确认：未同意前不初始化推送 SDK 或连接服务器
- 服务器地址配置与邮箱验证码登录（移动端 Bearer Token，存入 Keychain / Keystore）
- 面容 / 指纹应用锁（后台切回前台或冷启动锁定）
- 会话列表、流式对话、补充指令与停止
- 工具调用审批、Durable Plan 审核、通知点击直达审批卡片
- 推送通知管理（`awaiting_user` / `completed` / `failed`，推送负载脱敏）
- 任务（Run）监控与用量查看；回到前台时基于 cursor 追平运行中的输出
- 工作区只读浏览（文件、Git 变更）
- 知识库管理与手机端文件上传
- 设置：退出登录、更换服务器、应用内删除账号

## 本地开发

```bash
cd mobile
npm install
APP_VARIANT=development EXPO_PUBLIC_DEFAULT_SERVER_URL=http://192.168.1.10:15800 npx expo start
```

- `APP_VARIANT=development` 时允许连接局域网 `http://` 后端（iOS ATS 本地网络例外、Android 明文流量）；生产构建仅允许 `https://`。
- 应用依赖 `expo-secure-store`、`expo-notifications`、`expo-local-authentication` 等原生模块，建议使用 EAS 开发构建：`npx eas build --profile development --platform ios|android`。
- 推送通知需配置 EAS Project ID（`npx eas init`）并在服务端开启：
  - `MULTICLAW_MOBILE__PUSH_ENABLED=true`
  - `MULTICLAW_SECRETS_KEYRING_B64=...`（用于加密存储推送令牌）
  - 后端需启动 FastAPI（`./start.sh`）。

## 构建与提交（EAS）

```bash
npx eas build --profile production --platform all
npx eas submit --profile production --platform all
```

## 检查

```bash
npm run typecheck
npm run lint
npx expo export --platform android --platform ios
```
