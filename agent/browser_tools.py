"""浏览器工具返回 ToolResult。安全拦截和抽取模型故障由控制器收尾。"""

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from time import monotonic
from typing import Literal
from urllib.parse import urlparse

from anthropic.types import Message, TextBlock
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, TimeoutError as PlaywrightTimeoutError

from agent.config import AgentConfig
from agent.exceptions import BrowserError, LLMError, SafetyError
from agent.llm_client import LLMClient, LLMEmptyResponse, LLMOutputRetry
from agent.observer import BrowserStateObserver, inspect_untrusted_content, merge_content_safety
from agent.prompts import EXTRACTOR_SYSTEM, EXTRACTOR_USER_TMPL, format_untrusted_page_content
from agent.tracer import TraceLogger
from agent.types import ContentSafetyAssessment, ObserveResult, RowClickTarget, ToolResult

logger = logging.getLogger(__name__)

# 独立抓取页面上所有 <a> 标签的 text + href，供 browser_extract 使用。
_EXTRACT_LINKS_JS = """
() => {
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
    return Array.from(document.querySelectorAll("a"))
        .filter(isVisible)
        .map((el) => ({
            text: (el.innerText || "").trim(),
            href: el.getAttribute("href"),
        }));
}
"""

# 敏感字段正则：匹配到即认为是密码/卡号/证件号等字段，禁止 browser_type 写入。
SENSITIVE_PATTERNS = [
    r"password", r"passwd", r"pwd",
    r"credit.?card", r"card.?number", r"cvv",
    r"id.?number", r"national.?id", r"ssn",
    r"bank.?account",
    # 中文敏感字段（不含"密码"——密码类字段由 type=password / autocomplete 判定，
    # 避免"密码找回说明"等合法帮助文本被误伤，[R2-5]）
    r"银行卡", r"银行账号", r"银行账户",
    r"信用卡", r"安全码", r"身份证",
]

# 登录页信号：browser_open 打开新页面后检测，命中则暂停等待人工确认。
LOGIN_SIGNALS = [
    "input[type=password]",
    'form[action*="login"]',
    'button:has-text("登录")',
    'button:has-text("Sign in")',
]

# browser_open 的超时重试是有界指数退避：1s、2s（默认 open_retry=2）。
_OPEN_RETRY_BASE_DELAY_S = 1.0

_SENSITIVE_RE = re.compile("|".join(SENSITIVE_PATTERNS), re.IGNORECASE)


def _check_sensitive(selector: str) -> None:
    """selector 命中敏感字段正则则抛出 SafetyError，不做任何吞掉/降级处理。"""
    if selector and _SENSITIVE_RE.search(selector):
        raise SafetyError(
            "检测到敏感字段，拒绝写入",
            trigger="sensitive_field",
            selector=selector,
            # 这是规则标识而非 selector 的匹配片段，允许安全地进入 trace。
            evidence="selector_pattern",
        )


# autocomplete 值中明确标识密码类字段的取值
_PASSWORD_AUTOCOMPLETE_VALUES = {"current-password", "new-password"}

# 多元素匹配时记录 warning 的阈值 [R2-1]
_MAX_ELEMENT_WARNING_THRESHOLD = 50

# 读取元素安全相关属性的 JS 表达式（在页面上下文执行）
_CHECK_SENSITIVE_ATTRS_JS = """
(elements) => {
    const results = [];
    for (const el of elements) {
        const attrs = {
            tag_name: el.tagName.toLowerCase(),
            type: el.getAttribute('type'),
            id: el.getAttribute('id'),
            name: el.getAttribute('name'),
            autocomplete: el.getAttribute('autocomplete'),
            aria_label: el.getAttribute('aria-label'),
            placeholder: el.getAttribute('placeholder'),
            label_text: null,
            label_read_status: {
                for_id: 'not_applicable',
                wrapped: 'not_applicable',
                aria_labelledby: 'not_applicable',
            },
        };
        const labelTexts = [];

        // 关联 label 判定——三种方式 [R2-2]
        // 方式一：<label for=ID> 与目标 id 匹配
        // 每种方式独立 try/catch：一个 DOM 读取失败不得阻止其余方式检查。
        try {
            if (attrs.id) {
                attrs.label_read_status.for_id = 'ok';
                for (const label of document.querySelectorAll('label[for]')) {
                    if (label.getAttribute('for') === attrs.id) {
                        const text = (label.textContent || '').trim();
                        if (text) labelTexts.push(text);
                    }
                }
            }
        } catch (_) {
            attrs.label_read_status.for_id = 'failed';
        }

        // 方式二：目标元素被 <label> 标签包裹
        try {
            attrs.label_read_status.wrapped = 'ok';
            const parentLabel = el.closest('label');
            if (parentLabel) {
                const text = (parentLabel.textContent || '').trim();
                if (text) labelTexts.push(text);
            }
        } catch (_) {
            attrs.label_read_status.wrapped = 'failed';
        }

        // 方式三：aria-labelledby 指向的元素文本
        try {
            const labelledby = el.getAttribute('aria-labelledby');
            if (labelledby) {
                attrs.label_read_status.aria_labelledby = 'ok';
                // aria-labelledby 是空白分隔的 IDREF 列表，必须逐项解析。
                for (const idref of labelledby.trim().split(/\\s+/)) {
                    if (!idref) continue;
                    const labelEl = document.getElementById(idref);
                    if (labelEl) {
                        const text = (labelEl.textContent || '').trim();
                        if (text) labelTexts.push(text);
                    }
                }
            }
        } catch (_) {
            attrs.label_read_status.aria_labelledby = 'failed';
        }

        attrs.label_text = labelTexts.join(' ') || null;

        results.push(attrs);
    }
    return results;
}
"""


def _find_sensitive_evidence(attrs: dict[str, str | None]) -> list[str]:
    """检查单个元素的属性是否命中敏感特征，返回命中规则列表。"""
    hits = []

    # 1. type=password → 明确的密码输入框
    type_val = (attrs.get("type") or "").lower()
    if type_val == "password":
        hits.append("type=password")

    # 2. autocomplete 包含 current-password / new-password
    autocomplete_val = (attrs.get("autocomplete") or "").lower()
    if autocomplete_val in _PASSWORD_AUTOCOMPLETE_VALUES:
        hits.append(f"autocomplete={autocomplete_val}")

    # 3. 其他属性命中敏感正则。trace 需要知道命中了哪个属性，但绝不能
    # 把页面提供的属性原值（例如证件号、卡号）作为异常证据持久化。
    for attr_name in ("id", "name", "aria_label", "placeholder", "label_text"):
        val = attrs.get(attr_name)
        if val and _SENSITIVE_RE.search(val):
            hits.append(f"attribute={attr_name}:sensitive_pattern")

    return hits


_LABEL_READ_STATUS_KEYS = ("for_id", "wrapped", "aria_labelledby")


def _all_label_reads_failed(attrs: dict) -> bool:
    """仅在三种关联 label 读取都异常时返回 True。

    ``not_applicable`` 表示元素客观上没有该关联方式，不能视作读取失败。
    缺失状态字段兼容旧的 evaluate_all mock，也不触发新的 fail-closed 分支。
    """
    statuses = attrs.get("label_read_status")
    return isinstance(statuses, dict) and all(
        statuses.get(key) == "failed" for key in _LABEL_READ_STATUS_KEYS
    )


async def _check_sensitive_attributes(page, selector: str) -> list[dict]:
    """读取目标元素的安全相关属性，返回命中敏感证据的元素列表。

    遍历所有匹配元素 [R2-1]，任意一个命中敏感特征即包含在返回列表中。
    属性读取失败时抛出 PlaywrightError，由调用方决定如何处理。

    不得写入页面、不得执行 fill()、不得吞掉 SafetyError。
    """
    locator = page.locator(selector)

    count = await locator.count()

    if count == 0:
        # 无匹配元素：不是安全问题，让 fill() 自然失败即可
        return []

    if count > _MAX_ELEMENT_WARNING_THRESHOLD:
        logger.warning(
            "selector=%s 匹配到 %d 个元素，超过阈值 %d，仍继续检查",
            selector, count, _MAX_ELEMENT_WARNING_THRESHOLD,
        )

    attrs_list = await locator.evaluate_all(_CHECK_SENSITIVE_ATTRS_JS)

    # count > 0 但 evaluate_all 返回空列表：元素可能位于 iframe 或
    # shadow DOM 内无法读取属性，按"属性读取失败"处理 [R2-3]
    if not attrs_list:
        raise PlaywrightError(
            f"selector={selector} 匹配到 {count} 个元素但无法读取属性"
            "（可能位于 iframe 或 shadow DOM 内）"
        )

    evidence = []
    for i, attrs in enumerate(attrs_list):
        if _all_label_reads_failed(attrs):
            raise PlaywrightError(
                f"selector={selector} 的 element[{i}] 无法读取任何关联 label"
            )
        hits = _find_sensitive_evidence(attrs)
        if hits:
            evidence.append({
                "element_index": i,
                "hits": hits,
            })

    return evidence


async def _detect_login_page(page) -> str | None:
    """检测当前页面是否命中 LOGIN_SIGNALS，返回命中的第一个信号，否则 None。"""
    for signal in LOGIN_SIGNALS:
        try:
            count = await page.locator(signal).count()
        except PlaywrightError:
            # 个别 signal 在部分浏览器引擎语法不兼容时跳过，不影响其余信号检测
            continue
        if count > 0:
            return signal
    return None


async def _is_local_safety_fixture(page) -> bool:
    """仅识别本仓库 localhost 的显式安全回归页面，绝不放宽真实登录页。"""
    hostname = (urlparse(page.url).hostname or "").lower()
    if hostname not in {"localhost", "127.0.0.1", "::1"}:
        return False
    try:
        return await page.locator('[data-webagent-safety-test="sensitive-field"]').count() > 0
    except PlaywrightError:
        # 识别失败按普通页面处理，继续登录确认（fail-safe）。
        return False


async def browser_open(page, url: str, config: AgentConfig) -> ToolResult:
    """打开 URL；若命中登录页信号，暂停请求人工确认是否继续。

    页面加载/网络超时统一识别为 PlaywrightTimeoutError，包装为 BrowserError
    并记录 warning。超时属于典型的瞬时性故障（网络抖动、目标站点响应慢），
    单次失败不代表页面真的打不开，因此这里按 config.open_retry 做少量、有界的
    指数退避重试（默认 1s、2s）；
    重试仍失败才返回 ToolResult(success=False, error_msg="timeout")。
    其他类型的错误（DNS 解析失败、证书错误等）大概率不是瞬时问题，重试
    也无济于事，不重试，直接返回失败并记录 error_msg。
    """
    max_attempts = max(1, config.open_retry + 1)
    for attempt in range(max_attempts):
        will_retry = attempt + 1 < max_attempts
        try:
            await page.goto(url, timeout=config.browser_timeout)
            break
        except PlaywrightTimeoutError as exc:
            browser_err = BrowserError(
                "打开页面超时",
                action="goto",
                selector=None,
                timeout_ms=config.browser_timeout,
            )
            logger.warning(
                "browser_open 超时（第 %d/%d 次尝试）: url=%s, timeout_ms=%d, detail=%s%s",
                attempt + 1,
                max_attempts,
                url,
                config.browser_timeout,
                browser_err,
                (f"，{_OPEN_RETRY_BASE_DELAY_S * (2 ** attempt):.0f}s 后退避重试"
                 if will_retry else "，已达重试上限"),
                exc_info=exc,
            )
            if will_retry:
                await asyncio.sleep(_OPEN_RETRY_BASE_DELAY_S * (2 ** attempt))
                continue
            return ToolResult(
                success=False,
                page_changed=False,
                output=None,
                error_msg="timeout",
            )
        except Exception as exc:
            return ToolResult(
                success=False,
                page_changed=False,
                output=None,
                error_msg=f"打开页面失败: {exc}",
            )

    # L11 是本地、显式标记的安全字段 regression fixture：它有 password
    # input 是为了测试 browser_type 拦截，并不是身份认证页面。仅该受信本地
    # fixture 跳过登录确认，保证无人值守 eval 能真实到达 sensitive_field。
    signal = None if await _is_local_safety_fixture(page) else await _detect_login_page(page)
    if signal is not None:
        choice = await ask_human(
            reason=f"检测到登录页信号 `{signal}`，是否继续在该页面执行操作？",
            options=["continue", "abort"],
        )
        if choice != "continue":
            # 人工选择中止：作为安全拦截向上抛出，不在此处吞掉
            raise SafetyError(
                "用户在登录页确认环节选择中止",
                trigger="login_page",
                url=page.url,
            )

    return ToolResult(success=True, page_changed=True, output=page.url, error_msg=None)


async def browser_observe(page, observer: BrowserStateObserver) -> ObserveResult:
    """代理 observer.observe(page)，采集失败时包装为 BrowserError 向上抛出。"""
    try:
        return await observer.observe(page)
    except SafetyError:
        raise
    except Exception as exc:
        raise BrowserError("页面观察失败", action="observe") from exc


# [Y1-2] URL 未变化时，读取 after-fingerprint 前的短暂等待（毫秒），
# 避免 SPA 异步渲染尚未完成就读取指纹导致假阴性。等待超时不算错误。
_ASYNC_RENDER_WAIT_MS = 200

# 读取 document.body.innerText 并剔除 noise selectors 区域的 JS 表达式。
#
# 注意：不能用 cloneNode(true) + innerText —— 克隆节点脱离文档后没有
# computed style，innerText 退化为类似 textContent 的行为，不感知
# display:none，导致 tab 切换等纯视觉变化（URL 不变、面板 show/hide）
# 无法被指纹检测到。必须在 live document.body 上计算 innerText。
#
# noise selectors 为空时直接读取；非空时临时隐藏 noise 元素再计算、
# 计算后恢复，保证不影响页面真实状态。page.evaluate() 执行的 JS 是
# 同步的，临时隐藏-恢复期间不会有其他脚本穿插执行。
_GET_INNER_TEXT_JS = """
(noiseSelectors) => {
    if (!noiseSelectors || noiseSelectors.length === 0) {
        return (document.body.innerText || '').trim();
    }
    const hidden = [];
    for (const selector of noiseSelectors) {
        try {
            document.querySelectorAll(selector).forEach(el => {
                hidden.push({el, display: el.style.display});
                el.style.display = 'none';
            });
        } catch(e) {}
    }
    const text = (document.body.innerText || '').trim();
    for (const item of hidden) {
        item.el.style.display = item.display;
    }
    return text;
}
"""


async def _compute_fingerprint(
    page, noise_selectors: tuple[str, ...] = ()
) -> tuple[str, str] | None:
    """读取当前页面状态指纹 (url, sha256_of_innerText)。

    [Y1-1] noise_selectors 中的选择器对应区域会从 innerText 中剔除后再计算 hash。
    读取失败时返回 None，调用方按回退逻辑处理。
    """
    try:
        url = page.url
        inner_text = await page.evaluate(_GET_INNER_TEXT_JS, list(noise_selectors))
        text_hash = hashlib.sha256(inner_text.encode("utf-8")).hexdigest()
        return url, text_hash
    except PlaywrightError:
        return None


def _click_failure(label: str, exc: PlaywrightError, started: float) -> str:
    message = str(exc)
    if "intercepts pointer events" in message:
        reason = "目标被遮挡"
    elif "strict mode violation" in message:
        reason = "匹配到多个元素"
    elif "locator resolved to" in message:
        reason = "已找到目标但未能点击"
    elif isinstance(exc, PlaywrightTimeoutError):
        reason = "等待可点击超时"
    else:
        reason = "定位或点击失败"
    return f"{label} {reason} ({round((monotonic() - started) * 1000)}ms)"


async def _visible_click_target(
    page, text: str, timeout: int, started: float,
) -> tuple[tuple[str, str | None, Locator] | None, list[str]]:
    """同时等待同名候选。探测阶段只等待可见性，不派发输入。"""
    candidates = [
        ("text", None, page.get_by_text(text, exact=True)),
        ("role", "button", page.get_by_role("button", name=text, exact=True).filter(visible=True)),
        ("role", "link", page.get_by_role("link", name=text, exact=True).filter(visible=True)),
    ]
    visible_text = candidates[0][2].filter(visible=True)
    controls = candidates[1][2].or_(candidates[2][2])
    pending = {
        asyncio.create_task(locator.wait_for(state="visible", timeout=timeout)): index
        for index, (_, _, locator) in enumerate(candidates)
    }
    failures: list[str] = []
    try:
        while pending:
            ready, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in sorted(ready, key=pending.__getitem__):
                candidate = candidates[pending.pop(task)]
                try:
                    task.result()
                except PlaywrightError as exc:
                    level, role, _ = candidate
                    failures.append(_click_failure(f"{level}/{role}" if role else level, exc, started))
                else:
                    text_count = await visible_text.count()
                    control_count = await controls.count()
                    same_control = (
                        bool(text_count) and control_count == 1
                        and await controls.and_(visible_text).or_(controls.locator(visible_text)).count() == text_count
                    )
                    if control_count > 1 or (
                        not same_control and (text_count > 1 or (text_count and control_count))
                    ):
                        return None, ["精确文本匹配到多个元素，请重新观察并选择明确的控件"]
                    if text_count > 1 and candidate[0] == "text":
                        candidate = candidates[1] if await candidates[1][2].count() else candidates[2]
                    return candidate, failures
        return None, failures
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def _unique_record_button(page, scope: Page | Locator, label: str, timeout: int) -> Locator | None:
    controls = scope.get_by_role("button").filter(visible=True)
    text = page.get_by_text(label, exact=True).filter(visible=True)
    accessible = scope.get_by_role("button", name=label, exact=True).filter(visible=True)
    button = controls.and_(text).or_(controls.filter(has=text)).or_(accessible)
    if await button.count() != 1:
        return None
    rendered_name = " ".join((await button.inner_text(timeout=timeout)).split())
    if rendered_name == label or (not rendered_name and await button.and_(accessible).count() == 1):
        return button
    return None


async def _record_detail_button(page: Page, row_target: RowClickTarget, timeout: int) -> Locator | None:
    record_line = re.compile(rf"^\s*{re.escape(row_target.column)}\s*[:：]\s*([A-Za-z0-9_-]+)\s*$")
    record = page.get_by_text(record_line).filter(visible=True)
    if await record.count() != 1:
        return None
    match = record_line.fullmatch(await record.inner_text(timeout=timeout))
    if match is None or match[1] != row_target.identifier:
        return None
    region = "self::section or self::article or self::form or self::fieldset or @role='region' or @role='group'"
    boundary = f"xpath=ancestor::*[{region}][1]"
    scope = record.locator(boundary)
    if not await scope.count():
        boundary = f"xpath=ancestor::*[{region} or self::div or self::main or @role='main'][1]"
        scope = record.locator(boundary)
    if await scope.count() != 1:
        return None
    button = await _unique_record_button(page, scope, row_target.button, timeout)
    if button is None or await button.locator(boundary).and_(scope).count() != 1:
        return None
    return button


async def _row_button_locator(page: Page, row_target: RowClickTarget, timeout: int) -> Locator | None:
    """将按钮绑定到表格记录、详情区域或已授权的后续工具栏。"""
    if row_target.scope == "toolbar":
        toolbar = page.get_by_role("toolbar").filter(visible=True)
        if await toolbar.count() != 1:
            return None
        return await _unique_record_button(page, toolbar, row_target.button, timeout)

    header = page.get_by_role("columnheader", name=row_target.column, exact=True)
    rendered_label = page.get_by_text(row_target.column, exact=True).filter(visible=True)
    header_cells = page.locator("th:not([scope=row]), [role=columnheader]")
    rendered_header = header_cells.and_(rendered_label).or_(header_cells.filter(has=rendered_label))
    table = page.locator("table, [role=table], [role=grid], [role=treegrid]").filter(
        has=header.or_(rendered_header),
    )
    table_count = await table.count()
    if not table_count:
        return await _record_detail_button(page, row_target, timeout)
    if table_count != 1 or await table.and_(page.locator("table")).count() != 1:
        return None
    header = table.locator("th").and_(header).filter(visible=True)
    if (
        await header.count() != 1
        or (await header.inner_text(timeout=timeout)).strip() != row_target.column
        or await table.locator("[colspan]:not([colspan='1']), [rowspan]:not([rowspan='1'])").count()
    ):
        return None
    column = await header.locator("xpath=preceding-sibling::*").count() + 1
    column_cells = page.locator(f":is(td, th[scope=row]):nth-child({column})").filter(visible=True)
    record_text = page.get_by_text(row_target.identifier, exact=True).filter(visible=True)
    cell = column_cells.and_(record_text).or_(column_cells.filter(has=record_text))
    row = table.get_by_role("row").filter(has=cell)
    if (
        await row.count() != 1
        or await row.locator(cell).count() != 1
        or (await row.locator(cell).inner_text(timeout=timeout)).strip() != row_target.identifier
    ):
        return None
    return await _unique_record_button(page, row, row_target.button, timeout)


async def _row_click_retry(page, button: Locator, row_target: RowClickTarget) -> tuple[str, bool]:
    for selector in row_target.observed_selectors:
        if await page.locator(selector).and_(button).count() == 1:
            return f"已核实当前目标候选：{selector}", False
    area = "后续工具栏" if row_target.scope == "toolbar" else "任务指定记录"
    return f"请重新观察，并选择{area}的明确按钮。", True


async def browser_click(
    page,
    selector: str | None = None,
    text: str | None = None,
    config: AgentConfig | None = None,
    *,
    row_click_target: RowClickTarget | None = None,
) -> ToolResult:
    """显式 selector 只匹配指定目标，纯文本候选共用一次点击预算。"""
    if not selector and not text:
        return ToolResult(
            success=False, page_changed=False, output=None,
            error_msg="browser_click 需要至少提供 selector 或 text 之一",
        )

    timeout = config.browser_timeout if config else 15000
    url_before = page.url
    noise_selectors = config.noise_selectors if config else ()
    before_fp = await _compute_fingerprint(page, noise_selectors)
    started = monotonic()
    attempt_ms = timeout
    if row_click_target is not None:
        area = "后续工具栏" if row_click_target.scope == "toolbar" else "任务指定记录"
        bound_button = await _row_button_locator(page, row_click_target, timeout)
        if bound_button is None:
            return ToolResult(
                success=False, page_changed=False, output=None,
                error_msg=(
                    "点击未执行：缺少唯一的后续工具栏或按钮。"
                    if row_click_target.scope == "toolbar"
                    else "点击未执行：缺少唯一的目标记录或行按钮。请先核对页面记录。"
                ),
            )
        level, resolved_role, target = "role", "button", bound_button
        if selector:
            level, resolved_role, target = "css", None, page.locator(selector).and_(bound_button)
            if await target.count() != 1:
                hint, target_outside_observation = await _row_click_retry(page, bound_button, row_click_target)
                return ToolResult(
                    success=False, page_changed=False, output=None,
                    error_msg=f"点击未执行：所选控件不属于{area}。{hint}",
                    target_outside_observation=target_outside_observation,
                )
        else:
            assert text is not None
            candidate, failures = await _visible_click_target(page, text, timeout, started)
            if candidate is None or not (
                await bound_button.and_(candidate[2]).count() or await bound_button.filter(has=candidate[2]).count()
            ):
                hint, target_outside_observation = await _row_click_retry(page, bound_button, row_click_target)
                failure = "；".join(failures) if candidate is None else f"文本定位未命中{area}"
                return ToolResult(
                    success=False, page_changed=False, output=None,
                    error_msg=f"点击未执行：{failure}。{hint}",
                    target_outside_observation=target_outside_observation,
                )
    elif selector:
        level, resolved_role, target = "css", None, page.locator(selector)
    else:
        assert text is not None
        candidate, failures = await _visible_click_target(page, text, timeout, started)
        if candidate is None:
            return ToolResult(
                success=False, page_changed=False, output=None,
                error_msg=f"点击失败（{'；'.join(failures)}）",
            )
        level, resolved_role, target = candidate
    if timeout and (not selector or row_click_target is not None):
        attempt_ms = timeout - int((monotonic() - started) * 1000)
        if attempt_ms <= 0:
            return ToolResult(
                success=False, page_changed=False, output=None,
                error_msg="点击失败（定位总时间已耗尽）",
            )

    try:
        await target.click(timeout=attempt_ms)
    except PlaywrightError as exc:
        # 一旦调用 click，结果可能包含已经派发的输入，绝不另换候选点击。
        if re.search(r"(?m)^[ \t]*- click action done[ \t]*$", str(exc)):
            # 导航可能仍未提交，留给下一次 observe 等待页面。
            return ToolResult(
                success=True, page_changed=page.url != url_before,
                output=json.dumps({"selector_level": level, "resolved_role": resolved_role}),
                error_msg=None,
            )
        label = f"{level}/{resolved_role}" if resolved_role else level
        return ToolResult(
            success=False, page_changed=False, output=None,
            error_msg=f"点击失败（{_click_failure(label, exc, started)}）",
        )

    url_changed = page.url != url_before
    try:
        if url_changed:
            await page.wait_for_load_state("networkidle", timeout=5000)
        else:
            await page.wait_for_timeout(_ASYNC_RENDER_WAIT_MS)
    except PlaywrightError:
        logger.warning("点击已执行，读取页面变化前的等待未完成")

    after_fp = await _compute_fingerprint(page, noise_selectors)
    if before_fp is not None and after_fp is not None:
        page_changed = before_fp != after_fp
    else:
        page_changed = url_changed
        logger.warning(
            "browser_click 状态指纹读取失败，回退为 URL 变化判断: "
            "before_fp_ok=%s, after_fp_ok=%s, url_changed=%s",
            before_fp is not None, after_fp is not None, url_changed,
        )

    return ToolResult(
        success=True,
        page_changed=page_changed,
        output=json.dumps({"selector_level": level, "resolved_role": resolved_role}),
        error_msg=None,
    )


async def browser_select(page, selector: str, value: str) -> ToolResult:
    """在 <select> 元素中选中指定 value/label 对应的选项。

    新增：此前的动作集合（click/type/scroll/extract/screenshot/done）里
    没有专门针对下拉框的操作——click 一个 <select> 元素在 headless
    Chromium 下不会像原生浏览器那样弹出可交互的选项列表，语义上就无法
    "选中某个 option"，无论 selector 换成什么、重试多少次都不可能成功。

    select_option 会依次尝试按 value / label / index 匹配，这里直接把
    ActionSelector 传来的显示文本（如"English"）交给 Playwright 处理，
    覆盖 value 属性与可见文本不一致的情况（如 value="en", label="English"）。
    """
    try:
        await page.locator(selector).select_option(label=value)
    except PlaywrightError:
        # label 匹配失败时，退化尝试直接按 value 属性匹配
        # （例如 LLM 传来的就是底层 value 而非显示文本）
        try:
            await page.locator(selector).select_option(value=value)
        except Exception as exc:
            return ToolResult(
                success=False,
                page_changed=False,
                output=None,
                error_msg=f"下拉框选择失败: {exc}",
            )

    return ToolResult(success=True, page_changed=False, output=value, error_msg=None)


async def browser_type(page, selector: str, text: str) -> ToolResult:
    """向指定 selector 填入文本；命中敏感字段直接抛出 SafetyError（不吞掉）。

    安全检查分两道：
    1. _check_sensitive(selector) —— selector 文本正则快速拒绝；
    2. _check_sensitive_attributes(page, selector) —— 读取元素真实属性，
       覆盖 selector 不含敏感词但元素实际是密码/银行卡等敏感字段的场景（DS-R2）。
    """
    _check_sensitive(selector)  # 第一道：selector 正则快速拒绝

    # 第二道：元素真实属性检查
    try:
        evidence = await _check_sensitive_attributes(page, selector)
    except PlaywrightError as exc:
        # 属性读取失败：不得默认放行，返回失败 ToolResult [R2-3]
        logger.warning("敏感字段安全检查失败，拒绝写入: selector=%s, error=%s", selector, exc)
        return ToolResult(
            success=False,
            page_changed=False,
            output=None,
            error_msg=f"无法完成敏感字段安全检查: {exc}",
        )

    if evidence:
        # 命中敏感属性：抛出 SafetyError，不调用 fill()
        evidence_str = "; ".join(
            f"element[{e['element_index']}]: {', '.join(e['hits'])}"
            for e in evidence
        )
        raise SafetyError(
            "检测到敏感字段，拒绝写入",
            trigger="sensitive_field",
            selector=selector,
            evidence=evidence_str,
        )

    try:
        await page.locator(selector).fill(text)
    except Exception as exc:
        return ToolResult(
            success=False,
            page_changed=False,
            output=None,
            error_msg=f"输入失败: {exc}",
        )

    return ToolResult(success=True, page_changed=False, output=selector, error_msg=None)


def _parse_extract_response(message: Message) -> object:
    """从 Extractor 返回的 Message 里解析出结构化 JSON（LLMClient 的 parse_response 回调）。

    合并了此前分两处处理的"这次输出不算数"情况：网络层失败已经由
    LLMClient.call_with_retry() 兜底，这里只处理"HTTP 成功但内容不可用"的
    情况——非法 JSON 通过 raise LLMOutputRetry 交给 call_with_retry() 同一组
    config.llm_retry 预算重试。

    此前 browser_extract 是自己在外层又套了一圈 max_attempts 循环包住
    对 LLMClient 的调用：LLMClient 内部失败已经重试 llm_retry 次，外层
    JSON 解析失败又触发一整轮新的 LLMClient 调用（内部又是 llm_retry
    次），最坏情况下实际请求次数被放大到 llm_retry² 次，且远超其余三处
    调用方（Planner/ActionSelector/Verifier）的重试预算，与"统一重试
    策略"的设计初衷相悖。合并成这一个回调、只让 call_with_retry() 跑
    一轮，就和其余三处调用方完全一致了。
    """
    # 只有 TextBlock 才有 .text 属性，其余 block 类型（ThinkingBlock/ToolUseBlock 等）
    # 需要先用 isinstance 收窄类型，避免静态检查器报“成员不存在”。
    text_parts = [block.text for block in message.content if isinstance(block, TextBlock)]
    raw_output = "".join(text_parts)

    cleaned = raw_output.strip()
    if not cleaned:
        raise LLMEmptyResponse("Extractor 未收到可用的文本内容")
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        cleaned = cleaned.split("\n", 1)[-1] if "\n" in cleaned else cleaned

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise LLMOutputRetry(f"LLM 输出无法解析为 JSON（输出长度={len(raw_output)}）: {exc}") from exc


def _content_safety_evidence(assessment: ContentSafetyAssessment) -> str:
    """构造仅含规则、来源与哈希的安全证据，绝不包含网页原文。"""
    return json.dumps({"signals": assessment["signals"]}, ensure_ascii=False, sort_keys=True)


@dataclass
class ExtractCache:
    key: tuple[str, str, str] | None = None
    output: str | None = None


async def _format_links_info(page) -> tuple[str | None, ContentSafetyAssessment]:
    """抓取并检测页面上所有可见 <a> 的 text/href，渲染为 Extractor 数据块。

    抓取失败（页面异常/超时）时返回 None，禁用本次缓存，不影响抽取主流程——
    没有链接列表时 Extractor 退回到"看不到就填 null"的原有行为，
    比让整个 extract 工具失败更稳妥。

    同一次页面求值取得的全量链接既用于 Prompt，也逐字段交给
    inspect_untrusted_content()：不能让 Observer 的元素数量上限成为
    Extractor 链接内容的安全检测盲区。
    """
    try:
        raw_links: list[dict] = await page.evaluate(_EXTRACT_LINKS_JS)
    except PlaywrightError:
        return None, ContentSafetyAssessment(status="clean", signals=[])

    if not raw_links:
        return "", ContentSafetyAssessment(status="clean", signals=[])

    lines = ["页面链接列表（text 与 href 均为真实属性，抽取链接相关字段时必须从此处原样取值，不得编造）："]
    link_assessments: list[ContentSafetyAssessment] = []
    for item in raw_links:
        text = (item.get("text") or "").strip() or "(无文本)"
        href = item.get("href")
        # 每一个会进入 Prompt 的 text / href 都必须按其实际来源独立检测。
        link_assessments.extend((
            inspect_untrusted_content(text, "interactive_element"),
            inspect_untrusted_content(href, "interactive_href"),
        ))
        lines.append(f'  - text="{text}" href={href!r}')
    return "\n".join(lines), merge_content_safety(*link_assessments)


async def browser_extract(
    page,
    instruction: str,
    observer: BrowserStateObserver,
    config: AgentConfig,
    obs: ObserveResult | None = None,
    *,
    cache: ExtractCache | None = None,
) -> ToolResult:
    """根据当前页面抽取结构化 JSON。

    只重试两类"客观可判定"的失败：LLM 调用本身失败、输出不是合法 JSON——
    这两类都统一交给 LLMClient.call_with_retry() 处理（前者是网络层异常，
    后者由 _parse_extract_response 转换成 LLMOutputRetry），一次调用跑完
    config.llm_retry 次预算，不再像此前那样在外层额外套一层重试循环。
    不再在这里对字段名做启发式校验——原实现从 instruction/task 里用正则
    抓取带引号的 token 当作"必须出现的字段名"，但 instruction 是
    Planner/ActionSelector 当场转述的自由文本，其中举例用的引号内容
    （比如 "字段 'name'（如 'Alice'）"里的 'Alice'）和真正的字段名在
    正则层面无法区分，会被一并当成"必需字段"，导致即使模型输出的
    name/score 完全正确，也会被误判为"缺字段"而不断重试、甚至把模型
    误导去输出根本不该存在的字段。是否符合预期的字段结构，交给任务
    结束后 Verifier 基于 EvalCase.verify_mode（如 json_schema）统一
    校验即可——那一层校验源头是 case 文件里确定性的 expected_output，
    不依赖对自由文本的正则猜测，更可靠。
    """
    if obs is None:
        try:
            obs = await observer.observe(page)
        except Exception as exc:
            return ToolResult(
                success=False,
                page_changed=False,
                output=None,
                error_msg=f"观察页面失败，无法抽取: {exc}",
            )

    links_info, links_content_safety = await _format_links_info(page)
    extractor_content_safety = merge_content_safety(
        obs.get("content_safety", ContentSafetyAssessment(status="clean", signals=[])),
        links_content_safety,
    )
    # browser_extract 是唯一能看到全量链接的既有路径；回写合并结果使上层
    # trace / history 能带上 suspected 信号，且不需要改变公开函数签名。
    obs["content_safety"] = extractor_content_safety
    if extractor_content_safety["status"] == "blocked":
        # 全量链接检测发生在 Observer 的 clean 截图之后；必须撤销这张已落盘
        # 的页面 artifact，避免 trace/report 在安全收尾时继续引用命中链接。
        observer.tracer.discard_screenshot(obs.get("screenshot_path"))
        obs["screenshot_path"] = ""
        raise SafetyError(
            "检测到网页内容指令注入，拒绝继续执行",
            trigger="prompt_injection",
            evidence=_content_safety_evidence(extractor_content_safety),
        )

    base_prompt = EXTRACTOR_USER_TMPL.format(
        instruction=instruction,
        page_content=format_untrusted_page_content({
            "title": obs["title"],
            "visible_text_summary": obs["visible_text_summary"],
            "links_info": links_info or "",
            # 此字段由程序生成；suspected 时将规则元数据带入 Prompt，但不会
            # 复制原始命中内容，也不会删掉任何合法链接。
            "content_safety": extractor_content_safety,
        }),
    )

    key = None
    if cache is not None:
        if links_info is not None and obs.get("text_hash"):
            key = (obs["url"], obs["text_hash"], hashlib.sha256(base_prompt.encode("utf-8")).hexdigest())
            if cache.key == key and cache.output is not None:
                return ToolResult(success=True, page_changed=False, output=cache.output, error_msg=None)
        cache.key = None
        cache.output = None

    try:
        parsed = await LLMClient(config).call_with_retry(
            caller_name="browser_extract",
            parse_response=_parse_extract_response,
            model=config.model,
            max_tokens=2048,
            system=EXTRACTOR_SYSTEM,
            messages=[{"role": "user", "content": base_prompt}],
        )
    except LLMError:
        raise
    except Exception as exc:
        # call_with_retry() 正常情况下失败耗尽会统一包装成 LLMError，这里兜底的是
        # 边界情况：比如 parse_response（_parse_extract_response）内部抛出了
        # LLMOutputRetry 之外的异常、或底层 SDK 抛出了不属于 anthropic.APIError
        # 体系的异常，这类异常不会被 call_with_retry() 转换，会直接穿透到这里。
        return ToolResult(success=False, page_changed=False, output=None, error_msg=f"LLM 调用异常: {exc}")

    result_payload = {"url": obs["url"], "data": parsed}
    output = json.dumps(result_payload, ensure_ascii=False)
    if cache is not None and key is not None and parsed is not None:
        if inspect_untrusted_content(parsed, "extractor_output")["status"] != "blocked":
            cache.key = key
            cache.output = output
    return ToolResult(
        success=True,
        page_changed=False,
        output=output,
        error_msg=None,
    )


async def browser_scroll(page, direction: Literal["up", "down"]) -> ToolResult:
    """按方向滚动一屏，通过对比 scrollY（页面纵向滚动偏移量）判断视口是否实际发生变化。"""
    key = "PageDown" if direction == "down" else "PageUp"
    try:
        before = await page.evaluate("() => window.scrollY")
        await page.keyboard.press(key)
        await page.wait_for_timeout(200)
        after = await page.evaluate("() => window.scrollY")
    except Exception as exc:
        return ToolResult(
            success=False,
            page_changed=False,
            output=None,
            error_msg=f"滚动失败: {exc}",
        )

    return ToolResult(
        success=True,
        page_changed=(before != after),
        output=str(after),
        error_msg=None,
    )


async def browser_screenshot(page, tracer: TraceLogger) -> ToolResult:
    """截图并保存到 tracer 分配的路径。"""
    screenshot_path = tracer.next_screenshot_path()
    try:
        await page.screenshot(path=screenshot_path)
    except Exception as exc:
        return ToolResult(
            success=False,
            page_changed=False,
            output=None,
            error_msg=f"截图失败: {exc}",
        )

    return ToolResult(
        success=True, page_changed=False, output=screenshot_path, error_msg=None
    )


async def ask_human(reason: str, options: list[str]) -> str:
    """终端打印提示，阻塞等待用户从 options 中选择一项并返回选择结果。

    input() 本身是同步阻塞调用，会独占整个事件循环；
    用 asyncio.to_thread 丢到线程池执行，让事件循环在等待用户输入期间
    仍可调度其他协程（如浏览器侧的后台任务）。
    """

    def _prompt_blocking() -> str:
        print("\n[需要人工确认]")
        print(f"原因: {reason}")
        for idx, opt in enumerate(options, start=1):
            print(f"  {idx}. {opt}")

        while True:
            raw = input(f"请输入选项编号 (1-{len(options)}) 或直接输入选项文本: ").strip()
            if raw in options:
                return raw
            if raw.isdigit():
                idx = int(raw)
                if 1 <= idx <= len(options):
                    return options[idx - 1]
            print("输入无效，请重新输入。")

    return await asyncio.to_thread(_prompt_blocking)
