"""Group sticker suggestions. Decide how much to offer, never whether to send."""

from __future__ import annotations

import re
from dataclasses import dataclass

from chat_dynamics.sdk import ReplyContext
from chat_dynamics.sdk.expression import SOFT_BOUNDARY

from ..models import MediaPreference

# All keywords below describe a reaction by the bot, not a diagnosis of the speaker.
_NO_IMAGE = re.compile(
    r"(?:别|不要|不许|禁止|不用|不想看|不需要|停下|少发|不准|停止|不喜欢|讨厌)[^，。！？\n]{0,12}"
    r"(?:(?<![地意视蓝插构企])图(?!书|鉴|纸|标|形|层)|表情|贴纸|meme|sticker)|只(?:用|发|要|说|回)?(?:纯)?文字|纯文字",
    re.I,
)
_STOP = re.compile(r"别闹|闭嘴|别刷屏|别开玩笑|别玩梗|别再说|到此为止|适可而止")
_SENSITIVE = re.compile(
    r"住院|急诊|葬礼|去世|丧事|自杀|自残|想死|不想活|撑不住|抑郁|受伤|生病|出事|急救|救命|失恋|分手了|好难过|好伤心|好难受|心情不好"
    r"|难受|难过|心烦|崩溃|不开心|开心不起来|[没未不](?:有|能)?(?:搞定|成功|出货)|认真点|说正事|不(?:是|想)开玩笑"
    r"|只想(?:说说|吐槽|抱怨)|听我说|求助|怎么办|咋办|帮帮我|求救|安慰我|真的很累|我(?:又|还是|也|刚刚)?(?:输了|寄了|掉段|翻车)|连败",
)
_REQUEST = re.compile(r"(?:发|来|找|搜|查|回|给我|整).{0,9}(?:表情|贴纸|梗图)|斗图|sticker|meme", re.I)
_ACK = re.compile(r"(?:收到[了啦]?|好的?[嘞呀啊]?|行吧?|嗯+|哦+|明白了?|知道了?|谢谢|再见|拜拜|在吗)[~！!。，…?？ ]*")
_PLACEHOLDER = re.compile(r"(?:\[(?:图片|表情包?|动画表情|语音|视频|文件|转发消息)\]\s*)+")
_PLAY = re.compile(r"哈哈|笑死|笑喷|笑不活|绷不住|乐死|狗头|好家伙|离谱|逆天|蚌埠|玩梗|太草|逗你")
_VAGUE = re.compile(r"[我去这好真太也的不是有点就啊哇!！?？…。， ]{0,12}(?:离谱|逆天|绝了|好家伙|笑死|绷不住|真的假的|不会吧)[我了吧啊呀哈!！?？…。， ]{0,12}")
_SURPRISE = re.compile(r"真的假的|居然|竟然|不会吧|震惊|卧槽|我去|好家伙|离谱|逆天|啊[?？]|哇|什么鬼|啥情况")
_GREAT = re.compile(r"好耶|过了[!！]|搞定|成功了|终于.{0,6}(?:赢|过|出|好|完)|太棒|大功告成|下班|放假|开香槟|开心|出货了")
_TIRED = re.compile(r"困死|累死|好困|睡觉|晚安|躺平|不想上班|不想动|好累|摸鱼|摆烂")
_FOOD = re.compile(r"好吃|好香|夜宵|宵夜|奶茶|火锅|想吃|馋死|蛋糕|干饭|吃饭")
_AFFECTION = re.compile(r"贴贴|抱抱|摸摸|想你|爱你|喜欢你|亲亲|可爱捏|好可爱")
_TEASE = (
    (r"(?:你|安安).{0,5}(?:脸红|害羞|不好意思)|^脸红了", "脸红 害羞 捂脸 羞涩", "得意 平静 面无表情"),
    (r"你.{0,6}(?:摸鱼|偷懒|划水)|又在摸鱼", "无辜 探头 心虚 躺平", "冒汗 慌张 躲藏"),
    (r"你.{0,5}(?:又输|输啦|输了|嘴硬|翻车|又寄|掉段)|说好.{0,5}(?:赢|带飞)", "得意 嘴硬 自信 装傻", "委屈 大哭 瘫倒 破防"),
    (r"你.{0,3}(?:急了|生气|破防|炸毛)|别急呀", "淡定 平静 无语 装傻", "脸红 气鼓鼓 炸毛 生气"),
    (r"你.{0,6}(?:想我|喜欢我|偷偷|害羞)|夸你|你好可爱|你真可爱|你也太可爱", "得意 开心 傲娇 喜欢", "捂脸 害羞 脸红 心虚"),
    (r"(?:你|靠你|指望你).{0,5}(?:带我|带飞|来带|上吧|能行|可以吗|稳不稳)|全靠你|交给你了|包赢", "自信 得意 骄傲 加油", "心虚 冷汗 冒汗 慌张 瑟瑟发抖"),
    (r"你.{0,8}(?:不是.{0,5}说|自己说|说好的|又熬夜|又偷|自打脸)|被我发现|抓包|真香了|不许熬夜", "装傻 无辜 淡定 乖巧", "心虚 冷汗 冒汗 躲藏 探头"),
)
_TEASE_RULES = [(re.compile(pattern), lead, contrast) for pattern, lead, contrast in _TEASE]


@dataclass(frozen=True, slots=True)
class Intent:
    limit: int
    lead: tuple[str, ...] = ()
    contrast: tuple[str, ...] = ()


def group_turn(ctx: ReplyContext) -> bool:
    return bool(ctx.group_id and not ctx.extra.get("is_private"))


def declines_images(ctx: ReplyContext) -> bool:
    return bool(_NO_IMAGE.search(ctx.trigger_text))


def eligible(ctx: ReplyContext) -> bool:
    """Run before prefetch and again after the final voice and routing are known."""
    extra, text = ctx.extra, ctx.trigger_text.strip()
    decision = extra.get("decision") or {}
    if (not text or declines_images(ctx) or SOFT_BOUNDARY.search(text) or _STOP.search(text) or _SENSITIVE.search(text)
            or extra.get("suppress_optional_media") or extra.get("comfort_kind")
            or extra.get("multi_speaker_ambient") or (extra.get("_image_context") or {}).get("blocked")
            or extra.get("expression_mode") in {"listen", "comfort", "support", "light", "curious"}
            or extra.get("conversation_scene") in {"correct", "reconcile", "settle", "loss"}
            or decision.get("action") in {"close", "ignore", "clarify"} or decision.get("should_reply") is False
            or decision.get("state") == "supportive"):
        return False
    route = extra.get("routing") or {}
    if route.get("addressee_ids") and not (route.get("bot_is_addressee") or route.get("explicit_reply_to_bot")):
        return False
    if _PLACEHOLDER.fullmatch(text):
        return bool(extra.get("trigger_is_sticker") and extra.get("room_sticker_count", 0) >= 2)
    if extra.get("context_tier") == "minimal" and _ACK.fullmatch(text):
        return False
    if not _REQUEST.search(text) and (decision.get("state") == "focused" or decision.get("length") == "detailed"
                                      or re.search(r"怎么(?:做|弄|找|解决|处理|修|改|写)|求推荐|教教我|帮我(?:查|看|改|修|做)", text)):
        return False
    return True


def vague_reaction(ctx: ReplyContext) -> bool:
    return not ctx.extra.get("reply_text") and bool(_VAGUE.fullmatch(ctx.trigger_text.strip()))


def intent_for(ctx: ReplyContext, policy: MediaPreference, cap: int) -> Intent:
    """Offer alternatives for the bot's line. A contrary expression needs a specific, playful cue."""
    text, extra = ctx.trigger_text.strip(), ctx.extra
    mode = extra.get("expression_mode")
    decision = extra.get("decision") or {}
    play = bool(mode == "banter" or decision.get("state") == "playful" or _PLAY.search(text))
    exchange = bool(extra.get("room_sticker_count", 0) >= 2 or "斗图" in text)
    explicit = bool(_REQUEST.search(text))
    lead, contrast = "", ""
    if extra.get("_outfit_request"):
        # A playful reaction to being asked for a look, not another person's photo.
        lead, contrast = "害羞 捂脸 脸红 傲娇", "得意 装傻"
    elif not explicit:
        for pattern, normal, opposite in _TEASE_RULES:
            if pattern.search(text):
                lead, contrast = normal, opposite
                break
    if not lead:
        if _GREAT.search(text):
            lead = "开心 庆祝 欢呼 激动 好耶 开心激动"
        elif re.search(r"晚安|先睡|去睡|睡啦", text):
            lead = "晚安 被窝 睡觉 打哈欠 困倦"
        elif _TIRED.search(text):
            lead = "困倦 打哈欠 疲惫 躺平 睡觉 瘫倒"
        elif re.search(r"抱抱|贴贴|抱一下|抱住", text):
            lead = "拥抱 贴贴 搂抱 相拥 抱抱 害羞"
        elif re.search(r"摸摸|摸头|揉头", text):
            lead = "摸头 害羞 脸红"
        elif _AFFECTION.search(text):
            lead = "害羞 开心 可爱 脸红 贴贴"
        elif _FOOD.search(text):
            lead = "馋了 好吃 流口水 吃饭 美食"
        elif re.search(r"哈哈|笑死|笑喷|憋不住|绷不住|乐死", text):
            lead = "大笑 捂嘴 憋笑 轻笑 偷笑 笑哭"
        elif _SURPRISE.search(text):
            lead = "震惊 惊讶 疑惑 无语"
        elif play or (exchange and (extra.get("trigger_is_sticker") or "斗图" in text)):
            lead = "憋笑 搞怪 偷笑 大笑 发癫"
        elif mode == "reaction" and re.fullmatch(r"(?:啊+|诶+|噗+|喵+|草|绝了|牛啊)[~!！?？…]*", text):
            lead = "惊讶 疑惑 震惊 搞怪"
    if mode == "answer" and not (play or contrast or explicit or lead):
        return Intent(0)
    if not contrast and play and not explicit and not _GREAT.search(text) and not _TIRED.search(text):
        contrast = "无语 呆滞 面无表情" if not _SURPRISE.search(text) else "淡定 平静"
    if explicit and "斗图" not in text:
        # A specific sticker request must not be replaced with a joke on the requester.
        lead, contrast = "", ""
    limit = 3 if (play or contrast or exchange or explicit) else (2 if mode == "reaction" or lead else 1)
    if policy.frequency == "less":
        limit = min(limit, 2)
    elif policy.frequency == "more":
        limit += 1
    if mode == "reaction" and not exchange and not explicit:
        limit = min(limit, 2)
    return Intent(min(cap, limit, 3), tuple(lead.split()), tuple(contrast.split()))
