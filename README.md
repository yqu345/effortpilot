# EffortPilot

[![Tests](https://github.com/yqu345/effortpilot/actions/workflows/test.yml/badge.svg)](https://github.com/yqu345/effortpilot/actions/workflows/test.yml)
[![MIT](https://img.shields.io/badge/license-MIT-08765d)](LICENSE)
[English](README.en.md)

**像平时一样向 AI 提问，让它按任务难度和模型倍率自动选择思考强度。** 模型、账号和聊天入口保持原样。选档在本地完成，不额外调用模型，也不用每次打开一个新页面。

以支持 `low / medium / high / xhigh` 的演示模型为例，下面是实际规则的输出。

| 用户发出的任务 | 难度分 | 0.25× | 1× | 4× |
| --- | ---: | --- | --- | --- |
| 翻译成英文：早安 | 12 | low | low | low |
| 写一个 Python 函数处理 CSV | 34 | high | medium | low |
| 排查并发死锁 | 61 | xhigh | high | medium |
| 修复支付系统重复扣款 | 78 | xhigh | xhigh | high |

## 选一种接入方式

| 你正在用什么 | 只需配置一次 |
| --- | --- |
| Windows 上使用自定义服务商的 Codex | [下载 ZIP](https://github.com/yqu345/effortpilot/archive/refs/heads/main.zip)，解压后双击 `install-codex.cmd` |
| Open WebUI | 导入[单文件过滤器](integrations/openwebui/effortpilot_filter.py)，启用后分配给模型 |
| Python 应用 | 在创建客户端后调用 `instrument(client, router)` |
| 可修改 API 地址的其他客户端 | 把兼容接口指向本机代理，支持 SSE 流式响应 |

源码、命令行和 Windows 集成需要 Python 3.11 或更新版。核心只使用标准库。Open WebUI 过滤器在已有服务内运行。

### Codex 自动接入

适用于 `config.toml` 中已有 `[model_providers.名称]`、`base_url` 且使用 Responses HTTP 接口的用户，包括符合这些条件的 CC Switch 配置。仅使用内置 ChatGPT 登录、启用 WebSocket 或依赖自定义查询参数的配置暂不支持一键安装。

1. 双击 `install-codex.cmd`，或在仓库目录运行 `python -m effortpilot codex install`。脚本先备份配置并检查本机服务，再修改当前提供商的 `base_url`。
2. 重新打开 Codex，使它读取新地址。以后正常提问即可，Windows 登录时会自动启动后台服务。需要保留原来的上游程序，例如 CC Switch。
3. 想恢复时双击 `restore-codex.cmd`。它会撤销接入、移除登录启动项并停止后台服务。安装后你修改的其他设置会保留。

Codex 经常会随请求发送界面上选定的固定档位，因此这项集成会**覆盖发出的档位**。界面仍可能显示原值。未知模型、没有用户文本的请求、持久推理等场景会跳过自动选档。

<details>
<summary>安装位置、状态检查和故障恢复</summary>

- 服务只监听 `127.0.0.1:18765`，可在安装时用 `--port` 更改。登录启动项名为 `EffortPilot for Codex`。
- `%LOCALAPPDATA%\EffortPilot` 存放运行副本、`effortpilot.toml` 和原配置备份 `config-*.toml.bak`。备份可能包含原来的认证信息，请勿分享。还原后仍保留备份和运行文件。
- `python -m effortpilot codex status` 查看运行、接入和自启动状态。若服务未运行，可执行 `python -m effortpilot codex start`。切换服务商后，外部工具可能重写地址。若 `connected` 为假，先还原再重新安装。
- 若客户端连接失败，先运行 `python -m effortpilot codex uninstall` 并重新打开 Codex。只有手动恢复时才需要在备份中查找原提供商地址。
- 自动检测已有的 Codex 模型目录及 CC Switch 价格库。使用其他价格源时可运行 `python -m effortpilot codex install --prices https://gateway.example/api/pricing`，请换成自己的公开地址。修改本地策略文件后下次登录生效。

</details>

### Open WebUI

在管理员的 Functions 页面新增函数，导入或粘贴[过滤器完整代码](integrations/openwebui/effortpilot_filter.py)。保存并启用后，选定模型或设为全局。只在接受 `reasoning_effort` 的模型上启用。

在 Valves 中可设 `pricing_source`、`cache_seconds` 和 `override_explicit`。网关上的自定义模型可以用 `models_json` 登记，例如 `{"my-model":{"levels":["low","medium","high"],"multiplier":0.5}}`。配置文件路径相对于运行 Open WebUI 的服务器。默认关闭远程查价。

### Python SDK

在项目根目录运行 `python -m pip install .`。如果应用已经在用 OpenAI Python SDK，只需给已有的客户端接入策略。

```python
from openai import OpenAI
from effortpilot import Router
from effortpilot.sdk import instrument, uninstrument

client = OpenAI()
router = Router.from_toml("examples/effortpilot.toml")
instrument(client, router)

# 后续请求沿用原有写法。调用实际模型会正常计费。
response = client.responses.create(model="gpt-5.4", input="排查并发死锁")
print(response.output_text)

uninstrument(client)  # 需要撤销时调用
```

支持同步和 asyncio 客户端的 `responses.create()`、`chat.completions.create()`，包括 `stream=True`。只处理这个客户端实例，其他高级辅助方法不保证经过这两个入口。普通集成默认保留显式档位，传 `override=True` 才会覆盖。

### 兼容接口与命令行

```sh
python -m effortpilot serve --config examples/effortpilot.toml --upstream https://api.openai.com/v1
```

把客户端的 API 根地址改为 `http://127.0.0.1:8765/v1`，继续在原客户端设置密钥。上游地址需带版本路径。客户端强制发送固定档位时，可在启动命令末尾添加 `--override`。此模式需要让本机代理保持运行。

| 路径 | 行为 |
| --- | --- |
| `POST /v1/responses` | 调整 `reasoning.effort`，保留摘要等设置 |
| `POST /v1/chat/completions` | 调整 `reasoning_effort` |
| `GET /v1/models` 和 `POST /v1/responses/compact` | 转发到同一上游 |
| `POST /preview` | 输入 `{"task":"翻译成英文：早安","model":"demo-model","multiplier":1}`，返回档位、分数、依据和参数，不调用模型 |
| `GET /health` | 检查服务是否启动 |

只想检查效果时，运行以下命令或双击 `start-demo.cmd`。不带 `--upstream` 时只提供预览。

```sh
python -m effortpilot decide "排查并发死锁" --model demo-model --multiplier 1
python -m effortpilot decide "编写排序函数" --model other --levels low,medium,high --multiplier 2
python -m effortpilot serve --config examples/effortpilot.toml --open
```

`python -m effortpilot apply --api responses` 或 `--api chat` 从标准输入读取 UTF-8 JSON，标准输出只写改写后的 JSON。支持将原档位设成 `auto` 作为本地占位符。

## 它是怎么判断的

**难度**取最近一条用户消息的文本。中英文规则识别翻译、实现、排错、并发、迁移、推导、多步骤约束和严重故障等信号。尽量排除引用、示例和代码块。它不会读取你的仓库或完整意图，短追问、跨轮上下文和其他语言可能误判。

**倍率**按优先级读取。每次调用传入的数值优先，然后是模型配置中的固定值，最后才查价格表。缺失或异常时用 1× 并返回警告。配置见[示例文件](examples/effortpilot.toml)。

- 本地 JSON 支持 `{"模型名": 0.5}`。配置中的相对路径以 TOML 文件所在目录为准。
- New API 兼容站点使用完整的公开 HTTPS 价格表地址。只取同名模型的 `model_ratio`，跳过按次、阶梯等计费。不会把提示词、模型名或 API 密钥发给查价接口。
- `ccswitch://2` 读取本机 CC Switch 的模型输入单价和当前 Codex 渠道倍率。按每百万输入 token 2 美元作为 1×，例如单价 8 美元、渠道倍率 1 时折算为 4×。分母可调整。此数值只用于比较，不含输出、缓存和分组计费，不能预测实际账单。
- 长期运行的路由器默认缓存 300 秒，Codex 安装默认 60 秒。设为 0 可关闭。刷新失败后最多等待 15 秒重试。

**档位**按 `难度分 − 10 × log₂(倍率)` 计算，调整量四舍五入并限制在 ±16 分内。免费模型按最大加分处理。低于 23 分的简单任务不因便宜而升档。73 分以上的高难任务在有可用档位时至少用 `high`。

| 档位 | none | minimal | low | medium | high | xhigh | max | ultra |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 起始分数 | 0 | 8 | 12 | 23 | 48 | 73 | 90 | 97 |

只使用模型配置、目录或[内置表](effortpilot/router.py)中允许的档位，缺档时选最接近的可用档位。模型名区分大小写。未登记的模型默认跳过，可在 TOML 中逐个设置 `levels`，或在确认兼容后指定 `default_levels`。空数组表示关闭。

## 边界与开发

本地 HTTP 服务只适合可信的单用户机器。只接受指定路径、未压缩且有长度的 JSON 请求，正文上限 8 MiB。支持 SSE，暂不支持 WebSocket、上传和任意自定义请求头。客户端的请求内容与认证头会转发到你指定的上游。项目不记录请求正文和密钥。代理响应头可包含 `X-EffortPilot-Effort`、`X-EffortPilot-Score`、`X-EffortPilot-Multiplier` 和 `X-EffortPilot-Warning`。

```sh
python -m unittest discover -s tests -v
python tools/build_filter.py
```

安装 `openai` 和 `pydantic` 后可运行额外的 SDK 和过滤器测试。测试用本机模拟上游，无需真实 API 密钥。修改核心规则后请重新生成单文件过滤器，再运行测试。

[MIT 许可证](LICENSE)
