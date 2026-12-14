# EffortPilot

[中文文档](README.md) · [MIT](LICENSE)

EffortPilot selects reasoning effort per request using the latest user task, relative model cost and supported effort levels. It runs locally, makes no extra classification calls and keeps your chosen model.

| Environment | Setup |
| --- | --- |
| Windows Codex with a custom HTTP Responses provider | Run `install-codex.cmd` once and reopen Codex. Run `restore-codex.cmd` to disconnect. |
| Open WebUI | Import the [single-file Filter](integrations/openwebui/effortpilot_filter.py), enable and assign to compatible models. |
| Python 3.11+ | Run `python -m pip install .` from this repo and instrument your existing client. |
| Other compatible clients | Use the optional loopback proxy and change the client's base URL once. |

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

**Windows integration.** Requires Python 3.11+ with pythonw and an existing custom Responses provider in Codex TOML. The installer backs up the config under `%LOCALAPPDATA%\EffortPilot`, checks a loopback process on port 18765, adds a per-user Startup shortcut and replaces only the active provider URL. Keep the original upstream running. The integration overrides fixed effort on the wire, so the UI label can differ. Use `python -m effortpilot codex status` to check it, `codex start` under the same module to restart a stopped process or `python -m effortpilot codex uninstall` to restore the URL and remove auto-start. Keep backups private. They can contain credentials.

**Pricing.** Set `pricing_source` in [your TOML](examples/effortpilot.toml) to a local JSON map, a public HTTPS New API pricing endpoint or `ccswitch://2`. CC Switch uses local input USD per million tokens divided by 2 and multiplied by the active Codex provider factor. This is a relative signal, not a bill. Explicit per-call and per-model multipliers take precedence. Missing prices use 1× with a warning. Unrecognized model names pass through unless configured.

**Policy.** Chinese and English heuristics score the latest user text, ignoring most quoted material and code blocks. Each doubling of cost subtracts 10 points, capped at ±16. Simple tasks do not get boosted for cheap models. Critical tasks retain at least high when supported. See the [thresholds](effortpilot/router.py). Short follow-ups, ambiguous prompts and other languages can be misclassified.

Run `python -m unittest discover -s tests -v` with optional `openai` and `pydantic` for extra offline coverage. Run `python tools/build_filter.py` after editing shared modules.
