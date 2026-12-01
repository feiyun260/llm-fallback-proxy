# llm-fallback-proxy

[![CI](https://github.com/feiyun260/llm-fallback-proxy/actions/workflows/ci.yml/badge.svg)](https://github.com/feiyun260/llm-fallback-proxy/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![零依赖](https://img.shields.io/badge/%E4%BE%9D%E8%B5%96-%E9%9B%B6%E7%AC%AC%E4%B8%89%E6%96%B9%E4%BE%9D%E8%B5%96-brightgreen.svg)](#)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

[English](README.md) | 简体中文

**零第三方依赖的本地 OpenAI 兼容多模型自动兜底网关，专为 AI 编程助手（Coding Agents）与自动化流水线打造。**

普通反向代理只在遇到非 200 状态码时切换上游，但在真实的大模型调用中，上游经常返回 **HTTP 200**，接着却吐出一个空 SSE 流、流内 `{"error": ...}` 报错、或因图片输入发给了纯文本免费模型而报 400——直接把跑在半路的 AI 编程助手打断。

`llm-fallback-proxy` 运行在 `127.0.0.1`，仅靠 Python 3.10+ 标准库即可提供：**流式先探针再提交（SSE Stream Probing）**、**并发安全熔断冷却**、**多模态自动跳过纯文本模型**、**限时免费/套餐重置时间窗保护**，以及**禁止 3xx 重定向防密钥泄露**。

---

## 核心特性

- **零依赖开箱即用**：纯 Python 3.10+ 标准库，不需要 Docker、Redis、数据库或任何 `pip` 第三方依赖。
- **真正的 SSE 流式探测与无缝切换**：在收到首条有效正文 / `tool_calls` 或稳定思考增量（`reasoning` / `reasoning_content`）之前先缓冲，遇到空流、流内报错、429/402/403/5xx 时，**在给客户端发响应头前透明切换到下一个上游**。
- **熔断冷却状态机**：单个上游连续失败达到阈值后自动冷却一段时间，避免反复撞墙；若整条链所有上游都处于冷却期，自动按原序兜底放行，防止雪崩。
- **多模态能力感知跳过**：递归检测请求体里的 `image_url` / `input_image` / `image` / `data:image`，自动跳过标记为 `text_only: true` 的纯文本上游。
- **时间窗防扣费保护**：
  - `expires_at`：限时免费活动到期后自动永久跳过，防止到期偷偷按量扣费。
  - `pause_until`：套餐额度重置前临时跳过，保护按量钱包余额。
- **配置热加载（原子回滚）**：修改 JSON 配置自动生效；若改错语法，自动保留上一份合法配置并在 `/health` 暴露错误原因，不中断服务。
- **安全防线**：默认绑定本机回环并拒绝跨站浏览器 `Origin` 请求（403）；非回环远端默认要求 HTTPS；禁止 3xx 重定向防止 `Bearer Key` 泄露；严格拒绝未知配置键防拼错失效；`/health`、`/v1/models`、报错响应与 JSONL 审计日志严格不输出任何 API Key。

---

## 快速开始

```bash
git clone https://github.com/feiyun260/llm-fallback-proxy.git
cd llm-fallback-proxy

# 1. 校验示例配置（不启动服务）
PYTHONPATH=src python3 -m llm_fallback_proxy --validate --config examples/config.minimal.json

# 2. 设置环境变量并启动
export OPENROUTER_API_KEY="sk-or-..."
export OPENAI_API_KEY="sk-..."
cp examples/config.minimal.json config.json
PYTHONPATH=src python3 -m llm_fallback_proxy --config config.json
```

或使用 `pip install -e .` 安装后直接运行 `llm-fallback-proxy --config config.json`。

### 验证与观测

```bash
# 查看健康状态、路由链展开和冷却情况（绝不输出密钥）
curl -s http://127.0.0.1:18791/health | python3 -m json.tool

# 流式调用（查看响应头 X-Fallback-Winner 确认最终命中的上游）
curl -i http://127.0.0.1:18791/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"tier-free","messages":[{"role":"user","content":"只回复 OK"}],"stream":true}'
```

更多多级路由、参数兼容（`strip_reasoning` / `min_max_tokens` / `min_reasoning_effort`）及客户端接入方式，请参考 [examples/config.coding-agent.json](examples/config.coding-agent.json) 与 [README.md](README.md)。

---

## 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## 开源协议

[MIT](LICENSE)
