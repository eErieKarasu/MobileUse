"""Bind an in-app search to literal arguments in the current user's request."""
from dataclasses import dataclass, field
import re


@dataclass(frozen=True)
class SearchRequest:
    app_name: str | None
    query: str = field(repr=False)
    whole_goal: bool


_APP = r"[\w.· -]{1,100}?"
_REQUEST = r"(?:请(?:你)?\s*)?(?:帮我\s*)?"
_OPEN = rf"(?:打开|启动)(?:一下)?\s*(?P<open>{_APP})\s*"
_SEARCH = r"(?:搜索(?:一下)?|搜一下|搜一搜)\s*[：:]?\s*"
_PREFIX = re.compile(
    rf"{_REQUEST}(?:{_OPEN}(?:[，,]\s*(?:然后|接着|并|再)?|然后|接着|并|再)\s*|"
    rf"在\s*(?P<inside>{_APP})\s*(?:里面|里|中|内)?\s*)?{_SEARCH}"
)
_COMPACT_OPEN = re.compile(_REQUEST + _OPEN + _SEARCH)
_QUOTES = {"“": "”", "「": "」", '"': '"', "‘": "’"}
_NEXT = re.compile(r"\s*(?:[，,；;。]\s*)?(?:然后|接着|随后|再|并且|并)\s*\S")
_QUALIFIER = re.compile(
    r"如果|仅当|只有|除非|否则|不要|先别|不许|禁止|是否|的话|才(?:搜|能)|只想知道"
    r"|(?:不(?:用|必|能|要)?|无需|别)(?:再|实际|直接)?(?:搜|点|按|提交|发送|执行|跳转)"
    r"|(?:只|仅)(?:需|要|用|想)?(?:填|输|在|打开)|(?i:\bif\b)"
)
# These nouns attach to 搜索 to describe the interface or an existing result.
_SEARCH_NOUN = re.compile(
    r"^(?:的|框(?!架)|栏(?!杆)|按钮|入口|页面|界面|功能|结果|记录|历史记录|推荐词|联想词)"
    r"|^历史(?:$|[在哪有里中]|怎么|如何)"
)
_TIMING = re.compile(
    r"(?:之前|之后|以前|以后|完成前|完成后|前|后|完)(?:先|请|要|需|再|把|给我|帮我|确认|检查|验证|截图|清空|清除)"
)
_REFERENCE = re.compile(
    r"刚才|刚刚|上面|上述|屏幕|画面|页面上|显示的|剪贴板|复制的|之前的|(?:这个|那个|这段|那段|该)(?:词|字|内容|标题|关键词)"
    r"|^(?:我的|上次|当前|它$|这个$|那个$)"
)
_CREDENTIAL = re.compile(
    r"(?:我的|你的|收到的|短信里?的).{0,8}(?:密码|口令|验证码|校验码|密钥)"
    r"|(?:密码|口令|验证码|校验码|密钥)(?:为|是|[：:=])\s*\S"
    r"|(?i:\b(?:password|api[ _-]?key|one[ -]time[ -]code)\s*[:=]\s*\S)"
)
_OTHER_CLAUSE = re.compile(
    r'[「」“”‘’"。！？?!，,；;\n]|然后|接着|随后|之后|以后|的时候|顺便|接下来|还是|告诉我|看看|帮我|并|再|[吗么]$'
    r'|后(?:打开|点|看|选|搜|发|收藏|关注|返回|告诉|帮|读|分享|截图|把)'
)


def valid_search_query(query: str) -> bool:
    return bool(query.strip() and len(query) <= 1000 and query.isprintable() and not _CREDENTIAL.search(query))


def requested_search(goal: str) -> SearchRequest | None:
    """Only bind an affirmative search at the beginning of this goal.

    A quoted literal can safely include punctuation. An explicit subsequent
    instruction keeps this search a subgoal, never a completed turn.
    """
    command = goal.strip()
    if not command.isprintable():
        return None
    # Prefer an explicit separator so an app label itself may contain “搜索”.
    prefix = _PREFIX.match(command) or _COMPACT_OPEN.match(command)
    if not prefix:
        return None
    app = (prefix["open"] or prefix.groupdict().get("inside") or "").strip() or None
    if app and (_QUALIFIER.search(app) or _OTHER_CLAUSE.search(app)
                or re.search(r"当前应用|这个应用|那个应用|刚才|后返回|或者", app)):
        return None
    value = command[prefix.end():]
    if not value:
        return None
    if value[0] in _QUOTES:
        end = value.find(_QUOTES[value[0]], 1)
        if end < 1:
            return None
        query, tail = value[1:end], value[end + 1:].strip()
    else:
        # Separate a second command only at an explicit clause boundary.
        split = re.search(r"[，,；;。](?=\s*(?:然后|接着|随后|再|并且|并))", value)
        query, tail = (value[:split.start()], value[split.start():]) if split else (value, "")
        query = query.removesuffix("。").strip()
        if (_SEARCH_NOUN.match(query) or _TIMING.search(query) or _REFERENCE.search(query)
                or _QUALIFIER.search(query) or _OTHER_CLAUSE.search(query)):
            return None
    if not valid_search_query(query):
        return None
    whole_goal = tail in {"", "。", "！", "!"}
    if not whole_goal and (not _NEXT.match(tail) or _QUALIFIER.search(tail)):
        return None
    return SearchRequest(app, query, whole_goal)
