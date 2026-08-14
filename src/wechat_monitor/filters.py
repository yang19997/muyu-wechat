"""废弃方案：旧标题关键词过滤原型。

该实现没有接入当前 Discovery，也不再作为未来过滤阶段的默认设计。以后
进入过滤阶段时，应从已验收的汇总输出重新设计规则和审计记录。
"""

from dataclasses import dataclass


# 命中这些词时通常可以跳过，但高价值词会覆盖它们。
LOW_VALUE_TERMS = (
    "节日",
    "海报",
    "节庆",
    "祝福",
    "节气",
    "日签",
    "招聘",
    "直播",
    "视频号",
    "预告",
    "抽奖",
)

HIGH_VALUE_TERMS = (
    "新品",
    "发布",
    "产品",
    "技术",
    "行业",
    "趋势",
    "企业动态",
    "解决方案",
    "发布会",
)

PURE_VIDEO_CARD_TYPES = ("video", "pure_video", "视频", "纯视频")


@dataclass(frozen=True)
class FilterDecision:
    """标题过滤结果。

    status 只有三种值：keep、skip、review。
    review 表示不能仅凭轻量信息安全判断，需要交给后续流程。
    """

    status: str
    reason: str
    matched_terms: tuple[str, ...] = ()


def _matched_terms(title: str, terms: tuple[str, ...]) -> tuple[str, ...]:
    """按定义顺序返回命中的关键词，避免日志顺序不稳定。"""

    return tuple(term for term in terms if term in title)


def evaluate_title(title: str, *, card_type: str = "") -> FilterDecision:
    """根据标题和消息卡片类型做第一层判断。

    规则顺序很重要：高价值词优先于低价值词，避免“节日新品发布”被误删。
    对纯视频卡片直接跳过；普通标题无法判断时交给 review 状态。
    """

    normalized_title = title.strip()
    if not normalized_title:
        return FilterDecision("review", "标题为空，无法判断")

    if card_type.strip().lower() in PURE_VIDEO_CARD_TYPES:
        return FilterDecision("skip", "纯视频卡片", (card_type.strip(),))

    high_terms = _matched_terms(normalized_title, HIGH_VALUE_TERMS)
    low_terms = _matched_terms(normalized_title, LOW_VALUE_TERMS)

    if high_terms:
        reason = "命中高价值词"
        if low_terms:
            reason += "，覆盖低价值词"
        return FilterDecision("keep", reason, high_terms + low_terms)

    if low_terms:
        return FilterDecision("skip", "命中低价值词", low_terms)

    return FilterDecision("review", "标题无法仅凭关键词判断")
