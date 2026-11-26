# inferdiff-chaos

[![CI](https://github.com/ApacheWang/inferdiff-chaos/actions/workflows/ci.yml/badge.svg)](https://github.com/ApacheWang/inferdiff-chaos/actions/workflows/ci.yml)

[English](#english) · [简体中文](#简体中文)

## English

`inferdiff-chaos` is a programmable local mock server for testing LLM SDKs, agents, and gateways. It serves deterministic fixtures over OpenAI Chat Completions and Responses, Anthropic Messages, and Gemini SSE. Run a clean stream, inject a protocol fault, or switch scenarios while `inferdiff doctor` demos and test suites use the same server. Python 3.11 or later is the only runtime requirement. All responses are generated locally without a GPU or API key.

### Run locally

```sh
python -m pip install .
inferdiff-chaos --port 8787 --scenario honest
```

Point an OpenAI client at `http://127.0.0.1:8787/v1` and use model `inferdiff-chaos`. If the client requires a key, use any placeholder such as `local`. For Anthropic, use the server origin as the SDK base URL and send requests to `/v1/messages`. For Gemini, send requests to `/v1beta/models/inferdiff-chaos:streamGenerateContent?alt=sse`.

```sh
inferdiff doctor http://127.0.0.1:8787/v1 --api-key local --profile full
# Additional probes in inferdiff v0.2
inferdiff doctor http://127.0.0.1:8787 --api-key local --protocol anthropic
inferdiff doctor http://127.0.0.1:8787 --api-key local --protocol gemini
```

The `honest` preset yields Grade A+ on the full OpenAI profile. It reports a token cap truthfully: for example, a clipped tool call ends with Chat Completions `length` or Responses `response.incomplete`.

### Switch scenarios

Open [the local Chaos Control Panel](http://127.0.0.1:8787/_chaos/) to switch presets, toggle faults, watch the inference request count, and copy `inferdiff doctor` commands for the running server. The panel works offline in English and Simplified Chinese. Use your server's port if it differs from `8787`.

```sh
curl http://127.0.0.1:8787/health
curl http://127.0.0.1:8787/_chaos/scenarios
curl -X POST http://127.0.0.1:8787/_chaos/scenario \
  -H 'Content-Type: application/json' \
  -d '{"scenario":"c1-chat-lie","faults":["c4-missing-usage"]}'
inferdiff doctor http://127.0.0.1:8787/v1 --api-key local --profile full
```

The switch applies to new inference requests. Each stream keeps the scenario it started with. The `faults` field accepts a list of names or a CSV string. Omit it to use the preset alone, or post `{"scenario":"honest"}` to clear all faults. At startup, use `--fault c1-chat-lie,c4-missing-usage` to add faults to the selected preset.

The CLI defaults to `127.0.0.1:8787` and accepts `--host`, `--port`, `--scenario`, `--fault`, `--model`, `--ttft-ms`, `--token-delay-ms`, and `--version`. Use port `0` to let the OS choose a free port. `--model` overrides the advertised and returned model ID. The first SSE event has no artificial delay by default and subsequent events are paced at 15 ms. The fake-stream preset uses a single write after 350 ms by default, or about 406 ms on Windows with a 15.625 ms clock tick. Access logging is disabled, including for requests with authentication headers. The control endpoints accept unauthenticated requests.

| Preset or fault | Wire behavior |
| --- | --- |
| `honest` | Truthful terminal events, tool fragments, and usage across all protocols |
| `c1-responses-lie` | Clipped Responses tool arguments with `status: "completed"` and no `arguments.done`. Chat truthfully reports `length`. |
| `c1-chat-lie` | Clipped Chat tool arguments with `finish_reason: "stop"` |
| `c2-reasoning-starved` | Reasoning consumes the budget, then Chat reports `stop` with no visible answer |
| `c4-missing-usage` | Chat omits the trailing usage chunk for `stream_options.include_usage`. Requests with `ignore_eos: true` keep their fixed-budget accounting. |
| `c5-tool-index-collision` | Two parallel Chat tool calls both start at index `0` |
| `c6-utf8-corruption` | Chat emits a Unicode replacement character and drops an emoji |
| `c7-fake-stream` | Delays SSE and flushes the complete stream at once |
| `c8-model-swap` | Alternates the Chat model and system fingerprint between seeded requests |
| `c9-anthropic-lie` | Anthropic clips tool input JSON and reports `end_turn` |
| `c10-gemini-lie` | Gemini clips text and reports `STOP` at the token cap |
| `all-breaches` | Applies every fault where the request activates it |

Faults apply to matching requests. For example, run the C5 probe or send a request for parallel tools to see the index collision. The C7 timing fault applies across providers.

### Verify the source checkout

Run the suite with `inferdiff` installed (or on `PYTHONPATH`). The selected Python environment needs `pip` and `setuptools >= 77.0.3` for the offline wheel build and install test. The suite uses local sockets and the actual `inferdiff` probes.

```sh
PYTHONPATH=src python -W error -m unittest discover -s tests -v
```

To verify against a local checkout of `inferdiff`, include its `src` directory on `PYTHONPATH` (colon-separated on Linux/macOS, semicolon-separated on Windows).

## 简体中文

`inferdiff-chaos` 是一个可编程的本地模拟服务，用于测试 LLM SDK、智能体和网关。它以固定的测试数据模拟 OpenAI Chat Completions、Responses、Anthropic Messages 和 Gemini SSE。可以先运行正常流，再动态注入协议故障，在同一个地址上运行自动化测试或演示 `inferdiff doctor`。运行环境只需 Python 3.11 或更高版本，无需 GPU 或 API 密钥。

### 本地运行

```sh
python -m pip install .
inferdiff-chaos --port 8787 --scenario honest
```

OpenAI 客户端的基地址为 `http://127.0.0.1:8787/v1`，模型名为 `inferdiff-chaos`。如果客户端要求填写密钥，可使用 `local` 等任意占位值。Anthropic Messages 使用服务根地址，接口路径为 `/v1/messages`。Gemini SSE 接口路径为 `/v1beta/models/inferdiff-chaos:streamGenerateContent?alt=sse`。

```sh
inferdiff doctor http://127.0.0.1:8787/v1 --api-key local --profile full
# inferdiff v0.2 可额外检测 Anthropic 和 Gemini
inferdiff doctor http://127.0.0.1:8787 --api-key local --protocol anthropic
inferdiff doctor http://127.0.0.1:8787 --api-key local --protocol gemini
```

`honest` 场景在完整的 OpenAI 检查中获得 A+。达到 token 上限时，模拟服务会如实报告状态。例如，工具调用被截断时，Chat Completions 返回 `length`，Responses 发出 `response.incomplete`。

### 运行时切换场景

打开[本地故障控制面板](http://127.0.0.1:8787/_chaos/)，即可切换预设、启停故障、查看推理请求计数，并复制适用于当前服务的 `inferdiff doctor` 命令。面板支持中英文，可离线使用。如果服务使用其他端口，请替换 `8787`。

```sh
curl http://127.0.0.1:8787/health
curl http://127.0.0.1:8787/_chaos/scenarios
curl -X POST http://127.0.0.1:8787/_chaos/scenario \
  -H 'Content-Type: application/json' \
  -d '{"scenario":"c1-chat-lie","faults":["c4-missing-usage"]}'
```

切换只影响后续请求，正在传输的请求会继续使用开始时的配置。`faults` 支持故障名列表或逗号分隔的字符串。省略该字段时只启用场景自带的故障，发送 `{"scenario":"honest"}` 即可清除全部故障。也可在启动时用 `--fault c1-chat-lie,c4-missing-usage` 叠加故障。

CLI 默认监听 `127.0.0.1:8787`，支持 `--host`、`--port`、`--scenario`、`--fault`、`--model`、`--ttft-ms`、`--token-delay-ms` 和 `--version`。端口设为 `0` 时由操作系统分配空闲端口。`--model` 会覆盖模型列表和推理响应中的模型名。默认首个 SSE 事件无额外等待，后续事件间隔 15 毫秒。假流式场景默认等待 350 毫秒，再一次性发出事件。在时钟粒度为 15.625 毫秒的 Windows 环境中，等待时间约为 406 毫秒。服务关闭访问日志，不记录认证请求头。控制接口无需认证。

| 场景或故障 | 表现 |
| --- | --- |
| `honest` | 如实报告结束状态、工具参数分片和 token 用量 |
| `c1-responses-lie` | Responses 工具参数截断却报告 `completed`，并省略 `arguments.done`。Chat 仍如实报告 `length`。 |
| `c1-chat-lie` | Chat 工具参数截断却报告 `stop` |
| `c2-reasoning-starved` | 推理耗尽预算，无可见回答，Chat 却报告 `stop` |
| `c4-missing-usage` | Chat 在请求 `include_usage` 时省略尾部用量事件。`ignore_eos: true` 的请求仍会收到固定预算的用量统计。 |
| `c5-tool-index-collision` | 两个并行 Chat 工具调用都使用索引 `0` |
| `c6-utf8-corruption` | Chat 返回 Unicode 替换字符并丢失一个表情符号 |
| `c7-fake-stream` | 等待后一次性发出所有 SSE 事件 |
| `c8-model-swap` | 带 seed 的 Chat 请求轮换返回的模型名及系统指纹 |
| `c9-anthropic-lie` | Anthropic 工具输入 JSON 截断却报告 `end_turn` |
| `c10-gemini-lie` | Gemini 文本达到上限被截断却报告 `STOP` |
| `all-breaches` | 叠加全部故障，由符合条件的请求触发 |

### 验证源码

按[上面的命令](#verify-the-source-checkout)，在 `PYTHONPATH` 中依次使用两个 inferdiff 版本的源码路径，然后分别运行 `python -W error -m unittest discover -s tests -v`。测试使用本地 HTTP 服务和真实的 inferdiff 探针。离线构建并安装 wheel 的测试需要预先提供 pip 和 setuptools 77.0.3 或更高版本。
