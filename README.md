# Web Agent — 浏览器任务自动化与评测

[![Tests](https://github.com/xyyojl/web-agent/actions/workflows/test.yml/badge.svg)](https://github.com/xyyojl/web-agent/actions/workflows/test.yml)

用自然语言驱动浏览器完成信息查找、页面导航、表单填写和结构化抽取。Agent 通过 LLM 规划并用 Playwright 执行动作，每步记录执行轨迹。评测套件支持重复运行、结果验证和失败复盘。

## 快速开始

支持 Python 3.11+。默认开发和评测环境使用 `.python-version` 指定的 Python 及 `uv.lock` 锁定的依赖。已有本地副本时，进入仓库根目录，从 `uv sync --locked` 开始。

```bash
git clone https://github.com/xyyojl/web-agent.git
cd web-agent
uv sync --locked
uv run --frozen python -m playwright install --only-shell chromium
cp -n .env.example .env
```

在 `.env` 中填写 `ANTHROPIC_API_KEY`。默认模型为 `claude-sonnet-4-6`，可用 `WEBAGENT_MODEL` 指定当前凭据可访问的模型。完整配置见 [`.env.example`](.env.example)。

若通过 `ANTHROPIC_BASE_URL` 连接自定义网关，请确认网关支持 `Authorization: Bearer` 鉴权和 `2026-10-21` 版 Messages API。[Anthropic 迁移指南](https://platform.claude.com/docs/en/api/migration-2026-10-21)

也可以用 ChatGPT 账号登录并授权套餐额度，作为本地任务和评测的模型后端。[ChatGPT 接入步骤](docs/usage.md#使用-chatgpt-套餐额度)

启动示例页面，并保持终端运行：

```bash
uv run python -m http.server 8080 --bind 127.0.0.1 --directory eval/pages
```

在另一个终端从仓库根目录执行：

```bash
uv run python main.py \
  --task "找到页面上的版本号，只返回完整版本字符串" \
  --url http://127.0.0.1:8080/text_find.html
```

预期输出为 `v2.3.1`。终端会显示本次运行的 trace 目录，其中有任务报告和执行轨迹。更多参数见 [CLI 与运行轨迹](docs/usage.md)。

## 评测结果

<img src="eval/assets/level_curve.svg" width="720" alt="2026-12-24 本地任务分层成功率：L1 30/30，L2 33/33，L3 48/48">

2026-12-24 的评测使用 `sensenova-6.9-flash`。45 个用例各运行三轮，**本地 120/120、公网 15/15 通过**。图中 37 条本地业务用例按难度分级，安全用例和公网用例单独统计。公网成绩对应运行时的网页内容。 [汇总报告](eval/artifacts/eval-20261224/summary.md) · [运行溯源](eval/artifacts/eval-20261224/manifest.json)

- **Planner 消融**：81 个业务对中，split 胜 1 对、平 80 对；merged 的 Agent 请求为 338 次，split 为 615 次。 [Planner 正式报告](eval/artifacts/ablation-20261225-planning/summary.md)
- **Vision 消融**：81 个业务对均为两臂通过。DOM+Vision 有 579 次带图请求收到 HTTP 200。 [Vision 正式报告](eval/artifacts/ablation-20261225-vision/summary.md)
- 端到端成绩、消融口径和历史失败案例见[评测分析与失败复盘](eval/benchmark.md)。
- 从一条本地用例开始验证评测流程。[单用例评测](eval/runbook.md#单用例评测) · [全量评测与归档](eval/runbook.md)

## 架构与开发

`AgentController` 编排「感知 → 规划 → 动作选择 → 执行 → 记录」循环，`Verifier` 在评测时独立验证任务结果。感知层提取默认最多 3000 字的可见文本，可通过 `WEBAGENT_OBS_TEXT_LIMIT` 调整。[架构设计](docs/arch-design.md)

在仓库根目录运行测试。`PYTHON_DOTENV_DISABLED=1` 让测试跳过本地 `.env`，避免模型等个人配置影响默认值断言。

```bash
PYTHON_DOTENV_DISABLED=1 uv run --frozen python -m pytest tests/ -q
```

## License

[MIT](LICENSE)
