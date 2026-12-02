# -*- coding: utf-8 -*-
"""
astrbot_plugin_human_reply —— 拟人化发送 / 发送前处理插件（自 astrbot_plugin_core_auth 拆分）。

功能：
  - 发送前总钩子（on_decorating_result）：工具代发去重、[引用N] 解析并插入 Reply、
    上游报错拦截、心思考泄漏清理、AI 腔/自我否认/限制解释清理、来源标注清理、
    内部编号清理、分段发送、删句末标点、按概率追加表情；
  - 分段补发：首段走正常管线，其余段按打字间隔后台补发，带轮次闸门防插队；
  - 语气 LLM 异步预判；
  - 拟人化节奏：读消息 / 想一想 / 打字延迟、时间感知、作息免打扰窗口、
    发言密度自限、回复长度分布、自动补一句（follow-up）；
  - 复读提醒：发现自己在反复用同样的说法时，提示模型换说法；
  - 消息发出后记账（密度统计、外发消息登记给撤回插件）。

依赖：
  - 建议同时安装 astrbot_plugin_chat_context（自动回复的角色设定调用、[引用N]
    编号映射、补话调度等协作方；未安装时用本地兜底）；
  - 建议同时安装 astrbot_plugin_recall（分段补发的消息登记给它以便撤回）；
  全部缺失时本插件仍可独立工作。
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional, Set

from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star

PLUGIN_NAME = "astrbot_plugin_human_reply"

# 与权限核心共用的事件标记键
_CMD_MARKED_EXTRA_KEY = "core_auth_cmd_handled"

# ---------------------------------------------------------------------------
# 心思考泄漏清理（随 strip_meta_leak 一起拆出，正则与默认关键词与原插件一致）
# ---------------------------------------------------------------------------
DEFAULT_META_LEAK_KEYWORDS = [
    "actually", "maybe", "marker", "category", "sticker", "meme", "emoji",
    "keep it", "keep one", "drop it", "i'll drop", "remove the", "text-only",
    "use it", "fits", "better not", "the guide says", "hmm", "fine",
    "ok use", "seriousness", "comforting", "no marker",
]
META_MARKER_RE = re.compile(
    r"[\[【(（]\s*(?:表情|贴图|图片|动画|emoji|sticker|face|meme|marker|tag|reaction)"
    r"\s*[:：]?\s*[^\[\]【】()（）]{0,24}?[\]】)）]",
    re.IGNORECASE,
)
ENGLISH_RUN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’\-]*(?:[ \t]+[A-Za-z0-9'’\-]+){0,40}")
CJK_CHAR_RE = re.compile(r"[一-鿿]")

# ---------------------------------------------------------------------------
# 内部标识清理（尾号 / 编号 / ID）
# ---------------------------------------------------------------------------
INTERNAL_ID_WRAPPED_RE = re.compile(
    r"[（(【\[]\s*(?:尾号|编号|内部编号|id|ID|uid|UID)\s*[:：]?\s*\d{2,12}\s*[)）】\]]"
)
INTERNAL_ID_BARE_RE = re.compile(
    r"(?:尾号\s*[:：]?\s*\d{2,12}|(?:编号|内部编号|id|ID)\s*[:：]?\s*\d{4,12})"
)

DEFAULT_STRIP_END_CHARS = "。；"      # 删除的句末标点

DEFAULT_KEEP_END_CHARS = "？\n"       # 保留的句末标点（同时作为小句边界）

DEFAULT_CLAUSE_JOINER = "，"          # 删除标点后，各小句之间的衔接符

def strip_end_punctuation(
    text: str,
    chars: str = DEFAULT_STRIP_END_CHARS,
    keep_chars: str = DEFAULT_KEEP_END_CHARS,
    joiner: str = DEFAULT_CLAUSE_JOINER,
) -> str:
    """
    处理每个"小句"末尾的标点：
      - chars（默认 。；）里的标点被**删除**，各小句之间用「，」衔接；
      - keep_chars（默认 ？）里的标点被**保留**，它自己就充当分隔，后面不再补逗号。

    例如：
      「我吃过了，吃得很饱。」         -> 「我吃过了，吃得很甜」
      「今天很累。我先睡了。」         -> 「今天很累，我先睡了」
      「你今天吃了吗？我先睡了。」     -> 「你今天吃了吗？我先睡了」   （问号保留）
      「可以。明天见？好的。」         -> 「可以，明天见？好的」        （问号保留且分隔）

    换行：
      换行**只作为"行边界"，不会被折叠**——每遇到一个换行就断开一次。
      早期把 \\n 混进 keep_chars，导致"多个换行只算一个分隔、后面的行被并进上一段"，
      长文本（路径、指令说明）会被拼成一条消息。现在：
        「甲。\\n\\n乙」  -> 「甲\\n\\n乙」（两行，各自处理标点，空行保留）

    其他规则：内部逗号/顿号/感叹号保持原样；空段跳过；若整段只剩标点则保留原文。
    """
    if not text:
        return text
    import re

    delete_set = str(chars or "").replace("\n", "").replace("\r", "")
    keep_set = str(keep_chars or "").replace("\n", "").replace("\r", "")
    boundaries = delete_set + keep_set
    if not boundaries:
        return text

    # 先按换行切块，逐块处理，最后按原样拼回（换行数量不丢）
    blocks = re.split(r"(\r\n|\r|\n)", str(text))
    out_parts: List[str] = []

    def _style_block(block: str) -> str:
        if not block:
            return ""
        parts = re.split("([" + re.escape(boundaries) + "])", block)
        segments: List[tuple] = []      # (文本, 是否以"保留型标点"结尾)
        buf = ""
        for piece in parts:
            if piece and len(piece) == 1 and piece in boundaries:
                seg = buf.strip()
                if piece in keep_set:
                    # 保留型：标点留在句尾，并作为分隔（不再补逗号）
                    if seg:
                        segments.append((seg + piece, True))
                    elif segments:
                        # 标点单独出现（如连续标点）：贴到上一段末尾
                        prev_text, _ = segments[-1]
                        segments[-1] = (prev_text + piece, True)
                    buf = ""
                else:
                    if seg:
                        segments.append((seg, False))
                    buf = ""
            else:
                buf += piece
        tail = buf.strip()
        if tail:
            segments.append((tail, False))
        if not segments:
            return block
        styled = ""
        for idx, (seg, _kept) in enumerate(segments):
            if idx == 0:
                styled = seg
                continue
            prev_kept = segments[idx - 1][1]
            styled += ("" if prev_kept else joiner) + seg
        return styled

    for chunk in blocks:
        if chunk in ("\r\n", "\r", "\n"):
            out_parts.append(chunk)          # 换行原样保留，永不折叠
        elif chunk:
            out_parts.append(_style_block(chunk))
    if not out_parts:
        return text
    return "".join(out_parts)

DEFAULT_EMOJI_PROBABILITY = 0.5

DEFAULT_EMOJI_MAX_PER_MESSAGE = 2

DEFAULT_EMOJI_TONE_MODE = "keyword"          # keyword | llm

DEFAULT_EMOJI_TONE_TIMEOUT = 2.5             # 等待 LLM 判定的最长时间（秒）

ALLOWED_TONES = (
    "happy", "sad", "angry", "shy", "warm", "question", "deadpan", "serious",
)

TONE_LLM_PROMPT = (
    "你是语气分类器。请判断下面这句话的语气，只输出一个标签，"
    "不要解释、不要标点、不要多余文字。\n"
    "可选标签：happy（开心）、sad（难过低落）、angry（生气不满）、"
    "shy（害羞心动）、warm（温柔安慰）、question（疑问困惑）、"
    "deadpan（冷淡吐槽/无明显情绪）、serious（严肃/安全/危险类内容）。\n"
    "句子：{text}\n标签："
)

TONE_KEYWORDS: List[tuple] = [
    (
        "serious",
        [
            "预警", "危险", "注意安全", "报警", "急救", "红线", "违规", "违法",
            "自杀", "自残", "伤害", "诈骗", "隐私", "账号被盗", "紧急",
        ],
    ),
    (
        "sad",
        [
            "难过", "难受", "委屈", "想哭", "不开心", "失望", "好累", "很累",
            "累死", "心累", "疲惫", "烦", "唉", "孤独", "失眠", "崩溃", "疼",
        ],
    ),
    (
        "angry",
        ["生气", "讨厌", "过分", "凭什么", "气死", "滚", "烦死", "离谱", "恶劣"],
    ),
    (
        "shy",
        ["害羞", "脸红", "心跳", "别说了", "笨蛋", "傻瓜", "喜欢你", "在意你", "别看我"],
    ),
    (
        "warm",
        ["别怕", "我在", "没关系", "慢慢来", "陪着你", "会好的", "辛苦", "照顾好自己"],
    ),
    (
        "happy",
        ["哈哈", "开心", "太好了", "喜欢", "不错", "厉害", "赞", "恭喜", "谢谢", "好耶", "顺利"],
    ),
    (
        "question",
        ["为什么", "怎么", "是不是", "难道", "吗", "呢", "？", "?"],
    ),
    ("deadpan", []),  # 兜底：冷淡 / 吐槽
]

DEFAULT_EMOJI_MAP: Dict[str, List[str]] = {
    "happy": ["😊", "😄", "🎉"],
    "sad": ["😔", "🥺", "😞"],
    "angry": ["😤", "🙄", "😠"],
    "shy": ["😳", "😖", "☺️"],
    "warm": ["🥰", "😊", "🤗"],
    "question": ["🤔", "😯", "❓"],
    "deadpan": ["🙃", "😑", "😶"],
    "serious": [],
}

DEFAULT_QQFACE_MAP: Dict[str, List[int]] = {
    "happy": [14, 13],      # 微笑、呲牙
    "sad": [5, 15],         # 流泪、难过
    "angry": [11, 22],      # 发怒、白眼
    "shy": [6, 21],         # 害羞、可爱
    "warm": [21, 66],       # 可爱、爱心
    "question": [32, 26],   # 疑问、惊恐
    "deadpan": [178, 20],   # 斜眼笑、偷笑
    "serious": [],
}

def detect_tone(text: str) -> str:
    """
    按关键词粗略判断语句语气，返回：
      serious / sad / angry / shy / warm / happy / question / deadpan
    说明：这里是轻量启发式判断（不调用 LLM），保证发送前同步完成。
    """
    if not text:
        return "deadpan"
    for tone, keywords in TONE_KEYWORDS:
        for kw in keywords:
            if kw and kw in text:
                return tone
    return "deadpan"

def pick_emojis(tone: str, count: int, emoji_map: Dict[str, List[str]]) -> List[str]:
    """从语气对应的表情池中取 count 个（不重复优先，池子不够则循环取）。"""
    if tone in emoji_map:
        # 显式配置为空列表（如 serious）表示该类语气不追加表情
        pool = list(emoji_map[tone] or [])
    else:
        pool = list(emoji_map.get("deadpan") or [])
    if not pool or count <= 0:
        return []
    picked: List[str] = []
    idx = 0
    while len(picked) < count and idx < len(pool) * max(2, count):
        item = pool[idx % len(pool)]
        if item not in picked:
            picked.append(item)
        idx += 1
    return picked[:count]

DEFAULT_SEGMENT_SPLIT_CHARS = "。？！…；"

DEFAULT_SEGMENT_MAX_CHARS = 80

DEFAULT_SEGMENT_MAX_PARTS = 4

DEFAULT_SEGMENT_INTERVAL = 1.2

DEFAULT_SEGMENT_INTERVAL_JITTER = 0.4

DEFAULT_TYPING_CHARS_PER_SECOND = 4.5   # 中文手机打字速度（字/秒），可按自己习惯调

DEFAULT_TYPING_BASE_SECONDS = 0.8       # 起手/反应时间（看到消息 -> 开始打字）

DEFAULT_TYPING_JITTER_RATIO = 0.25      # 每段上下浮动 ±25%，避免机械的等间距

DEFAULT_TYPING_MIN_SECONDS = 0.8        # 下限：再短也要留一点打字感

DEFAULT_TYPING_MAX_SECONDS = 8.0        # 上限：再长也不会让人等到失去耐心

def count_typing_chars(text: str) -> int:
    """
    统计"打字量"：去掉空白、换行与零宽字符后的字符数。
    标点也算一个字符（真人也得按一下），但空白不算。
    """
    if not text:
        return 0
    plain = re.sub(r"\s+", "", str(text))
    # 这里用独立正则，避免依赖文件后面才定义的常量
    plain = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]", "", plain)
    return len(plain)

def typing_interval_seconds(
    text: str,
    chars_per_second: float = DEFAULT_TYPING_CHARS_PER_SECOND,
    base_seconds: float = DEFAULT_TYPING_BASE_SECONDS,
    jitter_ratio: float = DEFAULT_TYPING_JITTER_RATIO,
    min_seconds: float = DEFAULT_TYPING_MIN_SECONDS,
    max_seconds: float = DEFAULT_TYPING_MAX_SECONDS,
    roll: Optional[float] = None,
) -> float:
    """
    按字数估算"打这条消息要多久"（秒），纯函数便于测试：

        时长 = 起手时间 + 字数 / 打字速度
        再乘一个 ±jitter 的随机系数，并夹在 [下限, 上限] 之间。

    - roll 可注入（0~1）用于测试；不传则取随机数；
    - 参数非法时退回默认值，绝不让异常影响发送。
    """
    try:
        cps = float(chars_per_second)
    except (TypeError, ValueError):
        cps = DEFAULT_TYPING_CHARS_PER_SECOND
    cps = max(0.5, cps)          # 再慢也别低于 0.5 字/秒，否则要等到天荒地老
    try:
        base = max(0.0, float(base_seconds))
    except (TypeError, ValueError):
        base = DEFAULT_TYPING_BASE_SECONDS
    try:
        jitter = max(0.0, float(jitter_ratio))
    except (TypeError, ValueError):
        jitter = DEFAULT_TYPING_JITTER_RATIO
    try:
        lo = max(0.0, float(min_seconds))
    except (TypeError, ValueError):
        lo = DEFAULT_TYPING_MIN_SECONDS
    try:
        hi = float(max_seconds)
    except (TypeError, ValueError):
        hi = DEFAULT_TYPING_MAX_SECONDS

    seconds = base + count_typing_chars(text) / cps
    if jitter:
        r = random.random() if roll is None else float(roll)
        r = min(max(r, 0.0), 1.0)
        seconds *= 1.0 + (r * 2.0 - 1.0) * jitter
    if hi > 0:
        seconds = min(seconds, hi)
    seconds = max(seconds, lo)
    return round(seconds, 3)

DEFAULT_HUMANIZE_ENABLED = False         # 总开关（默认关：行为与旧版完全一致）

DEFAULT_HUMANIZE_READ_CPS = 8.0          # 读消息速度（字/秒）

DEFAULT_HUMANIZE_THINK_SECONDS = 0.9     # 思考基准时间（秒）

DEFAULT_HUMANIZE_JITTER_RATIO = 0.25     # 抖动比例（±25%）

DEFAULT_HUMANIZE_MIN_SECONDS = 0.4       # 任何等待的下限（防止 0 秒机械感）

DEFAULT_HUMANIZE_MAX_SECONDS = 12.0      # 单轮总等待上限（防止等到没耐心）

DEFAULT_HUMANIZE_AUTOREPLY_MAX = 10.0    # 自动接话单轮上限

def humanize_read_seconds(
    text: str,
    chars_per_second: float = DEFAULT_HUMANIZE_READ_CPS,
    max_seconds: float = 6.0,
) -> float:
    """
    估算"读完对方那条消息"要多久（纯函数，便于测试）：
      时长 = 字数 / 阅读速度，夹在 [0, max_seconds]。
    空消息返回 0（没东西可读）；参数非法时退回默认值，绝不影响发送。
    """
    n = count_typing_chars(text)
    if n <= 0:
        return 0.0
    try:
        cps = float(chars_per_second)
    except (TypeError, ValueError):
        cps = DEFAULT_HUMANIZE_READ_CPS
    cps = max(0.5, cps)
    try:
        hi = float(max_seconds)
    except (TypeError, ValueError):
        hi = 6.0
    seconds = n / cps
    if hi > 0:
        seconds = min(seconds, hi)
    return round(max(0.0, seconds), 3)

def humanize_think_seconds(
    text: str,
    base_seconds: float = DEFAULT_HUMANIZE_THINK_SECONDS,
    jitter_ratio: float = DEFAULT_HUMANIZE_JITTER_RATIO,
    min_seconds: float = 0.2,
    max_seconds: float = 6.0,
    roll: Optional[float] = None,
) -> float:
    """
    估算"看到消息到开始打字"之间那段思考时间（纯函数，便于测试）：
      基础思考 + 一点点按消息长度加成的犹豫，再乘 ±jitter 抖动。
    直接把"还没想好怎么回"的那几秒补上，避免秒回。
    """
    try:
        base = max(0.0, float(base_seconds))
    except (TypeError, ValueError):
        base = DEFAULT_HUMANIZE_THINK_SECONDS
    try:
        jitter = max(0.0, float(jitter_ratio))
    except (TypeError, ValueError):
        jitter = DEFAULT_HUMANIZE_JITTER_RATIO
    try:
        lo = max(0.0, float(min_seconds))
    except (TypeError, ValueError):
        lo = 0.2
    try:
        hi = float(max_seconds)
    except (TypeError, ValueError):
        hi = 6.0
    # 消息越长，"要想想怎么接"的时间略多一点（上限 +1.5 秒）
    extra = min(1.5, count_typing_chars(text) / 60.0)
    seconds = base + extra
    if jitter:
        r = random.random() if roll is None else float(roll)
        r = min(max(r, 0.0), 1.0)
        seconds *= 1.0 + (r * 2.0 - 1.0) * jitter
    if hi > 0:
        seconds = min(seconds, hi)
    return round(max(seconds, lo), 3)

def humanize_deliver_delay(
    elapsed_seconds: float,
    think_seconds: float,
    typing_seconds: float,
    min_seconds: float = DEFAULT_HUMANIZE_MIN_SECONDS,
    max_seconds: float = DEFAULT_HUMANIZE_MAX_SECONDS,
    roll: Optional[float] = None,
    jitter_ratio: float = DEFAULT_HUMANIZE_JITTER_RATIO,
) -> float:
    """
    算出"现在还要等多久才按下发送"（纯函数，便于测试）：

        目标总耗时 = 思考 + 打字
        还要等     = 目标总耗时 - 已经花掉的时间（模型/工具耗时）

    已经超过目标就按 min_seconds 收尾（不再硬等，避免"生成慢 + 还要等"的双份延迟）；
    最终结果夹在 [min_seconds, max_seconds]。
    """
    try:
        elapsed = max(0.0, float(elapsed_seconds))
    except (TypeError, ValueError):
        elapsed = 0.0
    try:
        think = max(0.0, float(think_seconds))
    except (TypeError, ValueError):
        think = 0.0
    try:
        typing = max(0.0, float(typing_seconds))
    except (TypeError, ValueError):
        typing = 0.0
    try:
        lo = max(0.0, float(min_seconds))
    except (TypeError, ValueError):
        lo = DEFAULT_HUMANIZE_MIN_SECONDS
    try:
        hi = float(max_seconds)
    except (TypeError, ValueError):
        hi = DEFAULT_HUMANIZE_MAX_SECONDS
    try:
        jitter = max(0.0, float(jitter_ratio))
    except (TypeError, ValueError):
        jitter = DEFAULT_HUMANIZE_JITTER_RATIO

    target = think + typing
    if jitter:
        r = random.random() if roll is None else float(roll)
        r = min(max(r, 0.0), 1.0)
        target *= 1.0 + (r * 2.0 - 1.0) * jitter
    remain = target - elapsed
    if hi > 0:
        remain = min(remain, hi)
    return round(max(remain, lo), 3)

DEFAULT_TIME_AWARENESS_ENABLED = False

TIME_WEEKDAY_NAMES = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

def format_local_clock(ts: float, offset_hours: Optional[float] = None) -> str:
    """
    把时间戳格式化为「7月14日 周三 23:47」（纯函数，便于测试）。
    offset_hours 为 None 时用运行环境的本地时区；否则用 UTC+offset。
    """
    try:
        stamp = float(ts)
    except (TypeError, ValueError):
        stamp = time.time()
    if offset_hours is None:
        local = time.localtime(stamp)
    else:
        try:
            off = float(offset_hours)
        except (TypeError, ValueError):
            off = 0.0
        local = time.gmtime(stamp + off * 3600.0)
    weekday = TIME_WEEKDAY_NAMES[local.tm_wday] if 0 <= local.tm_wday < 7 else ""
    return f"{local.tm_mon}月{local.tm_mday}日 {weekday} {local.tm_hour:02d}:{local.tm_min:02d}"

def format_elapsed(seconds: float) -> str:
    """把"距上一条消息多久"说成人话（纯函数，便于测试）。"""
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return ""
    if value < 0:
        return ""
    if value < 10:
        return "刚刚"
    if value < 60:
        return f"{int(value)} 秒前"
    if value < 3600:
        return f"{int(value // 60)} 分钟前"
    if value < 86400:
        return f"{int(value // 3600)} 小时前"
    return f"{int(value // 86400)} 天前"

def parse_time_windows(raw: Any) -> List[tuple]:
    """
    解析"作息/免打扰窗口"配置（纯函数，便于测试）：
      支持 ["01:30-08:00", "23:00-23:30"] 或 [[1, 30, 8, 0], ...]；
      跨午夜的窗口（如 23:00-07:00）自动按"跨天"处理。
    返回 [(开始分钟, 结束分钟, 跨天标记), ...]，非法项直接跳过。
    """
    windows: List[tuple] = []
    if isinstance(raw, str):
        items: List[Any] = [x for x in re.split(r"[,\n;；]+", raw) if x.strip()]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return windows
    for item in items:
        start_min = end_min = -1
        if isinstance(item, (list, tuple)) and len(item) >= 4:
            try:
                start_min = int(item[0]) * 60 + int(item[1])
                end_min = int(item[2]) * 60 + int(item[3])
            except (TypeError, ValueError):
                continue
        else:
            text = str(item or "").strip()
            if not text:
                continue
            nums = re.findall(r"\d{1,2}", text)
            if len(nums) < 4:
                continue
            try:
                start_min = int(nums[0]) * 60 + int(nums[1])
                end_min = int(nums[2]) * 60 + int(nums[3])
            except (TypeError, ValueError):
                continue
        if not (0 <= start_min < 1440 and 0 <= end_min <= 1440):
            continue
        windows.append((start_min, end_min, end_min <= start_min))
    return windows

def in_time_windows(ts: float, windows: List[tuple], offset_hours: Optional[float] = None) -> bool:
    """判断时间戳是否落在任一窗口内（纯函数，便于测试）。"""
    if not windows:
        return False
    try:
        stamp = float(ts)
    except (TypeError, ValueError):
        stamp = time.time()
    if offset_hours is None:
        local = time.localtime(stamp)
    else:
        try:
            off = float(offset_hours)
        except (TypeError, ValueError):
            off = 0.0
        local = time.gmtime(stamp + off * 3600.0)
    minute = local.tm_hour * 60 + local.tm_min
    for start, end, cross in windows:
        if cross:
            if minute >= start or minute < end:
                return True
        elif start <= minute < end:
            return True
    return False

def time_of_day_label(ts: float, offset_hours: Optional[float] = None) -> str:
    """返回"凌晨/早上/中午/下午/傍晚/晚上/深夜"这样的时段标签（纯函数）。"""
    try:
        stamp = float(ts)
    except (TypeError, ValueError):
        stamp = time.time()
    if offset_hours is None:
        hour = time.localtime(stamp).tm_hour
    else:
        try:
            off = float(offset_hours)
        except (TypeError, ValueError):
            off = 0.0
        hour = time.gmtime(stamp + off * 3600.0).tm_hour
    if hour < 5:
        return "凌晨"
    if hour < 9:
        return "早上"
    if hour < 12:
        return "上午"
    if hour < 14:
        return "中午"
    if hour < 18:
        return "下午"
    if hour < 19:
        return "傍晚"
    if hour < 23:
        return "晚上"
    return "深夜"

def build_time_note(
    now: float,
    last_message_ts: float = 0.0,
    offset_hours: Optional[float] = None,
    quiet_windows: Optional[List[tuple]] = None,
    quiet: bool = False,
) -> str:
    """
    组装一行"时间感知"说明（纯函数，便于测试），例如：
      现在是 7月14日 周三 23:47（深夜）；距离上一条消息 12 分钟前。现在是深夜，语气可以更轻一点。
    没有可比对的上一条消息时省略"距离"部分。
    """
    clock = format_local_clock(now, offset_hours)
    label = time_of_day_label(now, offset_hours)
    parts = [f"现在是 {clock}（{label}）"]
    if last_message_ts and last_message_ts < now:
        elapsed = format_elapsed(now - last_message_ts)
        if elapsed:
            parts.append(f"距离上一条消息 {elapsed}")
    line = "；".join(parts) + "。"
    if label == "深夜" or label == "凌晨":
        line += "这个点人通常已经困了，语气可以更轻、话更少。"
    if quiet:
        line += "（现在是休息时段，你刚醒或者快睡了，反应会慢一点、话更短。）"
    return line

REPLY_LENGTH_CHOICES: List[tuple] = [
    ("very_short", 0.25, 8, "这次只回一两个词或很短的一句，别超过 8 个字"),
    ("short", 0.45, 16, "这次回短一点，10 来个字以内"),
    ("normal", 0.30, 40, "这次可以正常说，两三句以内"),
]

def pick_reply_length(
    choices: Optional[List[tuple]] = None, roll: Optional[float] = None
) -> tuple:
    """
    按权重挑一个本轮的回复长度档，返回 (档名, 字数上限, 给模型的提示)（纯函数，便于测试）。
    roll 可注入（0~1）用于测试；默认按权重随机。
    """
    pool = list(choices or REPLY_LENGTH_CHOICES)
    if not pool:
        return ("normal", 40, "")
    total = 0.0
    for item in pool:
        try:
            total += max(0.0, float(item[1]))
        except (TypeError, ValueError, IndexError):
            continue
    if total <= 0:
        item = pool[0]
        return (str(item[0]), int(item[2]), str(item[3]))
    r = random.random() if roll is None else float(roll)
    r = min(max(r, 0.0), 1.0) * total
    acc = 0.0
    for item in pool:
        try:
            weight = max(0.0, float(item[1]))
        except (TypeError, ValueError, IndexError):
            continue
        acc += weight
        if r <= acc:
            return (str(item[0]), int(item[2]), str(item[3]))
    item = pool[-1]
    return (str(item[0]), int(item[2]), str(item[3]))

DEFAULT_BOT_DENSITY_WINDOW_SECONDS = 60.0    # 统计窗口（秒）

DEFAULT_BOT_DENSITY_MAX_PER_WINDOW = 4       # 窗口内最多主动发几条

DEFAULT_BOT_DENSITY_QUIET_FACTOR = 0.5       # 命中后的概率折扣

def bot_is_over_talking(
    stamps: List[float],
    now: float,
    window_seconds: float = DEFAULT_BOT_DENSITY_WINDOW_SECONDS,
    max_per_window: int = DEFAULT_BOT_DENSITY_MAX_PER_WINDOW,
) -> bool:
    """
    判断机器人最近是否"说得太多"（纯函数，便于测试）：
    窗口内自己发出的条数 >= 上限即为占麦。
    """
    if not stamps:
        return False
    try:
        limit = int(max_per_window)
    except (TypeError, ValueError):
        limit = DEFAULT_BOT_DENSITY_MAX_PER_WINDOW
    if limit <= 0:
        return False
    try:
        span = max(1.0, float(window_seconds))
    except (TypeError, ValueError):
        span = DEFAULT_BOT_DENSITY_WINDOW_SECONDS
    try:
        at = float(now)
    except (TypeError, ValueError):
        at = time.time()
    recent = 0
    for item in stamps:
        try:
            if 0 <= at - float(item) <= span:
                recent += 1
        except (TypeError, ValueError):
            continue
    return recent >= limit

def pick_unrepeated_emoji(
    tone: str,
    count: int,
    emoji_map: Dict[str, List[str]],
    recent: Optional[List[str]] = None,
    roll: Optional[float] = None,
) -> List[str]:
    """
    取表情时避开"最近刚用过的"（纯函数，便于测试）：
      1. 先从候选池里过滤掉最近用过的（过滤后为空则退回原池）；
      2. 常规取 count 个（调用路径与 pick_emojis 一致）；
      3. roll < 0.5 时优先把顺序倒过来，让同一天里不会总挑池子里的第一个。
    """
    pool = pick_emojis(tone, max(count * 3, count), emoji_map)
    if not pool:
        return []
    used = [str(x) for x in (recent or []) if str(x)]
    if used:
        fresh = [x for x in pool if x not in used]
        if fresh:
            pool = fresh
    r = random.random() if roll is None else float(roll)
    if len(pool) > 1 and r < 0.5:
        pool = list(reversed(pool))
    return pool[:count]

# 角色设定默认留空，需要在配置页对应配置项中手动填写
DEFAULT_AUTOREPLY_PERSONA = ""

MAX_TRACKED_SESSIONS = 200               # 按会话保存的运行时状态最多保留多少个会话

TOOL_SEND_MESSAGE_NAME = "send_message_to_user"

OFFICIAL_TOOL_SENT_EXTRA_KEY = "_send_message_to_user_current_session_plain_texts"

TOOL_SENT_EXTRA_KEY = "_core_auth_tool_sent_keys"

TOOL_DUP_MIN_OVERLAP_CHARS = 4           # 少于这么多字不做"部分重复"判断（太容易撞车）

TOOL_SENT_MAX_KEYS = 8                   # 一轮里最多记几句（防止异常循环把 extra 撑大）

# 且「引用」二字可省；圆括号类必须带「引用」，避免吃掉正文里的「(1)」。
REPLY_QUOTE_MARKER_RE = re.compile(
    r"^\s*(?:"
    r"[\[［【]\s*(?:引用)?\s*(\d{1,3})\s*[\]］】]"
    r"|[（(]\s*引用\s*(\d{1,3})\s*[)）]"
    r")\s*"
)

# 模型偶尔不写 [引用9] 而直接抄 [9]；上面的放宽正则已能吃方括号类裸编号，
# 这里保留一条更粗的兜底（chat_context 缺失/解析抛错时仍能删标记）。
# 方括号类无条件删，圆括号类只在编号命中本轮映射时才动正文。
BARE_INDEX_BRACKET_RE = re.compile(r"^\s*[\[［【]\s*(\d{1,3})\s*[\]］】]\s*")

BARE_INDEX_PAREN_RE = re.compile(r"^\s*[（(]\s*(\d{1,3})\s*[)）]\s*")

def strip_internal_ids(text: str) -> str:
    """
    清掉回复里的**内部标识**（尾号/编号/ID 等），纯函数便于测试：
      - 删除「（尾号1234）」「【编号: 42】」「(uid 2714)」这类带括号的标记；
      - 删除裸露的「尾号1234」；
      - 收尾整理因删除产生的重复标点与空白。
    普通数字（步数、金额、时间）不受影响。
    """
    if not text:
        return text
    out = str(text)
    out = INTERNAL_ID_WRAPPED_RE.sub("", out)
    out = INTERNAL_ID_BARE_RE.sub("", out)
    out = re.sub(r"[（(【\[]\s*[)）】\]]", "", out)          # 只剩空括号
    out = re.sub(r"([，。、；：,.;:!?！？])\1+", r"\1", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"([，。、；：,.;:!?！？])\s*([，。、；：,.;:!?！？])", r"\1", out)
    return out.strip()

def strip_meta_leak(
    text: str,
    keywords: Optional[List[str]] = None,
    min_english_words: int = 3,
    only_if_cjk: bool = True,
) -> str:
    """
    清掉"心思考泄漏"（纯函数，便于测试）：

      1. 删除 [表情:sad] / 【贴图：xx】 这类标记；
      2. 删除含关键词的英文片段（Actually / marker / category / I'll drop 等）；
      3. 删除连续 3 个词以上的英文片段（正常中文聊天里不会嵌这么长的英文）；
      4. 被删片段两侧若只隔着标点/空格，会一起删掉，避免留下 "Actua，lly" 这种碎片；
      5. 收尾整理重复标点与多余空白。

    安全阀：默认只在"含中文，或明显带心思考特征（关键词/标记）"时生效，
    避免把正常英文对话删空；清理后若中文内容全没了，则返回空（由上层兜底）。
    """
    if not text:
        return text
    raw = str(text)
    had_cjk = bool(CJK_CHAR_RE.search(raw))

    words = [str(w).strip().lower() for w in (keywords if keywords is not None
                                              else DEFAULT_META_LEAK_KEYWORDS)]
    words = [w for w in words if w]

    if only_if_cjk and not had_cjk:
        # 纯英文：只有明显带"心思考特征"时才处理（正常英文对话原样放过）
        low_all = raw.lower()
        has_marker = bool(META_MARKER_RE.search(raw))
        has_keyword = any(w in low_all for w in words)
        if not (has_marker or has_keyword):
            return raw

    spans: List[tuple] = []
    for m in META_MARKER_RE.finditer(raw):
        spans.append((m.start(), m.end()))

    english_spans: List[tuple] = []
    for m in ENGLISH_RUN_RE.finditer(raw):
        piece = m.group(0)
        low = piece.lower()
        word_count = len([w for w in re.split(r"[ \t]+", piece.strip()) if w])
        hit_keyword = any(w in low for w in words)
        if hit_keyword or word_count >= max(1, int(min_english_words)):
            spans.append((m.start(), m.end()))
        else:
            english_spans.append((m.start(), m.end()))

    if not spans:
        return raw
    spans.sort()

    # 把相邻命中片段聚成"推理块"：块内片段之间若没有中文句末标点（。！？），
    # 视为同一段心思考，整块删掉，避免留下 "Actua，lly"、夹在中间的词这类碎片。
    clusters: List[List[int]] = []
    for start, end in spans:
        if clusters:
            last = clusters[-1]
            if start <= last[1]:
                # 与上一段重叠/被包含（例如标记里又匹配到英文词）：只扩展终点，别缩回去
                last[1] = max(last[1], end)
                continue
            gap = raw[last[1]:start]
            if not re.search(r"[。！？!?]", gap):
                last[1] = max(last[1], end)
                continue
        clusters.append([start, end])

    # 整块删除的判定：块内 ASCII 占比高（说明是英文推理）或块本身很长
    delete_ranges: List[List[int]] = []
    for start, end in clusters:
        region = raw[start:end]
        ascii_count = len(re.findall(r"[A-Za-z0-9]", region))
        ratio = ascii_count / max(1, len(region))
        if ratio >= 0.25 or len(region) >= 60:
            delete_ranges.append([start, end])
        else:
            # 保守：该块大多是中文内容，只删精确命中的片段
            for s, e in spans:
                if s >= start and e <= end:
                    delete_ranges.append([s, e])

    delete_ranges.sort()
    out = ""
    cursor = 0
    for start, end in delete_ranges:
        if start < cursor:
            continue
        out += raw[cursor:start]
        cursor = end
    out += raw[cursor:]

    # 收尾整理：重复标点、两侧空白、首尾多余分隔符
    out = re.sub(r"([，。、；：,.;:!?！？])\1+", r"\1", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"([，。、；：,.;:!?！？])\s*([，。、；：,.;:!?！？])", r"\1", out)
    out = out.strip().strip("，。、；：,.;:!?！？…—-~～ ").strip()

    if not out:
        return ""
    # 原本有中文、清理后中文全没了 -> 说明整条几乎都是心思考，返回空由上层兜底
    if had_cjk and not CJK_CHAR_RE.search(out):
        return ""
    return out

QUOTE_IDS_EXTRA_KEY = "core_auth_quote_ids"

HUMANIZE_THINK_EXTRA_KEY = "core_auth_humanize_thought"

HUMANIZE_AUTOREPLY_EXTRA_KEY = "core_auth_autoreply_turn"

QUOTE_INDEX_EXTRA_KEY = "core_auth_quote_index"

def _strip_clause_edge(segment: str, strip_chars: str = "，、, ") -> str:
    """去掉小句两端的逗号/顿号/空格（分段时产生的悬挂标点）。"""
    chars = str(strip_chars or "")
    out = str(segment or "")
    if not chars:
        return out.strip()
    return out.strip().strip(chars).strip()

def split_long_clause_run(
    body: str,
    min_chars: int = 24,
    max_clause_chars: int = 12,
    min_clauses: int = 3,
    split_chars: str = "，、",
    strip_chars: str = "，、, ",
) -> List[str]:
    """
    把"逗号连写的一长串"拆成多个小句（纯函数，便于测试）——只在**保守条件**下才拆：

      1. 先按 split_chars（默认中文逗号/顿号）切成小句；
      2. 小句数不足 min_clauses 时原样返回
         （「嗯，好」「今天很累，我先睡了」这种两句正常话不会被拆）；
      3. 满足**任一**条件才真的拆开：
         - 整串字数 > min_chars（说明它是一长串连写，不是一句正常的话）；
         - 所有小句都不超过 max_clause_chars（说明是"短句堆在一起"，像连发的几条）；
      4. 不满足则原样返回，保持"一句话就是一条消息"。

    参数为 0/负数表示关闭对应条件；任何异常都退回原样，绝不影响发送。
    """
    raw = str(body or "").strip()
    if not raw:
        return []
    try:
        chars = [c for c in str(split_chars or "") if c]
        if not chars:
            return [raw]
        pattern = "([" + re.escape("".join(chars)) + "])"
        pieces = re.split(pattern, raw)
        clauses: List[str] = []
        buf = ""
        for piece in pieces:
            if piece and len(piece) == 1 and piece in chars:
                seg = _strip_clause_edge(buf, strip_chars)
                if seg:
                    clauses.append(seg)
                buf = ""
            else:
                buf += piece
        tail = _strip_clause_edge(buf, strip_chars)
        if tail:
            clauses.append(tail)
        if len(clauses) < max(2, int(min_clauses or 2)):
            return [raw]

        try:
            long_run = int(min_chars) > 0 and count_typing_chars(raw) > int(min_chars)
        except (TypeError, ValueError):
            long_run = False
        try:
            all_short = int(max_clause_chars) > 0 and all(
                count_typing_chars(c) <= int(max_clause_chars) for c in clauses
            )
        except (TypeError, ValueError):
            all_short = False
        if not (long_run or all_short):
            return [raw]
        return clauses if clauses else [raw]
    except Exception:  # noqa: BLE001
        return [raw]

def _join_parts(parts: List[str]) -> str:
    """
    把两段文字接成一段**不带换行**的话（纯函数，便于测试）。

    规则：
      - 前一段以句末标点（。！？…；）结尾 -> 直接接；
      - 前一段以逗号/顿号/空格结尾   -> 去掉那个标点再接；
      - 前一段没有标点             -> 用「，」补一个（中文连写习惯）。
    **绝不用 \n**：换行在 QQ 里看起来就是"分行"，用户会以为发了两条。
    """
    left = str(parts[0] or "").rstrip()
    right = str(parts[1] or "").lstrip()
    if not left:
        return right
    if not right:
        return left
    if left[-1] in "。！？…；!?;":
        return left + right
    if left[-1] in "，、, ":
        return left[:-1].rstrip() + "，" + right
    return left + "，" + right

def _repair_split_continuations(
    segments: List[str],
    min_chars: int = 10,
    hard_bounds: Optional[Set[int]] = None,
) -> List[str]:
    """
    把**被切碎的半句话**粘回去（纯函数，便于测试）。

      模型输出「这张是校服，角度也还是从下往上拍的，一点多了，收一收」
      -> 逗号切分把它切成 4 条，一条一条隔几秒发出去，用户看到的是"分行"的碎片。
      一整个句子的后半截不该单独成条 —— 那读起来不像人说话，像被截断。

    两种粘回：
      A. 碎块（短于 min_chars，且**本来就没有句末标点**）-> 并进前一条；
      B. 通篇都是碎块（例如「收一收」「去睡吧」）-> **全部并成一条**，
         因为这时候"分条"本身就是误判，根本没有值得分开发的内容。

    ⚠️ 关键：判断"是不是半句话"必须用**原始**文本（含标点）。
    带句末标点的短句（「嗯。」「我先睡了。」）是**完整的话**，不能粘
    —— 早期实现先去标点再判断，结果把「嗯。\n我先睡了。」粘成了一条。
    min_chars <= 0 表示关闭。
    """
    parts = [str(s or "").strip() for s in (segments or [])]
    parts = [p for p in parts if p]
    if len(parts) < 2:
        return parts
    try:
        limit = int(min_chars)
    except (TypeError, ValueError):
        limit = 10
    if limit <= 0:
        return parts

    def _is_fragment(text: str) -> bool:
        """是"半句话"：短，且本来就没有句末标点（说明它是被切出来的后半截）。"""
        if not text:
            return False
        if text[-1] in "。！？…；!?;":
            return False          # 自带句末标点 = 完整的一句，保留
        return count_typing_chars(text) < limit

    # 模型自己写的换行是**硬边界**：那里的短句是它有意单独发的，不能粘回去
    bounds = set(hard_bounds or ())

    # B：全是碎块（且没有硬边界隔着）-> 并成一条
    if not bounds and all(_is_fragment(p) for p in parts):
        merged = parts[0]
        for nxt in parts[1:]:
            merged = _join_parts([merged, nxt])
        return [merged]

    # A：把碎片并进前一条（遇到硬边界就断开，不跨边界粘）
    out: List[str] = [parts[0]]
    for idx in range(1, len(parts)):
        nxt = parts[idx]
        prev = out[-1]
        prev_ends_sentence = bool(prev) and prev[-1] in "。！？…；!?;"
        if _is_fragment(nxt) and idx not in bounds and not prev_ends_sentence:
            # 前一条自己就是完整的一句（自带句末标点）-> 这里是新的一句，不粘
            out[-1] = _join_parts([prev, nxt])
        else:
            out.append(nxt)
    return out

# 异常状态播报（不是角色该说的话）
# 还裹着表情标记单独发了一条。这类整段丢，不发给用户。
_STATUS_NOISE_RE = re.compile(
    r"^(?:(?:系统|服务器|接口|模型|工具|服务|网络|平台)?"
    r"(?:出现|发生)了?(?:异常|错误)(?:信息)?|异常信息|错误信息)$"
)


def is_meaningless_segment(segment: str) -> bool:
    """
    这一段是不是"没有可读内容"（纯符号/纯空白，如 &&&&、***、……）：
    这种段不该单独占一条消息 —— 真人不会专门发一条只有标点的消息。

    只有在里面**一个字母/数字/汉字都没有**时才算无意义；？、… 这类
    纯语气符号也不单独发（正常回复里它们总是跟在文字后面）。

    把「异常状态播报」也算无意义（出现了异常信息 / 系统异常 等）。
    &confused&&  出现了异常信息&confused&& 单独一条发了出去 ——
    这种"系统播报"不是角色会说的话，整段丢掉，不要单独发一条。

    ⚠️ 判定前必须先剥掉不可见字符与 HTML 实体：
       用户收到一条**看不见内容**的消息。原因是这里的正则看到 &shy; 里的 s/h/y
       三个拉丁字母，就判成"有可读内容"。剥掉实体之后它就只剩空串，会被正确判成无意义。
    """
    text = strip_invisible_artifacts(str(segment or ""))
    if not text.strip():
        return True
    # 先剥掉可能残留的表情标记，再判断是不是纯"异常播报"
    text = strip_plugin_markers(text)
    compact = re.sub(r"[\s，。、；：,.;:!?！？·…\-—~～]+", "", text)
    if compact and _STATUS_NOISE_RE.match(compact):
        return True
    return not re.search(r"[0-9A-Za-z\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", text)


# 不可见字符与"伪装成文字的" HTML 实体
#
# 模型（尤其是长上下文、被要求"别说重复"时）会在句尾塞 &shy;（软连字符 U+00AD 的
# HTML 实体）或零宽字符。它们在 QQ 里看不见，但会：
#   2. 让"复读/去重"判断失灵（两句看起来一样，其实藏着零宽字符）。
# 因此出站前统一剥掉。
_INVISIBLE_ENTITY_RE = re.compile(
    r"&(?:shy|nbsp|zwnj|zwj|ensp|emsp|thinsp|hairsp|lrm|rlm|"
    r"ZeroWidthSpace|NegativeVeryThinSpace|NegativeThinSpace|"
    r"NegativeMediumSpace|NegativeThickSpace|shy);",
    re.IGNORECASE,
)

_INVISIBLE_NUMERIC_ENTITY_RE = re.compile(
    r"&#(?:8203|8204|8205|8206|8207|8288|12288|65279|"
    r"[xX]200[bBcCdD]|[xX]2060|[xX][fF][eE][fF][fF]);"
)

_INVISIBLE_CHARS_RE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180e"
    "\u200b-\u200f\u202a-\u202e\u2060-\u2064\u206a-\u206f"
    "\ufeff\uffa0]"
)


def strip_invisible_artifacts(text: str) -> str:
    """
    剥掉不可见字符与 HTML 实体（&shy;、&nbsp;、零宽空格…）。

    返回空串表示"剥完没有正文"，调用方应按"没有内容"处理（不要发空消息）。
    只剥不可见部分，正文一个字都不动：
      "那你睡吧&shy;" -> "那你睡吧"
      "&shy;&shy;"     -> ""
      "abc&shy;def"    -> "abcdef"
    """
    if not text:
        return text
    out = _INVISIBLE_ENTITY_RE.sub("", text)
    out = _INVISIBLE_NUMERIC_ENTITY_RE.sub("", out)
    out = _INVISIBLE_CHARS_RE.sub("", out)
    if not out.strip():
        return ""
    return out


def _split_oversized_line(line: str, max_chars: int, strip_chars: str = "，、, ") -> List[str]:
    """
    单行超过 max_chars 时的处理：

    早期实现在这里按逗号重排 + 硬切，结果把长路径/URL 切断
    （...\\chinese-clip-vit-base-patch16 被切成两半），用户看到的是一条断掉的技术串，
    比"消息长一点"糟糕得多。现在：

      - 一行就是一条消息，**永远不在这里拆**；
      - 单行超长时原样返回（由调用方记一条 info 日志提醒，可调大 segment_max_chars）；
      - 分条只发生在"换行"和"句末标点"这些**天然边界**上。
    """
    text = str(line or "")
    return [text] if text else []

DEFAULT_TAIL_MARKERS: List[str] = [
    "挺好", "不错", "好的", "好吧", "好呀", "好啊", "可以", "行吧", "行啊",
    "嗯嗯", "是的", "对呀", "对啊", "是吧", "就是", "真的", "确实",
    "辛苦了", "谢谢", "晚安", "早安", "哈哈", "笑死", "厉害", "可爱",
]

DEFAULT_ANSWER_LEADERS: List[str] = [
    "没有", "没", "不是", "不", "是的", "是", "对", "嗯", "有", "好", "行",
    "差不多", "还行", "还好",
]

DEFAULT_QUESTION_TAILS: List[str] = ["呢", "吗", "?", "？"]

DEFAULT_DEMURRAL_TAILS: List[str] = [
    "没什么", "算了", "没事", "不用", "随便", "无所谓", "不知道", "不清楚",
    "没所谓", "算了算了", "不聊了", "没话说",
]

def looks_like_tiny_reaction(
    segment: str,
    tail_markers: Optional[List[str]] = None,
    answer_leaders: Optional[List[str]] = None,
    question_tails: Optional[List[str]] = None,
    demurral_tails: Optional[List[str]] = None,
    max_chars: int = 8,
    min_chars: int = 3,
) -> bool:
    """
    判断一段短句是不是"该先说的那句话"——反应（那挺好）或回答（没有，收得早）。
    真人的顺序是**先给反应/回答、再说具体**，模型却常把它写在最后一行。

    条件是（全部满足）：
      - 长度在 [min_chars, max_chars]：太短（「嗯」）不当回答，太长是内容；
      - 且**不是"推托式收尾"**（没什么/算了/不用…）——那是把话收住的，提到最前就读反了；
      - 且（命中附和标记 **或** 以回答词开头）；
      - 且**不以「呢/吗/?/？」结尾**（那是追问，提到最前会把问答颠倒）。
    """
    text = str(segment or "").strip()
    if not text:
        return False
    try:
        lo = max(0, int(min_chars))
        hi = int(max_chars)
    except (TypeError, ValueError):
        lo, hi = 3, 8
    length = count_typing_chars(text)
    if length < lo or length > hi:
        return False
    for tail in (question_tails if question_tails is not None
                 else DEFAULT_QUESTION_TAILS):
        if tail and text.endswith(str(tail)):
            return False
    for demur in (demurral_tails if demurral_tails is not None
                  else DEFAULT_DEMURRAL_TAILS):
        if demur and str(demur) in text:
            return False
    markers = [str(m) for m in (tail_markers if tail_markers is not None
                                else DEFAULT_TAIL_MARKERS) if str(m)]
    if markers and any(m in text for m in markers):
        return True
    leaders = [str(m) for m in (answer_leaders if answer_leaders is not None
                                else DEFAULT_ANSWER_LEADERS) if str(m)]
    return bool(leaders) and any(text.startswith(m) for m in leaders)

REACTION_LEAD_RE = re.compile(
    r"^(?:哦|噢|喔|诶|欸|哎|啊|呀|哈|咦|原来|敢情|搞半天|所以说|这么说|"
    r"怪不得|难怪|竟然|居然)",
)

def move_reaction_earlier(
    segments: List[str],
    tail_markers: Optional[List[str]] = None,
    answer_leaders: Optional[List[str]] = None,
    max_chars: int = 14,
) -> List[str]:
    """
    把"结论式反应"从后面提到最前面（纯函数，便于测试）。

      模型输出「那结果出来了吧，还打算试别的吗 / 哦，原来是来试我的」——
      「哦，原来是来试我的」是**反应过来**的那句，真人会先说它、再问后续。
      但 move_reaction_first 只看最后一段、且长度阈值只有 8 字，10 字的它没被识别。

    两条触发条件（都要满足，宁缺毋滥）：
      1. 有**非第一段**以反应词开头（哦/原来/怪不得/难怪…）或命中附和标记，且不太长；
      2. 它前面存在**问句段** —— 说明"没说完的话"被放在了前面，这是顺序反了的强信号。
    ⚠️ 问句判断**不能只看问号**：插件的删标点逻辑会把「？」保留但在文中也可能压根没写，
    """
    parts = [str(s or "").strip() for s in (segments or [])]
    if len(parts) < 2:
        return list(segments or [])

    question_tails = ("？", "?", "吗", "呢")
    # 「么」必须单独判：它可能是疑问（「你说什么」），但更多时候是**非疑问的词尾**
    # 角色设定建议用「算了/没什么」收尾，而「没什么」一旦被判成问句，
    # 下面的循环就会把真反应句（算了）挪到它前面，
    # 把「诶 / 算了 / 没什么」搞成「诶 / 没什么 / 算了」。
    _NON_QUESTION_MO = re.compile(r"(?:什|怎|这|那|多|要|干|为|没)么$")

    def _is_question(text: str) -> bool:
        if not text:
            return False
        if text.endswith(question_tails):
            return True
        if text.endswith("么"):
            return not bool(_NON_QUESTION_MO.search(text))
        return False

    markers = [str(x) for x in (tail_markers if tail_markers is not None
                                else DEFAULT_TAIL_MARKERS) if str(x)]
    leaders = [str(x) for x in (answer_leaders if answer_leaders is not None
                                else DEFAULT_ANSWER_LEADERS) if str(x)]
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = 14

    for idx in range(1, len(parts)):
        seg = parts[idx]
        if not seg or _is_question(seg):
            continue                    # 问句不提前
        if count_typing_chars(seg) > limit:
            continue                    # 太长的是正文，不是反应
        is_reaction = bool(REACTION_LEAD_RE.match(seg)) or looks_like_tiny_reaction(
            seg, tail_markers=markers, answer_leaders=leaders, max_chars=limit
        )
        # 条件 2：**它前面**有问句（不看问句是否在末尾——末尾的判断是另一条规则的事）
        if is_reaction and any(_is_question(s) for s in parts[:idx]):
            return [seg] + parts[:idx] + parts[idx + 1:]
    return parts

def move_reaction_first(
    segments: List[str],
    tail_markers: Optional[List[str]] = None,
    answer_leaders: Optional[List[str]] = None,
    max_chars: int = 8,
    min_segments: int = 3,
) -> List[str]:
    """
    把"反应式短句"提到最前面（纯函数，便于测试）——修**语序**而不是合句。

    真人听到好消息先给反应再说具体：**「那挺好」→「两天假，别又睡到中午」→「有什么打算」**。
    模型却常把附和写在最后一行，读起来像"先说别的、最后才想起来同意"。

    只处理**末尾的反应句**（格式化的附和/评价，如「那挺好」「谢谢」「晚安」），
    判定见 looks_like_tiny_reaction。

    为什么不去管"回答句"（例如被问「衣服打湿了吗」而把「没有，收得早」写在中间）：
      ① 纯看文本分不出哪句是回答（「挂在屋里晾着」和「没有，收得早」结构相同）；
      ② 拿用户原话做双字组合比对也没用（「没有，收得早」与「那衣服打湿了吗」
         一个双字组合都不共享，因为它答的是**上一轮**晾衣服那件事）。
    这类"先回答"的语序只能靠模型自己保证，因此写进了角色设定（表达偏好一节）。

    **为什么要求 3 段以上**：两段往往是"陈述 + 尾随问句"，
    例如「我吃过了 / 你呢」——调换会变成「你呢 / 我吃过了」，反而怪。
    中间段的顺序**不动**。
    """
    if not segments:
        return []
    try:
        need = int(min_segments)
    except (TypeError, ValueError):
        need = 3
    if need > 1 and len(segments) < need:
        return list(segments)
    tail = str(segments[-1] or "")
    if not looks_like_tiny_reaction(
        tail,
        tail_markers=tail_markers,
        answer_leaders=answer_leaders,
        max_chars=max_chars,
    ):
        return list(segments)
    return [tail] + list(segments[:-1])

def split_message_segments(
    text: str,
    split_chars: str = DEFAULT_SEGMENT_SPLIT_CHARS,
    max_chars: int = DEFAULT_SEGMENT_MAX_CHARS,
    max_parts: int = DEFAULT_SEGMENT_MAX_PARTS,
    split_newline: bool = True,
    keep_chars: str = DEFAULT_KEEP_END_CHARS,
    split_commas: bool = False,
    comma_min_chars: int = 24,
    comma_max_clause_chars: int = 12,
    comma_min_clauses: int = 3,
    reaction_first: bool = True,
    continuation_min_chars: int = 10,
) -> List[str]:
    """
    把一条回复拆成多个小段：
      1. **换行是硬边界**：每一个换行都断开一次（空行也保留），换行数量绝不折叠
         —— 长文本（路径、指令说明）不会被拼成一条；
      2. 每行内部再按句末标点（默认 。？！…；）切分；keep_chars（如 ？）里的标点
         留在本段末尾，保住问句语气；
      3. **只有单行超过 max_chars 才切它**（优先逗号、再硬切）——正常一行绝不会被拆，
         所以 C:\\...\\chinese-clip-vit-base-patch16 这种长路径在默认 80 以内是完整的；
      4. split_commas=True 时再做一层保守的逗号切分（见 split_long_clause_run）；
      5. 段数超过 max_parts 时，把多余的段**用换行合并**进最后一段（保留换行，不再用逗号）。
    返回：小段列表（至少 1 段；无内容时返回 []）。
    """
    if not text:
        return []
    import re as _re

    keep_set = str(keep_chars or "").replace("\n", "").replace("\r", "")
    hard_blocks = _re.split(r"[\r\n]+", text) if split_newline else [str(text)]

    raw_segments: List[str] = []
    # hard_blocks 之间是**模型自己写的换行** —— 那是它明确要"分几条发"，属于硬边界，
    # 后面任何合并/粘回逻辑都不许跨过去（否则「收一收\n去睡吧」会被并成一条）。
    hard_bounds: Set[int] = set()
    for block_index, block in enumerate(hard_blocks):
        if block_index > 0:
            hard_bounds.add(len(raw_segments))   # 下一个入队的段是新 block 的开头
        pieces = _re.split("([" + _re.escape(split_chars) + "])", block)
        buf = ""
        for piece in pieces:
            if piece and all(ch in split_chars for ch in piece):
                if keep_set and all(ch in keep_set for ch in piece):
                    # 保留型边界（如 ？）：标点并入本段末尾，保住问句语气
                    seg = (buf + piece).strip()
                    if seg:
                        raw_segments.append(seg)
                else:
                    b = buf.strip()
                    if b:
                        raw_segments.append(b)
                buf = ""
            else:
                buf += piece
        b = buf.strip()
        if b:
            raw_segments.append(b)

    # 保守的逗号切分：把"逗号连写的长串"拆开（否则模型用逗号写的回复永远是 1 条）
    if split_commas:
        expanded: List[str] = []
        for seg in raw_segments:
            pieces_out = split_long_clause_run(
                seg,
                comma_min_chars,
                comma_max_clause_chars,
                comma_min_clauses,
            )
            # 同一行内切出来的"半句话"要粘回去；跨行不粘
            # （模型自己写的换行=它要连发，那是硬边界）
            if len(pieces_out) > 1:
                pieces_out = _repair_split_continuations(
                    pieces_out, continuation_min_chars
                )
            expanded.extend(pieces_out)
        raw_segments = [s for s in expanded if s]

    wrapped: List[str] = []
    for seg in raw_segments:
        wrapped.extend(_split_oversized_line(seg, max_chars))

    wrapped = [s for s in wrapped if s and not is_meaningless_segment(s)]
    if not wrapped:
        return []
    # 把"反应式短句"提到最前：真人听到好消息先给反应，再说具体
    if reaction_first:
        wrapped = move_reaction_first(wrapped)
        # 再处理"结论式反应"落在后面、而问句在前的情况
        wrapped = move_reaction_earlier(wrapped)
    if max_parts > 0 and len(wrapped) > max_parts:
        head = wrapped[: max_parts - 1]
        # 条数超限：把多出来的并进最后一条，**用标点接、不用换行**
        # （换行在 QQ 里看起来就是"分行"，用户会以为发了两条）
        tail = wrapped[max_parts - 1]
        for extra in wrapped[max_parts:]:
            tail = _join_parts([tail, extra])
        wrapped = head + [tail]
    return wrapped

def normalize_for_match(text: str) -> str:
    """
    把文本压成"用于配对"的形式（纯函数，便于测试）：
    去掉所有空白与零宽字符、全角标点/字母数字统一成半角。
    撤回时要拿它把"本地记录的发出去的文本"和"群历史里的文本"对上。
    """
    raw = str(text or "")
    raw = re.sub(r"[\s\u200b-\u200f\u2060\ufeff]+", "", raw)
    # 全角 -> 半角（标点与 ASCII 可见字符），避免"Ａ"和"A"、"！"和"!"配不上
    cjk_punct = {
        "。": ".", "，": ",", "、": ",", "；": ";", "：": ":",
        "？": "?", "！": "!", "（": "(", "）": ")", "“": '"', "”": '"',
        "‘": "'", "’": "'", "【": "[", "】": "]", "《": "<", "》": ">",
    }
    out_chars = []
    for ch in raw:
        if ch in cjk_punct:
            out_chars.append(cjk_punct[ch])
            continue
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:      # 全角 ！ 到 ～ -> 半角
            out_chars.append(chr(code - 0xFEE0))
        elif code == 0x3000:               # 全角空格
            continue
        else:
            out_chars.append(ch)
    return "".join(out_chars)

def dup_key(text: str) -> str:
    """
    把文本压成"去重比对"用的骨架：只保留字母/数字/汉字，丢掉标点、空白与表情。

    为什么不能直接用 normalize_for_match：工具代发的是**原文**（带句号），
    本插件的正常管线会删句末标点、可能再补表情；只有把标点表情都抹掉，
    「喏，点你名了。就这一下，别得寸进尺」和「喏 点你名了 就这一下 别得寸进尺」
    才能判成同一句。
    """
    return "".join(ch for ch in normalize_for_match(text) if ch.isalnum())

def strip_dup_prefix(original: str, key_prefix: str) -> str:
    """
    从原文开头切掉一段"归一化后等于 key_prefix"的内容，返回剩下的原文。
    匹配不上时返回 ""。

    用途：模型把工具已经发出去的那句话又复述了一遍、后面还接了新内容
    （工具发「喏，点你名了」，回复是「喏，点你名了。就这一下，别得寸进尺」），
    这时只把新内容发出去，而不是整条重发或整条丢掉。
    """
    if not original or not key_prefix:
        return ""
    matched = 0
    idx = 0
    total = len(key_prefix)
    while idx < len(original) and matched < total:
        piece = dup_key(original[idx])
        if piece and key_prefix.startswith(piece, matched):
            matched += len(piece)
        idx += 1
    if matched < total:
        return ""
    return original[idx:].lstrip(" \t\r\n，,。.、；;：:!！?？~～…—-")

def tool_args_text(tool_args: Any) -> str:
    """
    从 send_message_to_user 的调用参数里取出"会以文字发出去的内容"。

        {"messages": [{"type": "mention_user", "mention_user_id": "..."},
                      {"type": "plain", "text": "喏，点你名了。就这一下，别得寸进尺"}]}
    也兼容 messages/message 直接给字符串、段里用 content 而不是 text 的情况。
    图片/语音/文件段（path/url）不参与比对。
    """
    if isinstance(tool_args, str):
        return tool_args.strip()
    if not isinstance(tool_args, dict):
        return ""
    raw = tool_args.get("messages")
    if raw is None:
        raw = tool_args.get("message")
    if raw is None:
        raw = tool_args.get("text")
    parts: List[str] = []

    def _collect(node: Any) -> None:
        if isinstance(node, str):
            parts.append(node)
            return
        if isinstance(node, dict):
            for key in ("text", "content"):
                value = node.get(key)
                if isinstance(value, str):
                    parts.append(value)
                    return
            for value in node.values():
                if isinstance(value, (dict, list, tuple)):
                    _collect(value)
            return
        if isinstance(node, (list, tuple)):
            for item in node:
                _collect(item)

    try:
        _collect(raw)
    except Exception:  # noqa: BLE001
        return ""
    return "".join(parts).strip()

DEFAULT_AI_CLICHE_PHRASES: List[str] = [
    # 情感黑话 / 咨询师腔
    "我接住你的情绪", "接住你的情绪", "先接住你", "我理解你的感受", "我理解你的情绪",
    "我懂你的感受", "我感受到了你的", "情绪价值", "提供情绪价值", "陪伴感",
    "我在这里陪着你", "我会一直陪着你", "允许自己", "你已经很棒了", "抱抱你",
    "你的感受是合理的", "你的情绪是正当的",
    # AI 万能回应
    "有什么我可以帮你的", "有什么可以帮你的吗", "还有什么可以帮您", "希望对你有所帮助",
    "希望我的回答对你有帮助", "希望能帮到你", "如果你愿意，可以跟我多说一点",
    "如果你愿意的话，可以", "需要我帮你做什么吗", "随时可以找我聊",
    # 自我说明 / 旁白
    "作为一个AI", "作为一个 AI", "作为一个人工智能", "我是一个AI", "我是一个 AI",
    "我是人工智能", "作为语言模型", "我作为AI", "我先理解一下", "让我想想怎么回答",
    # 拒绝/不认同时的 AI 腔
    "这话我不接", "这个我不认", "我不能这么做", "我做不到", "我无法回答这个问题",
    "我需要更多信息才能回答", "这不在我的能力范围内", "你的问题我收到了",
    "我明白了", "我不是故意的", "请你理解", "这个话题我不想聊", "我拒绝回答这个问题",
    # 元评论 / 把字句
    "收回这句话", "这句话我收回", "刚才那句不算", "我重说一遍", "我改口",
    "纠正一下我刚才", "这句话有点重", "这句可能不合适", "我换个说法",
    "把这句话收回去", "把话收回", "把刚才那句撤回",
]

AI_CLICHE_SENTENCE_PATTERNS: List[str] = [
    r"作为(?:一个)?(?:AI|人工智能|语言模型|智能助手|助手)[，,]?[^。！？\n]{0,40}[。！？]?",
    r"很抱歉[，,]?\s*我(?:无法|不能|没办法)[^。！？\n]{0,30}[。！？]?",
    r"非常抱歉[^。！？\n]{0,30}[。！？]?",
    r"我(?:不能|无法|没办法)(?:这么做|回答|处理|帮你)[^。！？\n]{0,20}[。！？]?",
    r"(?:我)?需要更多信息[^。！？\n]{0,20}[。！？]?",
    r"这不在我的(?:能力|职责)范围内[^。！？\n]{0,20}[。！？]?",
    r"我拒绝回答[^。！？\n]{0,20}[。！？]?",
    r"(?:把)?(?:这句话|这话|刚才那句)(?:我)?(?:收回|撤回|不算)[^。！？\n]{0,10}[。！？]?",
    r"我(?:重说一遍|改口|换个说法)[^。！？\n]{0,10}[。！？]?",
    r"纠正一下我刚才[^。！？\n]{0,20}[。！？]?",
]

SELF_DENIAL_PATTERNS: List[str] = [
    # "这个也不是我" / "这不是我" / "不是我" / "不像我"（整段就是一句否认）
    r"^(?:嗯+[，,]?\s*)?(?:这|那)?(?:个)?(?:也)?(?:都)?不(?:是|像)我"
    r"(?:了|啦|啊|呀|呢|吧|哦)*[。！？，,～~\s]*$",
    # "这不是我的图/照片/画"
    r"^(?:这|那)(?:张|个|条)?(?:图|画|照片)?(?:也|都)?不是我(?:的)?(?:图|照片|画)",
    # "这张不是我" / "这个不是我"（段尾就结束）
    r"^(?:这|那)(?:张|个|条)(?:图|画|照片)?(?:也|都)?不(?:是|像)我"
    r"(?:了|啦|啊|呀|呢|吧|哦)*[。！？，,～~\s]*$",
    r"^(?:我)?(?:才)?不(?:长|是)这样",
    r"^(?:别|不要|又)乱发我的图",
]

SELF_DENIAL_RE = re.compile("|".join(f"(?:{p})" for p in SELF_DENIAL_PATTERNS), re.IGNORECASE)

def strip_self_denial(text: str) -> str:
    """
    删掉"这不是我"这类自我否认的整段（纯函数，便于测试）。

    只在段首匹配、且整段基本就是一句否认时才删；正常表达（「不是我干的」
    「不是我的问题」）不会命中，因为要求段首就是"不是我/不像我"这类形状。
    删空后返回空字符串，由上层兜底成「……」，绝不让空消息发出去。
    """
    if not text:
        return text
    out_lines: List[str] = []
    removed = False
    for line in str(text).split("\n"):
        stripped = line.strip()
        if stripped and SELF_DENIAL_RE.match(stripped):
            removed = True
            continue
        out_lines.append(line)
    if not removed:
        return text
    cleaned = "\n".join(out_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()

def strip_ai_cliches(
    text: str, phrases: Optional[List[str]] = None, patterns: Optional[List[str]] = None
) -> str:
    """
    清掉最露骨的 AI / 咨询师话术（纯函数，便于测试）：
      - 命中 phrases 里的固定说法 -> 整段删除（连同紧邻的标点）；
      - 命中 patterns 里的句式（"作为一个AI，……"、"很抱歉我无法……"）-> 整句删除；
      - 删除后整理多余空格与重复标点，避免留下"，，"这种痕迹；
      - 如果整条被清空，返回空字符串（由上层兜底成"……"，绝不发空消息）。
    只处理明确的话术，正常口语不碰。
    """
    if not text:
        return text
    out = str(text)
    words = [str(w).strip() for w in (phrases if phrases is not None
                                      else DEFAULT_AI_CLICHE_PHRASES)]
    words = [w for w in words if w]
    changed = False
    for word in words:
        if word and word in out:
            out = out.replace(word, "")
            changed = True
    pats = list(patterns if patterns is not None else AI_CLICHE_SENTENCE_PATTERNS)
    for pat in pats:
        p = str(pat or "").strip()
        if not p:
            continue
        try:
            new_out = re.sub(p, "", out)
        except re.error:
            continue
        if new_out != out:
            out = new_out
            changed = True
    if not changed:
        return text
    # 收尾整理：删除遗留的空括号、重复标点、行首标点、多余空白
    out = re.sub(r"[（(]\s*[)）]", "", out)
    out = re.sub(r"([，。、；：,.;:!?！？])\1+", r"\1", out)
    out = re.sub(r"([，、；：,;:])\s*(?=[。！？!?])", "", out)
    out = re.sub(r"^[\s，。、；：,.;:!?！？]+", "", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    lines = [ln.strip() for ln in out.split("\n")]
    return "\n".join(lines).strip()

# ---------------------------------------------------------------------------
# 冷硬「审判/记账」腔
#
# 我记下了 / 我认了 / 你掂量 / 我不拦 / 睡吧我守着 / 你去我跟……
# 它们不是脏话，但像在演一个看透一切的角色；按**整句**匹配删除，
# 不做子串替换（避免把「我跟你说」「这个箱子比那个重」误删）。
# ---------------------------------------------------------------------------

EDGY_STYLE_EXACT: List[str] = [
    "这句话稳", "比之前的都重", "比之前的都轻", "比之前的都强", "比之前的都稳",
    "我记下了", "我记得了", "我记住了", "这个账我记住了", "我记着了",
    "睡吧我守着", "你去我跟", "问别人还是问自己",
    "这句话接的漂亮", "这句话接得漂亮", "行我认", "这句话我不接",
    "这个我不认", "这话我留着", "他记得这事", "很平", "很直", "稳",
    "我不拦", "我跟", "回去睡", "我认", "认你", "我不催你", "不催",
    "这话我记着", "你这句话我记着", "认得实", "认下来", "认这个", "收不回去",
    "说的比谁都响", "你掂量", "你自己掂量", "我收下了",
    "声音没抖但比刚才稳", "比刚才轻", "比刚才重", "比刚才平",
    "这话我收下了", "这话我记下了",
]

EDGY_STYLE_PATTERNS: List[str] = [
    r"比之前(?:的)?都(?:重|轻|稳|强|平)",
    r"比刚才(?:都)?(?:重|轻|稳|强|平)",
    r"声音没抖.{0,4}但比刚才(?:稳|轻|重|平)",
    r"(?:这句|这话|这一句|你这句话|你那句).{0,8}比.{0,8}(?:沉|重|稳|轻|强)",
    r"(?:这句|这话|这一句|你这句话|你那句)(?:接得|接的|说得|说的)(?:漂亮|稳|好|重|轻)",
    r"(?:这句|这话|这一句)我(?:记下|记住|记着|收下|不接|认)",
    r"我(?:记下了|记住了|记得了|记着|收下了)",
    r"(?:他|她|ta|TA)记得这事",
    r"什么心思都写[在着].{1,8}上",
    r"这话是(?:ta|TA|他|她)告诉你的.{0,6}还是你自己想明白的",
    r"没接你(?:的|那句).{0,12}",
    r"(?:你|你自己)掂量(?:掂量)?",
    r"认得?实",
    r"认(?:下来|这个|你)",
    r"收不回去",
    r"说的比谁都响",
    r"睡吧.{0,4}我守着",
    r"你去.{0,4}我跟",
    r"行[，,]?.{0,6}(?:我认(?:了)?|记(?:住|下)(?:了)?|收下(?:了)?|知道了)",
    r".{1,8}就是认了",
]

_EDGY_EXACT_NORM = {
    re.sub(r"[\s，。！？!?；;、…~～\"'“”‘’（）()]+", "", x) for x in EDGY_STYLE_EXACT
}
_EDGY_PATTERNS = [re.compile(p) for p in EDGY_STYLE_PATTERNS]
_EDGY_PUNCT_RE = re.compile(r"[\s，。！？!?；;、…~～\"'“”‘’（）()]+")


def strip_edgy_style(text: str) -> str:
    """
    删掉「审判/记账」式冷硬短句（纯函数，便于测试）。

    按**整句**匹配：一句话去掉标点后完全等于名单里的词，或整句匹配句式，
    才删掉这一句；我跟你说、这个箱子比那个重 这类正常表达不受影响。
    整条被删空时返回空字符串，由上层兜底成「……」。
    """
    if not text:
        return text
    changed = False
    out_lines: List[str] = []
    for line in str(text).split("\n"):
        parts = re.split(r"(?<=[。！？!?；;])", line)
        kept: List[str] = []
        for part in parts:
            sentence = part.strip()
            if not sentence:
                continue
            key = _EDGY_PUNCT_RE.sub("", sentence)
            hit = False
            if key:
                if key in _EDGY_EXACT_NORM:
                    hit = True
                else:
                    for pattern in _EDGY_PATTERNS:
                        try:
                            if pattern.fullmatch(key):
                                hit = True
                                break
                        except re.error:
                            continue
            if hit:
                changed = True
                continue
            kept.append(part)
        if kept:
            out_lines.append("".join(kept).strip())
        elif line.strip():
            changed = True
        else:
            out_lines.append("")
    if not changed:
        return text
    out = "\n".join(out_lines)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()

UPSTREAM_ERROR_RE = re.compile(
    r"LLM\s*响应错误|All chat models failed|APIStatusError|AuthenticationError|"
    r"BadRequestError|NotFoundError|InternalServerError|EmptyModelOutputError|"
    r"APIConnectionError|ClientError|Insufficient Balance|invalid_request_error|"
    r"Error code:\s*\d{3}|RetryCallState|openai\.",
    re.IGNORECASE,
)

DEFAULT_UPSTREAM_ERROR_REPLY = "（我这边接口出了点问题，等下再说）"

def looks_like_upstream_error(text: str) -> bool:
    """这段文本是不是上游报错（而不是模型真正说的话）。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    return bool(UPSTREAM_ERROR_RE.search(raw))

# 提示词/角色设定泄露兜底（输出侧），按特征串硬拦。
# 命中就整条替换，不做局部删改（避免拼出半截更怪）。
PERSONA_LEAK_SIGNATURES = (
    "persona instructions",
    "system_reminder",
    "autoreply_",
    "wake_context_",
    "admin_override",
    "astrbot_plugin_",
    "default_autoreply",
)

PERSONA_LEAK_REPLACEMENT = "这个就不往外说了"

def looks_like_persona_leak(text: str) -> bool:
    """这段文本是不是在泄露角色设定、系统提示或内部配置。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    low = raw.lower()
    return any(sig in low for sig in PERSONA_LEAK_SIGNATURES)

REPEAT_OPEN_CHARS = 2           # 话头取几个字

REPEAT_MIN_EXACT = 3            # 同一段消息（归一化后）重复几次算复读

REPEAT_MIN_OPENING = 5          # 同一话头出现几次才算复读（比整句宽松得多）

REPEAT_RECENT_MAX = 14          # 只看最近这么多条自己发过的消息

REPEAT_PROMPT_TOP = 3           # 提示里最多列几个

REPEAT_SKIP_LEADS = (
    "嗯", "行", "好", "哦", "啊", "对", "是", "不", "没", "在", "我", "你",
    "他", "她", "那", "这", "谁", "啥", "怎", "为", "可", "会", "能", "要",
    "布", "知", "前", "什", "说", "截", "吃", "睡", "晚", "早",
)

REPEAT_IGNORE_RE = re.compile(
    r"^\[?(?:图片|视频|语音|文件|表情|Poke|ComponentType)[^\]]{0,12}\]?$"
    r"|正在(?:获取|查询|生成|处理|加载)"
)

# ---------------------------------------------------------------------------
# 出站重复兜底：防止同一条回复被重复发出
#
# 场景：模型有时会把**自己上一句**当成本轮回复再说一遍
#   中间隔了一轮新消息）。同一句话在短时间内原样再发一次，一律不发。
#
# 与「复读提醒」的区别：
#   - 复读提醒是**提示**（告诉模型换个说法，软约束）；
#   - 这里是**拦截**（发送前判同句，硬拦下，不发出去）。
# 两者互补：提示没拦住时由它兜底。
# ---------------------------------------------------------------------------
DEFAULT_OUTBOUND_DUP_SECONDS = 180.0   # 同一句在这个时间窗内再出现，判为重复
DEFAULT_OUTBOUND_DUP_MIN_CHARS = 8     # 短句（嗯/好/哈哈）重复是正常说话，不判

# 用户明确要求"再说一遍"时，放行（那是人家要的，不是复读）
REPEAT_ASK_RE = re.compile(
    r"再说(?:一)?遍|再讲(?:一)?遍|重复(?:一)?遍|刚才(?:说|讲)的?(?:什么|啥)"
    r"|你(?:说|讲)(?:了)?什么|没听清|没看清|念一遍"
)

def opening_key(text: str, chars: int = REPEAT_OPEN_CHARS) -> str:
    """
    取一段消息的"话头"（纯函数，便于测试）。

    **先剥掉标点再取字**，长度**固定**——否则「又戳，干嘛」会变成「又戳干」，
    """
    raw = str(text or "")
    raw = re.sub(r"[\s\u200b-\u200f\u2060\ufeff]+", "", raw)
    raw = re.sub(r"\[[^\]]{0,20}\]", "", raw)
    raw = re.sub(r"[，。！？、；：,.!?;:…~～\"'「」（）()\[\]]+", "", raw)
    if not raw:
        return ""
    try:
        size = max(1, int(chars))
    except (TypeError, ValueError):
        size = REPEAT_OPEN_CHARS
    return raw[:size]

def find_repetitions(
    messages: List[str],
    min_exact: int = REPEAT_MIN_EXACT,
    min_opening: int = REPEAT_MIN_OPENING,
    limit: int = REPEAT_PROMPT_TOP,
) -> Dict[str, List[str]]:
    """
    找出"复读"（纯函数，便于测试）。返回 {"exact": [...], "opening": [...]}。

    exact：整句（归一化后）重复 >= min_exact 次的——这是最刺眼的机器味。
    opening：同一话头出现 >= min_opening 次的，跳过正常起句词，
             并**去掉已经被 exact 报过的**（不然提示里同一件事说两遍）。
    两边都按次数从多到少排，各取 limit 个。
    """
    exact_count: Dict[str, int] = {}
    exact_sample: Dict[str, str] = {}
    opening_count: Dict[str, int] = {}
    for text in messages or []:
        body = str(text or "").strip()
        if not body or REPEAT_IGNORE_RE.search(body):
            continue        # 占位消息 / 纯图片标记，不是模型说的话
        norm_body = re.sub(r"[\s\u200b-\u200f\u2060\ufeff]+", "", body)
        if len(norm_body) >= 2:
            exact_count[norm_body] = exact_count.get(norm_body, 0) + 1
            exact_sample.setdefault(norm_body, body)
        key = opening_key(body)
        if key and key[0] not in REPEAT_SKIP_LEADS:
            opening_count[key] = opening_count.get(key, 0) + 1

    exact = [
        exact_sample[k]
        for k, v in sorted(exact_count.items(), key=lambda kv: -kv[1])
        if v >= max(2, int(min_exact))
    ][: max(1, int(limit))]
    reported_heads = {opening_key(e) for e in exact}
    opening = [
        k
        for k, v in sorted(opening_count.items(), key=lambda kv: -kv[1])
        if v >= max(2, int(min_opening)) and k not in reported_heads
    ][: max(1, int(limit))]
    return {"exact": exact, "opening": opening}

def build_repetition_note(
    repeated,
    examples: Optional[List[str]] = None,
) -> str:
    """
    生成给模型的"换个说法"提示（纯函数，便于测试）。

    只说"这些你刚反复用过"，**不告诉它该怎么写**——否则又变成另一种模板。
    兼容旧的"直接传一串话头"调用方式。
    """
    if isinstance(repeated, dict):
        exact = list(repeated.get("exact") or [])
        opening = list(repeated.get("opening") or [])
    else:
        exact, opening = list(repeated or []), []
    if not exact and not opening:
        return ""
    lines = ["（你刚刚**反复用了同一套说法**，这是最容易被看出是机器的地方。"]
    if exact:
        quoted = "、".join(f"「{e[:24]}」" for e in exact)
        lines.append(f"同一句重复了好几次：{quoted}。")
    if opening:
        heads = "、".join(f"「{h}」" for h in opening)
        lines.append(f"还有这些开头也是反复用的：{heads}。")
    lines.append("这次**换个说法**，别重排同一句，也别换汤不换药。不用刻意花样，正常接着聊就行。）")
    if examples:
        lines.append("（你刚说过的原话：" + " / ".join(f"「{e[:24]}」" for e in examples[:2]) + "）")
    return "\n".join(lines)

LIMITATION_EXCUSE_RE = re.compile(
    # 「我这边只有一块屏幕」「我这儿就只有这个窗口」「我这台手机」…
    r"(?:我|我这边|我这儿|这边|这儿|这)?(?:就)?(?:只)?(?:有|是)?"
    r"(?:[一二这那]?[块个台部]?)?(?:屏幕|窗口|手机|网页|平板)"
    r"|摸不着|摸不到|够不着|够不到|碰不着|碰不到|伸不过去|伸不过|牵不到|抱不到"
    r"|出不去|进不去|过不去"
    r"|门都没有"
    r"|又没有?(?:手|脚|身体|实体)"
    r"|毕竟我(?:只是|不过是|就是)(?:个|一个)?(?:程序|机器人|AI|软件|工具|模型)?"
    r"|我(?:只)?是(?:个|一个)?(?:程序|机器人|AI|软件|工具|模型)"
    r"|我又不是真人|我不是实体",
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")

def strip_limitation_excuses(text: str) -> str:
    """
    删掉"解释自己为什么做不到"的句子/分句（纯函数，便于测试）。

    处理粒度是**分句**（按 。！？；换行 切），只删含解释短语的那些分句；
    同一个句子里如果还有正常内容（如「我这边只有一块屏幕，摸不着锅」后面的
    关心句），只切成碎片的部分会被清掉并整理标点。
    删空后返回空字符串，由上层兜底，绝不让空消息发出去。
    """
    if not text:
        return text
    out_parts: List[str] = []
    removed = False
    for chunk in _SENTENCE_SPLIT_RE.split(str(text)):
        if not chunk.strip():
            continue
        if not LIMITATION_EXCUSE_RE.search(chunk):
            out_parts.append(chunk)
            continue
        # 这一段里有解释。按**逗号**拆成小句，逐句处理：
        #   - 含解释的小句：把解释短语本身删掉，剩下的内容留着
        #     （「我这台手机也帮不上」-> 「也帮不上」；若整句就只剩解释，则整句丢掉）
        #   - 不含解释的小句：原样保留
        # 关键：**逗号要留着**，否则「不行，我这台手机帮不上」会变成「不行也帮不上」
        pieces = re.split(r"([，,])", chunk)
        rebuilt: List[str] = []
        for piece in pieces:
            if piece in ("，", ","):
                rebuilt.append(piece)
                continue
            if not piece.strip():
                continue
            if LIMITATION_EXCUSE_RE.search(piece):
                left = LIMITATION_EXCUSE_RE.sub("", piece)
                left = re.sub(r"^[\s，,、]+", "", left).strip()
                # 把这一小句末尾的**句末标点**留下来（它是分句边界），
                # 否则「不行，我这台手机帮不上。」会变成「不行」，
                # 逗号跟着变悬挂 -> 最终被清掉 -> 变成「不行你自己吃吧」
                tail_punct = ""
                m_punct = re.search(r"([。！？…；!?;])\s*$", left)
                if m_punct:
                    tail_punct = m_punct.group(1)
                    left = left[: m_punct.start()].strip()
                if len(left) >= 3 and not left.startswith(("也", "都", "还")):
                    rebuilt.append(left + tail_punct)
                else:
                    # 只剩"也帮不上"这种尾巴：丢掉内容，但保留边界标点
                    while rebuilt and rebuilt[-1] in ("，", ","):
                        rebuilt.pop()
                    if tail_punct:
                        rebuilt.append(tail_punct)
                continue
            rebuilt.append(piece)
        merged = "".join(rebuilt)
        if merged.strip():
            out_parts.append(merged)
        removed = True
    if not removed:
        return text
    out = "".join(out_parts)
    # 收尾：清掉空括号、重复标点、行首标点与多余空行
    out = re.sub(r"[（(]\s*[)）]", "", out)
    out = re.sub(r"([，。、；：,.;:!?！？])\1+", r"\1", out)
    out = re.sub(r"^[\s，。、；：,.;:!?！？]+", "", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()

SOURCE_URL_RE = re.compile(r"(?:https?://|www\.)[^\s，。！？；、）)\]】\"'<>]+", re.IGNORECASE)

SOURCE_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,80})\]\(\s*(?:https?://|www\.)[^)\s]+\s*\)")

SOURCE_LABEL_RE = re.compile(
    r"^\s*(?:[-*•·]\s*)?(?:来源|来源：|参考|参考资料|出处|资料来源|引用|信息来源|链接)"
    r"\s*[:：]?\s*\S*",
)

SOURCE_ASK_RE = re.compile(
    r"(来源|出处|链接|网址|哪看的|哪里看|哪找的|搜的什么|查的什么|原文|reference|source)",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# 引号规范化
#   中文引号 “” 只允许少量使用（默认整条最多留一对）。
#
#   做法：把成对的引号统一改写成中文引号“”，超出额度的只保留内容、删掉引号；
#   落单的引号（只有开没有闭）直接删掉。
#
#   刻意不动的：
#     - 《》 是书名号，不是引号；
#     - don't / it's / students' 里的撇号不是引号（keep_apostrophe 默认开）；
#     - 含  的整段（代码/JSON）整条跳过，避免把结构化文本改坏。
# ---------------------------------------------------------------------------
DEFAULT_QUOTE_STYLE_NOTE = (
    "说话别带引号，一个都别加。转述别人怎么说的，直接把话摆出来就行——"
    "他说他不去了，就这么写。想强调就换个说法，别拿引号框起来。"
)

# 成对引号的样式表：(开, 闭)。开闭相同的（半角 " 和 '）按"成对出现"处理。
_QUOTE_PAIR_STYLES: List[tuple] = [
    ("“", "”"),
    ("「", "」"),
    ("『", "』"),
    ("＂", "＂"),
    ('"', '"'),
    ("'", "'"),
]
# 落单时要删掉的引号字符（含全角 ＂＇ 与弯引号 ‘ ’）
_QUOTE_FORBIDDEN_MARKS = "".join(
    ["“", "”", "「", "」", "『", "』", "＂", "＇", '"', "'", "‘", "’"]
)
# 占位符：先把"要保留的中文引号对"和"撇号"换成占位符，最后再还原，
# 这样"删掉落单引号"那一步不会误伤它们，也能处理嵌套（外对内对重叠）。
_QUOTE_KEEP_OPEN = "\u0000QO\u0000"
_QUOTE_KEEP_CLOSE = "\u0000QC\u0000"
_APOS_MASK = {"'": "\u0000A1\u0000", "’": "\u0000A2\u0000"}


def normalize_quotes(
    text: str,
    allow_pairs: int = 0,
    keep_apostrophe: bool = True,
    skip_code: bool = True,
) -> str:
    """
    统一引号（纯函数，便于测试）：
      - 成对引号按出现顺序，前 allow_pairs（默认 0）对改写成中文引号“”，
        其余只留内容、删掉引号；空引号对直接删；
      - 落单的引号全删；
      - keep_apostrophe=True 时保留英文撇号（don't / it's / students'）；
      - skip_code=True 且文本含代码围栏（```）时整条原样返回。
    没命中时原样返回，绝不改动无引号的正文。
    """
    if not text:
        return text
    src = str(text)
    if skip_code and "```" in src:
        return text

    # 1) 撇号先保护起来：字母/数字两侧的 ' 或 ’ 不算引号
    masked = src
    if keep_apostrophe:
        masked = re.sub(
            r"(?<=[A-Za-z0-9])['’](?=[A-Za-z0-9])",
            lambda m: _APOS_MASK.get(m.group(0), m.group(0)),
            masked,
        )
        # 复数所有格：students' books（撇号在字母后、空格/标点前）
        masked = re.sub(
            r"(?<=[A-Za-z])['’](?=[\s,.;:!?、，。；：？！）)\]}])",
            lambda m: _APOS_MASK.get(m.group(0), m.group(0)),
            masked,
        )

    # 2) 找出所有成对引号（各样式分别匹配，再按位置合并、丢掉重叠的内层）
    spans: List[tuple] = []
    for open_ch, close_ch in _QUOTE_PAIR_STYLES:
        if open_ch == close_ch:
            pat = re.compile(
                re.escape(open_ch) + r"([^" + re.escape(open_ch) + r"\n]*)" + re.escape(close_ch)
            )
        else:
            pat = re.compile(
                re.escape(open_ch)
                + r"([^"
                + re.escape(open_ch)
                + re.escape(close_ch)
                + r"]*)"
                + re.escape(close_ch)
            )
        for m in pat.finditer(masked):
            spans.append((m.start(), m.end(), m.group(1)))

    chosen: List[tuple] = []
    last_end = -1
    # 起点相同取更长的那一对（外层优先），其余内层一律丢弃
    for s, e, inner in sorted(spans, key=lambda x: (x[0], -(x[1] - x[0]))):
        if s < last_end:
            continue
        chosen.append((s, e, inner))
        last_end = e

    # 3) 按额度重建：前 allow_pairs 对留成“”，其余只留内容
    out: List[str] = []
    pos = 0
    used = 0
    for s, e, inner in chosen:
        out.append(masked[pos:s])
        if not inner.strip():
            out.append(inner)          # 空引号对：内容本来就是空，等于全删
        elif used < max(0, int(allow_pairs)):
            out.append(_QUOTE_KEEP_OPEN + inner + _QUOTE_KEEP_CLOSE)
            used += 1
        else:
            out.append(inner)
        pos = e
    out.append(masked[pos:])
    result = "".join(out)

    # 4) 剩下的落单引号全删（此时保留的中文引号对是占位符，不会被误删）
    result = re.sub("[" + re.escape(_QUOTE_FORBIDDEN_MARKS) + "]", "", result)

    # 5) 还原占位符
    result = result.replace(_QUOTE_KEEP_OPEN, "“").replace(_QUOTE_KEEP_CLOSE, "”")
    for raw, mask in _APOS_MASK.items():
        result = result.replace(mask, raw)
    return result


def strip_sources(text: str) -> str:
    """
    去掉回答里的来源标注（纯函数，便于测试）：
    markdown 链接、裸 URL、行首「来源/参考/出处」标签行。
    括号里的 URL 会连括号一起删；删完清理多余空括号、悬挂标点与空行。
    没命中时原样返回，绝不改动正常正文。
    """
    if not text:
        return text
    out = str(text)
    changed = False

    # 1) markdown 链接：[标题](url) -> 标题（标题没意义时整块删）
    def _md(match: "re.Match[str]") -> str:
        nonlocal changed
        label = (match.group(1) or "").strip()
        changed = True
        # 标题看起来就是裸域名/URL -> 整块删；否则保留标题文字
        if not label or re.fullmatch(r"[\w.\-]+\.\w{2,}(/\S*)?", label):
            return ""
        return label

    out = SOURCE_MD_LINK_RE.sub(_md, out)

    # 2) 括号里只有 URL：(https://…) / （https://…） -> 连括号删
    paren = re.compile(
        r"[（(]\s*(?:https?://|www\.)[^\s)）]+\s*[)）]", re.IGNORECASE
    )
    if paren.search(out):
        out = paren.sub("", out)
        changed = True

    # 3) 行首的「来源：…」「参考：…」整行删掉
    lines = []
    for line in out.split("\n"):
        if SOURCE_LABEL_RE.match(line):
            changed = True
            continue
        lines.append(line)
    out = "\n".join(lines)

    # 4) 只删"作为引用存在"的裸 URL：独占一行、位于句尾、或跟在引用标签后面。
    #    **正文中间提到的网址保留**（例如「我给你看看 https://x.com 这个网站」
    #    —— 那是内容，不是参考文献）。
    tail_url = re.compile(
        r"[\s，,、]*" + SOURCE_URL_RE.pattern + r"\s*[。！？!?]?\s*$",
        re.IGNORECASE | re.MULTILINE,
    )
    if tail_url.search(out):
        out = tail_url.sub("", out)
        changed = True
    line_url = re.compile(r"^\s*" + SOURCE_URL_RE.pattern + r"\s*$", re.IGNORECASE)
    kept_lines = []
    for line in out.split("\n"):
        if line.strip() and line_url.match(line):
            changed = True
            continue
        kept_lines.append(line)
    out = "\n".join(kept_lines)
    out = re.sub(
        r"(来源|参考|参考资料|出处|资料来源|引用|信息来源)\s*[:：]?\s*$",
        "",
        out,
        flags=re.MULTILINE,
    )

    if not changed:
        return text

    # 收尾：清掉空括号、行尾悬挂标点与连接词、多余空格与空行
    out = re.sub(r"[（(]\s*[)）]", "", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"[，,、；;]\s*(?=[。！？!?\n]|$)", "", out)
    out = re.sub(r"(?:来源|参考|出处)\s*[:：]?\s*$", "", out, flags=re.MULTILINE)
    out = re.sub(r"[ \t]+$", "", out, flags=re.MULTILINE)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()

def strip_plugin_markers(text: str, max_len: int = 64) -> str:
    """
    清掉"插件标记残渣"（纯函数，便于测试）：
      - 整行只有标记（&&meme&& / &&meme:abc123&&）-> 整行删除；
      - 标记跟在正文后面（快出来 &&meme&&）-> 只删标记，正文保留；
      - 标记里的零宽字符一并处理（模型爱在 && 里插零宽空格）。

    兼容**单边单 &** 的写法（&confused&&）。
    标记就原样发到了群里。现在 1~2 个 & 都认；两侧加了边界断言，
    不会碰 A&B、R&D 这种正常文字。

    不会碰正文内容；清理后若整条变空，由上层用兜底文本处理。
    """
    if not text:
        return text
    try:
        limit = max(0, int(max_len))
    except (TypeError, ValueError):
        limit = 64
    pattern = re.compile(
        r"(?<![A-Za-z0-9_&])&{1,2}[\s\u200b-\u200f\u2060\ufeff]*"
        r"[A-Za-z0-9_:\-]{1," + str(limit) + r"}"
        r"[\s\u200b-\u200f\u2060\ufeff]*&{1,2}(?![A-Za-z0-9_&])"
    )
    out_lines: List[str] = []
    changed = False
    for line in str(text).split("\n"):
        raw_line = line.rstrip("\r")
        hits = pattern.findall(raw_line) if "&" in raw_line else []
        # 只认"括号里有字母/数字"的标记：&&meme&&、&&meme:id&&；
        # &&&、&&&& 这类空标记不算，避免误删正常文字
        if not any(re.search(r"[A-Za-z0-9]", str(hit)) for hit in hits):
            out_lines.append(raw_line)
            continue
        stripped = pattern.sub("", raw_line)
        # 去掉标记后只剩空白/标点：这行本来就是"标记行"，整行丢弃
        if not re.sub(r"[\s，。、；：,.;:!?！？·…\-—~～]", "", stripped):
            changed = True
            continue
        out_lines.append(stripped.strip())
        changed = True
    if not changed:
        return text
    return "\n".join(out_lines).strip("\n")

def _norm_qq(value: Any) -> str:
    """把任意形态的 QQ 号归一化为纯数字字符串。"""
    if value is None:
        return ""
    text = str(value).strip()
    if text.endswith(".0"):
        text = text[:-2]
    return text

def _uid_of(event: AstrMessageEvent) -> str:
    """
    提取消息发送者 id（QQ号），只使用官方可靠的来源：

      1. event.get_sender_id()                       —— AstrBot 官方接口
      2. event.message_obj.sender.user_id / dict 字段 —— 官方消息对象
      3. 无法确定时返回空字符串（**绝不**猜测）

    但群聊的 session_id 形如 "aiocqhttp:GroupMessage:<群号>"，尾部是**群号**，
    于是"发送者"被误判成群，导致管理员身份识别异常、回应对象错位。
    该兜底逻辑已删除。
    """
    # 1) 官方接口
    try:
        getter = getattr(event, "get_sender_id", None)
        if callable(getter):
            uid = getter()
            if uid not in (None, ""):
                return _norm_qq(uid)
    except Exception:
        pass

    # 2) 官方消息对象 sender
    try:
        sender = getattr(getattr(event, "message_obj", None), "sender", None)
        if sender is not None:
            if isinstance(sender, dict):
                for key in ("user_id", "qq", "userId", "uid"):
                    text = _norm_qq(sender.get(key, ""))
                    if text:
                        return text
            else:
                for attr in ("user_id", "qq", "userId", "uid"):
                    try:
                        text = _norm_qq(getattr(sender, attr, ""))
                        if text:
                            return text
                    except Exception:
                        continue
    except Exception:
        pass

    # 3) 明确的空值：宁可不判定，也不要用群号/会话号冒充发送者
    return ""

def _self_id_of(event: AstrMessageEvent) -> str:
    """提取机器人自身 id（官方接口优先）。"""
    try:
        getter = getattr(event, "get_self_id", None)
        if callable(getter):
            value = getter()
            if value not in (None, ""):
                return _norm_qq(value)
    except Exception:
        pass
    try:
        return _norm_qq(getattr(getattr(event, "message_obj", None), "self_id", ""))
    except Exception:
        return ""

def _group_id_of(event: AstrMessageEvent) -> str:
    """提取群号（私聊为空）——仅用于日志/区分场景，绝不作为发送者身份。"""
    try:
        getter = getattr(event, "get_group_id", None)
        if callable(getter):
            value = getter()
            if value not in (None, ""):
                return _norm_qq(value)
    except Exception:
        pass
    try:
        return _norm_qq(getattr(getattr(event, "message_obj", None), "group_id", ""))
    except Exception:
        return ""

DEFAULT_MEMBER_NICKNAME_MAX = 500        # 单个会话最多记多少个成员


class HumanReplyPlugin(Star):
    """拟人化发送 / 发送前处理（文风清理、分段、表情、延迟、补话、复读提醒）。"""

    # 本地"已发消息"日志上限（复读提醒用；撤回登记转发给 recall 插件）
    BOT_SENT_LOG_MAX = 200

    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.config = config

        # 语气判定运行时状态（LLM 模式用）
        self._tone_cache: Dict[str, str] = {}
        self._tone_tasks: Dict[str, "asyncio.Task"] = {}
        self._tone_guard: int = 0

        # 分段回复：后台补发任务
        self._segment_tasks: Set[asyncio.Task] = set()
        # 每会话一把锁：保证同一会话"先说的回复先发完"
        self._segment_locks: Dict[str, "asyncio.Lock"] = {}
        # 轮次闸门：新一轮的第一条要等上一轮的分段发完
        self._turn_seq: Dict[str, int] = {}
        self._turn_pending_segments: Dict[str, int] = {}
        self._new_turn_waiting: Set[str] = set()
        self._awaiting_first_send: Set[str] = set()

        # 本地已发消息日志（复读提醒用；撤回登记转发给 recall 插件）
        self._bot_sent_log: Dict[str, List[dict]] = {}

        # 拟人化节奏（读消息 / 想一想 / 打字）
        self._think_started: Dict[str, float] = {}
        self._think_done: Dict[str, float] = {}
        self._humanize_tasks: Set[asyncio.Task] = set()

        # 发言密度 / 阅读耗时
        self._bot_send_ts: Dict[str, List[float]] = {}
        self._last_user_ts: Dict[str, float] = {}
        # 本会话**上一轮**用户消息的时间（时间感知用），
        # 不能直接用 _last_user_ts —— 它在收消息时就刷新成本轮时间了
        self._prev_user_ts: Dict[str, float] = {}
        self._pending_user_msg: Dict[str, str] = {}

        # 表情去重
        self._recent_emoji: Dict[str, List[str]] = {}
        self._pending_standalone_emoji: Dict[str, List[str]] = {}

        # 本轮时长提示（长度分布）
        self._reply_length_hint: Dict[str, tuple] = {}
        # 本轮思考耗时
        self._turn_think_seconds: Dict[str, float] = {}
        # 自动补一句（follow-up）任务
        self._followup_tasks: Set[asyncio.Task] = set()
        self._followup_ts: Dict[str, List[float]] = {}

        global _ACTIVE_PLUGIN
        _ACTIVE_PLUGIN = self
        logger.info(f"[{PLUGIN_NAME}] 拟人化发送插件已加载。")

    # ---------------- 配置读取 ----------------
    def _conf(self, key: str, default: Any) -> Any:
        cfg = self.config
        if cfg is None:
            return default
        for getter in (lambda: cfg.get(key), lambda: cfg[key], lambda: getattr(cfg, key)):
            try:
                value = getter()
                if value is not None:
                    return value
            except Exception:  # noqa: BLE001
                continue
        return default

    # ---------------- 指令标记 ----------------
    def _is_cmd_marked(self, event: AstrMessageEvent) -> bool:
        try:
            getter = getattr(event, "get_extra", None)
            if callable(getter):
                return bool(getter(_CMD_MARKED_EXTRA_KEY, False))
        except Exception:  # noqa: BLE001
            pass
        return False

    # ---------------- 临时内容块（复读提醒等注入用） ----------------
    def _make_text_part(self, text: str):
        """构造注入用的内容块：优先用官方 TextPart，失败则退化为 dict。"""
        part = None
        try:
            from astrbot.core.agent.message import TextPart  # type: ignore

            part = TextPart(text=text)
        except Exception:  # noqa: BLE001
            part = {"type": "text", "text": text}
        if bool(self._conf("wake_context_mark_temp", True)):
            try:
                marker = getattr(part, "mark_as_temp", None)
                if callable(marker):
                    marked = marker()
                    if marked is not None:
                        part = marked
            except Exception:  # noqa: BLE001
                pass
        return part

    # ---------------- 跨插件适配：群聊上下文（chat_context） ----------------
    def _get_cc(self):
        """运行时获取群聊上下文插件实例。"""
        # 优先走 AstrBot 官方插件注册中心
        try:
            _getter = getattr(self.context, "get_registered_star", None)
            if callable(_getter):
                _md = _getter("astrbot_plugin_chat_context")
                if _md is not None:
                    _inst = getattr(_md, "star_cls", None)
                    if _inst is not None:
                        return _inst
        except Exception:  # noqa: BLE001
            pass
        try:
            from astrbot_plugin_chat_context.main import get_chat_context_plugin as _cc_hook  # type: ignore

            return _cc_hook()
        except Exception:  # noqa: BLE001
            return None

    def _cc_autoreply_conf(self, key: str):
        """自动回复相关配置：优先用 chat_context 的；缺失时给本地兜底默认值。"""
        cc = self._get_cc()
        if cc is not None:
            try:
                return cc._autoreply_conf(key)
            except Exception:  # noqa: BLE001
                pass
        local_defaults = {
            "autoreply_persona_prompt": DEFAULT_AUTOREPLY_PERSONA,
            "autoreply_llm_timeout_seconds": 8.0,
            "autoreply_provider_id": "",
        }
        return local_defaults.get(key, "")

    async def _cc_autoreply_llm(
        self,
        prompt: str,
        event: AstrMessageEvent,
        system_prompt: str = "",
    ) -> str:
        """自动回复/补话用的 LLM 调用：优先转发给 chat_context，缺失时本地兜底。"""
        cc = self._get_cc()
        if cc is not None:
            try:
                return await cc._autoreply_llm(prompt, event, system_prompt)
            except Exception:  # noqa: BLE001
                pass
        return await self._generic_llm(prompt, event, system_prompt)

    def _cc_clean_autoreply(self, text: str, umo: str = "") -> str:
        """自动回复输出清理：优先转发给 chat_context，缺失时用本地清理兜底。"""
        cc = self._get_cc()
        if cc is not None:
            try:
                return cc._clean_autoreply(text, umo)
            except Exception:  # noqa: BLE001
                pass
        return self._generic_clean_autoreply(text, umo)

    async def _generic_llm(
        self,
        prompt: str,
        event: AstrMessageEvent,
        system_prompt: str = "",
    ) -> str:
        """本地兜底的通用 LLM 调用（兼容新旧 AstrBot API）。"""
        umo = getattr(event, "unified_msg_origin", "") or ""
        if hasattr(self.context, "llm_generate"):
            provider_id = ""
            if hasattr(self.context, "get_current_chat_provider_id"):
                try:
                    provider_id = await self.context.get_current_chat_provider_id(umo=umo)
                except Exception:  # noqa: BLE001
                    provider_id = ""
            try:
                resp = await self.context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=prompt,
                    system_prompt=system_prompt or None,
                )
            except TypeError:
                merged = (
                    f"{system_prompt}\n\n{prompt}" if system_prompt else prompt
                )
                resp = await self.context.llm_generate(
                    chat_provider_id=provider_id, prompt=merged
                )
            return str(getattr(resp, "completion_text", "") or "")
        try:
            provider = self.context.get_using_provider()
        except Exception:  # noqa: BLE001
            provider = None
        if provider is None:
            return ""
        try:
            resp = await provider.text_chat(
                prompt=prompt, session_id=None, system_prompt=system_prompt or None
            )
        except TypeError:
            merged = f"{system_prompt}\n\n{prompt}" if system_prompt else prompt
            resp = await provider.text_chat(prompt=merged, session_id=None)
        return str(getattr(resp, "completion_text", "") or "")

    def _generic_clean_autoreply(self, text: str, umo: str = "") -> str:
        """本地兜底的自动回复输出清理（去引号、限长度、清心思考、删句末标点）。"""
        if not text:
            return ""
        out = str(text).strip()
        out = out.splitlines()[0].strip() if out.splitlines() else out
        for ch in ('"', "'", "「", "」", "“", "”", "：", ":"):
            out = out.strip(ch)
        out = out.strip()
        out = self._apply_length_cap(out, umo)
        if len(out) > 60:
            out = out[:60].rstrip()
        if bool(self._conf("strip_meta_leak_enabled", True)):
            out = strip_meta_leak(
                out,
                list(self._conf("meta_leak_keywords", []) or []) or None,
                int(self._conf("meta_leak_min_english_words", 3) or 3),
                bool(self._conf("meta_leak_only_if_cjk", True)),
            )
        if bool(self._conf("strip_internal_ids_enabled", True)):
            out = strip_internal_ids(out)
        return strip_end_punctuation(out)

    # ---------------- 跨插件适配：撤回（recall） ----------------
    def _get_recall(self):
        """运行时获取撤回插件实例。"""
        # 优先走 AstrBot 官方插件注册中心
        try:
            _getter = getattr(self.context, "get_registered_star", None)
            if callable(_getter):
                _md = _getter("astrbot_plugin_recall")
                if _md is not None:
                    _inst = getattr(_md, "star_cls", None)
                    if _inst is not None:
                        return _inst
        except Exception:  # noqa: BLE001
            pass
        try:
            from astrbot_plugin_recall.main import get_recall_plugin as _recall_hook  # type: ignore

            return _recall_hook()
        except Exception:  # noqa: BLE001
            return None

    def _track_sent_text(self, umo: str, text: str, to_recall: bool = False) -> None:
        """
        登记一条"刚发出去的文本"：
          - 本地保留一份（复读提醒用）；
          - to_recall=True 时转发给撤回插件，供之后反查 message_id 撤回。
        """
        if not umo or not str(text or "").strip():
            return
        bucket = self._bot_sent_log.setdefault(umo, [])
        bucket.append({"ts": time.time(), "text": str(text)[:200]})
        if len(bucket) > self.BOT_SENT_LOG_MAX:
            del bucket[: len(bucket) - self.BOT_SENT_LOG_MAX]
        if to_recall:
            recall = self._get_recall()
            if recall is not None:
                try:
                    recall._track_sent_text(umo, text)
                except Exception:  # noqa: BLE001
                    pass

    # ---------------- [引用N]：转发给 chat_context，缺失时至少摘掉标记 ----------------
    def _extract_quote_marker(
        self, text: str, umo: str, event: Optional[AstrMessageEvent] = None
    ) -> tuple:
        cc = self._get_cc()
        if cc is not None:
            try:
                return cc._extract_quote_marker(text, umo, event)
            except Exception:  # noqa: BLE001
                pass
        if not text:
            return text, ""
        m = REPLY_QUOTE_MARKER_RE.match(text)
        if not m:
            return text, ""
        return text[m.end():].lstrip(), ""

    # ---------------- 裸编号兜底：[9] / 【9】 / (9) ----------------
    def _extract_bare_index(
        self, text: str, umo: str, event: Optional[AstrMessageEvent] = None
    ) -> tuple:
        """
        回复开头的裸编号（模型把上下文里的 [9] 直接抄了回来）。

        规则：
          - 方括号类（[ ［ 【）无条件删：中文聊天没人用这种开头，删了不会误伤；
          - 圆括号类（( （）只在编号命中本轮映射时才删，避免吃掉正文里的“(1)”；
          - 编号命中映射、且目标不晚于当前消息时，转成真正的引用（返回引用 id）；
          - 拿不到映射就只删标记、不引用 —— 宁可漏引，绝不让编号外泄。
        """
        if not text:
            return text, ""
        m = BARE_INDEX_BRACKET_RE.match(text)
        is_paren = False
        if not m:
            m = BARE_INDEX_PAREN_RE.match(text)
            is_paren = True
        if not m:
            return text, ""

        idx_text = m.group(1)
        cleaned = text[m.end():].lstrip()
        msg_id = ""
        cc = self._get_cc()
        if cc is not None and idx_text.isdigit():
            try:
                id_map = cc._quote_id_map_for(event, umo) or {}
                msg_id = str(id_map.get(int(idx_text)) or "")
                if msg_id and not cc._quote_order_ok(event, umo, msg_id):
                    msg_id = ""
            except Exception:  # noqa: BLE001
                msg_id = ""
        if is_paren and not msg_id:
            # 圆括号 + 无可引用目标：可能只是正文（“(1)”之类），原样放过
            return text, ""
        logger.info(
            f"[{PLUGIN_NAME}] 回复开头的裸编号 [{idx_text}] 已处理："
            f"{'转成引用' if msg_id else '仅删除标记（无本轮有效映射）'}"
        )
        return cleaned, msg_id

    # ---------------- 会话状态裁剪 ----------------
    def _prune_human_state(self, max_sessions: int = MAX_TRACKED_SESSIONS) -> None:
        """限制按会话保存的运行时状态规模，避免长期运行内存无限增长。"""
        stores = (
            self._bot_send_ts,
            self._last_user_ts,
            self._prev_user_ts,
            self._recent_emoji,
            self._pending_standalone_emoji,
            self._reply_length_hint,
            self._turn_think_seconds,
            self._think_started,
            self._think_done,
            self._followup_ts,
            self._bot_sent_log,
        )
        for store in stores:
            try:
                overflow = len(store) - int(max_sessions)
                if overflow > 0:
                    for key in list(store.keys())[:overflow]:
                        store.pop(key, None)
            except Exception:  # noqa: BLE001
                continue

    # ---------------- 用户消息记账（阅读耗时 / 密度自限用） ----------------
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def _user_msg_listener(self, event: AstrMessageEvent):
        """
        记录最近一条"对方发来的消息"的时间与文本：
        - 拟人化"读消息"耗时据此估算；
        - 机器人自己的消息、指令消息不参与。
        """
        try:
            text = str(getattr(event, "message_str", "") or "").strip()
            if not text:
                return
            uid = _uid_of(event)
            if not uid:
                return
            self_id = _self_id_of(event)
            if self_id and uid == self_id:
                return
            if text.startswith("/") or self._is_cmd_marked(event):
                return
            umo = getattr(event, "unified_msg_origin", "") or ""
            if not umo:
                return
            now = time.time()
            prev = float(self._last_user_ts.get(umo, 0.0) or 0.0)
            # 只在"确实换了一轮"时才记上一轮时间。
            # 同一条消息可能触发多次事件（去抖/重放），间隔不足 1 秒的不算新的一轮，
            # 否则 _prev_user_ts 会被自己覆盖成"刚刚"，时间感知又变回失效。
            if prev and (now - prev) > 1.0:
                self._prev_user_ts[umo] = prev
            self._last_user_ts[umo] = now
            self._pending_user_msg[umo] = text
            if len(self._last_user_ts) > MAX_TRACKED_SESSIONS * 2:
                self._prune_human_state()
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 用户消息记账跳过：{exc}")

    def _humanize_conf(self, key: str):
        defaults = {
            "humanize_enabled": DEFAULT_HUMANIZE_ENABLED,
            "humanize_read_cps": DEFAULT_HUMANIZE_READ_CPS,
            "humanize_read_max_seconds": 6.0,
            "humanize_think_seconds": DEFAULT_HUMANIZE_THINK_SECONDS,
            "humanize_jitter_ratio": DEFAULT_HUMANIZE_JITTER_RATIO,
            "humanize_min_seconds": DEFAULT_HUMANIZE_MIN_SECONDS,
            "humanize_max_seconds": DEFAULT_HUMANIZE_MAX_SECONDS,
            "humanize_autoreply_max_seconds": DEFAULT_HUMANIZE_AUTOREPLY_MAX,
            "humanize_type_enabled": True,
            "humanize_only_direct": False,
            "humanize_time_awareness_enabled": DEFAULT_TIME_AWARENESS_ENABLED,
            "humanize_timezone_offset_hours": None,
            "humanize_quiet_windows": [],
            "humanize_quiet_probability_factor": 0.15,
            "humanize_quiet_slow_factor": 2.0,
            "humanize_member_memory_enabled": True,
            "humanize_member_nickname_max": DEFAULT_MEMBER_NICKNAME_MAX,
            "humanize_followup_enabled": True,
            "humanize_followup_probability": 0.18,
            "humanize_followup_delay_min": 1.2,
            "humanize_followup_delay_max": 3.5,
            "humanize_followup_pool": [
                "……算了，也不是什么大事",
                "嗯，我在呢",
                "刚那句是不是说重了，当我没说",
                "对了，你别熬夜啊",
                "我这边下雨了，你那边呢",
                "刚才想说什么来着……忘了",
                "你今天话好少",
                "……没什么，就是想叫你一声",
            ],
            "humanize_followup_max_per_hour": 3,
            "humanize_followup_llm": False,
            "humanize_followup_llm_prompt": (
                "你刚刚已经回过一句话了，现在想再补一句。\n"
                "我说的是：{reply}\n对方说的是：{message}\n"
                "请补一句很短的话（12 字以内）：可以是想起来要补充的、也可以是自己嘀咕一句。"
                "不要重复上一句、不要提问、不要总结，句尾不要加句号。\n你的补充："
            ),
            "humanize_density_window_seconds": DEFAULT_BOT_DENSITY_WINDOW_SECONDS,
            "humanize_density_max_per_window": DEFAULT_BOT_DENSITY_MAX_PER_WINDOW,
            "humanize_density_quiet_factor": DEFAULT_BOT_DENSITY_QUIET_FACTOR,
            "humanize_length_enabled": True,
            "humanize_length_apply_to_main": False,
            "humanize_length_max_chars": 120,
        }
        return self._conf(key, defaults[key])

    def _time_offset(self) -> Optional[float]:
        """时区偏移（小时）；未配置时返回 None（用运行环境本地时区）。"""
        raw = self._humanize_conf("humanize_timezone_offset_hours")
        if raw in (None, "", "none", "None"):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def _quiet_windows(self) -> List[tuple]:
        """作息/免打扰窗口（解析失败一律当作没有窗口，不影响功能）。"""
        raw = self._humanize_conf("humanize_quiet_windows")
        try:
            return parse_time_windows(raw)
        except Exception:  # noqa: BLE001
            return []

    def _in_quiet_hours(self, now: Optional[float] = None) -> bool:
        windows = self._quiet_windows()
        if not windows:
            return False
        return in_time_windows(now if now is not None else time.time(), windows, self._time_offset())

    def _time_note(self, umo: str, now: Optional[float] = None) -> str:
        """生成"现在几点 / 隔了多久"的一行说明；未开启时间感知时返回空。"""
        if not bool(self._humanize_conf("humanize_time_awareness_enabled")):
            return ""
        stamp = now if now is not None else time.time()
        # 用"上一轮"的时间。_last_user_ts 在收到消息时就刷新成本轮了，
        # 拿它算永远是"刚刚"，隔了几个小时的断层看不出来 —— 这是"点歌十小时后
        # 还在接点歌"的直接成因之一。
        last_ts = float(self._prev_user_ts.get(umo, 0.0) or 0.0)
        try:
            return build_time_note(
                stamp, last_ts, self._time_offset(),
                self._quiet_windows(), self._in_quiet_hours(stamp),
            )
        except Exception:  # noqa: BLE001
            return ""

    def _humanize_applies(self, event: Optional[AstrMessageEvent] = None) -> bool:
        """总开关 + 作用范围判断（指令消息不参与，避免管理指令被拖慢）。"""
        if not bool(self._humanize_conf("humanize_enabled")):
            return False
        if bool(self._humanize_conf("humanize_only_direct")) and event is not None:
            if _group_id_of(event):
                return False
        return True

    def _read_seconds_for(self, umo: str, text: str) -> float:
        """读对方消息要多久（有 pending 文本时优先用它）。"""
        source = self._pending_user_msg.get(umo) or text or ""
        return humanize_read_seconds(
            source,
            self._humanize_conf("humanize_read_cps"),
            self._humanize_conf("humanize_read_max_seconds"),
        )

    async def _begin_turn_delay(self, event: AstrMessageEvent, umo: str, text: str) -> float:
        """
        P1：在**调模型之前**先等"读消息 + 想一想"，这样回复不再是生成完就冒出来。
        返回本次实际等待的秒数（0 表示没等）。异常一律吞掉，绝不影响回复。
        """
        if not umo or not self._humanize_applies(event):
            return 0.0
        # 指令消息不参与拟人化延迟：管理指令要立刻执行，不能被"想一想"拖慢
        raw = str(getattr(event, "message_str", "") or "").strip()
        if raw.startswith("/"):
            return 0.0
        try:
            if self._is_cmd_marked(event):
                return 0.0
        except Exception:  # noqa: BLE001
            pass
        try:
            read_s = self._read_seconds_for(umo, text)
            think_s = humanize_think_seconds(
                text,
                self._humanize_conf("humanize_think_seconds"),
                self._humanize_conf("humanize_jitter_ratio"),
            )
            total = read_s + think_s
            if self._in_quiet_hours():
                try:
                    factor = max(1.0, float(self._humanize_conf("humanize_quiet_slow_factor")))
                except (TypeError, ValueError):
                    factor = 2.0
                total *= factor
            try:
                cap = float(self._humanize_conf("humanize_max_seconds"))
            except (TypeError, ValueError):
                cap = DEFAULT_HUMANIZE_MAX_SECONDS
            if cap > 0:
                total = min(total, cap)
            self._turn_think_seconds[umo] = max(0.0, total)
            self._think_started[umo] = time.time()
            if total > 0:
                await asyncio.sleep(total)
            return round(max(0.0, total), 3)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 拟人化等待跳过：{exc}")
            return 0.0

    def _mark_generation_done(self, umo: str) -> None:
        """记下"模型已经出结果"的时间，供发送前扣除已耗时。"""
        if umo:
            self._think_done[umo] = time.time()

    def _mark_autoreply_turn(self, event: Optional[AstrMessageEvent]) -> None:
        """标记"这一轮是自动接话发起的"，发送前据此选用不同的等待上限。"""
        if event is None:
            return
        try:
            setter = getattr(event, "set_extra", None)
            if callable(setter):
                setter(HUMANIZE_AUTOREPLY_EXTRA_KEY, True)
        except Exception:  # noqa: BLE001
            pass

    def _is_autoreply_turn(self, event: Optional[AstrMessageEvent]) -> bool:
        if event is None:
            return False
        try:
            getter = getattr(event, "get_extra", None)
            if callable(getter):
                return bool(getter(HUMANIZE_AUTOREPLY_EXTRA_KEY, False))
        except Exception:  # noqa: BLE001
            pass
        return False

    def _claim_turn_delay(self, event: Optional[AstrMessageEvent]) -> bool:
        """
        给事件打一个"本轮已经等过"的标记：
        返回 True 表示这次是第一次（调用方应该等），False 表示本轮已经等过了。
        agent 一轮里可能多次触发等待钩子，靠它保证只等一次。
        """
        if event is None:
            return False
        try:
            getter = getattr(event, "get_extra", None)
            setter = getattr(event, "set_extra", None)
            if callable(getter) and callable(setter):
                if getter(HUMANIZE_THINK_EXTRA_KEY, False):
                    return False
                setter(HUMANIZE_THINK_EXTRA_KEY, True)
                return True
        except Exception:  # noqa: BLE001
            return True
        # 事件不支持 extra（极老版本）：退化为每次都等（等待本身仍有上限）
        return True

    def _elapsed_since_generation(self, umo: str) -> float:
        """从"模型出结果"到现在的秒数；没有记录时返回 0（宁可不少扣）。"""
        done = float(self._think_done.get(umo, 0.0) or 0.0)
        if not done:
            return 0.0
        return max(0.0, time.time() - done)

    def _deliver_delay_for(
        self, umo: str, final_text: str, is_autoreply: bool = False
    ) -> float:
        """
        发送前还要等多久：目标(思考+打字) - 生成已经花掉的时间。
        humanize_type_enabled=False 时只保留思考部分（不模拟打字）。

        is_autoreply=True 时用 humanize_autoreply_max_seconds 作为上限
        （主动接话比被叫时更"可等可不发"，所以上限单独配置）。
        """
        if not umo or not bool(self._humanize_conf("humanize_enabled")):
            return 0.0
        think = float(self._turn_think_seconds.get(umo, 0.0) or 0.0)
        typing = 0.0
        if bool(self._humanize_conf("humanize_type_enabled")):
            typing = self.typing_delay_for(final_text)
        try:
            cap = float(
                self._humanize_conf(
                    "humanize_autoreply_max_seconds" if is_autoreply
                    else "humanize_max_seconds"
                )
            )
        except (TypeError, ValueError):
            cap = DEFAULT_HUMANIZE_MAX_SECONDS
        return humanize_deliver_delay(
            self._elapsed_since_generation(umo),
            think,
            typing,
            self._humanize_conf("humanize_min_seconds"),
            cap,
            None,
            self._humanize_conf("humanize_jitter_ratio"),
        )

    def _note_bot_sent(self, umo: str) -> None:
        """记一条"机器人自己发出去了"（用于发言密度自限）。"""
        if not umo:
            return
        stamps = self._bot_send_ts.setdefault(umo, [])
        now = time.time()
        stamps.append(now)
        # 只留最近 10 分钟，避免无限增长
        self._bot_send_ts[umo] = [t for t in stamps if now - t <= 600.0]

    def _bot_talking_too_much(self, umo: str) -> bool:
        return bot_is_over_talking(
            self._bot_send_ts.get(umo) or [],
            time.time(),
            self._humanize_conf("humanize_density_window_seconds"),
            self._humanize_conf("humanize_density_max_per_window"),
        )

    def _density_factor(self, umo: str) -> float:
        """自己说得太多时给主动接话降权（1.0 = 不降）。"""
        if not self._bot_talking_too_much(umo):
            return 1.0
        try:
            return max(0.0, float(self._humanize_conf("humanize_density_quiet_factor")))
        except (TypeError, ValueError):
            return DEFAULT_BOT_DENSITY_QUIET_FACTOR

    def _pick_length_hint(self, umo: str) -> tuple:
        """本轮回复长度档（每轮抽一次，同一轮内保持一致）。"""
        cached = self._reply_length_hint.get(umo)
        if cached:
            return cached
        if not bool(self._humanize_conf("humanize_length_enabled")):
            picked = ("normal", 0, "")
        else:
            picked = pick_reply_length()
        if umo:
            self._reply_length_hint[umo] = picked
        return picked

    def _length_hint_text(self, umo: str) -> str:
        """把长度档转成一句给模型的提示（空表示不注入）。"""
        _name, limit, hint = self._pick_length_hint(umo)
        if not hint:
            return ""
        try:
            hard_cap = int(self._humanize_conf("humanize_length_max_chars"))
        except (TypeError, ValueError):
            hard_cap = 120
        if hard_cap > 0:
            return f"{hint}（无论如何不要超过 {hard_cap} 字）"
        return hint

    def _apply_length_cap(self, text: str, umo: str) -> str:
        """按本轮长度档做一次温和截断（只在明确超限时生效）。"""
        if not text or not umo:
            return text
        _name, limit, _hint = self._pick_length_hint(umo)
        if not limit or limit <= 0:
            return text
        # 给模型留出余量：上限的 2 倍之外才截断，避免把正常的句子砍断
        cap = max(limit * 2, int(limit) + 20)
        if len(text) <= cap:
            return text
        return text[:cap].rstrip()

    def _followup_conf(self, key: str):
        return self._humanize_conf(key)

    def _schedule_followup(self, event: AstrMessageEvent, umo: str, reply: str, user_text: str) -> None:
        """
        P7：回完之后隔一两秒再补一句短的（真人常有）。
        受概率、每小时上限与发言密度约束；任何异常都只是"不补"，不影响主回复。
        """
        if not umo or not reply:
            return
        if not bool(self._followup_conf("humanize_followup_enabled")):
            return
        if not umo:
            return
        # 说明：这里不依赖"拟人化总开关"——补话有自己的开关与概率，
        # 用户可能只想让自动接话偶尔补一句，而并不想引入整体延迟。
        if self._in_quiet_hours():
            return
        if self._bot_talking_too_much(umo):
            return
        try:
            probability = float(self._followup_conf("humanize_followup_probability"))
        except (TypeError, ValueError):
            probability = 0.18
        probability = min(max(probability, 0.0), 1.0)
        if probability <= 0 or random.random() >= probability:
            return
        try:
            limit = int(self._followup_conf("humanize_followup_max_per_hour"))
        except (TypeError, ValueError):
            limit = 3
        now = time.time()
        if limit > 0:
            stamps = [t for t in self._followup_ts.get(umo, []) if now - t < 3600]
            self._followup_ts[umo] = stamps
            if len(stamps) >= limit:
                return
        try:
            low = max(0.0, float(self._followup_conf("humanize_followup_delay_min")))
            high = max(low, float(self._followup_conf("humanize_followup_delay_max")))
        except (TypeError, ValueError):
            low, high = 1.2, 3.5
        try:
            task = asyncio.create_task(
                self._followup_worker(event, umo, reply, user_text, random.uniform(low, high))
            )
        except RuntimeError as exc:  # 没有运行中的事件循环
            logger.debug(f"[{PLUGIN_NAME}] 无法创建补话任务：{exc}")
            return
        self._followup_ts.setdefault(umo, []).append(now)
        self._followup_tasks.add(task)
        task.add_done_callback(lambda t: self._followup_tasks.discard(t))

    async def _followup_worker(
        self, event: AstrMessageEvent, umo: str, reply: str, user_text: str, delay: float
    ) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            text = ""
            if bool(self._followup_conf("humanize_followup_llm")):
                try:
                    template = str(self._followup_conf("humanize_followup_llm_prompt") or "")
                    prompt = (
                        template.replace("{reply}", str(reply)[:200])
                        .replace("{message}", str(user_text)[:200])
                    )
                    persona = str(
                        self._cc_autoreply_conf("autoreply_persona_prompt")
                        or DEFAULT_AUTOREPLY_PERSONA
                    )
                    timeout = min(8.0, float(self._cc_autoreply_conf("autoreply_llm_timeout_seconds") or 8.0))
                    raw = await asyncio.wait_for(
                        self._cc_autoreply_llm(prompt, event, persona), timeout=max(2.0, timeout)
                    )
                    text = self._cc_clean_autoreply(raw, umo)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"[{PLUGIN_NAME}] 补话生成失败，改用文案池：{exc}")
                    text = ""
            if not text:
                pool = [str(x) for x in (self._followup_conf("humanize_followup_pool") or []) if str(x)]
                if not pool:
                    return
                text = random.choice(pool)
            if not text or text.strip() == str(reply).strip():
                return
            # 补话也要过一遍"发送前处理"（删标点/表情），保持一致口吻
            styled = self._style_send_text(text)
            face_parts: list = []
            final_text = await self._append_emoji(face_parts, text, styled or text, umo)
            await self._send_extra_segment(umo, final_text, face_parts)
            # 补话也可能顺带决定"单独发个表情"
            standalone = list(self._pending_standalone_emoji.pop(umo, []) or [])
            if standalone:
                await self._send_standalone_emoji(umo, standalone)
            self._note_bot_sent(umo)
            logger.info(f"[{PLUGIN_NAME}] 已自动补一句：{final_text}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 补话发送失败：{exc}")

    def _repeat_conf(self, key: str):
        defaults = {
            "repeat_guard_enabled": True,     # 减少"同一套说法反复用"
            "repeat_recent_max": REPEAT_RECENT_MAX,
            "repeat_min_exact": REPEAT_MIN_EXACT,
        }
        try:
            return self._conf(key, defaults[key])
        except KeyError:
            rollback = self._conf(key, False)
            if key == "repeat_guard_enabled":
                return True
            if key == "repeat_recent_max":
                return REPEAT_RECENT_MAX
            if key == "repeat_min_exact":
                return REPEAT_MIN_EXACT
            return rollback

    async def _repetition_note(self, event: AstrMessageEvent) -> str:
        """
        复读提示：把"它刚反复用过的说法"列给模型，让它这次换个说法。

        角色设定里并没有这些词 —— 是模型沿着**自己上一轮的话**继续复读。
        和「这个也不是我」「我这边只有一块屏幕」同一个机制：
        它自己的回复就在上下文里，于是被当成"我的说话风格"。
        """
        if not bool(self._repeat_conf("repeat_guard_enabled")):
            return ""
        umo = getattr(event, "unified_msg_origin", "") or ""
        if not umo:
            return ""
        try:
            recent_max = int(self._repeat_conf("repeat_recent_max"))
        except (TypeError, ValueError):
            recent_max = REPEAT_RECENT_MAX
        recent_max = max(4, min(40, recent_max))
        try:
            min_exact = int(self._repeat_conf("repeat_min_exact"))
        except (TypeError, ValueError):
            min_exact = REPEAT_MIN_EXACT
        messages = [
            str(rec.get("text") or "")
            for rec in self._bot_sent_log.get(umo, [])[-recent_max:]
            if str(rec.get("text") or "").strip()
        ]
        if len(messages) < 3:
            return ""
        repeated = find_repetitions(messages, min_exact=max(2, min_exact))
        if not repeated.get("exact") and not repeated.get("opening"):
            return ""
        logger.info(
            f"[{PLUGIN_NAME}] 复读提醒已注入（整句 {len(repeated.get('exact') or [])} 个 /"
            f" 话头 {len(repeated.get('opening') or [])} 个）"
        )
        return build_repetition_note(repeated)

    # ---------------- 出站重复硬拦截（从原插件完整迁移） ----------------
    def _is_repeat_of_recent_reply(
        self, event: AstrMessageEvent, umo: str, text: str
    ) -> bool:
        """
        这条回复是不是和最近（默认 3 分钟内）已经发出去的某句**完全同句**。

        只比"骨架"（汉字/字母/数字），所以标点、表情的差异不影响；
        短句（默认 < 8 字）不判——「嗯」「好」「哈哈」重复是正常说话；
        用户明确说"再说一遍"时也不判（那是人家要的）。
        """
        try:
            if not umo or not text:
                return False
            enabled = self._conf("outbound_dup_guard_enabled", True)
            if isinstance(enabled, str):
                enabled = enabled.strip().lower() not in ("0", "false", "no", "off", "")
            if not enabled:
                return False
            ask = str(getattr(event, "message_str", "") or "")
            if ask and REPEAT_ASK_RE.search(ask):
                return False                      # 用户要求重复，放行
            try:
                window = float(
                    self._conf("outbound_dup_guard_seconds", DEFAULT_OUTBOUND_DUP_SECONDS)
                )
            except (TypeError, ValueError):
                window = DEFAULT_OUTBOUND_DUP_SECONDS
            window = max(5.0, window)
            try:
                min_chars = int(
                    self._conf(
                        "outbound_dup_guard_min_chars", DEFAULT_OUTBOUND_DUP_MIN_CHARS
                    )
                )
            except (TypeError, ValueError):
                min_chars = DEFAULT_OUTBOUND_DUP_MIN_CHARS
            min_chars = max(2, min(50, min_chars))
            key = dup_key(text)
            if len(key) < min_chars:
                return False
            now = time.time()
            for rec in reversed(self._bot_sent_log.get(umo, []) or []):
                try:
                    ts = float(rec.get("ts") or 0.0)
                    other = dup_key(str(rec.get("text") or ""))
                except Exception:  # noqa: BLE001
                    continue
                if ts and now - ts > window:
                    break
                if other and other == key:
                    return True
            return False
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 出站重复判断跳过：{exc}")
            return False

    def _normalize_quotes_conf(self, text: str) -> str:
        """
        按配置做引号规范化。

        放在发送前统一处理，而不是靠角色设定约束：模型会模仿自己历史里的写法，
        历史里全是「」，光靠提示词压不住；这里是最后一道硬闸。
        """
        try:
            if not bool(self._conf("quote_cleanup_enabled", True)):
                return text
            raw_allow = self._conf("quote_cleanup_allow_pairs", 0)
            try:
                allow = int(raw_allow)
            except (TypeError, ValueError):
                allow = 0
            return normalize_quotes(
                text,
                allow_pairs=max(0, allow),
                keep_apostrophe=bool(self._conf("quote_cleanup_keep_apostrophe", True)),
                skip_code=bool(self._conf("quote_cleanup_skip_code", True)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 引号规范化跳过：{exc}")
            return text

    def _quote_style_note(self) -> str:
        """给模型的一句"别用引号"的软约束（发送前那道硬闸兜底）。"""
        try:
            if not bool(self._conf("quote_style_note_enabled", True)):
                return ""
            text = self._conf("quote_style_note_text", DEFAULT_QUOTE_STYLE_NOTE)
            return str(text or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _style_send_text(self, text: str) -> str:
        """
        按配置对即将发送的文本做文风处理：
          - strip_end_punctuation_chars（默认 。；）里的标点被删除；
          - strip_end_keep_chars（默认 ？ + 换行）里的标点**保留**，用来保住
            问句语气与"模型自己分的行"。

        换行处理：不拆分时如果只是把换行替换成逗号，模型特意换行
        表达的分条节奏就被抹平了（而且一旦配置把换行移出保留集合，
        分段也会跟着失效）。所以这里在"不拆分"时改为**按行各自处理再拼回**，
        换行本身始终留着。拆分路径不受影响（_build_segments 已按换行切过）。

        引号：出口统一走一次 normalize_quotes。
        分段是按 。！？ 切的，可能正好切在一对引号中间（他说“今天很累 +
        ”我先睡了），这里逐段再规范一次，落单的引号会被删掉，不会出现半截引号。
        """
        if not text:
            return text
        if not self._conf("strip_end_punctuation_enabled", True):
            return self._normalize_quotes_conf(str(text))
        chars = str(self._conf("strip_end_punctuation_chars", DEFAULT_STRIP_END_CHARS))
        keep_chars = str(self._conf("strip_end_keep_chars", DEFAULT_KEEP_END_CHARS))
        joiner = str(self._conf("strip_end_clause_joiner", DEFAULT_CLAUSE_JOINER) or "，")
        if re.search(r"[\r\n]", str(text)):
            parts = re.split(r"(\r\n|\r|\n)", str(text))
            out: List[str] = []
            for piece in parts:
                if piece in ("\r\n", "\r", "\n"):
                    out.append(piece)          # 换行原样保留
                elif piece:
                    out.append(strip_end_punctuation(piece, chars, keep_chars, joiner))
            styled = "".join(out)
        else:
            styled = strip_end_punctuation(text, chars, keep_chars, joiner)
        return self._normalize_quotes_conf(styled)

    def _record_tool_sent_text(self, event: Optional[AstrMessageEvent], text: str) -> None:
        """
        记下"这句话已经由 send_message_to_user 直接发出去了"。

        存在**事件自己身上**（event extra），不是按会话存：
          - 同一轮里工具调用与最终回复用的是同一个 event 对象，够用；
          - 天然按轮失效，不会出现"上一轮工具发过、下一轮用户让它复述却被拦掉"。
        官方 v4.x 会留 _send_message_to_user_current_session_plain_texts，
        旧版本没有；这里兜底记一份，去重不依赖 AstrBot 版本。只做内存记账。
        """
        try:
            key = dup_key(text)
            if event is None or not key:
                return
            keys = event.get_extra(TOOL_SENT_EXTRA_KEY, [])
            if not isinstance(keys, list):
                keys = []
            keys = [str(k) for k in keys if str(k or "")]
            if key not in keys:
                keys.append(key)
            event.set_extra(TOOL_SENT_EXTRA_KEY, keys[-TOOL_SENT_MAX_KEYS:])
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 记工具代发内容跳过：{exc}")

    def _tool_sent_keys(self, event: Optional[AstrMessageEvent]) -> List[str]:
        """
        收集"本轮工具已经直接发出去的文字"（统一成 dup_key 骨架），来源两份：
          1) AstrBot 官方 event extra（send_message_to_user 发到当前会话时写入）；
          2) 插件自己在 on_llm_tool_respond 里记的（旧版没有 1 时兜底）。
        两处都拿不到就返回空 —— 此时去重不生效，行为与旧版完全一致。
        """
        keys: List[str] = []
        if event is None:
            return keys
        for extra_key in (OFFICIAL_TOOL_SENT_EXTRA_KEY, TOOL_SENT_EXTRA_KEY):
            try:
                raw = event.get_extra(extra_key, [])
            except Exception:  # noqa: BLE001
                raw = []
            if not isinstance(raw, list):
                continue
            for item in raw:
                key = dup_key(str(item or ""))
                if key and key not in keys:
                    keys.append(key)
        return keys

    def _dedupe_tool_sent_text(
        self, event: Optional[AstrMessageEvent], text: str
    ) -> str:
        """
        防止"工具刚发过、模型又说一遍"（必须在分段之前调用）。

        返回值：
          - ""      : 整条都是工具已发的重复内容 —— 不要再发；
          - 剩余正文 : 只重复了前半截 —— 把新内容发出去；
          - 原文本   : 没重复 —— 照常走后面的处理。

        判定用"骨架"（只比汉字/字母/数字），所以删标点、补表情都不影响；
        阈值见 TOOL_DUP_MIN_OVERLAP_CHARS（太短的句子不做部分重复判断）。
        """
        try:
            if not text:
                return text
            # 配置可能以字符串形式传进来（"false"/"0"），bool("false") 会读成真值
            enabled = self._conf("tool_dup_guard_enabled", True)
            if isinstance(enabled, str):
                enabled = enabled.strip().lower() not in ("0", "false", "no", "off", "")
            if not enabled:
                return text
            key = dup_key(text)
            if not key:
                return text
            for sent in self._tool_sent_keys(event):
                if key == sent:
                    logger.info(
                        f"[{PLUGIN_NAME}] 最终回复与 send_message_to_user 已发内容相同，"
                        f"已拦下（避免重复发送）：{text[:16]}"
                    )
                    return ""
                if len(sent) >= TOOL_DUP_MIN_OVERLAP_CHARS and key.startswith(sent):
                    rest = strip_dup_prefix(text, sent)
                    if dup_key(rest):
                        logger.info(
                            f"[{PLUGIN_NAME}] 最终回复重复了工具已发的前半截，"
                            f"只发新增部分：{rest[:16]}"
                        )
                        return rest
                    logger.info(
                        f"[{PLUGIN_NAME}] 最终回复只是工具已发内容的重复，"
                        f"已拦下：{text[:16]}"
                    )
                    return ""
                if len(key) >= TOOL_DUP_MIN_OVERLAP_CHARS and key in sent:
                    logger.info(
                        f"[{PLUGIN_NAME}] 最终回复是工具已发内容的片段，"
                        f"已拦下：{text[:16]}"
                    )
                    return ""
                if (
                    len(sent) >= TOOL_DUP_MIN_OVERLAP_CHARS
                    and sent in key
                    and len(key) - len(sent) <= TOOL_DUP_MIN_OVERLAP_CHARS
                ):
                    logger.info(
                        f"[{PLUGIN_NAME}] 最终回复几乎整段重复了工具已发内容，"
                        f"已拦下：{text[:16]}"
                    )
                    return ""
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 工具代发去重跳过：{exc}")
        return text

    def _emoji_conf(self, key: str):
        defaults = {
            "emoji_enabled": True,
            "emoji_probability": DEFAULT_EMOJI_PROBABILITY,
            "emoji_max_per_message": DEFAULT_EMOJI_MAX_PER_MESSAGE,
            "emoji_mode": "unicode",
            "emoji_map_json": "",
            "emoji_qqface_map_json": "",
            "emoji_skip_serious": True,
            "emoji_tone_mode": DEFAULT_EMOJI_TONE_MODE,
            "emoji_tone_provider_id": "",
            "emoji_tone_timeout_seconds": DEFAULT_EMOJI_TONE_TIMEOUT,
            # P5：降频 / 位置变化 / 不重样
            "emoji_probability_short": None,      # 短句概率；None = 与 emoji_probability 相同（旧行为）
            "emoji_short_chars": 6,               # 多短算"短句"
            "emoji_standalone_probability": 0.0,  # 表情单独成条的概率（默认关：不改变现有观感）
            "emoji_standalone_max_chars": 14,     # 正文多长以内才允许表情单独成条
            "emoji_recent_memory": 8,             # 记住最近几个用过的表情，避免重复
        }
        return self._conf(key, defaults[key])

    async def _tone_llm(self, text: str, umo: str = "") -> str:
        """
        调用 LLM 判定语气，返回标签；任何异常/超时/非法输出返回空字符串
        （由调用方回退到关键词判定）。
        """
        prompt = TONE_LLM_PROMPT.replace("{text}", text[:300])
        try:
            self._tone_guard += 1
            # + 推荐方式
            if hasattr(self.context, "llm_generate"):
                provider_id = str(self._emoji_conf("emoji_tone_provider_id") or "").strip()
                if not provider_id and hasattr(self.context, "get_current_chat_provider_id"):
                    try:
                        provider_id = await self.context.get_current_chat_provider_id(umo=umo)
                    except Exception:  # noqa: BLE001
                        provider_id = ""
                resp = await self.context.llm_generate(
                    chat_provider_id=provider_id, prompt=prompt
                )
                raw = getattr(resp, "completion_text", "") or ""
            else:
                # 兼容旧版本
                provider = self.context.get_using_provider()
                if provider is None:
                    return ""
                resp = await provider.text_chat(prompt=prompt, session_id=None)
                raw = getattr(resp, "completion_text", "") or ""
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] LLM 语气判定失败，回退关键词：{exc}")
            return ""
        finally:
            self._tone_guard = max(0, self._tone_guard - 1)

        # 从返回文本中提取第一个合法标签
        import re as _re

        for token in _re.findall(r"[a-zA-Z_]+", str(raw).lower()):
            if token in ALLOWED_TONES:
                return token
        return ""

    def _tone_task(self, text: str, umo: str) -> "asyncio.Task":
        """获取（或创建）某个文本的语气判定任务，避免同一文本重复请求。"""
        task = self._tone_tasks.get(text)
        if task is None or task.done():
            task = asyncio.create_task(self._tone_llm(text, umo))
            self._tone_tasks[text] = task
            # 任务完成后清理，防止字典无限增长
            task.add_done_callback(lambda _t, key=text: self._tone_tasks.pop(key, None))
        return task

    def _cache_tone(self, text: str, tone: str) -> None:
        self._tone_cache[text] = tone
        if len(self._tone_cache) > 256:  # 简单上限，超出丢弃最早的一批
            for key in list(self._tone_cache.keys())[:64]:
                self._tone_cache.pop(key, None)

    async def _resolve_tone(self, text: str, umo: str = "") -> str:
        """
        解析语气：
          - emoji_tone_mode=keyword：直接用关键词启发式；
          - emoji_tone_mode=llm    ：优先取缓存/进行中的 LLM 判定结果，
            超过 emoji_tone_timeout_seconds 或失败则回退关键词。
        """
        if not text:
            return "deadpan"
        mode = str(self._emoji_conf("emoji_tone_mode") or DEFAULT_EMOJI_TONE_MODE).lower()
        if mode != "llm":
            return detect_tone(text)
        cached = self._tone_cache.get(text)
        if cached:
            return cached
        try:
            timeout = float(self._emoji_conf("emoji_tone_timeout_seconds"))
        except (TypeError, ValueError):
            timeout = DEFAULT_EMOJI_TONE_TIMEOUT
        timeout = max(0.2, min(30.0, timeout))
        try:
            tone = await asyncio.wait_for(self._tone_task(text, umo), timeout=timeout)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            tone = ""
        if tone in ALLOWED_TONES:
            self._cache_tone(text, tone)
            return tone
        fallback = detect_tone(text)
        self._cache_tone(text, fallback)
        return fallback

    def _prewarm_tone(self, text: str, umo: str = "") -> None:
        """
        异步预判：在 LLM 回复刚生成、还未发送时就把语气判定任务挂到后台，
        这样真正发送前（on_decorating_result）大概率已经算好，不额外增加延迟。
        """
        if not self._emoji_conf("emoji_enabled"):
            return
        mode = str(self._emoji_conf("emoji_tone_mode") or DEFAULT_EMOJI_TONE_MODE).lower()
        if mode != "llm" or not text:
            return
        if "```" in text or text in self._tone_cache:
            return
        try:
            self._tone_task(text, umo)
        except Exception:  # noqa: BLE001
            pass

    def _segment_conf(self, key: str):
        defaults = {
            "segment_reply_enabled": True,
            "segment_split_chars": DEFAULT_SEGMENT_SPLIT_CHARS,
            "segment_split_newline": True,
            "segment_min_chars": 0,
            "segment_max_chars": DEFAULT_SEGMENT_MAX_CHARS,
            "segment_max_parts": DEFAULT_SEGMENT_MAX_PARTS,
            "segment_interval_seconds": DEFAULT_SEGMENT_INTERVAL,
            "segment_interval_jitter_seconds": DEFAULT_SEGMENT_INTERVAL_JITTER,
            "segment_interval_mode": "chars",   # chars=按字数模拟打字 / random=旧的随机间隔
            # P3：分段节奏拟人化（仅在 chars 模式下生效）
            "segment_burst_enabled": True,       # 短段连发（手快时连着敲两条的感觉）
            "segment_burst_probability": 0.35,   # 命中连发的概率
            "segment_burst_gap_seconds": 0.35,   # 连发时两条之间的间隔
            "segment_burst_max_chars": 12,       # 多短才算"可以连着发"
            "segment_pause_probability": 0.18,   # 段间偶尔"停一下再打字"
            "segment_pause_seconds": 2.5,        # 那次停顿的基准秒数
            # 模型常把回复用逗号连写成一句（角色设定禁止句号），
            # 于是分段永远只出 1 条 —— 这里补一层保守的逗号切分
            "segment_split_commas": True,        # 总开关
            "segment_comma_min_chars": 24,       # 整串超过多少字就认为"是一长串连写"
            "segment_comma_max_clause_chars": 12,  # 或：所有小句都 ≤ 这个长度（短句堆叠）
            "segment_comma_min_clauses": 3,      # 至少这么多小句才考虑按逗号切（保正常单句）
            "segment_reaction_first": True,      # 把"那挺好"这类反应式短句提到最前（真人先给反应再说具体）
            "segment_continuation_min_chars": 10,  # 短于这个字数的"半句话"粘回上一条（不单独成条、不用换行）
            "segment_multiline_hint": True,      # 提示模型"想分几条发就换行写"
            # 补发前先等首段真的发出去（否则首段还在"打字"、补发先到 → 反序）
            "segment_wait_first_sent": True,
            # 等首段的超时秒数；0 = 自动（humanize 上限 + 3s 余量）
            "segment_wait_first_timeout": 0,
        }
        # 注意：不认识的新键要回退到默认 False，而不是抛 KeyError ——
        # 早期实现直接 defaults[key]，一旦某个键没登记就会抛异常，
        try:
            default = defaults[key]
        except KeyError:
            logger.debug(f"[{PLUGIN_NAME}] 未登记的分段配置项 {key!r}，按 False 处理")
            return self._conf(key, False)
        return self._conf(key, default)

    def _build_segments(self, text: str) -> List[str]:
        """
        根据配置把回复切成多段。返回 [] 表示不拆分（走原来的整条发送逻辑）。

        注：模型把"回答"写在细节后面（语序问题）**不在这里修** —— 纯看分段文本
        那种情况由角色设定要求模型"第一句就是回答"来保证。
        """
        if not text or not self._segment_conf("segment_reply_enabled"):
            return []
        try:
            min_chars = int(self._segment_conf("segment_min_chars"))
        except (TypeError, ValueError):
            min_chars = 0
        if min_chars > 0 and len(text.strip()) < min_chars:
            return []
        try:
            max_chars = int(self._segment_conf("segment_max_chars"))
        except (TypeError, ValueError):
            max_chars = DEFAULT_SEGMENT_MAX_CHARS
        try:
            max_parts = int(self._segment_conf("segment_max_parts"))
        except (TypeError, ValueError):
            max_parts = DEFAULT_SEGMENT_MAX_PARTS
        segments = split_message_segments(
            text,
            split_chars=str(self._segment_conf("segment_split_chars") or DEFAULT_SEGMENT_SPLIT_CHARS),
            max_chars=max_chars,
            max_parts=max_parts,
            split_newline=bool(self._segment_conf("segment_split_newline")),
            keep_chars=str(self._conf("strip_end_keep_chars", DEFAULT_KEEP_END_CHARS)),
            split_commas=bool(self._segment_conf("segment_split_commas")),
            comma_min_chars=int(self._segment_conf("segment_comma_min_chars") or 0),
            comma_max_clause_chars=int(
                self._segment_conf("segment_comma_max_clause_chars") or 0
            ),
            comma_min_clauses=int(self._segment_conf("segment_comma_min_clauses") or 0),
            reaction_first=bool(self._segment_conf("segment_reaction_first")),
            continuation_min_chars=int(
                self._segment_conf("segment_continuation_min_chars") or 0
            ),
        )
        return segments

    def _typing_conf(self, key: str):
        defaults = {
            "typing_chars_per_second": DEFAULT_TYPING_CHARS_PER_SECOND,
            "typing_base_seconds": DEFAULT_TYPING_BASE_SECONDS,
            "typing_jitter_ratio": DEFAULT_TYPING_JITTER_RATIO,
            "typing_min_seconds": DEFAULT_TYPING_MIN_SECONDS,
            "typing_max_seconds": DEFAULT_TYPING_MAX_SECONDS,
            "typing_apply_to_first_message": False,
        }
        return self._conf(key, defaults[key])

    def typing_delay_for(self, text: str) -> float:
        """按最终文本的字数估算打字耗时（秒）。"""
        return typing_interval_seconds(
            text,
            self._typing_conf("typing_chars_per_second"),
            self._typing_conf("typing_base_seconds"),
            self._typing_conf("typing_jitter_ratio"),
            self._typing_conf("typing_min_seconds"),
            self._typing_conf("typing_max_seconds"),
        )

    def _segment_interval(self) -> float:
        """旧的随机间隔（segment_interval_mode=random 时使用）。"""
        try:
            base = float(self._segment_conf("segment_interval_seconds"))
        except (TypeError, ValueError):
            base = DEFAULT_SEGMENT_INTERVAL
        try:
            jitter = float(self._segment_conf("segment_interval_jitter_seconds"))
        except (TypeError, ValueError):
            jitter = DEFAULT_SEGMENT_INTERVAL_JITTER
        base = max(0.0, base)
        jitter = max(0.0, jitter)
        return base + (random.random() * jitter if jitter else 0.0)

    def _segment_interval_for(self, final_text: str) -> float:
        """
        计算"发出这一段之前要等多久"：
          - segment_interval_mode=chars（默认）：按最终文本字数模拟打字速度；
          - =random：沿用旧的固定/随机间隔。
        """
        mode = str(self._segment_conf("segment_interval_mode") or "chars").lower()
        if mode == "random":
            return self._segment_interval()
        return self.typing_delay_for(final_text)

    def _segment_burst_gap(self) -> float:
        """连发间隔（短段连着敲两条时用），夹一个下限避免 0 秒。"""
        try:
            gap = float(self._segment_conf("segment_burst_gap_seconds"))
        except (TypeError, ValueError):
            gap = 0.35
        return max(0.05, gap)

    def _segment_pause_extra(self) -> float:
        """段间那次"停一下再打字"的额外秒数（未命中返回 0）。"""
        try:
            probability = float(self._segment_conf("segment_pause_probability"))
        except (TypeError, ValueError):
            probability = 0.18
        probability = min(max(probability, 0.0), 1.0)
        if probability <= 0 or random.random() >= probability:
            return 0.0
        try:
            base = max(0.0, float(self._segment_conf("segment_pause_seconds")))
        except (TypeError, ValueError):
            base = 2.5
        return base * random.uniform(0.6, 1.4)

    def _can_burst(self, prev_text: str, next_text: str) -> bool:
        """
        这一段是否适合"连发"：前一段和这一段都足够短（顺手敲完随手发），
        并且确实开启了连发。命中后段间隔缩到 0.2~0.5 秒，像手快的人连着发两条。
        """
        if not bool(self._segment_conf("segment_burst_enabled")):
            return False
        try:
            max_chars = int(self._segment_conf("segment_burst_max_chars"))
        except (TypeError, ValueError):
            max_chars = 12
        if max_chars <= 0:
            return False
        if count_typing_chars(prev_text) > max_chars or count_typing_chars(next_text) > max_chars:
            return False
        try:
            probability = float(self._segment_conf("segment_burst_probability"))
        except (TypeError, ValueError):
            probability = 0.35
        probability = min(max(probability, 0.0), 1.0)
        return probability > 0 and random.random() < probability

    async def _finalize_segment(self, text: str, umo: str) -> tuple:
        """
        把一段文本处理成"最终形态"：删标点 -> 追加表情。
        返回 (最终文本, 表情组件列表)；分段间隔按这个最终文本的字数计算。
        """
        styled = self._style_send_text(text) if text else text
        base_text = styled or text
        face_parts: list = []
        final_text = await self._append_emoji(face_parts, base_text, base_text, umo)
        return final_text, face_parts

    async def _send_extra_segment(
        self, umo: str, final_text: str, face_parts: Optional[list] = None
    ) -> None:
        """补发一条已处理好的分段消息（文本与表情组件由调用方给出）。"""
        if not umo or not final_text:
            return
        # 最后一道闸：只有不可见字符（&shy;、零宽）的分段绝不发出去。
        # 发出去就是一条"什么都没有"的消息，比不发更糟。
        cleaned = strip_invisible_artifacts(str(final_text))
        if not cleaned.strip():
            logger.info(
                f"[{PLUGIN_NAME}] 分段只剩不可见字符，已丢弃不发：{str(final_text)[:24]!r}"
            )
            return
        if cleaned != final_text:
            logger.info(
                f"[{PLUGIN_NAME}] 分段里的不可见字符已清掉：{str(final_text)[:24]!r}"
            )
            final_text = cleaned
        # 这条是直发路径（分段补发、自动补话都走这里），
        # 不经过 on_decorating_result，所以引号要在这里再规范一次。
        # 主回复的分段已经在上游清理过，“一对以内”的结果再跑一遍不会变。
        normalized = self._normalize_quotes_conf(str(final_text))
        if normalized != final_text:
            logger.info(
                f"[{PLUGIN_NAME}] 分段引号已规范：{str(final_text)[:24]!r}"
            )
            final_text = normalized
        if not str(final_text).strip():
            return
        try:
            chain = MessageChain().message(final_text)
            if face_parts:
                # qqface 模式：尝试把 Face 组件追加到消息链（失败则只发文本）
                try:
                    chain.chain.extend(face_parts)
                except Exception:  # noqa: BLE001
                    pass
            await self.context.send_message(umo, chain)
            self._note_bot_sent(umo)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 分段补发失败：{exc}")

    def _turn_token(self, umo: str) -> int:
        """该会话已开始的"轮"计数（每轮回复开始时 +1）。"""
        return int(self._turn_seq.get(umo, 0))

    def _turn_pending(self, umo: str) -> int:
        """该会话还有几组分段没发完。"""
        return int(self._turn_pending_segments.get(umo, 0))

    def _first_send_wait_timeout(self) -> float:
        """
        等首段发出的实际上限（秒）。

        之前写死 6 秒，但首段的拟人化延迟最高能到 humanize_max_seconds
        （默认 12 秒），长首段必然超时、补发抢跑 → 反序。
        现在：配置里显式填了正数就用它；填 0（默认）就自动取
        humanize 上限 + 3 秒余量，保证等得到；下限 6 秒。
        """
        raw = self._segment_conf("segment_wait_first_timeout")
        try:
            explicit = float(raw)
        except (TypeError, ValueError):
            explicit = 0.0
        if explicit > 0:
            return explicit
        try:
            cap = float(self._humanize_conf("humanize_max_seconds"))
        except (TypeError, ValueError):
            cap = DEFAULT_HUMANIZE_MAX_SECONDS
        return max(6.0, cap + 3.0)

    async def _wait_first_part_sent(self, umo: str, max_wait: Optional[float] = None) -> None:
        """
        等**第一条（首段）真的发出去**再开始补发后续分段。

          首段走正常管线，但发送前有"模拟打字"延迟；而分段补发是**后台任务**，
          按自己的延迟计时 —— 两条各自计时、没有任何先后约束，于是可能**反序**：
            15:03:51  分段计划：共 2 条 | 会 / 有些话我就是不想接，晾在
            15:03:57  分段补发 1/1（等 4.34s）：有些话我就是不想接，晾在那儿挺好  ← 先发
            15:03:58  Prepare to send: 会                                        ← 后发
          用户看到的就是"回答跑到解释后面去了"。

        做法：首段发送时在 _awaiting_first_send 里登记 umo；
        本协程轮询等待它被 _after_message_sent 清掉，然后才开始补发。
        超时上限默认自动，见 _first_send_wait_timeout，
        不再写死 6 秒；万一钩子没触发，兜底超时仍会放行，不会把后续分段永远卡住。
        """
        if not umo:
            return
        import time as _time

        if max_wait is None:
            max_wait = self._first_send_wait_timeout()
        deadline = _time.monotonic() + max(0.0, float(max_wait))
        waited = 0.0
        step = 0.02
        while _time.monotonic() < deadline:
            if umo not in self._awaiting_first_send:
                if waited > 0.3:
                    logger.info(
                        f"[{PLUGIN_NAME}] 首段已发出，开始补发后续分段（等了 {waited:.1f}s）"
                    )
                return
            await asyncio.sleep(step)
            waited += step
        logger.warning(
            f"[{PLUGIN_NAME}] 等首段发出超时（{max_wait:.0f}s），直接补发以免卡住"
        )
        self._awaiting_first_send.discard(umo)

    async def _wait_previous_turn(self, umo: str, token: int, max_wait: float = 30.0) -> None:
        """
        等"上一轮"把话说完再发这一轮的第一条。

        为什么需要：新一轮的第一条是走正常管线发的（那一瞬间还不受分段锁保护），
        所以旧轮的分段还在慢慢发时，新轮的第一条会插进去 —— 从用户视角就是
        "它先说别的、最后才回到我刚才那句"。

        做法：
          1. 先**举手通知旧轮"有新请求在等"**（记进 _new_turn_waiting）——
             旧轮的补发循环看到这个标记就**立刻把剩下的全发完**，不再按打字速度
             一条条拖。这是关键修复：以前这里只是傻等，旧轮还在 2~3 秒一条地慢慢发，
          2. 以 50ms 为间隔等它发完；
          3. 上限 max_wait 秒（默认 30s），避免极端情况把回复卡死。
        """
        if not umo or token <= 0:
            return
        # 已经轮到我、且没人排队 -> 不需要等，也不举手（否则会误让别的轮加速）
        if self._turn_pending(umo) <= 0 and self._turn_token(umo) <= token:
            return
        # 举手：告诉旧轮"后面有新的在等"，让它加速把剩余分段发完
        self._new_turn_waiting.add(umo)
        import time as _time

        deadline = _time.monotonic() + max(0.0, float(max_wait))
        waited = 0.0
        step = 0.05
        try:
            while _time.monotonic() < deadline:
                if self._turn_pending(umo) <= 0 and self._turn_token(umo) <= token:
                    if waited > 0.2:
                        logger.info(
                            f"[{PLUGIN_NAME}] 已等到上一轮发完再发本条（等了 {waited:.1f}s）"
                        )
                    return
                await asyncio.sleep(step)
                waited += step
            logger.warning(
                f"[{PLUGIN_NAME}] 等待上一轮超时（{max_wait:.0f}s），本条直接发出以免卡住"
            )
        finally:
            self._new_turn_waiting.discard(umo)

    def _segment_lock(self, umo: str) -> "asyncio.Lock":
        """每个会话一把分段锁：保证"同一会话同一时刻只有一组分段在发"。"""
        lock = self._segment_locks.get(umo)
        if lock is None:
            lock = asyncio.Lock()
            self._segment_locks[umo] = lock
            if len(self._segment_locks) > MAX_TRACKED_SESSIONS:
                for key in list(self._segment_locks.keys())[:64]:
                    if not getattr(self._segment_locks.get(key), "locked", lambda: False)():
                        self._segment_locks.pop(key, None)
        return lock

    def _segment_busy(self, umo: str) -> bool:
        """
        该会话是否有**其它**分段任务在排队等锁。

        注意：不能用 lock.locked() —— 正在发送的这个 worker 自己就持有锁，
        用它判断会导致"每次检查都以为有人在排队"，于是永远只等一个 0.1 秒切片，
        所以看的是**等待队列**（asyncio.Lock._waiters）里有没有别人。
        """
        try:
            lock = self._segment_locks.get(umo)
            if lock is None:
                return False
            waiters = getattr(lock, "_waiters", None)
            return bool(waiters)
        except Exception:  # noqa: BLE001
            return False

    async def _sleep_or_flush(self, umo: str, delay: float) -> None:
        """
        等待 delay 秒；但只要**有新的东西在等这一轮发完**，就立刻停止等待、马上发出去。

        三种情况会提前结束等待（都是"旧内容再拖下去就会插到新内容前面"的场景）：
          1. 同一会话有新的分段任务在排队（_segment_busy）；
          2. **新一轮的回复正在等我们发完**（_new_turn_waiting）——
             而旧轮还在 2~3 秒一条地按打字速度慢慢发，5 秒才放行。
             现在旧轮一看到有人等，就把剩下的直接发完；
          3. 用户又发来了新消息（同一会话的轮次已经往前走了）。
        实现：把剩余时间切成 100ms 的小片，每片检查一次。
        """
        if delay <= 0:
            return
        waited = 0.0
        step = 0.1
        while waited < delay:
            await asyncio.sleep(min(step, delay - waited))
            waited += step
            if self._segment_busy(umo) or self._turn_is_waiting(umo):
                logger.info(
                    f"[{PLUGIN_NAME}] 有新一轮在等，提前发出剩余分段"
                    f"（省下 {max(0.0, delay - waited):.1f}s）"
                )
                return

    def _turn_is_waiting(self, umo: str) -> bool:
        """是否有新一轮正等着这一轮发完（有 -> 立刻把剩余分段发出去）。"""
        try:
            return umo in self._new_turn_waiting
        except Exception:  # noqa: BLE001
            return False

    async def _segment_worker(self, umo: str, segments: List[str]) -> None:
        """
        后台依次补发后续分段：
        每段先按"最终文本字数"算出打字耗时并等待，再发送；任一条失败即停止。

        P3 起节奏更自然：
          - 前一段与这一段都很短、且命中连发概率 -> 用 0.2~0.5 秒的短间隔（连发感）；
          - 否则按打字耗时等待，并偶尔叠一次"停一下再打字"的额外停顿。

        修"回复顺序错乱"：
          补发是**后台任务**，如果它还在慢慢发（按字数模拟打字，长回复可能持续十几秒），
          而用户又发了新消息、新一轮回复已经发出来了，旧回复的剩余分段就会插到新回复中间，
          读起来像"答非所问、语句错位"。
          现在：**同一会话同一时刻只允许一组分段在发**（会话级锁），
          并且新的补发请求一进来，正在等待的那一段会**立刻发出**（见 _sleep_or_flush），
          保证同一会话的消息顺序永远是"先说的先发完"。
        """
        async with self._segment_lock(umo):
            try:
                # 先等首段真的发出去，否则可能反序（首段还在"打字"，补发先到了）
                await self._wait_first_part_sent(umo)
                await self._segment_worker_inner(umo, segments)
            finally:
                # 无论成功失败都要放行下一轮，否则会话会被永久卡住
                self._turn_pending_segments[umo] = max(
                    0, int(self._turn_pending_segments.get(umo, 0)) - 1
                )

    async def _segment_worker_inner(self, umo: str, segments: List[str]) -> None:
        prev_final = ""
        total = len(segments)
        for idx, text in enumerate(segments, start=1):
            try:
                final_text, face_parts = await self._finalize_segment(text, umo)
                mode = str(self._segment_conf("segment_interval_mode") or "chars").lower()
                if mode == "chars" and self._can_burst(prev_final or final_text, final_text):
                    delay = self._segment_burst_gap()
                elif mode == "chars":
                    # "想一下再打"：命中时用停顿替代打字耗时，
                    # 而不是"打完字再额外发呆"，避免把总等待拉成双份
                    pause = self._segment_pause_extra()
                    delay = pause if pause > 0 else self._segment_interval_for(final_text)
                else:
                    delay = self._segment_interval_for(final_text)
                await self._sleep_or_flush(umo, delay)
                await self._send_extra_segment(umo, final_text, face_parts)
                # 分段补发**不走正常管线**，after_message_sent 不会触发，
                # 所以这里要自己登记一条，否则撤回功能找不到它
                self._track_sent_text(umo, final_text, to_recall=True)
                logger.info(
                    f"[{PLUGIN_NAME}] 分段补发 {idx}/{total}（等 {delay:.2f}s）：{final_text[:16]}"
                )
                prev_final = final_text
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[{PLUGIN_NAME}] 分段补发中断：{exc}")
                return

    def _schedule_segments(self, umo: str, segments: List[str], wait_first: bool = False) -> None:
        """
        把“后续分段”交给后台任务发送（首段仍由正常管线发出）。
        安全校验：umo（会话标识）必须在且格式合法，否则宁可不发，
        绝不能让分段消息发到错误的会话去。

        wait_first=True 时（首段还带打字节流、补发可能抢在它前面 —— 见
        _wait_first_part_sent 的说明），补发前先等首段发出去。
        """
        if not segments:
            return
        if not umo or ":" not in umo:
            logger.warning(
                f"[{PLUGIN_NAME}] 分段补发已跳过：会话标识无效（umo={umo!r}），"
                f"无法确认目标会话"
            )
            return
        if wait_first and not self._segment_conf_off("segment_wait_first_sent"):
            self._awaiting_first_send.add(umo)
        try:
            task = asyncio.create_task(self._segment_worker(umo, segments))
        except RuntimeError as exc:  # 没有运行中的事件循环
            logger.error(f"[{PLUGIN_NAME}] 无法创建分段任务：{exc}")
            self._awaiting_first_send.discard(umo)
            return
        # 登记"这一会话还有一组分段没发完"：新一轮的第一条要等它
        self._turn_pending_segments[umo] = int(
            self._turn_pending_segments.get(umo, 0)
        ) + 1
        self._segment_tasks.add(task)
        task.add_done_callback(lambda t: self._segment_tasks.discard(t))

    def _segment_conf_off(self, key: str) -> bool:
        """配置项是否为"关闭"（读取失败按开启处理，保证默认行为）。"""
        try:
            return not bool(self._segment_conf(key))
        except Exception:  # noqa: BLE001
            return False

    def _emoji_maps(self) -> tuple:
        """返回 (unicode 映射, QQ 表情 ID 映射)，支持用配置 JSON 覆盖默认值。"""
        uni_map: Dict[str, List[str]] = {k: list(v) for k, v in DEFAULT_EMOJI_MAP.items()}
        qq_map: Dict[str, List[int]] = {k: list(v) for k, v in DEFAULT_QQFACE_MAP.items()}
        raw_uni = str(self._emoji_conf("emoji_map_json") or "").strip()
        if raw_uni:
            try:
                data = json.loads(raw_uni)
                if isinstance(data, dict):
                    for key, value in data.items():
                        if isinstance(value, list):
                            uni_map[str(key)] = [str(x) for x in value]
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] emoji_map_json 解析失败：{exc}")
        raw_qq = str(self._emoji_conf("emoji_qqface_map_json") or "").strip()
        if raw_qq:
            try:
                data = json.loads(raw_qq)
                if isinstance(data, dict):
                    for key, value in data.items():
                        if isinstance(value, list):
                            qq_map[str(key)] = [int(x) for x in value]
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] emoji_qqface_map_json 解析失败：{exc}")
        return uni_map, qq_map

    def _emoji_probability_for(self, text: str) -> float:
        """
        这条消息加表情的概率（P5）：
          - emoji_probability_short 未配置时 == emoji_probability（与旧版行为完全一致）；
          - 很短的回复（默认 ≤6 字，如「嗯」「好」）走短句概率，默认更低；
          真人不是每条都带表情，短句尤其少。
        """
        try:
            base = float(self._emoji_conf("emoji_probability"))
        except (TypeError, ValueError):
            base = DEFAULT_EMOJI_PROBABILITY
        base = min(max(base, 0.0), 1.0)
        short_cfg = self._emoji_conf("emoji_probability_short")
        if short_cfg in (None, ""):
            return base
        try:
            short = float(short_cfg)
        except (TypeError, ValueError):
            return base
        short = min(max(short, 0.0), 1.0)
        try:
            threshold = int(self._emoji_conf("emoji_short_chars"))
        except (TypeError, ValueError):
            threshold = 6
        if threshold > 0 and count_typing_chars(text) <= threshold:
            return short
        return base

    def _emoji_recent_limit(self) -> int:
        try:
            return max(0, int(self._emoji_conf("emoji_recent_memory")))
        except (TypeError, ValueError):
            return 8

    def _remember_emoji(self, umo: str, emojis: List[str]) -> None:
        """记下这次用的表情，避免下一条重复用同一个。"""
        if not umo or not emojis:
            return
        limit = self._emoji_recent_limit()
        if limit <= 0:
            return
        recent = self._recent_emoji.setdefault(umo, [])
        for item in emojis:
            if item in recent:
                recent.remove(item)
            recent.append(item)
        del recent[:-limit]

    def _recent_emojis(self, umo: str) -> List[str]:
        return list(self._recent_emoji.get(umo) or [])

    async def _send_standalone_emoji(self, umo: str, emojis: List[str]) -> None:
        """
        P5：把表情当成**独立的一条消息**发出去（真人常这样：先回一句，再单独补个表情）。
        OneBot 的 Face 段被分段处理切碎是已知问题，所以独立表情只走 unicode 字符。
        """
        if not umo or not emojis:
            return
        text = "".join(emojis)
        if not text:
            return
        try:
            chain = MessageChain().message(text)
            await self.context.send_message(umo, chain)
            self._note_bot_sent(umo)
            self._remember_emoji(umo, list(emojis))
            logger.info(f"[{PLUGIN_NAME}] 已单独发送表情：{text}")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 单独发送表情失败：{exc}")

    def _schedule_standalone_emoji(
        self, umo: str, emojis: List[str], delay: float = 0.3
    ) -> None:
        """把"单独发一条表情"排到后台（先让主消息出去，再补表情）。"""
        if not umo or not emojis:
            return
        try:
            task = asyncio.create_task(
                self._standalone_emoji_worker(umo, list(emojis), max(0.0, float(delay)))
            )
        except RuntimeError as exc:  # 没有运行中的事件循环
            logger.debug(f"[{PLUGIN_NAME}] 无法创建表情发送任务：{exc}")
            return
        self._segment_tasks.add(task)
        task.add_done_callback(lambda t: self._segment_tasks.discard(t))

    async def _standalone_emoji_worker(
        self, umo: str, emojis: List[str], delay: float
    ) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await self._send_standalone_emoji(umo, emojis)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 表情补发失败：{exc}")

    async def _append_emoji(
        self, chain: list, raw_text: str, styled_text: str, umo: str = ""
    ) -> str:
        """
        按语气在消息末尾追加 QQ 表情：
          - 先按 emoji_probability（短句可用 emoji_probability_short 单独设定）掷骰，
            未命中则原样返回；
          - 语气判定：emoji_tone_mode=keyword 用关键词启发式；
            =llm 则优先使用异步预判好的 LLM 结果（超时/失败自动回退关键词）；
          - 严肃/安全内容跳过；
          - 追加数量 1~emoji_max_per_message（硬上限 2）；
          - 尽量不用最近几条刚用过的表情（emoji_recent_memory）；
          - emoji_mode=unicode 追加表情字符；=qqface 追加 OneBot Face 组件；
          - emoji_standalone_probability：小概率让表情**单独成为一条消息**，
            此时本函数把表情挂到 self._pending_standalone_emoji，由调用方发出去。
        返回处理后的文本（qqface 模式文本不变，表情以组件形式追加到链尾）。
        若决定"表情单独成条"，表情会暂存到 self._pending_standalone_emoji[umo]，
        由调用方在合适时机（通常是主消息发出后）发出去。
        """
        if umo:
            self._pending_standalone_emoji.pop(umo, None)
        if not self._emoji_conf("emoji_enabled"):
            return styled_text
        if not styled_text:
            return styled_text
        if "```" in raw_text or "```" in styled_text:  # 代码块不加表情
            return styled_text

        tone = await self._resolve_tone(raw_text or styled_text, umo)
        if tone == "serious" and self._emoji_conf("emoji_skip_serious"):
            return styled_text

        probability = self._emoji_probability_for(styled_text)
        if random.random() >= probability:
            return styled_text

        try:
            max_per = int(self._emoji_conf("emoji_max_per_message"))
        except (TypeError, ValueError):
            max_per = DEFAULT_EMOJI_MAX_PER_MESSAGE
        max_per = max(0, min(2, max_per))  # 每条消息硬上限 2 个
        if max_per <= 0:
            return styled_text
        count = random.randint(1, max_per)

        mode = str(self._emoji_conf("emoji_mode") or "unicode").lower()
        uni_map, qq_map = self._emoji_maps()
        recent = self._recent_emojis(umo)

        # 独立表情：只有 unicode 字符才做（Face 段单独成条容易被协议端/分段处理切碎）
        if mode != "qqface":
            try:
                standalone_p = float(self._emoji_conf("emoji_standalone_probability"))
            except (TypeError, ValueError):
                standalone_p = 0.12
            standalone_p = min(max(standalone_p, 0.0), 1.0)
            try:
                standalone_max = int(self._emoji_conf("emoji_standalone_max_chars"))
            except (TypeError, ValueError):
                standalone_max = 14
            if (
                standalone_p > 0
                and random.random() < standalone_p
                and (standalone_max <= 0 or count_typing_chars(styled_text) <= standalone_max)
            ):
                picked = pick_unrepeated_emoji(tone, 1, uni_map, recent)
                if picked:
                    if umo:
                        self._pending_standalone_emoji[umo] = list(picked)
                    return styled_text

        if mode == "qqface":
            ids = pick_emojis(tone, count, qq_map)
            if not ids:
                return styled_text
            try:
                import astrbot.api.message_components as Comp

                for face_id in ids:
                    chain.append(Comp.Face(id=int(face_id)))
                self._remember_emoji(umo, [str(x) for x in ids])
                return styled_text
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"[{PLUGIN_NAME}] QQ 表情发送失败，回退为字符表情：{exc}"
                )

        emojis = pick_unrepeated_emoji(tone, count, uni_map, recent)
        if not emojis:
            return styled_text
        self._remember_emoji(umo, emojis)
        return styled_text + "".join(emojis)

    @filter.on_decorating_result()
    async def _on_decorating_result(self, event: AstrMessageEvent):
        """
        全局发送前钩子（发送前完成全部处理）：
          0. 工具代发去重：send_message_to_user 已经直接发过的话不再重复发；
          1. 分段回复：先按句末标点把回复切成多条（切段本身即完成了句末标点删除），
             首段保留在本条消息里由正常管线发出，其余段按间隔后台补发；
          2. 若不拆分（只有一段），则删除每个小句末尾的 。？； 并以中文逗号连写；
          3. 按概率检测语气，在消息末尾追加合理的 QQ 表情（每条最多两个）。
        只处理整条消息链的最后一个文本段，避免影响链中间内容。
        例子：「今天很累。我先睡了。」-> 开启分段时发两条：「今天很累」「我先睡了」
        """
        try:
            result = event.get_result()
            chain = result.chain
            if not chain:
                return
            comp = chain[-1]
            original = getattr(comp, "text", None)
            if not isinstance(original, str) or not original:
                return
            umo = getattr(event, "unified_msg_origin", "") or ""

            # 0.0005) 出站重复兜底：模型有时会把**自己上一句**当成本轮回复再说一遍
            #         同一句话在短时间内原样再发一次，一律不发。
            #         这是**硬拦截**；软约束由 _repetition_note 的复读提醒负责。
            if self._is_repeat_of_recent_reply(event, umo, original):
                logger.info(
                    f"[{PLUGIN_NAME}] 最终回复与最近发过的内容完全相同，"
                    f"已拦下（避免一句话发两次）：{original[:16]}"
                )
                try:
                    if chain and chain[-1] is comp:
                        chain.pop()
                    else:
                        chain.remove(comp)
                except Exception:  # noqa: BLE001
                    try:
                        chain.clear()
                    except Exception:  # noqa: BLE001
                        pass
                return

            # 0.001) 工具代发去重：send_message_to_user 已经把这句话发给用户了，
            #        模型又把它当本轮最终回复说一遍 —— 整条拦下；只重复了前半截就只发新内容。
            #        必须放在分段之前：分段会把文本改掉，之后官方那层"完全相等"的比对就失效了
            deduped = self._dedupe_tool_sent_text(event, original)
            if deduped != original:
                if not deduped.strip():
                    # 整条都是重复内容：把这段文本从消息链上摘掉（链上还有图片之类就留着）
                    try:
                        if chain and chain[-1] is comp:
                            chain.pop()
                        else:
                            chain.remove(comp)
                    except Exception:  # noqa: BLE001
                        try:
                            chain.clear()
                        except Exception:  # noqa: BLE001
                            pass
                    return
                original = deduped
                try:
                    comp.text = original
                except Exception:  # noqa: BLE001
                    pass

            # 0) 引用处理：模型若写了 [引用N]，先把标记摘掉并解析出要引用的消息 id。
            #    这一步必须放在分段/删标点之前：标记不进正文，正文照旧走后面的处理。
            #    编号映射以**本轮事件**为准，群里多人发言时不会引用错人。
            raw, quote_id = self._extract_quote_marker(original, umo, event)
            if not quote_id:
                #    把它当"想引用第 9 条"处理；映射不可用就只删标记，绝不外泄。
                raw, quote_id = self._extract_bare_index(raw, umo, event)
            # 0.01) 先剥不可见字符与 HTML 实体。
            #       必须放在最前面：模型常把 &shy; / 零宽字符塞在句尾，
            #       后面任何一步（分段、去重、删标点）都会被它骗过去。
            #       用户收到一条看不见内容的消息。
            stripped_invisible = strip_invisible_artifacts(raw)
            if stripped_invisible != raw:
                logger.info(
                    f"[{PLUGIN_NAME}] 已清掉不可见字符/HTML 实体"
                    f"（{len(raw) - len(stripped_invisible)} 个字符）：{raw[:24]!r}"
                )
                raw = stripped_invisible
            if not raw.strip():
                # 整条回复只剩不可见字符 —— 没有可说的，不开这个口。
                logger.info(f"[{PLUGIN_NAME}] 整条回复剥完不可见字符后为空，本轮不发")
                try:
                    if chain and chain[-1] is comp:
                        chain.pop()
                    else:
                        chain.remove(comp)
                except Exception:  # noqa: BLE001
                    try:
                        chain.clear()
                    except Exception:  # noqa: BLE001
                        pass
                return
            # 0.05) 上游报错**绝不能发给用户**：AstrBot 在模型/接口报错时会把错误正文
            #       还被分段切成三条）。这里换成一句人话。
            if bool(self._conf("hide_upstream_errors", True)) and looks_like_upstream_error(raw):
                logger.warning(
                    f"[{PLUGIN_NAME}] 上游报错被拦下，未发给用户：{raw[:120]}"
                )
                raw = str(
                    self._conf("upstream_error_reply", DEFAULT_UPSTREAM_ERROR_REPLY)
                    or DEFAULT_UPSTREAM_ERROR_REPLY
                )
            # 0.1) 用户是不是**明确要过来源**？要过就整条放行（不清 URL/链接）。
            #      判据取本轮用户原话（没有则退回模型输出前的消息文本）。
            try:
                _asked_text = str(getattr(event, "message_str", "") or "")
                sources_asked = bool(SOURCE_ASK_RE.search(_asked_text)) if _asked_text else False
            except Exception:  # noqa: BLE001
                sources_asked = False
            # 0.5) 清掉"心思考泄漏"（英文推理、[表情:xx] 标记等），必须在分段之前
            if bool(self._conf("strip_meta_leak_enabled", True)):
                raw = strip_meta_leak(
                    raw,
                    list(self._conf("meta_leak_keywords", []) or []) or None,
                    int(self._conf("meta_leak_min_english_words", 3) or 3),
                    bool(self._conf("meta_leak_only_if_cjk", True)),
                )
            # 0.55) 清掉"插件标记残渣"（如 &&meme&&）：合法标记已被高优先级插件消费，
            #       剩下的说明插件认不出、替换不掉；不清掉就会被分段切成一条独立消息发出去
            if bool(self._conf("strip_plugin_markers_enabled", True)):
                cleaned_marker = strip_plugin_markers(raw)
                if cleaned_marker != raw:
                    logger.info(
                        f"[{PLUGIN_NAME}] 已清掉模型输出里的插件标记残渣"
                        f"（清掉 {len(raw) - len(cleaned_marker)} 个字符）"
                    )
                    raw = cleaned_marker
            # 0.56) 提示词/角色设定/内部配置泄露兜底：命中特征串整条替换。
            #       角色设定的「不外泄」是软约束，被套话时不一定守得住，这里硬拦一次。
            if bool(self._conf("strip_persona_leak_enabled", True)):
                if looks_like_persona_leak(raw):
                    logger.warning(
                        f"[{PLUGIN_NAME}] 输出疑似泄露角色设定或系统提示，已替换：{raw[:80]}"
                    )
                    raw = str(
                        self._conf("persona_leak_reply", PERSONA_LEAK_REPLACEMENT)
                        or PERSONA_LEAK_REPLACEMENT
                    )
            # 0.58) 清掉最露骨的 AI/咨询师话术（「我接住你的情绪」「希望能帮到你」…）
            #       角色设定里已明令禁止，这里是发送前兜底，防止偶尔失守漏给用户
            if bool(self._conf("strip_ai_cliches_enabled", True)):
                cleaned_ai = strip_ai_cliches(
                    raw, list(self._conf("ai_cliche_phrases", []) or []) or None
                )
                if cleaned_ai != raw:
                    logger.info(
                        f"[{PLUGIN_NAME}] 已清掉 AI 腔话术（{len(raw) - len(cleaned_ai)} 个字符）"
                    )
                    raw = cleaned_ai
                    if not raw.strip():
                        raw = "……"
            # 0.585) 清掉「审判/记账」式冷硬短句
            #        这句话稳 / 比之前的都重 / 我记下了 / 我认了 / 你掂量…
            #        按整句匹配，避免误删「我跟你说」「这个箱子比那个重」。
            if bool(self._conf("strip_edgy_style_enabled", True)):
                cleaned_edgy = strip_edgy_style(raw)
                if cleaned_edgy != raw:
                    logger.info(
                        f"[{PLUGIN_NAME}] 已清掉冷硬审判腔"
                        f"（{len(raw) - len(cleaned_edgy)} 个字符）"
                    )
                    raw = cleaned_edgy
                    if not raw.strip():
                        raw = "……"
            # 0.59) 清掉「这个也不是我」这类自我否认（用户发图时反复出现的那句）
            #       因为它自己的回复就在上下文里。所以这句话一律不许发出去。
            if bool(self._conf("strip_self_denial_enabled", True)):
                cleaned_deny = strip_self_denial(raw)
                if cleaned_deny != raw:
                    logger.info(
                        f"[{PLUGIN_NAME}] 已清掉自我否认话术（{len(raw) - len(cleaned_deny)} 个字符）"
                    )
                    raw = cleaned_deny
                    if not raw.strip():
                        raw = "……"
            # 0.593) 清掉"解释自己为什么做不到"（「我这边只有一块屏幕」「摸不着锅」…）
            #        角色设定里已明令禁止，但它连着三次都先说拒绝、再补解释 —— 提示词压不住，
            #        而且解释了就像系统在报限制、角色当场崩，所以发送前删掉。
            if bool(self._conf("strip_limitation_excuse_enabled", True)):
                cleaned_excuse = strip_limitation_excuses(raw)
                if cleaned_excuse != raw:
                    logger.info(
                        f"[{PLUGIN_NAME}] 已清掉「做不到的解释」"
                        f"（{len(raw) - len(cleaned_excuse)} 个字符）"
                    )
                    raw = cleaned_excuse
                    if not raw.strip():
                        raw = "……"
            # 0.595) 用户没要来源时，不要把「来源：xxx」「[标题](url)」「https://...」发出去
            #        真人聊天不附参考文献。用户明确问来源时整条放行（见 _sources_requested）。
            if bool(self._conf("strip_sources_enabled", True)) and not sources_asked:
                cleaned_src = strip_sources(raw)
                if cleaned_src != raw:
                    logger.info(
                        f"[{PLUGIN_NAME}] 已清掉来源标注（{len(raw) - len(cleaned_src)} 个字符）"
                    )
                    raw = cleaned_src
                    if not raw.strip():
                        raw = "……"
            # 0.6) 清掉内部标识（尾号/编号/ID）——这些只给模型区分同名用户，不能发给用户
            if bool(self._conf("strip_internal_ids_enabled", True)):
                raw = strip_internal_ids(raw)
            # 0.65) 引号规范化：禁半角/全角/直角引号，中文引号只留少量。
            #       必须放在分段之前：引号常把句末标点包在里面（“今天很累。”），
            #       先切段就会切出一个只剩 ” 的孤段。
            if bool(self._conf("quote_cleanup_enabled", True)):
                cleaned_quote = self._normalize_quotes_conf(raw)
                if cleaned_quote != raw:
                    logger.info(
                        f"[{PLUGIN_NAME}] 已规范引号"
                        f"（{len(raw) - len(cleaned_quote)} 个字符）：{raw[:24]!r}"
                    )
                    raw = cleaned_quote
            if not raw.strip():
                # 标记后面没有正文（极端情况）：避免发出空消息
                raw = "……"
            if quote_id:
                try:
                    import astrbot.api.message_components as Comp

                    already = any(
                        getattr(c, "id", None) is not None
                        and c.__class__.__name__ == "Reply"
                        for c in chain
                    )
                    if not already:
                        chain.insert(0, Comp.Reply(id=quote_id))
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[{PLUGIN_NAME}] 引用段构造失败：{exc}")

            # 0.9) 轮次闸门：上一轮的分段还没发完就等它 —— 新一轮的第一条也是
            #      "这一轮的一部分"，抢在旧轮前面发出去，用户读到的就是错位的对话
            turn_token = 0
            if umo:
                try:
                    self._turn_seq[umo] = int(self._turn_seq.get(umo, 0)) + 1
                    turn_token = self._turn_seq[umo]
                    if self._turn_pending(umo) > 0:
                        logger.info(
                            f"[{PLUGIN_NAME}] 上一轮还有 {self._turn_pending(umo)} 组分段在发，"
                            f"本轮先等它发完"
                        )
                    await self._wait_previous_turn(umo, turn_token)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"[{PLUGIN_NAME}] 轮次闸门跳过：{exc}")

            # 1) 先分段（必须在删标点之前，否则边界标点没了就无法切分）
            #    注意：_build_segments 可能只返回 1 段（原文只有一段、但内部有纯符号行被过滤掉），
            #    这时也要用它的结果 —— 否则那些被过滤掉的符号行会跟着原文一起发出去。
            segments = self._build_segments(raw)
            if segments:
                base_raw = segments[0]
                # 分段计划日志（便于和 QQ 里实际收到的条数对账）：
                # 只打条数与每段前 12 字，不泄露长正文
                logger.info(
                    f"[{PLUGIN_NAME}] 分段计划：共 {len(segments)} 条 | "
                    + " / ".join(s[:12] for s in segments[:6])
                )
                if len(segments) > 1:
                    self._schedule_segments(umo, segments[1:], wait_first=True)
            else:
                # 全被过滤掉时**不能回退发原文** —— 原文可能整条都是
                # &confused&& 出现了异常信息 这种标记/异常播报，回退就会把垃圾发出去。
                if is_meaningless_segment(raw):
                    base_raw = "……"
                else:
                    base_raw = raw

            # 2) 逐段删标点（整条发送时仍按小句逗号连写）
            new_text = self._style_send_text(base_raw)

            # 3) 追加表情（按概率、每条最多两个；小概率改成"单独发一条表情"）
            new_text = await self._append_emoji(chain, base_raw, new_text, umo)
            standalone = list(self._pending_standalone_emoji.pop(umo, []) or []) if umo else []

            # 3.2) 可选：主回复也按"长度分布"收一下（默认关闭，避免改变既有回复长度）
            if umo and bool(self._humanize_conf("humanize_length_apply_to_main")):
                capped = self._apply_length_cap(new_text, umo)
                if capped:
                    new_text = capped

            # 3.4) 真人延迟：补足"思考 + 打字"中还没花掉的那部分时间
            #      自动接话的那一轮用单独的上限（humanize_autoreply_max_seconds）
            first_delay = 0.0
            if umo:
                first_delay = self._deliver_delay_for(
                    umo, new_text, is_autoreply=self._is_autoreply_turn(event)
                )
            if standalone:
                # 单独的表情稍晚一点发（先说话，再补个表情）
                self._schedule_standalone_emoji(umo, standalone, delay=min(first_delay, 1.5) + 0.3)

            # 3.5) 可选：首条也按字数模拟"打字耗时"再发出
            #      （拟人化总时长已启用时不再叠加，避免"生成慢 + 两份等待"）
            if first_delay <= 0 and bool(self._typing_conf("typing_apply_to_first_message")):
                first_delay = self.typing_delay_for(new_text)
            if first_delay > 0:
                await asyncio.sleep(first_delay)

            # 注意：这里要与**原始文本**比较——标记被摘掉时也必须回写，
            # 否则 [引用N] 会原样发给用户
            if new_text == original and not quote_id:
                return
            try:
                comp.text = new_text
            except Exception:  # noqa: BLE001
                # 组件不可变时重建 Plain 并替换（注意引用段插入后位置会变）
                import astrbot.api.message_components as Comp

                idx = chain.index(comp) if comp in chain else len(chain) - 1
                chain[idx] = Comp.Plain(new_text)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 发送前处理跳过：{exc}")

    if hasattr(filter, "on_llm_request"):

        @filter.on_llm_request()
        async def _on_llm_request_repeat_guard(self, event: AstrMessageEvent, req):
            """
            复读提醒：刚反复用过的说法，这次提醒模型换一个。
            （见 _repetition_note 的说明——不提醒的话它会一路复读自己的历史。）
            """
            try:
                note = await self._repetition_note(event)
                if not note:
                    return
                parts = getattr(req, "extra_user_content_parts", None)
                if parts is None:
                    current = str(getattr(req, "system_prompt", "") or "")
                    setattr(
                        req, "system_prompt",
                        f"{current}\n\n{note}".strip() if current else note,
                    )
                else:
                    parts.append(self._make_text_part(note))
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[{PLUGIN_NAME}] 复读提醒跳过：{exc}")

    if hasattr(filter, "on_llm_request"):

        @filter.on_llm_request()
        async def _on_llm_request_quote_style(self, event: AstrMessageEvent, req):
            """
            引号软约束：先告诉模型"别用引号"，
            发送前再有一道硬闸兜底（normalize_quotes）。
            只加软约束的话压不住（模型会照抄自己历史里的「」），
            只加硬闸的话每轮都要删一遍、容易在句子里留下空档，两层一起用最稳。
            """
            try:
                note = self._quote_style_note()
                if not note:
                    return
                parts = getattr(req, "extra_user_content_parts", None)
                if parts is None:
                    current = str(getattr(req, "system_prompt", "") or "")
                    setattr(
                        req,
                        "system_prompt",
                        f"{current}\n\n{note}".strip() if current else note,
                    )
                else:
                    parts.append(self._make_text_part(note))
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[{PLUGIN_NAME}] 引号软约束跳过：{exc}")

    if hasattr(filter, "on_waiting_llm_request"):

        @filter.on_waiting_llm_request()
        async def _on_waiting_llm_request_delay(self, event: AstrMessageEvent):
            """
            主回复路径（被 @ 的对话）的"读 + 想"延迟。

            这个钩子在"准备调模型但还没拿到会话锁"时触发，正是放延迟的最佳位置：
            等待期间不占用会话锁，所以不会拖慢同一会话里其它消息的处理。
            仅当 humanize_enabled 打开时生效；同一轮只等一次（agent 多步不会反复等）。
            老版本 AstrBot 没有这个钩子时，主回复就只保留"发送前的打字补时"。
            """
            try:
                umo = getattr(event, "unified_msg_origin", "") or ""
                if not umo or not self._humanize_applies(event):
                    return
                if self._is_autoreply_turn(event):
                    return  # 自动接话那条路径自己已经等过了
                if not self._claim_turn_delay(event):
                    return
                text = str(getattr(event, "message_str", "") or "")
                # 与自动接话共用同一套模型与上限
                await self._begin_turn_delay(event, umo, text)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[{PLUGIN_NAME}] 主回复拟人化等待跳过：{exc}")

    if hasattr(filter, "on_llm_response"):

        @filter.on_llm_response()
        async def _on_llm_response_prewarm(self, event: AstrMessageEvent, resp):
            """
            LLM 回复刚生成、还未进入发送阶段时：
              1) 把语气判定任务挂到后台，使发送前（on_decorating_result）
                 能直接取用结果，几乎不增加延迟；
              2) 记下"模型出结果"的时间点，发送前据此扣掉已经花掉的时间
                 （避免"生成慢 + 再等一整份打字时间"的双份延迟）。
            """
            try:
                umo = getattr(event, "unified_msg_origin", "") or ""
                if umo:
                    self._mark_generation_done(umo)
                text = getattr(resp, "completion_text", "") or ""
                if not text:
                    return
                self._prewarm_tone(str(text).strip(), umo)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[{PLUGIN_NAME}] 语气预判跳过：{exc}")

    if hasattr(filter, "on_llm_tool_respond"):

        @filter.on_llm_tool_respond()
        async def _on_llm_tool_respond_tool_send(
            self, event: AstrMessageEvent, tool, tool_args, tool_result
        ):
            """
            send_message_to_user 是"绕过发送管线、直接调平台接口"的工具。
            它发完之后，模型常把同一句话再当本轮最终回复说一遍 —— 这里把
            "工具真正发出去的文字"记下来，发送前（on_decorating_result）据此去重。

            只在工具没报错时记录：工具报错说明内容没发出去，记了会把真正的回复也拦掉。
            """
            try:
                if str(getattr(tool, "name", "") or "") != TOOL_SEND_MESSAGE_NAME:
                    return
                if bool(getattr(tool_result, "isError", False)) or bool(
                    getattr(tool_result, "is_error", False)
                ):
                    return
                umo = getattr(event, "unified_msg_origin", "") or ""
                # 发到别的会话（工具支持 session 参数）跟本轮最终回复无关，不记
                target = ""
                if isinstance(tool_args, dict):
                    target = str(tool_args.get("session") or "").strip()
                if target and ":" in target and umo and target != umo:
                    return
                text = tool_args_text(tool_args)
                if not text:
                    return
                self._record_tool_sent_text(event, text)
                logger.debug(
                    f"[{PLUGIN_NAME}] 记下 send_message_to_user 已发内容"
                    f"（{len(text)} 字），最终回复若重复会被拦下"
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[{PLUGIN_NAME}] 工具代发记录跳过：{exc}")

    if hasattr(filter, "after_message_sent"):

        @filter.after_message_sent()
        async def _after_message_sent(self, event: AstrMessageEvent):
            """
            消息真正发出去之后：登记一次"机器人说过话"，用于发言密度自限
            （自己刚说了一堆时，主动接话的意愿自动降低）。
            注意：本钩子可能在 AstrBot 会话锁内触发，所以这里只做内存记账，
            不做任何等待、IO 或网络操作。
            """
            try:
                umo = getattr(event, "unified_msg_origin", "") or ""
                if umo:
                    self._note_bot_sent(umo)
                    # 首段已经发出 -> 解除补发的等待（见 _wait_first_part_sent）
                    self._awaiting_first_send.discard(umo)
                    # 撤回功能：记下刚发出去的文本（AstrBot 不给插件的消息 id，只能这样反查）
                    try:
                        result = event.get_result() if hasattr(event, "get_result") else None
                        chain = getattr(result, "chain", None) or []
                        text = "".join(
                            str(getattr(c, "text", "") or "") for c in chain
                        )
                        if text:
                            self._track_sent_text(umo, text, to_recall=True)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(f"[{PLUGIN_NAME}] 记录已发消息跳过：{exc}")
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[{PLUGIN_NAME}] 发送后记账跳过：{exc}")

    async def terminate(self):
        # AstrBot 卸载/关闭插件时会 await star_cls.terminate()
        # （star_manager._terminate_plugin）。这里必须是 **async**：
        # 之前写成同步 def，await None 抛 TypeError，
        # 「关闭插件」整条流程中断、状态写不进 inactivated_plugins —— 表现为**关不掉**。
        #
        # 取消后台补发 / 补话 / 语气判定任务，并**有界等待**它们真正结束，
        # 避免插件卸载后还有协程在跑（会发消息、改状态）。
        cancelled = []
        for task_set in (self._segment_tasks, self._humanize_tasks, self._followup_tasks):
            for task in list(task_set):
                try:
                    task.cancel()
                    cancelled.append(task)
                except Exception:  # noqa: BLE001
                    pass
        for task in list(self._tone_tasks.values()):
            try:
                task.cancel()
                cancelled.append(task)
            except Exception:  # noqa: BLE001
                pass
        if cancelled:
            try:
                # 上限 1 秒：这些都是自己 create_task 的，会响应取消；
                # 超时只是兜底，避免万一有卡住的把关闭流程拖死。
                await asyncio.wait(cancelled, timeout=1.0)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[{PLUGIN_NAME}] 等待后台任务收尾跳过：{exc}")
        global _ACTIVE_PLUGIN
        if _ACTIVE_PLUGIN is self:
            _ACTIVE_PLUGIN = None
        logger.info(f"[{PLUGIN_NAME}] 拟人化发送插件已卸载。")


# ---------------------------------------------------------------------------
# 模块级访问点
# ---------------------------------------------------------------------------
_ACTIVE_PLUGIN: Optional["HumanReplyPlugin"] = None


def get_human_reply_plugin() -> Optional["HumanReplyPlugin"]:
    return _ACTIVE_PLUGIN

