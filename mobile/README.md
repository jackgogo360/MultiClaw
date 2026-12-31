# MultiClaw Mobile

MultiClaw 的 iOS / Android 原生客户端，基于 Expo SDK 58（React Native、Expo Router）。与 Web 前端 `frontend/` 相互独立，通过共享包 `packages/multiclaw-client` 复用类型、SSE 解析与 API 客户端。

## 功能

- 服务器地址配置与邮箱验证码登录（移动端 Bearer Token，存入 Keychain / Keystore）
- 会话列表、流式对话、补充指令与停止
- 工具调用审批、Durable Plan 审核
- 任务（Run）监控与用量查看；回到前台时基于 cursor 追平运行中的输出
- 工作区只读浏览（文件、Git 变更）
- 设置：退出登录、更换服务器、应用内删除账号

## 本地开发

```bash
cd mobile
npm install
APP_VARIANT=development EXPO_PUBLIC_DEFAULT_SERVER_URL=http://192.168.1.10:15800 npx expo start
```

- `APP_VARIANT=development` 时允许连接局域网 `http://` 后端（iOS ATS 本地网络例外、Android 明文流量）；生产构建仅允许 `https://`。
- 应用依赖 `expo-secure-store` 等原生模块，建议使用 EAS 开发构建：`npx eas build --profile development --platform ios|android`。
- 后端需启动 FastAPI（`./start.sh`），移动端走 `/api/auth/mobile/*` 认证接口。

## 检查

```bash
npm run typecheck
npm run lint
npx expo export --platform android --platform ios
```
