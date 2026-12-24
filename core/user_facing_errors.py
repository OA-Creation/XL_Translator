"""Turn raw exception text into one sentence a non-technical user can act on.

The app used to hand users the exception string verbatim.  Real examples from a
UI walkthrough: ``407:413: syntax error ... (-2741)`` for an AppleScript that
Word for Mac no longer accepts, ``[Errno 8] nodename nor servname provided`` for
a DNS failure, ``Package not found at '...'`` for a corrupted .docx.  None of
those tell the user what happened or what to do next.

Rules this module follows:

* One sentence, cause first, then the one action worth taking.  No error codes,
  no library names, no URLs.
* Only rewrite what we recognize.  An unmatched message is returned as-is
  (minus obvious noise) — hiding an unknown failure behind a vague sentence is
  worse than showing the raw text, because it destroys the only clue we have.
* Never invent a cause.  Every pattern below was observed in a real run or is a
  documented error string of a library we call.
* The raw text stays available to whoever logs at debug level; this function is
  for the sentence that reaches the user's eyes.
"""

from __future__ import annotations

import re

from loguru import logger

__all__ = ["humanize_error", "strip_error_noise"]


# Lines that carry nothing for the reader.  httpx appends the MDN link to every
# HTTP status error; tracebacks leak internals.
_NOISE_PATTERNS = (
    re.compile(r"^For more information check:.*$", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^\s*Traceback \(most recent call last\):.*$", re.IGNORECASE | re.MULTILINE),
)


QUOTA_EXHAUSTED_SENTENCE = "该账号的接口额度或余额不足，请充值或更换连接。"


# 只说发生了什么。以前写「程序已自动放慢并重试」，可这句话多半出现在已经放弃之后
# （重试用完、连接测试、本机地址不重试），等于说反了。
RATE_LIMITED_SENTENCE = "接口反馈请求过于频繁（被限流）。"

# 额度、余额、欠费的说法只此一份：humanize_error 的规则和 is_quota_problem 共用。
# 以前两处各写一份，内容早就对不上（一处认 quota exceeded，一处不认）。
_QUOTA_MARKERS: tuple[str, ...] = (
    r"insufficient[_\s-]*(?:user[_\s-]*)?quota",  # OpenAI insufficient_quota、new-api insufficient_user_quota
    r"quota (?:is )?(?:not enough|exceeded|exhausted)",
    r"exceeded your current quota",
    r"tokenstatusexhausted",
    r"billing hard limit",
    r"\bbilling\b",
    r"payment required",
    # 只认「余额不够」的说法：光一个 balance 会把 load balance 一类的网关报错也算进来。
    r"insufficient (?:account )?balance",
    r"balance (?:is )?(?:not enough|insufficient|too low)",
    r"\b402\b",
    r"余额不足",
    r"额度不足",
    r"额度或余额不足",
    r"额度已用尽",
    r"额度已用完",
    r"令牌额度",
    r"欠费",
)

# 写着 quota、其实是「每分钟次数」一类的限流（Gemini 429 的写法），等一会儿就好，不是没钱。
_RATE_QUOTA_MARKERS: tuple[str, ...] = (
    r"quota exceeded for (?:quota )?metric",
    r"per[_\s-]?minute",
)


def strip_error_noise(value: object) -> str:
    """Collapse an exception (or message) to a single trimmed line."""
    raw = value if isinstance(value, str) else str(value or "")
    for pattern in _NOISE_PATTERNS:
        raw = pattern.sub("", raw)
    return " ".join(raw.split()).strip()


# 接口上没有这个模型（模型名填错，或这个密钥用不了它）。连接测试认出这种情况时也用这句。
MODEL_NOT_FOUND_MESSAGE = "接口上找不到此模型，请在设置中确认模型名称是否正确。"

# (markers, sentence).  Markers are regexes matched against the whole message
# case-insensitively; the first rule with any match wins, so specific rules go
# above general ones.  Bare status codes are wrapped in \b so a count or a byte
# size never trips them.
_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    # --- 本机 Office 自动化 ---
    # 这四句只说本机 Office 那边发生了什么。是否有内置方式接手要由调用方补充：
    # Word 编号预处理确实会接手，.xls 转换不会（不选兼容转换就是失败），
    # 在共用句子里替所有调用方承诺「已改用内置方式处理」会当场说谎。
    (
        (
            r"-1743",
            r"not authorized to send apple events",
            r"assistive access",
            # AppleScript 的授权拒绝也可能只报一句 permission denied / declined
            # permission，必须在下面那条「文件被占用」之前认出来，否则会把人指去
            # 关闭无关程序。
            r"declined permission",
            r"apple ?events?.{0,40}(not permitted|permission denied)",
            r"(not permitted|permission denied).{0,40}apple ?events?",
        ),
        "系统未授权本程序控制 Office。请在「系统设置 › 隐私与安全性 › 自动化」中授权后重试。",
    ),
    (
        # AppleScript 等 Office 回话超过两分钟（-1712）。必须在下面通用的 timed out
        # 那条之前认出来，否则会被说成「模型服务响应超时」。
        (r"-1712", r"apple ?event timed out"),
        "本机 Office 长时间没有响应，可能有提示框在等待操作，或文件无法打开。",
    ),
    (
        (r"-2741", r"syntax error", r"-1708", r"doesn['’]t understand"),
        "本机 Office 不支持这项自动化操作。",
    ),
    (
        (r"-600\b", r"-609\b", r"application isn['’]t running"),
        "本机 Office 无响应。",
    ),
    (
        (r"-10827", r"klsnoexecutablerr"),
        "macOS 找不到可启动的 Microsoft Excel，可能是 Excel 安装或系统注册异常；请先手动打开一次 Excel，如仍失败，请修复或重新安装 Office。",
    ),
    (
        (r"-10814", r"can['’]t be found", r"no such application"),
        "本机未安装 Microsoft Office。",
    ),
    # --- 文件本身的问题 ---
    (
        (r"package not found at", r"not a zip file", r"badzipfile"),
        "无法打开此文件，可能已损坏，或扩展名与实际格式不符。",
    ),
    (
        (r"does not support the old \.xls", r"\bxlrd\b", r"unsupported format, or corrupt file"),
        "此文件为旧版 .xls 格式，需先转换为 .xlsx 才能翻译。",
    ),
    (
        (r"has been corrupted", r"cannot open broken document", r"cannot open document", r"failed to open"),
        "无法打开此文件，可能已损坏或设置了打开密码。",
    ),
    (
        (r"is encrypted", r"password required", r"workbook is protected"),
        "此文件受密码保护，无法读取。请先移除密码后重试。",
    ),
    (
        (r"no such file or directory", r"filenotfounderror", r"cannot find the file"),
        "文件不存在或已被移动，请重新选择来源。",
    ),
    (
        (r"permission denied", r"used by another process", r"access is denied"),
        "文件被其他程序占用，或没有读写权限。请关闭占用该文件的程序后重试。",
    ),
    (
        (r"no space left on device", r"disk full", r"not enough space"),
        "磁盘空间不足，无法写出结果文件。",
    ),
    # --- 网络与接口 ---
    (
        (
            r"nodename nor servname",
            r"name or service not known",
            r"temporary failure in name resolution",
            r"getaddrinfo failed",
            r"failed to resolve",
        ),
        "无法连接网络：无法解析接口地址，请检查网络、代理以及接口地址是否正确。",
    ),
    (
        (r"certificate verify failed", r"certificate_verify_failed", r"self.signed certificate"),
        "没能确认对方的安全证书。可以先重试；反复出现时，请检查系统时间、代理和安全软件，公共网络可能要先登录。",
    ),
    (
        # 握手中途断开（UNEXPECTED_EOF 一类）：网络差时很常见，和代理、安全软件没有必然关系。
        (r"\bsslerror\b", r"ssl: "),
        "安全连接没能建立，多半是网络不稳定，可以直接重试。",
    ),
    (
        (
            r"connection refused",
            r"failed to establish a new connection",
            r"connection reset",
            r"connection aborted",
            # httpx 的 ConnectError：端口不通、地址写错时就是这一句。
            r"all connection attempts failed",
        ),
        "接口拒绝了连接，请检查网络，以及这条连接的地址是否可用。",
    ),
    (
        (r"timed out", r"timeout"),
        # 原文写的是「网络不稳定时可以把并发调低一些」。2026-08 对中转站的 125 次
        # 调用做过延迟统计：两个延迟峰在启动时的并发均值是 8.76 对 8.77，延迟跟并发
        # 度根本不相关。照着这句去调并发，只会让人白折腾一轮还是超时，所以那句删掉。
        #
        # 但也不能反过来断言「不是本机网络的问题」——这条规则是全局的，Excel/Word 文本
        # 翻译、文件扫描、格式转换都会走到它，挂着不稳的 VPN 跑批量时那句话正好说反。
        # 而且 502/504 网关故障的报文里也带 "timeout"，会先被这一条吃掉。
        # 所以只说观察得到的事实（重试常常就过）和一个不越界的倾向（反复超时多半在上游）。
        "模型服务响应超时，重试通常即可解决；如反复超时，多为该连接的服务端正在排队。",
    ),
    # 额度必须排在 401、403 前面：new-api 这类中转站令牌额度用完时回 401
    # 「该令牌额度已用尽 TokenStatusExhausted[…]」，账户额度用完时回 403
    # 「user quota is not enough」。以前先命中 401/403，用户被指去查密钥、查模型权限。
    # 但每分钟次数一类的「quota」其实是限流（Gemini 的 429 写法），要先认出来。
    (_RATE_QUOTA_MARKERS, RATE_LIMITED_SENTENCE),
    (_QUOTA_MARKERS, QUOTA_EXHAUSTED_SENTENCE),
    (
        (r"invalid api key", r"incorrect api key", r"\bunauthorized\b", r"\b401\b"),
        "接口拒绝了此 API 密钥，请在设置中检查该连接的密钥是否正确。",
    ),
    (
        (r"\bforbidden\b", r"\b403\b"),
        "接口拒绝了本次请求，可能是该 API 密钥没有此模型的访问权限。",
    ),
    (
        (r"model_not_found", r"do not have access to", r"\b404\b"),
        MODEL_NOT_FOUND_MESSAGE,
    ),
    (
        (r"rate limit", r"too many requests", r"\b429\b", r"并发达到上限"),
        RATE_LIMITED_SENTENCE,
    ),
    (
        (r"service unavailable", r"service temporarily unavailable", r"\b503\b"),
        "接口所在的服务暂时不可用，请稍后重试，或在设置里换一条连接。",
    ),
    (
        (r"bad gateway", r"gateway time", r"\b502\b", r"\b504\b"),
        "接口网关暂时异常，请稍后重试。",
    ),
    (
        (r"internal server error", r"\b500\b"),
        "模型服务返回错误，请稍后重试。",
    ),
)

_QUOTA_RE = re.compile("|".join(_QUOTA_MARKERS), re.IGNORECASE)
_RATE_QUOTA_RE = re.compile("|".join(_RATE_QUOTA_MARKERS), re.IGNORECASE)

_COMPILED: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile("|".join(markers), re.IGNORECASE), sentence) for markers, sentence in _RULES
)


def _response_bodies(value: object) -> str:
    """异常（和它包着的异常）带的 HTTP 响应正文。

    httpx 的异常文字只有「Client error '401 Unauthorized' for url …」，中转站写的原因
    （「该令牌额度已用尽」「user quota is not enough」）只在响应正文里。不看正文，
    额度用完永远被当成密钥错（401）或没权限（403）。
    """
    if not isinstance(value, BaseException):
        return ""
    texts: list[str] = []
    seen: set[int] = set()
    stack: list[BaseException] = [value]
    while stack and len(seen) < 8:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        response = getattr(current, "response", None)
        if response is not None:
            try:
                body = response.text
            except Exception as exc:  # noqa: BLE001 - 流式响应没读过正文：这里只是补充线索
                logger.debug(f"读取错误响应正文失败：{exc!r}")
                body = ""
            if isinstance(body, str) and body:
                texts.append(body[:2000])
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                stack.append(linked)
    return " ".join(texts)


def _says_quota(text: str) -> bool:
    return bool(_QUOTA_RE.search(text)) and not _RATE_QUOTA_RE.search(text)


def is_quota_problem(value: object) -> bool:
    """额度、余额、欠费一类的失败：充了值就好，模型和配置本身没问题。

    认原始报文，也认已经换成人话的那句；是异常时连它带的响应正文一起看。
    """
    text = strip_error_noise(value) or str(value or "")
    return _says_quota(text) or _says_quota(_response_bodies(value))


def humanize_error(value: object, fallback: str = "") -> str:
    """Return one user-readable sentence for ``value``.

    ``value`` may be an exception or an already-stringified message.  Unknown
    messages come back as-is (noise stripped) unless ``fallback`` is given, in
    which case ``fallback`` is used — pass it only where the raw text is known
    to be useless to the reader.
    """
    message = strip_error_noise(value)
    if not message:
        return fallback
    # 原因写在响应正文里的额度用尽（异常文字只有状态码），排在 401/403 那几条前面认出来。
    if not _says_quota(message) and _says_quota(_response_bodies(value)):
        return QUOTA_EXHAUSTED_SENTENCE
    for pattern, sentence in _COMPILED:
        if pattern.search(message):
            return sentence
    return fallback or message


# 「给用户看的一句话」的判定标准，写在这里是因为几个 runner 都要用同一条标准；放在这里而不是 core.task_runner，是为了不用它的地方不必在启动时加载表格库（工作包 1.9）。
# humanize_error 认识的原因会被换成中文；它认不出的照原样返回——那是库该有的
# 默认，却正是我们不能端到界面上的东西。所以这里再加一道闸：句子里必须有中文，
# 且不能带请求地址或 JSON 错误体，否则就用调用点给的兜底句，原文只留给 debug 日志。
_USER_REASON_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_USER_REASON_URL_RE = re.compile(r"\b(?:https?|wss?)://", re.IGNORECASE)
_USER_REASON_JSON_RE = re.compile(r"\{\s*[\"']")


def user_facing_reason(value: object, *, fallback: str) -> str:
    """Return one plain-Chinese sentence describing ``value`` to a user."""
    sentence = humanize_error(value)
    if not _USER_REASON_CJK_RE.search(sentence):
        return fallback
    if _USER_REASON_URL_RE.search(sentence) or _USER_REASON_JSON_RE.search(sentence):
        return fallback
    return sentence
