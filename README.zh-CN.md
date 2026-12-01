# llm-fallback-proxy

[![CI](https://github.com/feiyun260/llm-fallback-proxy/actions/workflows/ci.yml/badge.svg)](https://github.com/feiyun260/llm-fallback-proxy/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![零依赖](https://img.shields.io/badge/%E4%BE%9D%E8%B5%96-%E9%9B%B6%E7%AC%AC%E4%B8%89%E6%96%B9%E4%BE%9D%E8%B5%96-brightgreen.svg)](#)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

> **语言切换**：[English](README.md) | **简体中文**

**零第三方依赖的本地 OpenAI 兼容多模型自动兜底网关，专为 AI 编程助手（Coding Agents）与自动化流水线打造。**

普通反向代理只在遇到非 200 状态码时切换上游。但在真实的大模型调用中，上游经常返回 **HTTP 200**，紧接着却吐出一个空 SSE 流、流内 `{"error": ...}` 报错、触发突发 429，或者因为请求带图片发给了纯文本免费模型而报 400——直接把跑在半路的 AI 编程助手打断。

`llm-fallback-proxy` 运行在 `127.0.0.1`，仅使用 Python 3.10+ 标准库，就能提供：**提交前 SSE 流式探测（Pre-commit SSE Probing）**、**单上游熔断冷却**、**多模态自动跳过纯文本模型**、**限时免费/套餐重置时间窗保护**，以及**禁止 3xx 重定向防密钥泄露**。

---

## 工作原理

```text
AI 编程助手 / 脚本（OpenCode、Pi、Continue、Cursor、SDK...）
        │  POST /v1/chat/completions  (model: "tier-free")
        ▼
┌────────────────────────────────────────────────────────────────────┐
│                     llm-fallback-proxy (127.0.0.1)                 │
│                                                                    │
│  1. JSON 配置热加载（改错自动保留上一份合法配置，不中断服务）      │
│  2. 跳过不满足条件的上游：                                         │
│     • 已禁用 / 缺少 API Key / 命中 X-Skip-Upstreams 请求头         │
│     • 超过有效期（expires_at）或处于暂停窗（pause_until）          │
│     • 请求含图片且上游标记为 text_only                             │
│     • 处于熔断冷却期（若全部上游都在冷却，自动按原序兜底放行）     │
│  3. 规范化请求参数（strip_reasoning / min_max_tokens / effort）    │
│  4. 发往上游 POST（强制阻断 HTTP 3xx 重定向，回环直连绕过环境代理）│
│  5. 在向客户端提交 HTTP 200 响应头之前先做探测：                   │
│     • SSE 流式：按完整事件缓冲，直到收到正文 / 稳定思考流 / 报错   │
│     • 非流式 JSON：拦截响应体 error 字段与空回复                   │
│  6. 遇到 402/403/429/5xx/空流/流内报错/断流，透明切换下一个上游    │
│  7. 透传流式响应 + 返回 X-Fallback-Winner + 写入 JSONL 审计日志    │
└────────────────────────────────────────────────────────────────────┘
        │                    │                    │
        ▼                    ▼                    ▼
     上游 #1              上游 #2              上游 #3
  （免费 / 促销）       （订阅套餐）         （按量保底）
```

---

## 为什么不用普通反代或重型网关？

| 能力 | 普通 HTTP 反代 | 重型 LLM 网关 | `llm-fallback-proxy` |
|---|---|---|---|
| 运行依赖 | Nginx / Caddy | Docker + 数据库 + Redis + 大量依赖 | **零依赖（纯 Python 3.10+ 标准库）** |
| HTTP 200 空 SSE 流 / 流内 `error` 自动切换 | 不支持 | 往往不完整 | **支持（`probe_stream` 先探后发响应头）** |
| 推理模型 SSE 支持（`reasoning_content` / `reasoning`） | 不支持 | 参差不齐 | **支持（长推理与短推理流均兼容）** |
| 图片请求自动跳过纯文本模型 | 不支持 | 少见 | **支持（递归扫描多模态载荷）** |
| 促销到期 / 套餐重置防误扣费时间窗 | 不支持 | 需手动改 | **支持（`expires_at` / `pause_until`）** |
| 拦截 HTTP 3xx 防止 Bearer Key 泄露 | 需手配 | 参差不齐 | **默认内置（`_NoUpstreamRedirect`）** |
| 配置热加载（无需重启） | 需 reload | 重启或调管理接口 | **改文件自动生效（改错自动回滚）** |

---

## 快速开始

### 1. 克隆或安装

```bash
git clone https://github.com/feiyun260/llm-fallback-proxy.git
cd llm-fallback-proxy

# 方式 A：免安装直接运行
PYTHONPATH=src python3 -m llm_fallback_proxy --validate --config examples/config.minimal.json

# 方式 B：以可编辑模式安装命令行入口
pip install -e .
llm-fallback-proxy --version
```

### 2. 配置环境变量并启动

```bash
export OPENROUTER_API_KEY="sk-or-..."
export OPENAI_API_KEY="your-openai-key"

llm-fallback-proxy init --non-interactive --preset minimal --output config.json
# 免安装时，也可将 examples/config.minimal.json 复制为 config.json。
# 若已执行 pip install -e .：
llm-fallback-proxy --config config.json
# 或免安装直接跑：
PYTHONPATH=src python3 -m llm_fallback_proxy --config config.json
# llm-fallback-proxy v0.1.0 listening on http://127.0.0.1:18791/v1
```

> 说明：`examples/config.minimal.json` 中的付费后备上游 `openai-fallback` 默认为 `enabled: false`，避免照抄示例时意外扣费；需要启用付费兜底时将其改为 `true` 并配置 `OPENAI_API_KEY`。

### 3. 使用 `curl` 验证

```bash
# 查看健康状态、生效路由链和冷却情况（绝不暴露 API Key）
curl -s http://127.0.0.1:18791/health | python3 -m json.tool

# 向逻辑分层发送流式聊天请求
curl -i http://127.0.0.1:18791/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "tier-free",
    "messages": [{"role": "user", "content": "只回复 OK"}],
    "stream": true
  }'
```

查看响应头里的 `X-Fallback-Winner` 即可知道本次请求最终由哪个上游完成。

---

## 接入 AI 编程助手与 SDK

将任意支持 OpenAI 协议的工具接口地址指向 `http://127.0.0.1:18791/v1`，把模型名填为你在配置里定义的分层名（如 `tier-free`、`tier-balanced`、`tier-frontier`）即可。

<details>
<summary>OpenCode（<code>~/.config/opencode/opencode.json</code>）</summary>

```json
{
  "provider": {
    "fallback": {
      "npm": "@ai-sdk/openai-compatible",
      "options": {
        "baseURL": "http://127.0.0.1:18791/v1",
        "apiKey": "local"
      },
      "models": {
        "tier-free": { "name": "Fallback Free Tier" },
        "tier-balanced": { "name": "Fallback Balanced Tier" }
      }
    }
  }
}
```
</details>

<details>
<summary>OpenAI Python SDK</summary>

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:18791/v1", api_key="local")
resp = client.chat.completions.create(
    model="tier-free",
    messages=[{"role": "user", "content": "你好！"}],
)
print(resp.choices[0].message.content)
```
</details>

---

## 配置项速查

完整多级分层模板见 [examples/config.coding-agent.json](examples/config.coding-agent.json)。

### 顶层配置

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `host` | string | `"127.0.0.1"` | 监听地址（修改后需重启；`--validate` 显示配置文件中的值） |
| `port` | int | `18791` | 监听端口（`1..65535`，修改后需重启） |
| `default_tier` | string \| null | `null` | 请求未知模型时的默认回退分层（`null` 或省略时返回 HTTP 400） |
| `audit_log` | string \| null | `null` | 可选的 JSONL 审计日志追加路径 |
| `max_request_bytes` | int | `10485760` | 最大 POST 请求体大小（10 MiB） |
| `max_response_bytes` | int | `16777216` | 非流式上游最大响应体大小（16 MiB） |
| `cooldown.failure_threshold` | int | `3` | 触发熔断冷却的连续失败次数 |
| `cooldown.cooldown_seconds` | number | `180` | 单次冷却时长（秒） |
| `stream_probe.reasoning_lines` | int | `12` | 提前提交所需的连续思考增量事件数 |
| `stream_probe.max_lines` | int | `1500` | 流式探测与单事件最大行数上限 |
| `stream_probe.max_line_bytes` | int | `262144` | 单行 SSE 最大字节数（256 KiB） |
| `stream_probe.max_buffer_bytes` | int | `2097152` | 探测缓冲与单事件最大字节数（2 MiB） |
| `upstreams` | object | 必填 | 上游名称到上游配置的映射 |
| `tiers` | object | 必填 | 逻辑分层名到有序上游列表的映射 |

### 单个上游配置

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `url` | string | 必填 | 上游完整的 HTTP(S) chat completions 接口地址 |
| `model` | string | 必填 | 发往上游时的真实模型 ID |
| `api_key` | string | `""` | 支持 `${ENV_VAR}` 占位符；环境变量未设置时自动标记为缺 Key 并跳过（`skipped_missing_key`） |
| `requires_key` | bool | `bool(api_key)` | 缺 Key 时直接跳过，绝不发出空的 `Bearer` 请求头 |
| `headers` | object | `{}` | 额外请求头（值同样支持 `${ENV_VAR}`，自动拒绝保留 hop-by-hop 头） |
| `timeout` | number | `45` | 上游 HTTP 超时时间（秒） |
| `enabled` | bool | `true` | 快速开关某个上游，无需从分层里删除 |
| `text_only` | bool | `false` | 请求含 `image_url` / `input_image` / `image` / `data:image` 时自动跳过 |
| `expires_at` | ISO-8601 | `null` | 带时区的到期时间（`now >= expires_at` 永久跳过，记 `skipped_expired`） |
| `pause_until` | ISO-8601 | `null` | 带时区的暂停截止时间（`now < pause_until` 临时跳过，记 `skipped_paused`） |
| `strip_reasoning` | bool | `false` | 剥离 `reasoning` 与 `reasoning_effort` 字段，适配不支持思考参数的上游 |
| `min_max_tokens` | int | `null` | 将过低的 `max_tokens` / `max_completion_tokens` 抬升至该下限 |
| `min_reasoning_effort` | string | `null` | 将 `"none"` / `"minimal"` 思考强度自动抬升至指定档位（如 `"low"`） |
| `allow_insecure_http` | bool | `false` | 允许向非回环地址的明文 `http://` 上游发送请求时必须显式设为 `true` |

---

## 配置向导与上游诊断

```bash
llm-fallback-proxy init
llm-fallback-proxy init --non-interactive --preset coding-agent --output config.json
llm-fallback-proxy --config config.json --doctor --doctor-timeout 10 --json
```

`init` 会询问监听地址与端口、预设、是否启用 JSONL 审计日志及输出位置。两个预设都用 `${ENV_VAR}` 占位符引用密钥。`minimal` 提供 `tier-free`，`coding-agent` 增加 `tier-balanced` 和 `tier-frontier`。需要付费上游时请手动启用。覆盖已有文件须加 `--force`。

`--validate` 离线检查配置。`--doctor` 并发向符合条件的上游发送 `max_tokens=1` 的最小非流式探测（仍遵守上游配置的 token 下限）。探测可能消耗服务商额度，但不会影响运行时冷却状态。超时参数以秒为单位，作用于每次探测的套接字操作。省略 `--json` 可查看表格。每个已配置分层都有至少一个探测成功的上游时，退出码为 `0`，否则为 `1`。

## 调试与观测

### 状态面板

启动代理后打开 `http://127.0.0.1:18791/ui` 或 `/`。面板无需联网加载资源，每 5 秒刷新，展示路由链、上游可用与冷却状态，以及最近 50 条已完成路由的请求。`GET /api/recent` 返回 `requests` 数组，按从旧到新排列。记录只保存在内存中，关闭磁盘审计也可查看，重启后清空。面板展示路由状态，如需主动探测上游，请运行 `--doctor`。

![llm-fallback-proxy 本地状态面板](docs/assets/dashboard.png)

- **`GET /health`**：查看生效路由链、每个上游的实时状态（`enabled`、`has_key`、`expired`、`paused`、`cooling`、`failures`、`cooldown_remaining_s`）以及热加载错误（`config_reload_error`），严禁输出任何密钥。
- **`GET /v1/models`**：以 OpenAI 兼容格式返回已配置的逻辑分层列表。
- **`X-Skip-Upstreams` 请求头**：用逗号分隔上游名或目标模型名，在单次请求里临时跳过它们，方便灰度调试与演练降级链。
- **`X-Fallback-Winner` 响应头**：在每次成功的 `/v1/chat/completions`（`200`）响应上返回最终命中的上游名称。
- **JSONL 审计日志**：记录时间戳、解析后实际使用的分层（`requested`）、命中上游、是否发生兜底切换（`fallback_used`，全失败时为 `false`）、总耗时、命中尝试的首字耗时（`attempt_first_token_ms`）及每次尝试的状态与耗时。

---

## 安全设计

- **默认本机回环 + 跨站防护**：默认只绑定 `127.0.0.1`，绑定回环地址时，`Host` 必须指向回环地址且端口匹配。浏览器 `Origin` 必须使用 HTTP(S)、回环地址并显式指定代理端口；不符合时返回 `403`。面向本机单用户设计；如需暴露给局域网或公网，请在前方加带鉴权的反向代理。
- **默认强制 HTTPS**：非回环远端禁止明文 `http://` 上游，除非显式配置 `allow_insecure_http: true`；对本机回环上游自动绕过环境变量 `HTTP_PROXY`，避免本地凭据误发给外部代理。
- **禁止跟随 3xx 重定向**：上游返回 `301`/`302`/`307`/`308` 一律阻断并触发兜底切换，防止 `Authorization: Bearer ...` 泄露给第三方主机或从 HTTPS 降级为明文 HTTP。
- **凭据保护**：`/health`、`/ui`、`/api/recent`、`/v1/models`、502 失败汇总、命令行诊断与审计日志均省略 API Key 和 `Authorization` 请求头。
- **严格配置校验与安全热加载**：拒绝未知字段（防止把 `expires_at` 拼错后静默失效）、控制字符、保留头、URL 内嵌凭据与非有限 JSON 数值；热加载文件损坏时自动维持上一份合法配置。

---

## 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](LICENSE)
