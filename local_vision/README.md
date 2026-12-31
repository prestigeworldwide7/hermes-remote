# Opt-in local vision endpoint (macOS)

Worker URL: `http://127.0.0.1:8080/v1/chat/completions`. Model: `desktop-vision`. No API key. No service is installed. Leave the worker’s ownership, consent and human-approval checks enabled. This model is **not** an authority on whether an action is safe or a task is complete.

From `~/Projects/desktop-remote`:

```sh
python3 -B local_vision/runner.py fetch  # explicit download; skips verified cached files
python3 -B local_vision/test_contract.py
python3 -B local_vision/smoke.py         # starts/stops its own server, uses generated tiles only
python3 -B local_vision/runner.py serve  # optional foreground run; Ctrl-C to stop
```

For an existing worker configuration, use `--endpoint http://127.0.0.1:8080/v1/chat/completions --model desktop-vision`. Do not start another worker to test the model. `serve --port PORT` is available if needed. To keep the endpoint off ports that other local services own, list them in `HERMES_LOCAL_VISION_RESERVED_PORTS` (comma-separated); those ports are refused. Nothing changes worker defaults, sends input events, or accesses a desktop or control socket.

## Runtime and boundaries

- Needs a [llama.cpp](https://github.com/ggml-org/llama.cpp) `llama-server` binary built with multimodal support: set `HERMES_LOCAL_VISION_ENGINE` to its path, or put it on `PATH`. A named binary that is missing is an error; nothing else is run in its place. Tested with llama.cpp at upstream commit `e6d624b`. The endpoint starts its own process and never touches a server or model you already run. Requires Python 3.9+ and `/usr/bin/sandbox-exec`. No pip, system packages, launch job, or Metal allocation needed. One CPU slot, 4 threads, 4096-token context.
- `fetch` retrieves two SHA-256-pinned files from [ggml-org/SmolVLM-500M-Instruct-GGUF, fixed revision](https://huggingface.co/ggml-org/SmolVLM-500M-Instruct-GGUF/tree/72e986006ef53e37cdd3f6d4241c90b0f01df376): Q8_0 weights and matching vision projector, **545,590,272 bytes** combined, under `~/.cache/desktop-remote/local-vision/`. Serving requires the verified cache; it never downloads. Remove that cache directory when the endpoint is stopped to reclaim the space.
- The front end accepts a numeric loopback Host only and rejects browser Origin headers. It has no general proxy route. The inference backend listens on a private UNIX socket and macOS denies new outbound connections from that process. The adapter accepts inline PNG/JPEG only; it does not fetch image URLs or read image paths. No request or response bodies are logged. Local processes are trusted; this is not an authenticated multi-user service. Never tunnel it.
- Supported chat subset: `stream:false`, optional system message, one user message containing one text part and one inline image, `tool_choice:"required"`, one non-parallel function call. Supply up to eight function tools with object arguments; worker schemas including nested `oneOf` are supported. Unrelated OpenAI features are not implemented.
- SmolVLM’s stock template emits text rather than native tool calls. The adapter passes the function choices and argument schemas to llama.cpp as a constrained JSON response format. It returns only a completed, parsed, validated **model-generated** name and arguments; malformed or truncated inference produces HTTP 502, not a synthetic action. It does not execute tools.

## Verification and limit

`smoke.py` checks `/props` for `vision:true`, the model alias, and two actual non-streaming calls with identical instructions and choices. Changing only the generated rectangular tile from blue to red changed `report_color`’s argument from `blue` to `red`. Both returned exactly one function call with `finish_reason:"tool_calls"`. The smoke test sends no screenshots and runs no worker.

A separate synthetic `agent_worker.Model.ask` check passed the worker’s actual three-tool schema and decision parser, returning `finish`. Its summary repeated the task rather than naming the color. **The endpoint and simple visual discrimination are verified; reliable interpretation of desktop tasks is not.** Reject uncertain proposals; do not use this result to relax human review.
