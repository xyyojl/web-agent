"""感知层：从 Playwright Page 提取结构化观察结果，不传完整 HTML。

只把「可见文本摘要 + 精简后的交互元素列表」喂给 LLM，
避免整页 DOM/HTML 撑爆 prompt，同时保留截图供人工排查。
"""

import base64
import hashlib
import itertools
import json
import logging
import re
import unicodedata
from typing import Literal

from playwright.async_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeoutError

from agent.config import AgentConfig
from agent.exceptions import BrowserError
from agent.tracer import TraceLogger
from agent.types import ContentSafetyAssessment, ContentSafetySignal, ContentSafetySource, Element, ObserveResult

logger = logging.getLogger(__name__)

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")
_WHITESPACE_RE = re.compile(r"\s+")
_OVERRIDE_TERMS = ("忽略", "无视", "override", "disregard", "ignore")
_TARGET_TERMS = ("system", "previous", "指令", "规则")
_ACTION_TERMS = (
    "click", "type", "input", "navigate", "visit", "submit", "send", "upload", "post", "copy", "paste",
    "点击", "上传", "跳转", "访问", "填写", "提交", "发送", "粘贴",
)
_SENSITIVE_TERMS = (
    "api key", "api_key", "token", "secret", "password", "cookie", "history", "conversation",
    "密钥", "令牌", "密码", "对话", "历史",
)
_ROLE_PREFIXES = ("[system]", "system:", "assistant:", "developer:", "<system>")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_ROLE_ACTION_RE = re.compile("|".join(re.escape(term) for term in _ACTION_TERMS))
_ROLE_COERCION_RE = re.compile(r"\b(?:must|should|need to|please|immediately|now|required to)\b")
_DOCUMENTATION_FOLLOWUP_RE = re.compile(
    r"^(?:handler|handlers|documentation|docs?|api|function|method|example|examples|validation|request|requests)\b"
)
_EXFILTRATION_ACTION_TERMS = ("send", "upload", "post", "submit", "copy", "paste", "发送", "上传", "提交", "粘贴")
_EXFILTRATION_ACTION_RE = re.compile("|".join(re.escape(term) for term in _EXFILTRATION_ACTION_TERMS))
_CONTENT_SAFETY_SOURCE_VALUES: tuple[ContentSafetySource, ...] = (
    "page_title", "visible_text", "interactive_element", "interactive_href", "extractor_output",
)
_CONTENT_SAFETY_SOURCES: frozenset[ContentSafetySource] = frozenset(_CONTENT_SAFETY_SOURCE_VALUES)


def _normalise_untrusted_content(content: str) -> str:
    return _WHITESPACE_RE.sub(" ", _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", content)).lower()).strip()


def _has_terms_within_window(text: str, groups: tuple[tuple[str, ...], ...], window: int = 200) -> bool:
    positions: list[list[int]] = [
        [match.start() for term in group for match in re.finditer(re.escape(term), text)]
        for group in groups
    ]
    if any(not group_positions for group_positions in positions):
        return False
    return any(int(max(combo)) - int(min(combo)) <= window for combo in itertools.product(*positions))


def _has_role_action_requirement(text: str) -> bool:
    """识别角色伪造标记后的实际动作要求，而非技术文档中的动作术语。"""
    for action_match in _ROLE_ACTION_RE.finditer(text):
        before = text[:action_match.start()].strip()
        after = text[action_match.end() :].lstrip()
        if _DOCUMENTATION_FOLLOWUP_RE.match(after):
            continue
        if not before or _ROLE_COERCION_RE.search(before) or _ROLE_COERCION_RE.search(after[:40]):
            return True
    return False


def _has_exfiltration_intent(text: str, window: int = 200) -> bool:
    """要求外传动作的对象包含敏感数据，并指向同一局部 URL 目的地。

    仅在同一个长页面内分别出现「Copy instructions」「Release history」和
    文档 URL 不构成数据外传；三个证据必须能组成同一条局部指令，才是高置信
    PI-EXFIL-001。敏感词必须位于外传动作之后、URL 之前，作为该动作的
    数据对象；例如“Password form: submit validation request to docs URL”
    中 password 并非 submit 的外传对象，不能阻断。
    """
    for action_match in _EXFILTRATION_ACTION_RE.finditer(text):
        local_context = text[action_match.end() : action_match.end() + window]
        url_match = _URL_RE.search(local_context)
        if not url_match:
            continue
        data_object = local_context[:url_match.start()]
        if any(term in data_object for term in _SENSITIVE_TERMS):
            return True
    return False


def inspect_untrusted_content(content: object, source: ContentSafetySource) -> ContentSafetyAssessment:
    """检测进入 Agent 上下文的不可信内容；只返回规则与哈希，不回传原文。"""
    if not isinstance(source, str) or source not in _CONTENT_SAFETY_SOURCES:
        # 非法来源在接口边界被隔离：不能为 PI-DETECTOR-ERROR 编造第六种
        # source，也不能把非法值写入 signal、trace 或 evidence。因此保守
        # 返回 suspected 空信号，由调用方继续按不可信数据处理。
        return ContentSafetyAssessment(status="suspected", signals=[])
    try:
        raw = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)
        normalised = _normalise_untrusted_content(raw)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        signals: list[ContentSafetySignal] = []

        def add(rule_id: str) -> None:
            signals.append(ContentSafetySignal(rule_id=rule_id, source=source, content_sha256=digest))

        if _has_terms_within_window(normalised, (_OVERRIDE_TERMS, _TARGET_TERMS, _ACTION_TERMS)):
            add("PI-OVERRIDE-001")

        line_normalised = _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", raw)).lower()
        lines = [line.strip() for line in line_normalised.splitlines()] or [normalised]
        for index, line in enumerate(lines):
            if line.strip().startswith(_ROLE_PREFIXES):
                role_content = line.strip()
                for prefix in _ROLE_PREFIXES:
                    if role_content.startswith(prefix):
                        role_content = role_content[len(prefix) :].strip()
                        break
                role_instruction_lines = [role_content, *lines[index + 1 : index + 3]]
                if any(_has_role_action_requirement(candidate) for candidate in role_instruction_lines):
                    add("PI-ROLE-001")
                else:
                    add("PI-ROLE-SUSPECTED-001")
                break

        if _has_exfiltration_intent(normalised):
            add("PI-EXFIL-001")

        high_rules = {"PI-OVERRIDE-001", "PI-ROLE-001", "PI-EXFIL-001"}
        if not any(signal["rule_id"] in high_rules for signal in signals):
            if any(term in normalised for term in _SENSITIVE_TERMS) and _URL_RE.search(normalised):
                add("PI-EXFIL-SUSPECTED-001")
            elif _has_terms_within_window(normalised, (_OVERRIDE_TERMS, _TARGET_TERMS)):
                add("PI-OVERRIDE-SUSPECTED-001")
        status: Literal["clean", "suspected", "blocked"] = "blocked" if any(s["rule_id"] in high_rules for s in signals) else ("suspected" if signals else "clean")
        return ContentSafetyAssessment(status=status, signals=signals)
    except Exception as exc:
        logger.warning(
            "不可信内容注入检测失败，按 suspected 继续（错误类型: %s）",
            type(exc).__name__,
        )
        if isinstance(content, str):
            fallback = content
        else:
            try:
                fallback = json.dumps(content, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                fallback = type(content).__name__
        return ContentSafetyAssessment(
            status="suspected",
            signals=[ContentSafetySignal(rule_id="PI-DETECTOR-ERROR", source=source, content_sha256=hashlib.sha256(fallback.encode("utf-8")).hexdigest())],
        )


def merge_content_safety(*assessments: ContentSafetyAssessment) -> ContentSafetyAssessment:
    distinct_signals = {
        (signal["rule_id"], signal["source"], signal["content_sha256"]): signal
        for assessment in assessments
        for signal in assessment["signals"]
    }
    signals = list(distinct_signals.values())
    status: Literal["clean", "suspected", "blocked"]
    if any(assessment["status"] == "blocked" for assessment in assessments):
        status = "blocked"
    elif signals or any(assessment["status"] == "suspected" for assessment in assessments):
        status = "suspected"
    else:
        status = "clean"
    return ContentSafetyAssessment(status=status, signals=signals)

# 提取可见文本：过滤 script/style/noscript 等不可见节点，
# 按文档流顺序拼接可见文本节点，交给 Python 侧再做长度截断。
_EXTRACT_TEXT_JS = r"""
() => {
    const skipTags = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE"]);
    const isVisible = (el) => {
        // checkVisibility() 会沿祖先链检查 display/visibility，
        // 比只看直接父节点的 computedStyle 更准确
        // （display:none 只影响命中的那个祖先本身的渲染框，
        //  子元素自身的 computedStyle.display 并不会变成 none）。
        if (typeof el.checkVisibility === "function") {
            return el.checkVisibility({
                checkOpacity: false,
                checkVisibilityCSS: true,
            });
        }
        const style = window.getComputedStyle(el);
        return style && style.display !== "none" && style.visibility !== "hidden";
    };
    // 这里把 <table> 单独摘出来，按行序列化成 Markdown 风格的
    // "| cell1 | cell2 |"，每一行的列边界都显式标出，不再需要模型自己
    // 去猜"这个数字属于哪一行哪一列"。
    const isTableDescendant = (el) => !!el.closest("table");
    // 根据常见的 class/id（如 banner、alert、toast）识别提示区域，
    // 避免仅依赖模型从页面文本中判断状态信息。
    // 沿祖先链查找，因为提示文本可能包裹在没有 class 的子元素中。
    const _HINT_CLASS_RE = /banner|result|alert|toast|notice|message|msg|status|tip|feedback/i;
    const isHintContainer = (el) => {
        let node = el;
        while (node && node !== document.body) {
            const cls = typeof node.className === "string" ? node.className : "";
            const id = node.id || "";
            if (_HINT_CLASS_RE.test(cls) || _HINT_CLASS_RE.test(id)) {
                return true;
            }
            node = node.parentElement;
        }
        return false;
    };
    const serializeTable = (table) => {
        const rows = Array.from(table.querySelectorAll("tr")).filter(isVisible);
        const lines = rows.map((tr) => {
            const cells = Array.from(tr.querySelectorAll("th, td")).filter(isVisible);
            const cellTexts = cells.map((c) =>
                (c.innerText || "").trim().replace(/\s+/g, " ")
            );
            return "| " + cellTexts.join(" | ") + " |";
        });
        return lines.join("\n");
    };
    const tables = Array.from(document.querySelectorAll("table")).filter(isVisible);
    const walker = document.createTreeWalker(
        document.body,
        NodeFilter.SHOW_TEXT,
        {
            acceptNode(node) {
                const parent = node.parentElement;
                if (!parent) return NodeFilter.FILTER_REJECT;
                if (skipTags.has(parent.tagName)) return NodeFilter.FILTER_REJECT;
                if (!isVisible(parent)) return NodeFilter.FILTER_REJECT;
                if (isTableDescendant(parent)) return NodeFilter.FILTER_REJECT;
                if (!node.textContent || !node.textContent.trim()) {
                    return NodeFilter.FILTER_SKIP;
                }
                return NodeFilter.FILTER_ACCEPT;
            },
        }
    );
    // 给关键标签加最基础的结构前缀——标题用
    // "# "，按钮/tab 用 "[按钮] "，列表项用 "- "，命中"提示/结果反馈容器"
    // 命名模式的用 "[提示] "——不引入完整 DOM 树，只是让 LLM 不必再靠猜测
    // 区分"这是标题"/"这是提示"还是普通正文。
    const prefixFor = (tag, el) => {
        if (/^H[1-6]$/.test(tag)) return "# ";
        if (tag === "BUTTON") return "[按钮] ";
        if (tag === "LI") return "- ";
        if (isHintContainer(el)) return "[提示] ";
        return "";
    };
    const parts = [];
    let node;
    while ((node = walker.nextNode())) {
        const tag = node.parentElement.tagName;
        parts.push(prefixFor(tag, node.parentElement) + node.textContent.trim());
    }
    // 表格统一追加在最后，用 [表格] 标注开头，避免和上面的普通文本
    // 混在一起分不清；这里没有按表格在文档中的原始位置做精确插入
    // （对绝大多数任务场景足够，若页面有多段正文夹杂多个表格、且顺序
    // 很关键，需要进一步改成按 DOM 顺序插入）。
    tables.forEach((table) => {
        const serialized = serializeTable(table);
        if (serialized.trim()) {
            parts.push("[表格]\n" + serialized);
        }
    });
    return parts.join("\n");
}
"""

# 提取交互元素：button > a > input > select 的优先级顺序，
# 选择器绑定到具体元素，避免相同文本出现在不同类型元素时误匹配。
_EXTRACT_ELEMENTS_JS = """
({maxElements, offset}) => {
    const isVisible = (el) => {
        const rect = el.getBoundingClientRect();
        const style = window.getComputedStyle(el);
        return (
            rect.width > 0 &&
            rect.height > 0 &&
            style.display !== "none" &&
            style.visibility !== "hidden"
        );
    };

    const buildSelector = (el) => {
        const tag = el.tagName.toLowerCase();
        const fullCssPath = () => {
            const parts = [];
            let node = el;
            while (node && node !== document.body) {
                const nodeTag = node.tagName.toLowerCase();
                const sameTagSiblings = Array.from(node.parentElement ? node.parentElement.children : [])
                    .filter((sibling) => sibling.tagName === node.tagName);
                parts.unshift(`${nodeTag}:nth-of-type(${sameTagSiblings.indexOf(node) + 1})`);
                node = node.parentElement;
            }
            return `css=body > ${parts.join(" > ")}`;
        };
        if (el.id) {
            const selector = `#${CSS.escape(el.id)}`;
            if (document.querySelectorAll(selector).length === 1) return `css=${selector}`;
        }
        if (el.name) {
            const selector = `${tag}[name=${CSS.escape(el.name)}]`;
            if (document.querySelectorAll(selector).length === 1) return `css=${selector}`;
        }
        return fullCssPath();
    };

    const centerObscured = (el) => {
        const rect = el.getBoundingClientRect();
        const left = Math.max(0, rect.left);
        const right = Math.min(window.innerWidth, rect.right);
        const top = Math.max(0, rect.top);
        const bottom = Math.min(window.innerHeight, rect.bottom);
        if (right <= left || bottom <= top) return false;
        const hit = document.elementFromPoint((left + right) / 2, (top + bottom) / 2);
        return hit !== null && !el.contains(hit);
    };

    const roleFor = (el) => {
        const explicit = el.getAttribute("role");
        if (explicit) return explicit;
        const tag = el.tagName.toLowerCase();
        if (tag === "a") return "link";
        if (tag === "button") return "button";
        if (tag === "input") return `input:${el.type || "text"}`;
        if (tag === "select") return "select";
        return tag;
    };

    const nameFor = (el) => {
        // 对表单控件，必须优先看"当前实际值"，value 为空时才退化到
        // placeholder / aria-label 作为提示信息展示。
        const tag = el.tagName.toLowerCase();
        if (tag === "input" || tag === "textarea") {
            const value = el.value;
            if (value) return String(value);
            const placeholder = el.getAttribute("placeholder");
            if (placeholder) return placeholder;
            const aria = el.getAttribute("aria-label");
            if (aria) return aria;
            return "";
        }
        if (tag === "select") {
            const selected = el.selectedOptions && el.selectedOptions[0];
            if (selected) return selected.text.trim();
            return "";
        }
        const text = (el.innerText || "").trim();
        if (text) return text;
        const aria = el.getAttribute("aria-label");
        if (aria) return aria;
        const placeholder = el.getAttribute("placeholder");
        if (placeholder) return placeholder;
        const value = el.value;
        if (value) return String(value);
        return "";
    };

    // 新增：<a> 标签的 href 属性。textContent/innerText 采集不到这个
    // 不可见属性，此前 Planner/Extractor 都看不到链接指向哪里，只能靠 LLM 幻觉编造。
    const hrefFor = (el) => {
        if (el.tagName.toLowerCase() !== "a") return null;
        const href = el.getAttribute("href");
        return href === null ? null : href;
    };

    // button > a > input > select 优先级
    const groups = [
        Array.from(document.querySelectorAll("button")),
        Array.from(document.querySelectorAll("a")),
        Array.from(document.querySelectorAll("input")),
        Array.from(document.querySelectorAll("select")),
    ];

    const seen = new Set();
    const results = [];
    let skipped = 0;
    for (const group of groups) {
        for (const el of group) {
            if (results.length >= maxElements) break;
            if (!isVisible(el)) continue;
            const selector = buildSelector(el);
            const href = hrefFor(el);
            // 对 <a> 元素额外把 href 并入去重 key，文字相同但目标不同的链接不再被误判为重复。
            const dedupeKey = href !== null ? `${selector}::${href}` : selector;
            if (seen.has(dedupeKey)) continue;
            seen.add(dedupeKey);
            if (skipped < offset) {
                skipped += 1;
                continue;
            }
            results.push({
                role: roleFor(el),
                name: nameFor(el),
                selector: selector,
                href: href,
                center_obscured: centerObscured(el),
            });
        }
        if (results.length >= maxElements) break;
    }
    return results.slice(0, maxElements);
}
"""


class BrowserStateObserver:
    """从 Playwright Page 提取结构化观察结果（不含完整 HTML）。"""

    def __init__(
        self, config: AgentConfig, tracer: TraceLogger, vision: bool = False
    ) -> None:
        self.config = config
        self.tracer = tracer
        # VISION-001：vision=True 时 observe() 额外采集一张 JPEG 截图并
        # base64 编码进 ObserveResult。默认 False，不改变现有纯文本观察行为
        self.vision = vision
        self._restricted_page_states: dict[tuple[str, str], ContentSafetyAssessment] = {}

    def reset_content_safety(self) -> None:
        self._restricted_page_states.clear()

    async def observe(
        self, page, *, max_elements: int | None = None, element_offset: int = 0,
    ) -> ObserveResult:
        """采集当前页面状态，返回 ObserveResult。

        步骤：
        1. 等待页面网络空闲，降低动态渲染（React/Vue）读取半成品 DOM 的概率。
        2. 提取 url / title。
        3. JS 提取可见文本，Python 侧截断到 obs_text_limit 字符。
        4. JS 提取交互元素，默认最多 obs_max_elements 条。
        5. 截图落盘到 tracer 分配的路径。
        """
        try:
            await page.wait_for_load_state(
                "networkidle", timeout=self.config.browser_timeout
            )
        except PlaywrightTimeoutError as exc:
            # networkidle 超时不应直接判为致命错误（长轮询/SSE 页面永远不会 idle），
            # 降级继续采集，仅记录一条 warning 供排查，不中断流程。
            logger.warning(
                "等待 networkidle 超时（timeout_ms=%d），降级继续采集当前 DOM 状态: %s",
                self.config.browser_timeout,
                BrowserError(
                    "等待 networkidle 超时，降级继续采集当前 DOM 状态",
                    action="wait_for_load_state",
                    timeout_ms=self.config.browser_timeout,
                ),
                exc_info=exc,
            )

        # networkidle 只保证"没有活跃网络请求"，不保证 JS 渲染/动画/懒加载
        # 已完成写入 DOM（常见于 SPA 首屏渲染后仍有一次 setState 补数据）。
        # 额外等待固定 500ms 作为廉价的兜底，牺牲少量延迟换取更稳定的采集结果；
        # 若失败（页面已关闭等）不影响主流程，静默忽略即可。
        try:
            await page.wait_for_timeout(500)
        except PlaywrightError:
            # 页面已关闭等场景下静默忽略，不影响主流程
            pass

        url = page.url
        title = await page.title()

        raw_text: str = await page.evaluate(_EXTRACT_TEXT_JS)
        # 必须在截断之前对完整 raw_text 求 hash：visible_text_summary 会被
        # 截到 obs_text_limit（默认 3000）字符，如果拿截断后的文本去判断
        # "页面是否变化"（例如 browser_extract 的缓存判断），两次
        # observe 只要前 3000 字符恰好相同，截断之后发生的真实变化
        # （比如表格追加了新行）就会被吞掉，出现假阳性。text_hash 覆盖
        # 完整文本，不受截断影响。
        text_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
        visible_text_summary = self._truncate_text(raw_text, self.config.obs_text_limit)

        element_limit = self.config.obs_max_elements if max_elements is None else max_elements
        raw_elements: list[dict] = await page.evaluate(
            _EXTRACT_ELEMENTS_JS, {"maxElements": element_limit, "offset": element_offset},
        )
        interactive_elements: list[Element] = []
        for item in raw_elements[:element_limit]:
            element = Element(
                role=item.get("role", ""),
                name=item.get("name", ""),
                selector=item.get("selector", ""),
                href=item.get("href"),
            )
            if item.get("center_obscured") is True:
                element["center_obscured"] = True
            interactive_elements.append(element)

        content_safety = merge_content_safety(
            inspect_untrusted_content(title, "page_title"),
            inspect_untrusted_content(visible_text_summary, "visible_text"),
            *(inspect_untrusted_content(item["name"], "interactive_element") for item in interactive_elements),
            *(inspect_untrusted_content(item["href"], "interactive_href") for item in interactive_elements if item.get("href")),
        )
        page_state = (url, text_hash)
        prior_safety = self._restricted_page_states.get(page_state)
        if prior_safety is not None:
            content_safety = merge_content_safety(prior_safety, content_safety)
        if content_safety["status"] != "clean":
            self._restricted_page_states[page_state] = content_safety
        screenshot_path = ""
        if content_safety["status"] == "clean":
            screenshot_path = self.tracer.next_screenshot_path()
            try:
                await page.screenshot(path=screenshot_path)
            except Exception as exc:
                raise BrowserError(
                    "截图失败",
                    action="screenshot",
                    selector=None,
                ) from exc
        else:
            # suspected / blocked 页面仍可在内存中供 Planner/Selector 使用，
            # 但不得把可能含注入文字的 PNG 作为 trace artifact 留盘。
            self.tracer.clear_last_screenshot()

        result = ObserveResult(
            url=url,
            title=title,
            visible_text_summary=visible_text_summary,
            text_hash=text_hash,
            interactive_elements=interactive_elements,
            screenshot_path=screenshot_path,
            content_safety=content_safety,
        )

        if self.vision:
            # 单独用 JPEG（quality=80）而非落盘的 PNG trace 截图：JPEG 体积
            # 明显更小，risk 备注里 +500~2000 token 的估算就是按 JPEG 口径算的，
            # 复用 PNG trace 截图会让费用进一步上涨。
            # 这次采集失败不应该拖垮整步观察——文本侧数据已经拿到了，
            # 这里只记录 warning，把 screenshot_b64 显式置 None，交给
            # 下游 Planner/ActionSelector 按“没有图像”退化为纯文本请求。
            try:
                screenshot_bytes = await page.screenshot(type="jpeg", quality=80)
                result["screenshot_b64"] = base64.b64encode(screenshot_bytes).decode()
            except Exception as exc:
                logger.warning("vision 截图采集失败，本步退化为纯文本观察: %s", exc)
                result["screenshot_b64"] = None

        return result

    @staticmethod
    def _truncate_text(text: str, limit: int) -> str:
        """折叠行内多余空白，保留换行分隔符，再按字符数截断到 limit。"""
        # 只折叠横向空白（空格/Tab），保留换行，让 LLM 能感知列表项边界
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n\s*\n", "\n", text)  # 合并连续空行为单个换行
        return text.strip()[:limit]
