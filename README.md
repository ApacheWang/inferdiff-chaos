# inferdiff-chaos

[![CI](https://github.com/ApacheWang/inferdiff-chaos/actions/workflows/ci.yml/badge.svg)](https://github.com/ApacheWang/inferdiff-chaos/actions/workflows/ci.yml)

[English](#english) · [简体中文](#简体中文)

## English

`inferdiff-chaos` is a programmable local mock server for testing LLM SDKs, agents, and gateways. It serves deterministic fixtures and replays recorded SSE for OpenAI Chat Completions and Responses, Anthropic Messages, and Gemini. Use it to exercise `inferdiff doctor`, `inferdiff proxy --fallback-url`, and client retry logic. Python 3.11 or later is the only runtime requirement. A GPU and API key are unnecessary.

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

The CLI defaults to `127.0.0.1:8787`. Use port `0` to let the OS choose a free port. `--model` overrides the advertised model ID and the model ID in synthetic responses. The default delay before the first SSE event is 0 ms, or 450 ms with `slow-ttft`. Set `--ttft-ms` to override it. Later events have a 15 ms default interval, configurable with `--token-delay-ms`. The fake-stream preset batches events after at least 350 ms, with an adjustment for coarse clocks. Access logging is disabled. The control endpoints accept unauthenticated requests.

| Preset or fault | Wire behavior |
| --- | --- |
| `honest` | Truthful terminal events, tool fragments, and usage across all protocols |
| `c1-responses-lie` | Clipped Responses tool arguments with `status: "completed"` and no `arguments.done`. Chat truthfully reports `length`. |
| `c1-chat-lie` | Clipped Chat tool arguments with `finish_reason: "stop"` |
| `c2-reasoning-starved` | Reasoning consumes the budget, then Chat reports `stop` with no visible answer |
| `c3-ignore-eos-early-stop` | OpenAI stops after 8 tokens when `ignore_eos: true` and the fixed token budget exceeds 8. Chat reports `stop` and 8 completion tokens when usage is requested. |
| `c4-missing-usage` | Chat omits the trailing usage chunk for `stream_options.include_usage`. Requests with `ignore_eos: true` keep their fixed-budget accounting. |
| `c5-tool-index-collision` | Two parallel Chat tool calls both start at index `0` |
| `c6-utf8-corruption` | Chat emits a Unicode replacement character and drops an emoji |
| `c7-fake-stream` | Delays SSE and flushes the complete stream at once |
| `c8-model-swap` | Alternates the Chat model and system fingerprint between seeded requests |
| `c9-anthropic-lie` | Anthropic clips tool input JSON and reports `end_turn` |
| `c10-gemini-lie` | Gemini clips text and reports `STOP` at the token cap |
| `http-503-overload` | Inference requests receive `503 Service Unavailable` with a JSON error before streaming |
| `http-429-rate-limit` | Inference requests receive `429 Too Many Requests` with a JSON error and `Retry-After: 1` |
| `midstream-drop` | Sends two SSE events, then closes the connection without a terminal event |
| `slow-ttft` | Delays the first SSE event by 450 ms by default, then sends the remaining events incrementally |
| `all-breaches` | Combines the original v0.1 protocol faults on matching requests |

Faults apply to matching requests. For example, run the C5 probe or send a request for parallel tools to see the index collision. The C7 timing fault applies across providers.

### Test proxy failover

Start the two mock upstreams and the inferdiff v0.2 proxy in separate terminals.

```sh
inferdiff-chaos --port 8787 --scenario http-503-overload
inferdiff-chaos --port 8788 --scenario honest
inferdiff proxy --port 8789 --upstream http://127.0.0.1:8787 --fallback-url http://127.0.0.1:8788
```

```sh
curl -i -N http://127.0.0.1:8789/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"inferdiff-chaos","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

The healthy stream comes from the fallback and carries `X-Inferdiff-Upstream: fallback`. Switch the primary to `midstream-drop` to exercise a failure after the proxy has started sending the primary response.

### Replay a recorded stream

Pass an SSE capture written by `inferdiff record`, `inferdiff doctor --save-dir`, or `inferdiff proxy --save-dir`.

```sh
inferdiff-chaos --port 8787 --replay capture.trace.jsonl --speed 0
```

Each JSON POST to the capture's inference route starts the same stream from the beginning. Use `/v1/chat/completions`, `/v1/responses`, `/v1/messages`, or the recorded Gemini model and API version with `:streamGenerateContent?alt=sse`. For Gemini model discovery, start the replay server with `--model` set to the recorded model. Other inference routes return 404. Replay sends the saved wire bytes, including any terminal SSE events. Replay takes precedence over the synthetic scenarios.

`--speed 1.0` (the default) uses the recorded first-event and inter-event delays. `--speed 2.0` halves those delays, and `--speed 0` sends the frames immediately. Replay ignores recorded request headers and query parameters. If a frame reflects a request credential present in the file, the server rejects the capture at startup. Review captured outputs before sharing them, since replay serves the recorded response contents.

### Verify the source checkout

Run the suite with `inferdiff` installed (or on `PYTHONPATH`). The selected Python environment needs `pip` and `setuptools >= 77.0.3` for the offline wheel build and install test. The suite uses local sockets and the actual `inferdiff` probes.

```sh
PYTHONPATH=src python -W error -m unittest discover -s tests -v
```

To verify against a local checkout of `inferdiff`, include its `src` directory on `PYTHONPATH` (colon-separated on Linux/macOS, semicolon-separated on Windows).

## 简体中文

`inferdiff-chaos` 是一个可编程的本地模拟服务，用于测试 LLM SDK、智能体和网关。它支持 OpenAI Chat Completions、Responses、Anthropic Messages 和 Gemini，可生成固定测试流，也可回放已录制的 SSE。可用它测试 `inferdiff doctor`、`inferdiff proxy --fallback-url` 和客户端重试逻辑。运行环境只需 Python 3.11 或更高版本，无需 GPU 或 API 密钥。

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

CLI 默认监听 `127.0.0.1:8787`。端口设为 `0` 时由操作系统分配空闲端口。`--model` 会覆盖模型列表和模拟响应中的模型名。首个 SSE 事件默认无额外等待，`slow-ttft` 场景默认等待 450 毫秒，可用 `--ttft-ms` 覆盖。后续事件间隔默认 15 毫秒，可用 `--token-delay-ms` 调整。假流式场景至少等待 350 毫秒，再一次性发出事件，计时精度较低时会延长等待。服务关闭访问日志。控制接口无需认证。

| 场景或故障 | 表现 |
| --- | --- |
| `honest` | 如实报告结束状态、工具参数分片和 token 用量 |
| `c1-responses-lie` | Responses 工具参数截断却报告 `completed`，并省略 `arguments.done`。Chat 仍如实报告 `length`。 |
| `c1-chat-lie` | Chat 工具参数截断却报告 `stop` |
| `c2-reasoning-starved` | 推理耗尽预算，无可见回答，Chat 却报告 `stop` |
| `c3-ignore-eos-early-stop` | OpenAI 在 `ignore_eos: true` 且固定预算超过 8 个 token 时提前结束。Chat 报告 `stop`，请求用量统计时返回 8 个补全 token。 |
| `c4-missing-usage` | Chat 在请求 `include_usage` 时省略尾部用量事件。`ignore_eos: true` 的请求仍会收到固定预算的用量统计。 |
| `c5-tool-index-collision` | 两个并行 Chat 工具调用都使用索引 `0` |
| `c6-utf8-corruption` | Chat 返回 Unicode 替换字符并丢失一个表情符号 |
| `c7-fake-stream` | 等待后一次性发出所有 SSE 事件 |
| `c8-model-swap` | 带 seed 的 Chat 请求轮换返回的模型名及系统指纹 |
| `c9-anthropic-lie` | Anthropic 工具输入 JSON 截断却报告 `end_turn` |
| `c10-gemini-lie` | Gemini 文本达到上限被截断却报告 `STOP` |
| `http-503-overload` | 推理请求在开始流式传输前收到 HTTP 503 和 JSON 错误 |
| `http-429-rate-limit` | 推理请求收到 HTTP 429、JSON 错误和 `Retry-After: 1` |
| `midstream-drop` | 发出两个 SSE 事件后关闭连接，省略终止事件 |
| `slow-ttft` | 首个 SSE 事件默认延迟 450 毫秒，之后逐条发出事件 |
| `all-breaches` | 对符合条件的请求叠加 v0.1 中的协议故障 |

### 测试代理故障转移

按[上面的命令](#test-proxy-failover)在三个终端中启动 503 主服务、正常备用服务和 inferdiff v0.2 代理，然后向代理发送流式请求。代理切换到备用服务后，响应头会包含 `X-Inferdiff-Upstream: fallback`。将主服务切换为 `midstream-drop`，可以测试代理开始转发主服务响应后连接中断的情况。

### 回放录制的流

可使用 `inferdiff record`、`inferdiff doctor --save-dir` 或 `inferdiff proxy --save-dir` 生成的 SSE 录制文件。

```sh
inferdiff-chaos --port 8787 --replay capture.trace.jsonl --speed 0
```

每次向匹配的接口发送 JSON POST 请求，都会从头回放录制的流。OpenAI 和 Anthropic 分别使用 `/v1/chat/completions`、`/v1/responses` 和 `/v1/messages`。Gemini 使用录制时的模型名和 API 版本，方法为 `:streamGenerateContent?alt=sse`。如果客户端会查询 Gemini 模型列表，请在启动回放服务时用 `--model` 指定录制时的模型名。其他推理接口返回 404。回放按原始字节发送录制帧，包括已录制的 SSE 终止事件。回放优先于模拟场景。

默认的 `--speed 1.0` 保留首帧延迟和帧间隔，`--speed 2.0` 将延迟减半，`--speed 0` 立即发送。回放忽略原请求头和查询参数。如果录制文件中的请求凭据出现在响应帧中，服务会在启动时拒绝加载该文件。回放会发送录制的响应内容，分享文件前请检查其中的数据。

### 验证源码

按[上面的命令](#verify-the-source-checkout)，在 `PYTHONPATH` 中依次使用两个 inferdiff 版本的源码路径，然后分别运行 `python -W error -m unittest discover -s tests -v`。测试使用本地 HTTP 服务和真实的 inferdiff 探针。离线构建并安装 wheel 的测试需要预先提供 pip 和 setuptools 77.0.3 或更高版本。
