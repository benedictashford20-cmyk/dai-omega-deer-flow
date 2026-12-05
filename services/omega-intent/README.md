# Dai Ω intent service（OS 层意图/导购）

daiizen 应用层的对话框把「压缩后的在售目录」投影到这里，由模型直接产出
回答与选品 id；daiizen 只做 id → 商品卡映射，业务数据与订单始终不出应用侧。

## 接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/health` | 存活 + 模型信息 |
| POST | `/api/v1/intent` | 仅结构化意图（本地链路的可插拔层） |
| POST | `/api/v1/shop-chat` | 目录内对话 + 选品（主路径） |

鉴权：`Authorization: Bearer $OMEGA_INTENT_TOKEN`，未配置令牌时一律 503。

## 回复语言

回答语言**跟随用户最新一条消息**，与 UI locale 无关：英文问就英文答，中文问就中文答。
`locale` 参数只用于消息本身没有语言特征（纯数字/表情）时的兜底。

## 环境变量（/opt/omega-intent/.env，600）

```
OMEGA_INTENT_BASE_URL=https://api.deepseek.com/v1
OMEGA_INTENT_API_KEY=...        # DeepSeek key
OMEGA_INTENT_MODEL=deepseek-flash
OMEGA_INTENT_TOKEN=...          # 32 hex，服务间令牌
# 可选：主模型失败时按顺序自动切换（JSON 数组）
OMEGA_INTENT_FALLBACKS=[{"base":"https://open.bigmodel.cn/api/paas/v4","key":"...","model":"glm-4.6"}]
```

## 部署（HK 43.129.72.104）

```bash
sudo mkdir -p /opt/omega-intent && sudo cp app.py requirements.txt /opt/omega-intent/
sudo python3 -m venv /opt/omega-intent/venv
sudo /opt/omega-intent/venv/bin/pip install -r /opt/omega-intent/requirements.txt
sudo cp omega-intent.service /etc/systemd/system/ && sudo systemctl daemon-reload
sudo systemctl enable --now omega-intent
```

nginx（`/etc/nginx/sites-enabled/maoai-prod` 的 443 块）：

```nginx
location /omega-intent/ { proxy_pass http://127.0.0.1:8801/; proxy_read_timeout 30s; }
```

## 模型选择依据（2026-12 实测）

- 宿主机 Ollama：`llama3.2:1b` 复读示例、`qwen2.5:3b` 关键词退化、`gemma3:4b` 在 2C/3GB OOM。
- 原 omega 容器三家云 key（DeepSeek/Zhipu/Groq）全部 401/403 失效。
- 阿里云百炼 qwen-plus：可用，1.2–2.5s，分类/预算/语言正确（曾作过渡）。
- DeepSeek deepseek-flash：1.6–1.8s，JSON 稳定、选品准确、余额 78.23 元，**定为默认**。
- DeepSeek deepseek-v4-pro：5.3s 且 JSON 截断，暂不用。
- 智谱 glm-4.6 可用（1.3s）；glm-5.3-flash 6.8s JSON 失败，暂不用。
- Kimi kimi-k2.6 可用但要求 temperature=1；MiniMax M3.1-Flash 10.7s JSON 失败。
- 输出预算 900 tokens + JSON 解析失败重试一次，避免长回答被截断后回落。

## 主备模型与可观测

`_providers()` 先主模型、再按 `OMEGA_INTENT_FALLBACKS` 顺序逐个尝试；某家返回 HTTP≥400、异常或空文本则继续下一家，全部失败才 502（错误摘要含各家失败原因）。

`/health` 返回 `providers` 列表；`/api/v1/intent` 与 `/api/v1/shop-chat` 的 `model` 字段是本次实际服务的模型名，便于核对是否发生降级。
