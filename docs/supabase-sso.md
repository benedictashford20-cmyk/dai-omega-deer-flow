# Supabase SSO（与 daiizen 共用账号）

Dai Ω 网关在原有「邮箱密码会话」和「PAT」之外，接受 Supabase access token。
目的：同一个账号（例如 `sean_lab@me.com`）在 daiizen 与 Dai Ω 使用同一份身份，管理员标记只需在 Supabase 维护一次。

## 凭证优先级

| 请求形态 | 认证路径 |
|---|---|
| `Authorization: Bearer dfp_...` | 本地 PAT（原逻辑不变） |
| `Authorization: Bearer <supabase-jwt>` | Supabase SSO（本次新增） |
| `Cookie: access_token=<本地 JWT>` | 本地邮箱密码会话（兜底，原逻辑不变） |

Bearer 头存在但校验失败时一律硬 401，不回落 cookie——与 PAT 的既有语义一致，避免 CSRF 绕过。

## 角色映射

- 只读 `app_metadata.role` / `user_metadata.role`，取值 `admin` / `user`。
- **不读**顶层 `role` claim：Supabase 里它恒为 `authenticated`（PostgREST 角色），把它当管理员会直接放权。
- 本地已有账号 → 复用本地用户（存储归属不变）；Supabase 声明 `admin` 时**仅本次请求提升**，不写库、不降级本地 admin。
- 本地无账号 → 按 `SUPABASE_AUTH_AUTO_PROVISION`（默认开）自动开通；要求邮箱已验证。

## 环境变量

| 变量 | 必填 | 说明 |
|---|---|---|
| `SUPABASE_URL` | 是 | 启用 SSO 的前提，如 `https://fczherphuixpdjuevzsh.supabase.co` |
| `SUPABASE_JWT_SECRET` | 否 | 仅旧版 HS256 项目需要；ES256 走 JWKS 不需要 |
| `SUPABASE_JWT_ISSUER` | 否 | 默认 `{SUPABASE_URL}/auth/v1`，自定义域名时覆盖 |
| `SUPABASE_JWT_AUDIENCE` | 否 | 默认 `authenticated` |
| `SUPABASE_AUTH_AUTO_PROVISION` | 否 | 默认 `1`；设 `0` 时只允许已有本地账号 |
| `SUPABASE_AUTH_ALLOWED_EMAIL_DOMAINS` | 否 | 逗号分隔的邮箱域名白名单，不设则不限制 |

ES256 验签依赖 `pyjwt[crypto]`（已加入 `backend/pyproject.toml`）。JWKS 地址为
`{SUPABASE_URL}/auth/v1/.well-known/jwks.json`，密钥缓存 5 分钟。

## 验证方式

```bash
curl -H "Authorization: Bearer $SUPABASE_ACCESS_TOKEN" \
  https://<omega-host>/api/v1/auth/me
```

返回的 `system_role` 应为 `admin`，`permissions` 为完整集合。修改密码、管理 PAT 等
`require_session_source` 路由仍只接受本地会话，SSO 用户不会被允许改本地密码。

## 边界

- 本次只改 API 鉴权层；omega 前端若要直接用 Supabase 登录，还需要在登录页接
  Supabase JS 并处理 token 刷新（token 默认 1 小时过期）。
- 线上 omega 的实际部署位置未在本轮确认（HK 两台主机上只有 DMB 相关容器），
  部署时需确保 `SUPABASE_URL` 注入进程环境。
