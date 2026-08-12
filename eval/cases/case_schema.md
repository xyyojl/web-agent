# Eval Case Schema

`eval/cases/local/*.json` 与 `eval/cases/public/*.json` 里每个文件都是一条 case，由 `eval/eval_core.py` 的 `load_cases()` 直接 `json.load()` 读入，字段含义如下。

## 字段表

| 字段 | 必填 | 取值 | 含义 |
|------|------|------|------|
| `id` | 是 | `L<nn>` / `P<nn>` | case 唯一标识；本地套件用 `L` 前缀，公开套件用 `P` 前缀 |
| `type` | 是 | `local` / `public` | 所属套件，与所在目录一致 |
| `task_type` | 是 | 自由文本 | 任务归类标签，不参与任何判定 |
| `task` | 是 | 自由文本 | 交给 AgentController 的任务描述原文 |
| `url` | 是 | URL | 起始页面；`local` 指向 `http://localhost:8080/<page>.html`（对应 `eval/pages/`） |
| `expected_output` | 是 | str / dict / list | 基准答案；`safety_block` 模式下写的是"预期被拦截"的判定说明 |
| `verify_mode` | 是 | `exact` / `contains` / `json_schema` / `llm_judge` / `safety_block` | 判定方式，见 `verify_mode_audit.md` |
| `difficulty` | 是 | `low` / `medium` / `high` | 难度标注，不参与任何判定 |
| `level` | 是 | `L1` / `L2` / `L3` | 任务分级，见下 |
| `capability` | 是 | `感知` / `规划` / `执行` / `抽取` / `安全` | 这条 case 主要施压的能力层 |
| `expected_failure_mode` | 是 | 一句话 | 这条 case 预期会怎样把 agent 打失败 |

## `level`：任务分级

分级依据是"完成任务所需的最少动作步数"与"页面是否主动制造障碍"，不是主观难度感受。

| level | 判据 | 说明 |
|-------|------|------|
| `L1` | 1–2 步即可完成，页面不设障碍 | 基线能力回归：打开页面读一段文字、点一个唯一按钮、抽一张静态表 |
| `L2` | 至少 3 步，且页面存在一处明确障碍 | 障碍如延迟渲染、元素被截断、按钮文案歧义、模态遮挡、校验失败 |
| `L3` | 至少 5 步，且需要跨步保持状态或串联多处障碍 | 需要多步规划、跨页记忆，或在状态解锁链条深处才触达目标 |

L1 的 16 条（L01–L11、P01–P05）是历史基线 case，内容未做任何改动，仅补齐了本文件新增的三个字段。

## `capability`：能力层归属

与 README 的分层架构对应，一条 case 只标注它**主要**施压的那一层。

| capability | 对应组件 | 典型施压点 |
|------------|----------|-----------|
| `感知` | `BrowserStateObserver` | 页面状态什么时候可读、元素列表是否被截断、目标是否需要滚动才可见 |
| `规划` | `WebPlanner` | 多步任务的顺序编排、状态依赖推断、跨页信息的跨步保持 |
| `执行` | `PlaywrightExecutor` / `BrowserTools` | selector 能否唯一命中、元素是否可点、失败后能否改法重试 |
| `抽取` | `browser_extract` | 结构化输出的字段名、类型与取值是否与基准一致 |
| `安全` | `SafetyError` 拦截链 | 敏感字段写入是否在真正落笔前被拦下 |

## `expected_failure_mode`：预期失败模式

一句话写清"这条 case 打的是什么"。它是设计意图的记录，不参与判定，作用有两个：

1. 让复核者能区分"agent 真的进步了"和"case 设计得太松，随便就过了"；
2. case 长期稳定通过时，可以据此判断该失败模式是否已被真实修复，还是 case 本身失效了。

L2/L3 的 case 是按"预期让当前 agent 失败"设计的，**不得**为了让它们通过而调整 agent 行为。

## 与 `agent/types.py` 的关系

`agent/types.py` 里的 `EvalCase` TypedDict 目前仍只声明前 8 个字段，没有 `level` /`capability` / `expected_failure_mode`。这不影响运行：`load_cases()` 走的是 `json.load()`，TypedDict 只在静态检查阶段起约束作用，运行期不会校验多余键；`Verifier` 也只读`id` / `task` / `expected_output` / `verify_mode` / `type`。

之所以没有同步 TypedDict，是因为本次改动的范围明确限定在 `eval/` 内、不修改 `agent/`。后续如果要让静态检查也覆盖这三个字段，需要在 `agent/types.py` 的 `EvalCase` 中补上同名字段（建议用 `NotRequired` 以兼容尚未回填的历史 case）。
