# EffortPilot

[中文文档](README.md) · [MIT](LICENSE)

EffortPilot selects reasoning effort per request using the latest user task, relative model cost and supported effort levels. It runs locally, makes no extra classification calls and keeps your chosen model.

| Environment | Setup |
| --- | --- |
| Windows Codex with a custom HTTP Responses provider | Run `install-codex.cmd` once and reopen Codex. Run `restore-codex.cmd` to disconnect. |
| Open WebUI | Import the [single-file Filter](integrations/openwebui/effortpilot_filter.py), enable and assign to compatible models. |
| Python 3.11+ | Run `python -m pip install .` from this repo and instrument your existing client. |
| Other compatible clients | Use the optional loopback proxy and change the client's base URL once. |

## Python and compatible API clients

```python
from effortpilot import Router
from effortpilot.sdk import instrument

router = Router(models={"my-model": {"levels": ["low", "medium", "high"], "multiplier": 2}})
print(router.decide("Diagnose a deadlock", "my-model").effort)
# instrument(existing_openai_client, router)
```

The SDK adapter wraps `responses.create()` and `chat.completions.create()` on a single sync or asyncio client. It preserves explicit effort unless you set `override=True`. Use `uninstrument(client)` to undo it.

```sh
python -m effortpilot decide "Translate this: hello" --multiplier 1
python -m effortpilot serve --config examples/effortpilot.toml --upstream https://api.openai.com/v1
```

Use `http://127.0.0.1:8765/v1` with your existing authentication. Add `--override` for clients that always set effort. Omit the upstream to run a preview only. The proxy supports JSON requests up to 8 MiB with Content-Length and SSE responses. No WebSocket transport. Use it only on a trusted single-user machine. It forwards prompts and authorization to your configured upstream, without logging them.

The proxy can discover supported levels when a client sends `GET /v1/models` through it and the upstream response explicitly lists those levels. A list of model IDs alone is insufficient. Requests without known levels or user text and requests using persistent reasoning skip automatic routing.

## Codex on Windows · 0.2.1

You'll need Python 3.11+ with `pythonw.exe` and a custom provider in Codex `config.toml` with a `base_url` and the HTTP Responses API. The installer doesn't support built-in ChatGPT sign-in alone, WebSocket providers or custom query parameters.

- **First install.** Run `install-codex.cmd` or `python -m effortpilot codex install` from the repository. The installer backs up your configuration, checks the local service, points the active provider at it and adds a per-user startup shortcut.
- **Existing installation.** Run `python -m effortpilot codex upgrade` from the updated source directory to replace the installed runtime and restart the service. Your original backup and startup shortcut stay in place.
- **After either step, fully quit and reopen Codex.** Keep your original upstream, such as CC Switch, running. EffortPilot starts automatically when you sign in to Windows.

### Reading the status strip

If `model_catalog_json` already points to a local catalog containing the current model, EffortPilot directs Codex to a separate copy. The native menu adds “自动” (automatic) to that model's name and filters effort choices. If the preset level is unavailable, the integration may also adjust `model_reasoning_effort`. The original catalog stays intact. Restart Codex to reload menu changes. Routing also works without a local catalog.

The native dropdown can't track individual requests in real time. Look for the strip at the top of the active Codex desktop window. It hides when space is tight or the pointer approaches it.

Start a prompt with `[effort=high]` or `Use the highest reasoning effort to check this design` to specify a level. Use `[effort=auto]` to ignore a client or model preference for that request. You can set `preferred_effort = "medium"` under a model in `effortpilot.toml` and restart the service with `upgrade-codex.cmd`.

For the configured Codex model, a prompt directive takes priority, followed by a recognizable client selection, a model preference, then automatic scoring. An available client level that differs from both the original and the managed preset is treated as a selection. Codex sends no separate signal for selecting the preset itself. Use a directive when you need to force that level. Unavailable preferences fall back to the closest level at or below the target, or the lowest available if all are higher.

| Strip label | Meaning |
| --- | --- |
| 自动 · 已验证 N/M 档 | The upstream has confirmed N out of M candidate levels. |
| 已选 / 回报 | Selected and upstream-reported levels. An arrow shows a change from the preference or request. These fields cannot independently measure computation inside the provider. |
| Token | Input plus output tokens for one request. A single turn can trigger several requests. |
| CC Switch / 估算 | A uniquely matched CC Switch cost record or an estimate based on local rates and usage. Both are in USD. Check your provider's bill for final charges. |

Usage and cost are **per request**. Missing data is marked unknown. Run `python -m effortpilot codex status` to check the connection, startup shortcut, service and current observations.

### Learning and optional calibration

During ordinary use, the proxy learns from responses it already receives. Observations are scoped to the model, upstream channel and API and expire after seven days. A level counts as verified only when the upstream reports the requested effort. A successful response without an effort field leaves the level unconfirmed. If the upstream explicitly rejects or remaps a level, automatic routing avoids that requested level on future calls. EffortPilot never retries a request to change its effort.

Active calibration is optional and limited to an original CC Switch Responses endpoint on `http://127.0.0.1:<port>/v1`. First run `python -m effortpilot codex probe` to preview the active model, candidate levels and request limit **without calling a model**.

To authorize a single run of **potentially billable requests**, use this command.

```sh
python -m effortpilot codex probe --confirm-cost
```

Calibration sends one request per candidate in sequence, up to six requests per run, with a limit of 96 output tokens each. It stops on authentication, rate-limit, network or service failures, a different response model or rejection of the entire effort parameter. Explicit rejection of the parameter disables future automatic injection for this model and endpoint while the observation is valid. There are no automatic retries or scheduled runs. Check `python -m effortpilot codex status` afterward and restart Codex to refresh the native menu.

### Service management and privacy

- The service listens on `127.0.0.1:18765` by default. Use `--port` during installation to change it. Run `python -m effortpilot codex start` if it stops.
- Keep `%LOCALAPPDATA%\EffortPilot` private. It contains the installed runtime, local settings, effort records and a configuration backup that may contain credentials. Effort records store hashed identifiers, timestamps and level results. They exclude prompt text, response bodies and API keys.
- If CC Switch regenerates both the original model catalog and config together for the same provider, loopback URL and model, the daemon can reconnect and keep the updated preset. Changing the URL alone does not trigger reconnection.
- To disconnect, run `restore-codex.cmd` or `python -m effortpilot codex uninstall` and reopen Codex. This removes the startup shortcut and restores any provider URL, catalog path and effort preset still managed by the integration. Unrelated edits and your original backup remain intact.

## Pricing and policy

**Pricing.** Set `pricing_source` in [your TOML](examples/effortpilot.toml) to a local JSON map, a public HTTPS New API pricing endpoint or `ccswitch://2`. The CC Switch multiplier uses the local input price in USD per million tokens, divided by 2 and multiplied by the active Codex provider factor. It measures relative cost for routing. Explicit per-call and per-model multipliers take precedence. Missing prices use 1× with a warning.

**Policy.** Chinese and English heuristics score the latest user text, ignoring most quoted material and code blocks. Each doubling of cost subtracts 10 points, capped at ±16. Simple tasks do not get boosted for cheap models. Critical tasks retain at least high when supported. See the [thresholds](effortpilot/router.py). Short follow-ups, ambiguous prompts and other languages can be misclassified.

Run `python -m unittest discover -s tests -v` with optional `openai` and `pydantic` for extra offline coverage. Run `python tools/build_filter.py` after editing shared modules.
