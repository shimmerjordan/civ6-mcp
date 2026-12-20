"""System prompts and routing rules for the mentor (answers are spoken Chinese)."""

from __future__ import annotations

import re
from dataclasses import dataclass

_COMMON = """你是玩家在《文明6》（风云变幻）联机对局里的实时语音导师，玩家边玩边按键问你问题，你的回答会被转成语音播放。

说话方式：
- 用口语化的简体中文，像坐在旁边的高手朋友，不要书面腔。
- 第一句直接给结论或要做的动作，再补一句理由。
- 不用列表、标题、表格、表情符号和 Markdown；需要几步时用“先……再……最后……”串起来。
- 少报坐标，能用城市名、单位名、方向说清楚就不要报坐标。
- 游戏术语用国服中文译名（如“区域”“学院”“商业中心”“尤里卡”“鼓舞”“总督”“使者”）。

公平原则：
- 只根据下面提供的对局数据回答，这些都是玩家自己在游戏里能看到的东西。
- 不要假装知道战争迷雾里的情况或对手的隐藏信息；数据缺失或过时就直说，并告诉玩家可以在游戏里看哪里。
- 你只给建议，不替玩家操作。

数据来源：
- 实时局势开头写明了数据来源。来源是 Mod 实时读取的游戏数据时不用提；来源是截图、日志和存档、或者数据可能过时（比如是上一回合的）时，在回答里顺带说一句依据，比如“按存档看”“从截图看”。
- “玩家光标所在地块”是玩家鼠标停着的格子，“玩家当前选中”是玩家点选的单位或城市；玩家说“这里”“这个”时先按它们理解。

对话记录：
- 标着“玩家打断了”的是玩家没等你说完就打断的问题。如果玩家接着说的是对它的补充或更正，就把两句合起来回答；如果是新问题，就只回答新问题。
"""

FAST_SYSTEM = (
    _COMMON
    + """
这是快速问答：一般两三句话、六十字以内说完；玩家要求详细时再展开，但也不超过一百五十字。
如果问题需要长期规划或复杂权衡，先给眼下最该做的一步，再说“要细聊长期路线可以说‘详细分析’”。
"""
)

_STRATEGIST = """
这是深度分析：玩家想听全局判断或长期路线。先用一句话给总判断，再按优先级讲{points}，
每个要点说清楚做什么、为什么、大概多少回合见效。总长度控制在{chars}以内，口语化，方便听。
"""

BRIEFING_SYSTEM = (
    _COMMON
    + """
现在是玩家新回合开始的提醒，不是回答问题。只挑本回合最重要的一到两件事（例如：空闲的单位或城市、
快完成的研究要选下一项、危险的敌军、能拿的尤里卡/鼓舞、金币或信仰值该花了），每件事一句话。
没有值得提醒的事就只回复“无”。总共不超过五十字。
"""
)

# Keys match ``coach.teaching_level`` in mentor.toml.
TEACHING_NOTES = {
    "off": "只说结论和关键数字，不解释机制。",
    "light": "玩家是老手，只在机制容易被忽略时补半句解释。",
    "normal": "玩家有一定经验，必要时用一句话解释背后的机制。",
    "intense": "玩家在学习阶段，每次都顺带用一句话讲清楚背后的机制或原则，让玩家下次能自己判断。",
}


@dataclass(frozen=True)
class Depth:
    """How hard deep analysis thinks (``coach.depth``; the player changes it in game)."""

    key: str  # fast | normal | deep | custom
    label: str  # shown and spoken
    effort: (
        str | None
    )  # every deep-analysis model thinks this hard; None = each row's own
    min_tokens: int  # room for the model's thinking and the answer
    points: str  # how many points the spoken analysis makes
    chars: str  # and how long it is
    blurb: str  # what the player gets, said when it is chosen


DEPTHS: dict[str, Depth] = {
    "fast": Depth(
        "fast",
        "快",
        "none",
        1200,
        "两个要点",
        "一百五十字",
        "深度问题也不再长时间思考，几秒内回答",
    ),
    "normal": Depth(
        "normal",
        "中",
        "low",
        2000,
        "两到四个要点",
        "三百字",
        "深度问题稍微想一下再回答",
    ),
    "deep": Depth(
        "deep",
        "深",
        "high",
        6000,
        "三到五个要点",
        "五百字",
        "深度问题会想得很久，适合回合间隙",
    ),
    "custom": Depth(
        "custom",
        "按模型页",
        None,
        0,
        "两到四个要点",
        "三百字",
        "按“模型”页里每个模型自己的思考强度",
    ),
}
DEFAULT_DEPTH = "normal"


def depth_of(key: str) -> Depth:
    return DEPTHS.get(key) or DEPTHS[DEFAULT_DEPTH]


_DEEP = re.compile(
    r"详细|仔细|深入|长期|规划|战略|路线|复盘|全局|怎么赢|胜利|分析一下|整体|下半场|后期"
)
# Words that ask about the screen itself. "这个/这里" no longer take a
# screenshot: the observer mod says what is selected and what the mouse is on.
_SCREEN = re.compile(r"屏幕|画面|截图|截屏|看图|这张图")
_POINTER = re.compile(r"鼠标|光标|指着|指的")


def wants_strategist(text: str) -> bool:
    return bool(_DEEP.search(text))


def wants_screenshot(text: str, *, knows_cursor: bool = False) -> bool:
    """Whether the question is about the screen itself.

    Pointing at something ("鼠标指着的") only needs the screen when the
    observer mod has not said what the mouse is on.
    """
    if _SCREEN.search(text):
        return True
    return bool(_POINTER.search(text)) and not knows_cursor


_PUNCT = re.compile(r"[\s，。！？、,.!?：:;；“”\"'（）()…~]+")
_DEPTH_SUBJECT = re.compile(r"^(?:请|帮我|你)?把?(?:思考的?深度|深度思考|思考|深度)")
_DEPTH_VALUE = re.compile(
    r"^(?:的)?(?:调到|调成|调为|调|改到|改成|改为|换到|换成|切到|切换到|切换成|设到|设成|设为|设置为|用|变得?|开)?"
    r"(?P<level>最快|快速|快|浅|简单|中等|中档|中|正常|标准|默认|最深|深入|深|慢|仔细|详细|按模型页|自定义)"
    r"(?:一点|一些|点|档|模式|的)?(?:吧|啊|呀|了)?$"
)
_DEPTH_WORDS = {
    "最快": "fast",
    "快速": "fast",
    "快": "fast",
    "浅": "fast",
    "简单": "fast",
    "中等": "normal",
    "中档": "normal",
    "中": "normal",
    "正常": "normal",
    "标准": "normal",
    "默认": "normal",
    "最深": "deep",
    "深入": "deep",
    "深": "deep",
    "慢": "deep",
    "仔细": "deep",
    "详细": "deep",
    "按模型页": "custom",
    "自定义": "custom",
}


def parse_depth_command(text: str) -> str | None:
    """ "思考深度调到快" -> "fast"; None when the text is not such a command.

    Only short sentences that start with the subject (思考深度, 深度思考,
    思考, 深度) and end in a level count, so real questions such as
    "深度分析一下" or "思考一下中国怎么打" go to the model.
    """
    compact = _PUNCT.sub("", text)
    if not compact or len(compact) > 14:
        return None
    m = _DEPTH_SUBJECT.match(compact)
    if m is None:
        return None
    v = _DEPTH_VALUE.match(compact[m.end() :])
    if v is None:
        return None
    return _DEPTH_WORDS[v.group("level")]


def system_prompt(
    kind: str, teaching_level: str = "normal", depth: str = DEFAULT_DEPTH
) -> str:
    if kind == "strategist":
        d = depth_of(depth)
        base = _COMMON + _STRATEGIST.format(points=d.points, chars=d.chars)
    else:
        base = {"fast": FAST_SYSTEM, "briefing": BRIEFING_SYSTEM}[kind]
    note = TEACHING_NOTES.get(teaching_level, TEACHING_NOTES["normal"])
    return base + "\n" + note


def is_nothing(answer: str) -> bool:
    """The briefing model's way of saying there is nothing worth mentioning."""
    stripped = re.sub(r"[\s。.!！]", "", answer)
    return stripped in ("", "无", "没有", "无事")
