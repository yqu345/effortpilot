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

### Windows 版 Codex · 0.2.1

需要 Python 3.11+（含 `pythonw.exe`），以及 `config.toml` 中已配置 `base_url`、使用 Responses HTTP 接口的自定义提供商。仅使用内置 ChatGPT 登录、启用 WebSocket 或依赖自定义查询参数时，暂不支持一键安装。

- **初次接入**时双击 `install-codex.cmd`，或在仓库目录运行 `python -m effortpilot codex install`。安装程序会备份配置、检查本机服务，再把当前提供商的 `base_url` 指向本机。
- **已经安装过**的用户请在新版源码目录运行 `python -m effortpilot codex upgrade`，更新并重启后台服务。升级会保留原配置备份和登录启动项。

安装或升级后，**完全退出并重新打开 Codex**。原来的上游程序（如 CC Switch）需要保持运行。之后正常提问即可，后台服务会在 Windows 登录时自动启动。

#### 在哪里看实际档位

如果 `model_catalog_json` 已指向包含当前模型的本地目录文件，集成会让 Codex 读取一份**模型目录副本**。原生模型菜单会在当前模型名后显示“自动”，并筛选可用档位。若预设档位已不可用，集成可能同步调整 `model_reasoning_effort`。原目录文件保持原样。请重启 Codex 载入更新后的菜单。没有可用目录时，仍可通过本机代理选档。

**实时结果看窗口上沿的状态条**。它只在 Codex 桌面窗口位于前台且空间足够时显示，鼠标靠近会暂时隐藏。原生下拉框无法逐次跟随请求变化。

#### 想自己选档时

| 你想做什么 | 怎么用 |
| --- | --- |
| 指定本次强度 | 在提问开头写 `用 high 思考，帮我排查死锁`、`请用最高档推理，检查这个方案` 或 `[effort=low] 翻译这段话` |
| 继续自动选档 | 平时直接提问。若要临时忽略手选或模型偏好，在开头加 `[effort=auto]` |
| 为某个模型指定常用档位 | 在 `effortpilot.toml` 的对应模型配置段里写 `preferred_effort = "medium"`。修改后重启本机服务，可用 `upgrade-codex.cmd` |

对已接入的 Codex 默认模型，优先顺序是本次明确指令、可识别的客户端手选、模型常用档位、难度与倍率自动选档。客户端发出的可用档位与安装前预设和自动调整后的预设都不同时，按手选处理。客户端没有标记是否点过菜单，手选与预设相同时请用文字指定。若指定档位不可用，会优先取不高于它的最近可用档位，仅有更高档时选最低可用档。普通代理与 SDK 默认保留客户端写死的档位。

#### 怎么看状态条

| 状态条 | 如何理解 |
| --- | --- |
| 自动 · 已验证 N/M 档 | M 个候选档位中，已有 N 个得到上游一致回报 |
| 已选 / 回报 | “已选”是发出的档位，“回报”来自上游返回的字段。箭头表示原指定档与选档或回报不同。无法据此独立测量后台算力 |
| Token | 本次请求的输入与输出 token 之和。一次对话可能触发多个请求 |
| CC Switch / 估算 | 前者来自唯一匹配的 CC Switch 本地费用记录，后者按本地价格表和用量计算。两者均以美元显示，最终费用以服务商账单为准 |

用量和费用均按**单次请求**显示。数据不全时显示“未知”。运行 `python -m effortpilot codex status` 可检查服务、接入、自启动状态及当前档位记录。

#### 自动验证与可选校准

正常使用时，代理从现有请求的响应中学习，不额外发请求。记录按**模型、中转渠道和接口**区分，有效期 7 天。只有上游明确回报与请求一致的档位才算已验证。请求成功但没回报档位时仍未证实。上游明确拒绝某档，或把它改为另一档时，后续自动选档会避开原档位。若上游明确返回整个强度参数不受支持，代理会停止给该模型和接口自动添加档位。EffortPilot 不会为换档重发本次请求。

仅原上游为本机 CC Switch 回环地址（`http://127.0.0.1:端口/v1`）的 Responses 集成支持主动校准。运行 `python -m effortpilot codex probe` 可先查看当前模型、候选档位和最多请求次数，**预览不调用模型**。

如愿意承担测试请求费用，再运行一次以下命令。

```sh
python -m effortpilot codex probe --confirm-cost
```

每档依次测试一次，单次校准最多发出 6 个请求，每个请求最多输出 96 个 token。遇到认证失败、限流、网络中断或服务异常会停止。不会自动重试或定期校准。校准后可运行 `python -m effortpilot codex status` 查看记录，重启 Codex 载入更新后的原生菜单。

<details>
<summary>服务管理、配置备份与还原</summary>

- 服务默认只监听 `127.0.0.1:18765`，可在安装时用 `--port` 更改。登录启动项名为 `EffortPilot for Codex`。服务停止时运行 `python -m effortpilot codex start`。
- `%LOCALAPPDATA%\EffortPilot` 保存运行副本、`effortpilot.toml`、原配置备份和本机档位记录。备份可能含有原来的认证信息，请勿分享整个目录。档位记录只使用哈希标识、时间和选档结果，不保存提示词、回复正文或 API 密钥。
- 安装时自动检测已有的模型目录和 CC Switch 价格库。也可用 `python -m effortpilot codex install --prices https://gateway.example/api/pricing` 指定自己的公开价格表。
- 当 CC Switch 同时重新生成原模型目录和配置，且提供商、本机端口、模型和目录路径保持一致时，后台服务会尝试重新接入，沿用新预设，保留其他配置项。单独改写地址或切换其他提供商时不会强制接管。可用 `codex status` 查看 `connected`。
- 双击 `restore-codex.cmd` 或运行 `python -m effortpilot codex uninstall` 撤销接入和登录启动项，再重新打开 Codex。还原会恢复仍由集成管理的地址、目录路径和预设档位，保留其他配置改动与原始备份。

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
| `GET /v1/models` | 转发到上游，从返回的模型列表中动态读取明确列出的思考档位 |
| `POST /v1/responses/compact` | 转发到同一上游 |
| `POST /preview` | 输入 `{"task":"翻译成英文：早安","model":"demo-model","multiplier":1}`，返回档位、分数、依据和参数，不调用模型 |
| `GET /health` | 检查服务是否启动 |
| `GET /status` | 查看当前请求的档位、用量、费用来源和档位验证记录 |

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

候选档位来自模型配置、目录或[内置表](effortpilot/router.py)。使用通用代理时，如果客户端通过代理请求 `GET /v1/models`，且响应明确列出支持的思考档位，代理还可动态识别这些档位。仅返回模型名时无法据此判断。模型名区分大小写。

缺档时选择最接近的可用档位。没有已知档位、没有用户文本或使用持久推理时，代理跳过自动选档。可在 TOML 中为单个模型设置 `levels`，或在确认兼容后指定 `default_levels`。空数组表示关闭。

## 边界与开发

本地 HTTP 服务只适合可信的单用户机器。只接受指定路径、未压缩且有长度的 JSON 请求，正文上限 8 MiB。支持 SSE，暂不支持 WebSocket、上传和任意自定义请求头。客户端的请求内容与认证头会转发到你指定的上游。项目不记录请求正文和密钥。代理响应头可包含 `X-EffortPilot-Effort`、`X-EffortPilot-Score`、`X-EffortPilot-Multiplier` 和 `X-EffortPilot-Warning`。

```sh
python -m unittest discover -s tests -v
python tools/build_filter.py
```

安装 `openai` 和 `pydantic` 后可运行额外的 SDK 和过滤器测试。测试用本机模拟上游，无需真实 API 密钥。修改核心规则后请重新生成单文件过滤器，再运行测试。

[MIT 许可证](LICENSE)
