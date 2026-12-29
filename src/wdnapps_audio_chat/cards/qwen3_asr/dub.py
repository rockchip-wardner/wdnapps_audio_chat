"""配音导出（2026-11-26）。

「音频文件」/「含音轨的视频」两个来源**不再做同声传译** ⇒ 改成**导出**：

======================  ==================================================
来源                    产出
======================  ==================================================
音频文件                目标语言的**音频文件**（ASR → 翻译 → TTS）
含音轨的视频            ① 目标语言的**音频文件**
                        ② **双字幕**（原文 + 译文）烧进画面的视频文件
                        ③ ①+② 重新封装成的一个音视频文件
======================  ==================================================

文件名 = **源文件名称 + 目标语言 + 音色**，存在**工程目录的产物目录**里
（``app/uploads/qwen3_asr/dub/`` —— 宿主 ``app.core.uploads`` 给本卡
预留的可写目录）：

.. code-block:: text

    会议录音.wav      →  <工程目录>/app/uploads/qwen3_asr/dub/会议录音_zh-CN_news_female.wav
    宣传片.mp4        →  <工程目录>/app/uploads/qwen3_asr/dub/宣传片_zh-CN_news_female.wav
                       <工程目录>/app/uploads/qwen3_asr/dub/宣传片_zh-CN_news_female.mp4

⚠️ **产物为什么不再落在源文件同级目录**（2026-11-28 用户要求）
--------------------------------------------------------------

上一版把产物写进**源文件的同级目录** ⇒ 三个毛病：

1. **源目录可能是只读的**（系统目录 / 挂载的只读分区）⇒ 导出直接失败；
2. **产物散落在各处** —— 源文件在哪儿，产物就在哪儿 ⇒ 用户回头找
   不到自己生成的东西；
3. **没法统一管** —— 「占满本地磁盘」的风险管不住（这正是用户要
   「删除 / 一键清除」的原因）。

⇒ 现在统一落到**本卡自己的产物目录**（工程目录内）：一处可列、可播、
可删、可一键清空 ⇒ 磁盘占用始终看得见、管得住。

⚠️ **文件名规则没变**（``<源名>_<目标语言>_<音色>``）⇒ 同样的源 + 同样
的语言 + 同样的音色 ⇒ **同一个文件名** ⇒ 重复导出是**覆盖**，不是
无限堆积（这也是「不会占满磁盘」的一半保证）。

⚠️ **为什么「导出」而不是「同传」**
----------------------------------

同传是「边识别边播」—— 它跟**播放头**绑死（跟播放 / 不等播放），
适合麦克风这种**没有文件、没有播放头**的实时场景。而文件 / 视频源
本来就有一个**确定的成品**（整段文件）⇒ 用户要的是「处理好的文件」，
不是「边播边念」⇒ 导出更贴合需求，也更可控（可以重跑、可以挑文件播）。

⚠️ **管线与顺序**
----------------

.. code-block:: text

    音频文件:  解码 ──► ASR ──► 翻译 ──► TTS ──► 拼成一条音轨 ──► 落盘
    含音轨视频: 拆音轨 ──► ASR ──► 翻译 ──► TTS ──► 拼成一条音轨 ──► 落盘
                            └──────────── 字幕（原文 + 译文 + 时间） ──┐
    烧字幕 ──► 重新封装 ◄────────────────────────────────────────────┘

**字幕的节奏**靠的是 ASR 那一层本来就有的**逐句时间戳**
（``service.py::_tr_time_at``）—— 译文与原文是**同一句**、同一段时间
⇒ 烧出来的字幕天然跟原声对齐。

⚠️ **复用现成的机器，不另起一套**
--------------------------------

* **ASR** —— 走 ASR 卡的 :meth:`_AsrManager.transcribe_stream`（**同一套**
  增量解码 / 回看 / 断句逻辑）⇒ 页面上的「实时翻译 + 字幕实时显示」
  **照常工作**（这次识别就是那一次识别）。
* **翻译** —— 走 ASR 卡的 :class:`TranslationService`（同一套队列 / 降级 /
  质量闸）。本模块只**旁听**它的结果（:meth:`TranslationService.
  set_result_listener`），**不改动**它的行为。
* **TTS** —— 走宿主桥 :func:`app.core.audio.tts_bridge.synthesize_pcm`
  （卡片之间不直接 import）。
* **视频** —— 见 :mod:`cards.qwen3_asr.video_burn`。
"""
from __future__ import annotations

import json
import logging
import queue
import re
import shutil
import tempfile
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

LOG = logging.getLogger("qwen3_asr.dub")

#: 配音导出只对**文件类**来源有意义（麦克风没有文件可导）。
DUB_KINDS = ("audio", "video")

#: 一条字幕最短显示时长（秒）—— 太短会一闪而过。
_MIN_CUE_SEC = 0.6

# --------------------------------------------------------------------------- #
# 产物目录（2026-11-28 用户要求：产物落到**工程目录**里，不落源文件旁边）
# --------------------------------------------------------------------------- #

#: 本卡在宿主 ``app/uploads/`` 下的子目录名（**与 manifest 的
#: ``uploads_dir`` 一致** —— ``uploads/qwen3_asr``）。
#:
#: ⚠️ 用**下划线**不是连字符 —— 卡 id 是 ``qwen3-asr``，但 manifest 里
#:    声明的目录名是 ``uploads/qwen3_asr`` ⇒ 两边必须一致。
_DUB_CARD_ID = "qwen3_asr"

#: 产物目录里那个**清单**文件的名字（不是产物本身，别把它当产物列出去）。
_DUB_INDEX_NAME = "index.json"

#: 产物**总量**上限（字节）—— 超过就不让再导出。
#:
#: ⚠️ **为什么要上限**（用户原话：「防止生成的文件可能占满本地磁盘」）——
#:    产物是**用户点一次生成一次** ⇒ 没人盯着的话几十分钟就能堆几十 G
#:    ⇒ 光有「删除」按钮不够，得**在源头**拦住。
_DUB_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024      # 2 GiB

#: 产物允许的后缀（音频 + 视频）。
_DUB_ARTIFACT_EXTS = (".wav", ".mp4")


def dub_output_root() -> Path:
    """配音导出的**产物目录**（工程目录内）。

    ⚠️ **走宿主那一份**（``app.core.uploads.get_card_uploads_root``）——
       卡片**不自己拼路径**（宿主那边是唯一的真值源，且带「卡 id 合法性」
       校验与「目录不存在就建」的逻辑）。

    ⇒ 实际路径：``<宿主工程目录>/app/uploads/qwen3_asr/dub/``。

    ⚠️ ``OSError`` **不抛** —— 目录建不出来（只读 fs）时，让**第一次真的
       写文件**去报错（错误信息更贴近真正的原因）。
    """
    from app.core.uploads import get_card_uploads_root

    root = get_card_uploads_root(_DUB_CARD_ID) / "dub"
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # noqa: BLE001
        LOG.warning("dub: 产物目录建不出来（%s）: %s", root, exc)
    return root


def _format_size(n: int) -> str:
    """字节数 ⇒ 人话（KB / MB / GB）。"""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "?"
    if n < 1024:
        return "{} B".format(n)
    if n < 1024 * 1024:
        return "{:.1f} KB".format(n / 1024.0)
    if n < 1024 * 1024 * 1024:
        return "{:.1f} MB".format(n / (1024.0 * 1024))
    return "{:.2f} GB".format(n / (1024.0 * 1024 * 1024))


class DubQuotaError(Exception):
    """产物目录**已超上限** ⇒ 不让再导出（防占满磁盘）。

    ⚠️ **单独一个异常类型** —— API 层要把它映射成 **507**
    （「磁盘/配额不够」），跟 409（互斥）/ 400（参数错）/ 502（模型没起来）
    分开。
    """

#: ⚠️ **不再等页面上正在跑的识别**（2026-11-27 用户要求：严格互斥）——
#:    上一版是「等它跑完（上限 1800 s），超时才停掉它」⇒ 用户明确说
#:    **不要等** ⇒ 现在识别在跑时**直接 409**（见 :meth:`DubEngine.start`）。
#:    ⇒ 那个「等待上限」常量已删除。

#: **等本机的 TTS 实例就绪**最多等多久（秒）。
#: ⚠️ TTS 加载实测 ~22 s ⇒ 180 s 足够从零起一个。
#: ⇒ 超时了**不放弃**（继续往下走）⇒ 在 ``warnings`` 里说清楚。
#: ⚠️⚠️ **绝不借对端的算力**（2026-12-01 用户定案）⇒ ``TtsSession`` 现在
#: 用 ``include_remote=False`` 解析 ⇒ 本机没有就是**没有**
#: ⇒ 超时之后合成会报「功能未启用」，**不会**悄悄把活甩给对端板子。
_DUB_WAIT_LOCAL_TTS_SEC = 180.0

#: ⚠️ **合成消费者线程的上限**（2026-12-01，O1）—— 安全阀。
#:
#: ⇒ 同卡 2 份的加速比**估** ~1.21×（不是 2 卡并行的 1.85× —— 同卡要抢
#:   带宽与内存带宽）；再往上（第 3 份）收益很小
#:   ⇒ 2~3 份足够 ⇒ 上限给 4（够用，且不会因为池子异常膨胀而失控）。
#: ⚠️ **本板实测：第 2 份根本起不来**（RK182X 的 DDR 碎片 ⇒
#:   ``MODEL_SETUP fail``）⇒ 真机始终跑的是**单份串行**
#:   ⇒ 这个上限只是个安全阀。
_DUB_MAX_TTS_CONSUMERS = 4

#: **超长的句要切到多长**（字符）—— 2026-12-01 用户拍板（方案 A+C，cap=30）。
#:
#: ⚠️ **为什么是 30**（真机《圆桌派》中间 3 分钟实测，31 句）：
#:
#: ==============  =====  ======  =====  =======
#: 切法            段数   中位字   最长   >40 字
#: ==============  =====  ======  =====  =======
#: 现状（只切句末）   31     18    **120**    8
#: cap=20           62     15     32      0
#: **cap=30**      **53**  **18**  **37**  **0**
#: cap=40           43     20     39      0
#: ==============  =====  ======  =====  =======
#:
#: ⇒ 30 字是甜点：>40 字的句归零、段数只 +22。
#:
#: ⚠️ **代价可控**：实测 TTS 的**每句固定开销 ≈ 0**（回归截距 −0.05 s、
#: R²=0.981）⇒ 切细**几乎不增加音频长度** ⇒ 全局变速比几乎不变
#: ⇒ 「与原生等长」不受影响。
_DUB_SOFT_SPLIT_CHARS = 30

#: ⚠️ **多短的句子算「小句」**（2026-12-01，O3）—— 短于这个字数的句子
#: 会被**并进下一句**。
#:
#: ⚠️ **为什么是 10**（实测 3 分钟片子，47 句）——
#: * 真机实测**每句固定开销 0.44~0.50 s**（墙钟 − 音频时长）⇒ 句数就是钱；
#: * 短句（<10 字）合成出来只有 1~2 s ⇒ **光开销就占一半** ⇒ 最该并；
#: * 再往上并（>10 字）⇒ 落位/变速的粒度变粗 ⇒ 字幕漂移变大
#:   ⇒ 用户抱怨过的「字幕对不上」会回来。
#:
#: ⇒ **只并碎片** ⇒ 实测 **47 句 → 42 句** ⇒ 端到端
#: **225.15 s → 213.27 s（−11.9 s / −5.3%）**，原文一个字没丢。
_DUB_MERGE_SHORT_CHARS = 10

#: 文件名里不安全的字符（换掉，别让用户拿到一个建不出来的路径）。
_UNSAFE_NAME = re.compile(r"[^\w一-鿿.\-]+")


# --------------------------------------------------------------------------- #
# 「这句到底翻出来没有」的判据（2026-11-30）
# --------------------------------------------------------------------------- #
#
# ⚠️⚠️ **为什么导出要单独判一次**（实测 2026-11-30，用户报「导出成英文，
# 结果还有中文」）：
#
# * 翻译**失败**时，后端广播的 ``text`` 是**原文**（这样界面能显示
#   「原文（未翻译）」）⇒ 只判「译文非空」就会把**原文当译文**；
# * 「源语 == 目标语」时后端**透传**（不浪费推理）⇒ 译文也是原文 ——
#   在「源语≠目标语」的导出里，那同样是**假的译文**。
#
# ⇒ 真机实测（《圆桌派》EP01 导出成英文，1424 句）：
#   **62 句（4.3%）**的「英文译文」就是中文原文 ⇒ 画面上「英文」那行显示
#   中文、英文音色把中文念出来。另有 **13 句**是「只有标点」的碎片。
#
# ⇒ 所以导出这条路上，**「没翻出来」必须显式标出来**，不许冒充译文。

def _norm_text(text: str) -> str:
    """比两段文字「是不是同一句」用的口径（忽略空白与标点差异）。"""
    return "".join((text or "").split())


def _has_content(text: str) -> bool:
    """这段文字**有没有值得翻 / 值得念的内容**（字母 / 汉字 / 数字）。

    ⚠️ 与翻译服务的**批次缓存**同一个口径（``translation.py::_remember``）
    ⇒ 「只有标点」的碎片不进导出（TTS 会去念「。」）。
    """
    return any(ch.isalnum() for ch in (text or ""))


def _lang_pair(job: "DubJob") -> tuple:
    """(源语, 目标语) —— 归一成 provider 的语言 key（认不出就是空串）。"""
    try:
        from app.core.translate.npu_provider import normalize_language
        return (normalize_language(job.source_lang or ""),
                normalize_language(job.target_lang or ""))
    except Exception:  # noqa: BLE001 —— 宿主那边认不出就按原样比
        return ((job.source_lang or "").strip(),
                (job.target_lang or "").strip())


def _is_real_translation(orig: str, trans: str, status: str,
                         src: str, tgt: str) -> bool:
    """这句「译文」是不是**真的翻成了目标语言**。

    ⚠️ **三条判据（缺一不可）**：

    ① ``status`` 必须是 ``done``（``skipped`` 只在「同语种」时才算数）；
    ② **同语种**导出（**按文种校正后**的源语 == 目标语）⇒ ``译文 == 原文``
       是**应该的**（透传，不浪费推理）⇒ 算数；
    ③ **跨语种**导出 ⇒ 译文**不能和原文一样**（一样 = 没翻出来）。

    ⚠️ **源语要按「文种」校正**（``resolve_source_language``）—— ASR 偶尔把
    中文判成 English（实测《圆桌派》**46/1015 轮**）⇒ **不校正就会**把
    「源语==目标语」当成同语种 ⇒ 把**中文原文**当成合法的英文译文放过去。

    ⚠️ **认不出源语**（``src`` 为空）时**只按 status 判** —— 宁可放过，
    也不能把正常的译文误杀。
    """
    if status not in ("done", "skipped"):
        return False
    if not src or not tgt:
        return True          # 认不出语言 ⇒ 只信 status
    try:
        from app.core.translate.npu_provider import resolve_source_language
        src_eff = resolve_source_language(orig or "", src, tgt)
    except Exception:  # noqa: BLE001 —— 校正失败就按原源语比
        src_eff = src
    if src_eff == tgt:
        return True          # 真的是同语种（透传合理）
    return _norm_text(trans) != _norm_text(orig)


def sanitize_name(part: str, fallback: str = "x") -> str:
    """把一段文字变成能安全进文件名的片段。"""
    s = _UNSAFE_NAME.sub("_", (part or "").strip()).strip("._")
    return s or fallback


def _judge_sentence(src: str, tgt: str, *, orig: str, trans: str,
                    status: str, start_sec: float, end_sec: float
                    ) -> Tuple[Optional["DubSentence"], bool, bool]:
    """判一句「翻译结果」**能不能进导出** ⇒ 返回 ``(句子, 要不要合成, 没翻出来?)``。

    ⚠️⚠️ **为什么必须是**一个**函数**（2026-12-01 流水线的硬要求）——
    导出改成「**边翻边合成**」之后，一句译文**一到达**就要决定
    「要不要送去 TTS」⇒ 这时**还没跑完整段** ⇒ 不能等最后再统一筛。

    ⇒ 若「早合成」用的判据和「最终列表」用的判据**不是同一份** ⇒
    会出两类错：
    ① **没翻出来的句子被念出来**（翻译失败时后端广播的 ``text`` 是
       **原文** ⇒ 英文音色把中文念出来 —— 用户报「导出成英文却还有
       中文」的**声音那一半**）；
    ② 字幕里有的句子**没有配音**（或者反过来）⇒ 落位整体错位。

    ⇒ 所以两条路（**早合成** / **最终列表**）**都调这一个函数**。

    返回值：

    * ``句子 is None`` ⇒ **整句丢掉**（不进字幕、不进配音）；
    * ``要不要合成 = False`` 且句子不是 None ⇒ **留在字幕里、但没有配音**
      （就是「没翻出来」那几句：只有原文那行）。
    """
    trans = (trans or "").strip()
    if not trans:
        return None, False, False
    try:
        start = float(start_sec)
        end = float(end_sec)
    except (TypeError, ValueError):
        return None, False, False
    if start < 0:
        return None, False, False
    if end <= start:
        end = start + _MIN_CUE_SEC
    # ⚠️ **只有标点的碎片不进导出**（同批次缓存的口径）⇒ TTS 不会去念「。」
    if not _has_content(trans):
        return None, False, False
    s = DubSentence(orig=(orig or "").strip(), trans=trans,
                    start_sec=start, end_sec=end, status=(status or "done"))
    # ⚠️⚠️ **「没翻出来」不许冒充译文**（2026-11-30 修）
    if not _is_real_translation(s.orig, trans, s.status, src, tgt):
        s.trans = ""
        return s, False, True
    return s, True, False


def _fmt_timings(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """把 ``job.timings`` 整成**能 JSON 化**的样子。

    ⚠️ 里面既有**标量**（各阶段秒数）也有**列表**（``tts_per_sentence``
    的逐句明细）⇒ 不能一律 ``round(float(v), 3)``（列表会炸）。
    """
    out: Dict[str, Any] = {}
    for k, v in (raw or {}).items():
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, (int, float)):
            out[k] = round(float(v), 3)
        elif isinstance(v, list):
            out[k] = v
        elif isinstance(v, dict):
            out[k] = _fmt_timings(v)
        else:
            out[k] = str(v)
    return out


class DubBusyError(Exception):
    """配音导出**起不来**：页面上**有识别在跑**（严格互斥）。

    ⚠️ **单独一个异常类型**（2026-11-27）—— 不要继承 ``ValueError`` /
    ``RuntimeError``：API 层要把它单独映射成 **409**（跟「参数错了」
    的 400、「模型没起来」的 502 分开）。

    ⚠️⚠️ **别把这个类插在 ``@dataclass`` 和 ``class DubSentence`` 之间**
    （踩到过一次）—— 装饰器会**贴到上一个类**上 ⇒ ``DubBusyError`` 变成
    dataclass（``__init__() takes 1 positional argument``）⇒ 409 变成 500；
    而 ``DubSentence`` **没了装饰器** ⇒ ``DubSentence() takes no arguments``
    ⇒ 导出作业全挂。
    """


@dataclass
class DubSentence:
    """一句（原文 + 译文 + 时间）。"""

    orig: str
    trans: str
    start_sec: float
    end_sec: float
    status: str = "done"
    #: **这一句用的变速比**（1.0 = 没变速）。
    #:
    #: ⚠️ **2026-11-30 改**（用户实测判定「逐句变速没法听」⇒ 改成
    #: **全局统一变速**）—— 现在**所有句子的这个值都一样** ⇒ 它就是
    #: 「**语速全程一致**（固定节奏）」的证据。
    #:
    #: ⇒ 上一版这里是「每句各自的比值」（0.48~3.50 忽快忽慢）⇒ 已废弃。
    tempo: float = 1.0
    #: **这一句比原句晚了多久才开始念**（秒）。
    #:
    #: ⚠️ **2026-11-30 加** —— 全局变速之后，每句仍然**钉在原句的起点**
    #: ⇒ 正常情况下这个值是 **0**；只有当上一句**念不完自己的窗口**
    #: （碎片句、或原声那句特别短）时，这一句才会被**往后挤**。
    #:
    #: ⇒ 它是「**落位准不准**」的证据：页面和回归都拿它断言。
    drift_sec: float = 0.0
    #: **这句配音在音轨上的实际起止**（与 ``start_sec``/``end_sec`` **同一
    #: 时基**：音轨相对时间）。
    #:
    #: ⚠️ 没译文的句子 ⇒ 这两个都是 0。
    dub_start_sec: float = 0.0
    dub_end_sec: float = 0.0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "orig": self.orig,
            "trans": self.trans,
            "start_sec": round(float(self.start_sec), 3),
            "end_sec": round(float(self.end_sec), 3),
            "status": self.status,
            "tempo": round(float(self.tempo), 3),
            "drift_sec": round(float(self.drift_sec), 3),
            "dub_start_sec": round(float(self.dub_start_sec), 3),
            "dub_end_sec": round(float(self.dub_end_sec), 3),
        }


@dataclass
class DubJob:
    """一次配音导出的作业。"""

    id: str
    kind: str                       # "audio" / "video"
    source_path: str
    source_name: str
    target_lang: str
    ref_speaker: str = ""
    tts_model_id: str = ""
    state: str = "pending"          # pending/running/done/error/stopped
    phase: str = ""                 # 人话状态（「识别中」…）
    progress: float = 0.0           # 0..1
    message: str = ""
    error: str = ""
    #: **源语言**（识别出来的那个语种，如 "English"）—— 结果面板要标
    #: 「源语言 → 导出语言」⇒ 没有它就只标得出导出语言那一头。
    source_lang: str = ""
    #: **源媒体时长**（秒）—— 页面那条完成信息里的「音频 15.1 s」。
    #:
    #: ⚠️ **音频 = 文件时长，视频 = 音轨时长**（见 :meth:`_run` 里的
    #:    ``_dur``）⇒ 与识别那条「音频 15.1 s」是同一个口径。
    duration_sec: float = 0.0
    sentences: List[DubSentence] = field(default_factory=list)
    audio_path: str = ""
    video_path: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    warnings: List[str] = field(default_factory=list)
    #: **各阶段耗时**（秒）—— 导出慢的时候**要看这个**才知道慢在哪。
    #:
    #: ⚠️ **为什么要有**（2026-12-01 用户报「3 分钟的含音轨视频配音导出
    #:    耗时很久」）—— 原来这条链路上只有一句 ``phase``（「合成语音中」），
    #:    用户只能看到「卡在合成」⇒ 到底是**合成慢**、**识别慢**、还是
    #:    **封装慢**，**分不出来**。
    #:
    #: ⇒ 现在每个阶段都记一份**墙钟秒数**（含 TTS 的「每句固定开销」）。
    timings: Dict[str, float] = field(default_factory=dict)
    #: **主事件循环**（API 层是 async ⇒ 起作业时就有）。
    #:
    #: ⚠️ 译文要广播给 WS 订阅者，而订阅队列属于主循环 ⇒ 识别线程必须
    #: 知道**主循环是哪个**。⇒ 在 :meth:`DubEngine.start`（跑在主循环上）
    #: 抓下来，识别线程直接用。
    loop: Any = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "source_path": self.source_path,
            "source_name": self.source_name,
            "target_lang": self.target_lang,
            "ref_speaker": self.ref_speaker,
            "state": self.state,
            "phase": self.phase,
            "progress": round(float(self.progress), 4),
            "message": self.message,
            "error": self.error,
            "source_lang": self.source_lang,
            "duration_sec": round(float(self.duration_sec or 0.0), 2),
            "sentences": [s.as_dict() for s in self.sentences],
            "audio_path": self.audio_path,
            "video_path": self.video_path,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "warnings": list(self.warnings),
            "timings": _fmt_timings(self.timings),
        }


class DubArtifactStore:
    """配音导出**产物的清单**（落盘 JSON ⇒ **重启不消失**）。

    ⚠️ **为什么要有清单**（2026-11-28 用户要求：「做成可以下拉的列表，
       重启不消失」）—— 上一版是**扫源文件同级目录**找 ``<源名>_*``：
    文件确实还在盘上，但① 清单是「扫出来的」，源文件换了就再也列不出来；
    ② 目录里**混着用户的其它文件**（扫不出哪些是产物）；③ **重启后**
    页面拉不到任何东西（列表依赖当前的源路径）。

    ⇒ 现在：**产物目录是本卡专属的**（``app/uploads/qwen3_asr/dub/``）⇒
    目录里**只有**产物 ⇒ 可以放心列、放心删、放心一键清空。

    ⚠️ **清单与磁盘互为兜底**（:meth:`list`）：
    * 清单里有、盘上没了 ⇒ **从清单里去掉**（文件被用户手工删了）；
    * 盘上有、清单里没有 ⇒ **补进清单**（老版本产物 / 清单丢了 /
      用户把文件拷进来）⇒ **不会有「看不见的产物」**。

    ⚠️ **写清单要原子**（先写临时文件再 ``replace``）—— 断电 / 进程被
       杀 ⇒ 清单不会写成半截 JSON（半截 ⇒ 读不出来 ⇒ 产物全成了
       「孤儿」）。
    """

    def __init__(self, root: Optional[Path] = None) -> None:
        self._root = root
        self._lock = threading.RLock()
        self._items: Dict[str, Dict[str, Any]] = {}
        self._loaded = False

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    @property
    def root(self) -> Path:
        """产物目录（**每次现取** —— 目录可能被配置改掉）。"""
        if self._root is not None:
            return self._root
        return dub_output_root()

    @property
    def index_path(self) -> Path:
        return self.root / _DUB_INDEX_NAME

    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        raw = ""
        try:
            raw = self.index_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            LOG.info("dub: 读不到产物清单（%s）⇒ 稍后按磁盘重建", exc)
            return
        try:
            data = json.loads(raw or "{}")
        except ValueError as exc:
            LOG.warning("dub: 产物清单是坏 JSON（%s）⇒ 按磁盘重建", exc)
            return
        items = (data or {}).get("items")
        if not isinstance(items, list):
            return
        for it in items:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            self._items[name] = dict(it)

    def _save_locked(self) -> None:
        payload = {
            "version": 1,
            "updated_at": time.time(),
            "items": list(self._items.values()),
        }
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.root / (_DUB_INDEX_NAME + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self.index_path)
        except OSError as exc:
            LOG.warning("dub: 产物清单写不下去（%s）: %s", self.index_path, exc)

    def _safe_path(self, artifact_id: str) -> Optional[Path]:
        """把**产物 id**（= 文件名）解析成目录内的真实路径。

        ⚠️ **必须是目录里的一个裸文件名** —— 不许带 ``/``、不许是
        ``..``、不许越界 ⇒ 这套端点**没有鉴权** ⇒ 不能让它变成
        「任意文件删除」的口子。
        """
        name = str(artifact_id or "").strip()
        if not name or name in (".", ".."):
            return None
        if "/" in name or "\\" in name or "\x00" in name:
            return None
        if name == _DUB_INDEX_NAME:
            return None
        root = self.root
        try:
            p = (root / name).resolve(strict=False)
        except (OSError, RuntimeError):
            return None
        try:
            if not p.is_relative_to(root.resolve(strict=False)):
                return None
        except (AttributeError, ValueError):  # pragma: no cover
            if not str(p).startswith(str(root)):
                return None
        return p

    # ------------------------------------------------------------------ #
    # 对外
    # ------------------------------------------------------------------ #
    def list(self) -> List[Dict[str, Any]]:
        """列出**全部**产物（新的在前）+ 和磁盘对账。"""
        with self._lock:
            self._load_locked()
            root = self.root
            on_disk: Dict[str, Path] = {}
            try:
                for p in root.iterdir():
                    if not p.is_file():
                        continue
                    if p.name == _DUB_INDEX_NAME:
                        continue
                    if p.suffix.lower() not in _DUB_ARTIFACT_EXTS:
                        continue
                    on_disk[p.name] = p
            except OSError as exc:
                LOG.debug("dub: 扫产物目录失败（%s）: %s", root, exc)

            dirty = False
            # 清单里有、盘上没了 ⇒ 去掉
            for name in list(self._items.keys()):
                if name not in on_disk:
                    self._items.pop(name, None)
                    dirty = True
            # 盘上有、清单里没有 ⇒ 补进去
            for name, p in on_disk.items():
                if name in self._items:
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                self._items[name] = {
                    "name": name,
                    "kind": "video" if p.suffix.lower() == ".mp4" else "audio",
                    "size": int(st.st_size),
                    "created_at": float(st.st_mtime),
                    "source_name": "",
                    "target_lang": "",
                    "voice": "",
                    "duration_sec": 0.0,
                    "orphan": True,
                }
                dirty = True
            # 大小 / 时间刷新（用户可能手工改过文件）
            for name, p in on_disk.items():
                it = self._items.get(name)
                if it is None:
                    continue
                try:
                    size = int(p.stat().st_size)
                except OSError:
                    continue
                if it.get("size") != size:
                    it["size"] = size
                    dirty = True
            if dirty:
                self._save_locked()

            out: List[Dict[str, Any]] = []
            for it in self._items.values():
                item = dict(it)
                item["id"] = item.get("name") or ""
                item["path"] = str(root / item["id"])
                item["size_text"] = _format_size(item.get("size") or 0)
                item["url"] = "/api/qwen3-asr/dub/files/{}/raw".format(
                    _urlquote(item["id"]))
                out.append(item)
            out.sort(key=lambda it: (float(it.get("created_at") or 0.0),
                                     it.get("id") or ""), reverse=True)
            return out

    def total_size(self) -> int:
        """产物**总量**（字节）—— 用于「占满磁盘」的提示。"""
        return int(sum(int(it.get("size") or 0) for it in self.list()))

    def register(self, path: Path, *, kind: str = "audio",
                 source_name: str = "", target_lang: str = "",
                 voice: str = "", duration_sec: float = 0.0) -> Dict[str, Any]:
        """登记一个产物（导出成功后调用）。"""
        p = Path(path)
        with self._lock:
            self._load_locked()
            try:
                st = p.stat()
                size = int(st.st_size)
                mtime = float(st.st_mtime)
            except OSError:
                size, mtime = 0, time.time()
            item = {
                "name": p.name,
                "kind": kind or ("video" if p.suffix.lower() == ".mp4" else "audio"),
                "size": size,
                "created_at": time.time(),
                "mtime": mtime,
                "source_name": source_name or "",
                "target_lang": target_lang or "",
                "voice": voice or "",
                "duration_sec": round(float(duration_sec or 0.0), 2),
            }
            self._items[p.name] = item
            self._save_locked()
            return dict(item)

    def delete(self, artifact_id: str) -> bool:
        """删掉一个产物（文件 + 清单）。"""
        p = self._safe_path(artifact_id)
        if p is None:
            return False
        with self._lock:
            self._load_locked()
            existed = False
            try:
                if p.is_file():
                    p.unlink()
                    existed = True
            except OSError as exc:
                LOG.warning("dub: 删不掉产物 %s（%s）: %s", p, exc, exc)
                return False
            if self._items.pop(p.name, None) is not None:
                existed = True
            self._save_locked()
            return existed

    def clear(self) -> Dict[str, Any]:
        """**一键清空**：删掉目录里所有产物 + 清掉清单。"""
        removed = 0
        freed = 0
        with self._lock:
            self._load_locked()
            root = self.root
            try:
                for p in list(root.iterdir()):
                    if not p.is_file():
                        continue
                    if p.name == _DUB_INDEX_NAME:
                        continue
                    if p.suffix.lower() not in _DUB_ARTIFACT_EXTS:
                        continue
                    try:
                        freed += int(p.stat().st_size)
                        p.unlink()
                        removed += 1
                    except OSError as exc:
                        LOG.warning("dub: 清空时删不掉 %s（%s）", p, exc)
            except OSError as exc:
                LOG.warning("dub: 清空产物目录失败（%s）: %s", root, exc)
            had = len(self._items)
            self._items.clear()
            self._save_locked()
        return {"removed": max(removed, had), "freed": freed}

    def path_of(self, artifact_id: str) -> Optional[Path]:
        """产物 id ⇒ 真实路径（**只在目录内**；不在就 None）。"""
        p = self._safe_path(artifact_id)
        if p is None:
            return None
        try:
            if not p.is_file():
                return None
        except OSError:
            return None
        return p


def write_wav(path: Path, pcm: bytes, sample_rate: int) -> Path:
    """float32 单声道 PCM ⇒ 16-bit WAV 文件。"""
    import numpy as np

    arr = np.frombuffer(pcm, dtype="<f4")
    if arr.size == 0:
        raise ValueError("没有音频可写")
    clipped = np.clip(arr, -1.0, 1.0)
    s16 = (clipped * 32767.0).astype("<i2")
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(s16.tobytes())
    return path


def split_audio_track(video: Path, out_wav: Path) -> Tuple[float, float]:
    """把视频里的**音轨**抽出来落成 WAV。

    返回 ``(origin_sec, duration_sec)``：

    * ``origin_sec`` —— **音轨在容器里的起点**（秒）。字幕按**音轨相对
      时间**算 ⇒ 烧进画面时要加上它才是**容器时间**（否则音轨晚于画面
      起点的文件，字幕会整体提前）。
    * ``duration_sec`` —— 音轨时长。
    """
    import av
    import numpy as np

    container = av.open(str(video), timeout=(3.0, 10.0))
    try:
        streams = list(container.streams.audio)
        if not streams:
            raise ValueError("这个视频里没有音轨")
        stream = streams[0]
        rate = int(getattr(stream, "rate", 0) or 0) or 48000
        origin = 0.0
        st = getattr(stream, "start_time", None)
        tb = getattr(stream, "time_base", None)
        if st is not None and tb is not None:
            try:
                origin = float(st * tb)
            except Exception:  # noqa: BLE001
                origin = 0.0

        resampler = av.AudioResampler(format="fltp", layout="mono")
        # ⚠️⚠️ **边解边写，不要攒在内存里**（2026-11-30 修）——
        #
        # 原来是把**整条音轨**的帧全塞进 ``chunks``，最后再
        # ``np.concatenate`` 一次 ⇒ **峰值 = 两份全量**。
        #
        # ⇒ 98 分钟 × 48 kHz × float32 = **1.1 GB/份** ⇒ 峰值 **2.3 GB**
        # ⇒ 8 GB 的板子上**直接把 Web 服务 OOM 掉**（实测 2026-11-30：
        # ``Out of memory: Killed process (uvicorn) anon-rss 4368896kB``
        # ⇒ 导出作业连 ASR 都没跑完就没了）。
        #
        # ⇒ 现在：每解一帧就**立刻**写进 WAV ⇒ 内存**平的**（一帧的量级）。
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        total = 0
        with wave.open(str(out_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)

            def _write(items: Any) -> None:
                nonlocal total
                for item in (items if isinstance(items, list) else [items]):
                    if item is None:
                        continue
                    arr = item.to_ndarray().reshape(-1)
                    if arr.size == 0:
                        continue
                    wf.writeframes((np.clip(arr, -1.0, 1.0) * 32767.0)
                                   .astype("<i2").tobytes())
                    total += int(arr.size)

            for frame in container.decode(audio=0):
                _write(resampler.resample(frame))
            try:
                _write(resampler.resample(None))
            except Exception:  # noqa: BLE001
                pass
        if total <= 0:
            raise ValueError("音轨解出来是空的")
        return origin, total / float(max(1, rate))
    finally:
        try:
            container.close()
        except Exception:  # noqa: BLE001
            pass


def _wav_duration_sec(path: Path) -> float:
    """WAV 文件的**时长**（秒）—— 读文件头，不解码。

    ⚠️ **别拿 ``len(pcm) / sample_rate`` 算** —— ``pcm`` 是**字节数**
    （float32 = 4 字节/采样）⇒ 那样算出来是真实时长的 **4 倍**（踩过）。
    """
    try:
        with wave.open(str(path), "rb") as wf:
            return float(wf.getnframes()) / float(max(1, wf.getframerate()))
    except Exception:  # noqa: BLE001 — 读不到就当没有
        return 0.0


def _media_duration_sec(path: Path) -> float:
    """媒体的**时长**（秒）—— 只读容器头，不解码。

    ⚠️ 用它做「复用的结果覆盖了整段吗」的判据（见
    :meth:`DubEngine._reuse_page_result`）。
    """
    try:
        import av
        c = av.open(str(path), timeout=(5.0, 10.0))
        try:
            dur = float(c.duration or 0.0) / 1_000_000.0
            if dur > 0:
                return dur
            # 有些容器没有 duration ⇒ 用最长那条流
            best = 0.0
            for st in c.streams:
                if st.duration and st.time_base:
                    best = max(best, float(st.duration) * float(st.time_base))
            return best
        finally:
            c.close()
    except Exception:  # noqa: BLE001 — 读不到时长就当没有（不拦复用）
        return 0.0


def _trim_silence(arr, rate: int, thresh_db: float = -45.0,
                  margin_ms: int = 25):
    """裁掉一段 TTS 音频**首尾**的静音。

    ⚠️ **TTS 模型自己会在每段前面垫一段静音**（实测 ~0.45 s）⇒
    「按原句时间戳落位」之后，听感上配音会比字幕**慢半拍** ⇒
    裁掉首尾静音，首尾各留 ``margin_ms`` 的余量（别把气声/辅音削掉）。

    只裁**首尾**，中间的停顿保留（那是自然的呼吸）。
    """
    import numpy as np

    if arr is None or len(arr) == 0:
        return arr
    peak = float(np.abs(arr).max())
    if peak <= 1e-6:
        return arr
    thr = peak * (10.0 ** (thresh_db / 20.0))
    loud = np.abs(arr) >= thr
    nz = np.nonzero(loud)[0]
    if nz.size == 0:
        return arr
    margin = int(rate * margin_ms / 1000.0)
    start = max(0, int(nz[0]) - margin)
    end = min(len(arr), int(nz[-1]) + margin)
    return arr[start:end]


class _DubTtsStage:
    """「翻译 → 合成」的**流水线段**（2026-12-01）。

    ⚠️ **为什么要有它**（真机实测：3 分钟含音轨视频 ⇒ 266 s）：
    导出原来是**严格串行**的 —— ASR+翻译**全部跑完**（46.7 s）才开 TTS
    （191.2 s）⇒ 46.7 s 那段**纯等待**。

    ⇒ 而 **ASR+翻译在 npu0、TTS 在 npu1** ⇒ **两张不同的卡天然不争抢
    算力** ⇒ 只要**边翻边合成**，那 46.7 s 就能被**完全藏进** TTS 里
    ⇒ **零资源代价**（不用多起模型、不用卸载任何东西）。

    ⇒ 用法：

    1. ``start()`` —— 起后台线程；
    2. ``submit(seq, text, orig_start, orig_end)`` —— 翻译回调里**逐句**提交；
    3. ``close()`` + ``join()`` —— ASR 结束后等队列排空；
    4. ``items`` —— 合成好的 PCM（按 seq 索引）。

    ⚠️ **为什么合成在后台线程、而不是回调里直接做**：
    翻译服务的回调跑在**它自己的线程**上 ⇒ 在回调里同步合成 ⇒
    **翻译队列被堵住** ⇒ 后面的句子出不来 ⇒ 反而更慢。
    ⇒ 所以是「回调只投递、后台线程消费」。

    ⚠️⚠️ **一个 session 同时只能有一个推理在飞**（``LLMRPCSession`` 的
    RPC 执行器是 ``ThreadPoolExecutor(max_workers=1)``）⇒ **单个 worker
    进程**上的合成仍是**串行**的。

    ⇒ **O1（2026-12-01）：并行靠「多个 worker 进程」，不靠多线程。**
    同一个模型可以在**同一张卡**上跑多份（``max_replicas_per_card``），
    每份 = 一个独立 worker = **独立的 NPU 上下文** ⇒ 真能并行。
    ⇒ 这里按**会话池长度**开**多个消费线程**，每个线程**绑一份** worker。
    ⇒ 同卡 2 份的加速比**估** ~**1.21×**（不是 2 卡并行的 1.85× —— 同卡要抢
    带宽与内存带宽）。
    ⚠️⚠️ **本板实测：第 2 份起不来**（RK182X DDR 碎片 ⇒
    ``MODEL_SETUP fail``）⇒ 导出侧**失败即熔断**（试一次就不再试）
    ⇒ 这里真机跑的始终是**单份串行**。
    """

    def __init__(self, engine: "DubEngine", job: "DubJob",
                 tts_lang: str,
                 progress_cb: Optional[Any] = None) -> None:
        self._engine = engine
        self._job = job
        self._tts_lang = tts_lang or ""
        self._q: "queue.Queue" = queue.Queue()
        self._lock = threading.Lock()
        #: seq → ``(原句起点, 原句终点, 自然时长, arr)``
        self._items: Dict[int, Tuple[float, float, float, Any]] = {}
        #: **合成过的句数**（进度用）。
        self._done = 0
        #: ⚠️ **投递过的句数**（进度用）—— 合成段要显示「已合成 N/M 句」⇒
        #: 分母 = **投递总数**，不是识别出的总句数（有些句子没译文 ⇒
        #: 根本不合成 ⇒ 不该算进分母）。
        self._submitted = 0
        #: ⚠️ **生产者**投递完了没 —— **进度回调只在它结束后才发**
        #: （没结束时总数还在涨 ⇒ 分母不稳定 ⇒ 进度会来回跳）。
        self._producer_done = False
        #: ⚠️ **进度回调**（2026-12-01）—— ``cb(done, total)``。
        #: ⇒ 排空阶段（~190 s）页面上的进度条**不再是死数字**。
        self._progress_cb = progress_cb
        #: **合成真正在跑的时间**（秒）—— 队列空等的时间不算。
        self._busy_sec = 0.0
        #: **队列空等的时间**（秒）—— 翻译还没产出下一句时的等待。
        self._idle_sec = 0.0
        #: **采样率**（TTS 给的）。
        self._rate = 24000
        #: 消费线程撞到的**异常**（要抛回主线程 ⇒ 作业失败）。
        self._error: Optional[BaseException] = None
        self._closed = False
        #: ⚠️⚠️ **消费线程列表**（2026-12-01，O1）—— 原来是**一个**
        #: ``self._thread``；现在按**会话池长度**开**多个** ⇒ 并行合成。
        self._threads: List[threading.Thread] = []
        #: ⚠️⚠️ **本机 TTS 会话池**（O1）—— 每个元素是一个**绑定到某个
        #: worker** 的 ``TtsSession``。
        #: ⇒ **只增不减** ⇒ 已分配的「线程 ↔ worker」对应关系**不变**
        #: ⇒ 线程 i 永远用 ``self._pool[i]``。
        self._pool: List[Any] = []
        #: ⚠️ **正在合成的线程数**（算「墙钟忙碌时间」用）。
        self._active = 0
        #: ⚠️ **墙钟忙碌时间**（秒）——「至少有一个线程在合成」的那段。
        #: ⇒ 与 ``_busy_sec``（各线程耗时**之和**）**不是一回事**：
        #:    N 个线程并行时，``_busy_sec`` 会**大于**墙钟时间。
        self._wall_busy_sec = 0.0
        #: ⚠️ **墙钟忙碌的起点**（``_active`` 从 0 变 1 的那一刻）。
        self._busy_since = 0.0
        #: 时间戳（算重叠用）。
        self._started_at = 0.0
        self._first_task_at = 0.0
        self._last_task_at = 0.0
        self._finished_at = 0.0
        #: **生产者**（ASR+翻译）投递完的那一刻。
        self._producer_done_at = 0.0
        #: **生产者**跑多久（秒）—— 用来算「比串行省了多少」。
        self._producer_sec = 0.0
        #: ⚠️ **本机 TTS 等过了没**（只等一次）—— 2026-12-01（O1）起
        #: 「等」这件事由**消费者 0** 在 ``_acquire_session()`` 里做 ⇒
        #: 这个标志**不再用于跳过等待**，只留作**可观测状态**。
        self._tts_ready = False
        #: **等本机 TTS 就绪**花了多久（秒）。
        self._wait_sec = 0.0

    # ------------------------------------------------------------------ #
    # 对外
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        """起后台消费线程（**第一个**）。

        ⚠️⚠️ **为什么只起一个**（O1）—— 第 2 份 TTS 是**导出启动时**在
        **后台**拉起来的（要 ~30 s 才加载完）⇒ 一开始**只有 1 份**就绪。
        ⇒ 第 1 个线程跑起来之后，每次干完一件事就问一次「池子长大了
        吗」⇒ 长大了就**加线程** ⇒ **不用**在这里等第 2 份加载完。
        """
        self._started_at = time.time()
        with self._lock:
            th = threading.Thread(
                target=self._worker, args=(0,),
                name="dub-tts-stage-0", daemon=True)
            self._threads.append(th)
            # ⚠️ **在锁内 start** ⇒ ``join()`` 拿到的线程**一定已启动**
            #    （没启动就 join 会抛 RuntimeError）。
            th.start()

    def submit(self, seq: int, text: str,
               orig_start: float, orig_end: float) -> None:
        """投递一句要合成的译文（**不阻塞**）。"""
        text = (text or "").strip()
        if not text:
            return
        with self._lock:
            self._submitted += 1
        self._q.put((int(seq), text, float(orig_start), float(orig_end)))

    def close(self) -> None:
        """不再接新活（**每个消费者一个哨兵** ⇒ 已投递的都会做完）。"""
        with self._lock:
            self._closed = True
            n = len(self._threads)
        # ⚠️ **哨兵数 = 消费者数**（O1）—— 原来只有一个消费者 ⇒ 一个哨兵；
        #    现在多个 ⇒ 每个消费者一个 ⇒ 谁拿哨兵谁退出。
        for _ in range(max(1, n)):
            self._q.put(None)

    def mark_producer_done(self, producer_sec: float = 0.0) -> None:
        """**生产者**（ASR+翻译）投递完了 ⇒ 记下这一刻 + 它跑了多久。

        ⚠️ 有了这个才能算「两段**并行**了多久」和「比串行省了多少」。

        ⚠️ **同时也是「进度分母定下来了」的信号**（2026-12-01）——
        在这之前总数还在涨 ⇒ 进度百分比会来回跳 ⇒ 只在**这里之后**
        才发进度回调。
        """
        self._producer_done_at = time.time()
        self._producer_sec = float(producer_sec or 0.0)
        with self._lock:
            self._producer_done = True
        self._notify_progress()

    def _notify_progress(self) -> None:
        """把「已合成 N/M 句」报给回调（**只报真实进度**）。

        ⚠️ **只有生产者结束之后才报**（2026-12-01）—— 之前总数还在涨 ⇒
        分母不稳定 ⇒ 进度条会**来回跳** ⇒ 比死数字更让人困惑。
        """
        cb = self._progress_cb
        if cb is None:
            return
        with self._lock:
            if not self._producer_done:
                return
            done = int(self._done)
            total = int(self._submitted)
        if total <= 0:
            return
        try:
            cb(self._job, done, total)
        except Exception as exc:  # noqa: BLE001 —— 进度回调不许影响作业
            LOG.debug("dub: 进度回调失败: %s", exc)

    def _publish_timings(self) -> None:
        """把**流水线的耗时事实**写进 ``job.timings``。

        ⚠️ **放在这一层**（而不是 ``_run``）⇒ **不管谁在用**这段流水线
        （真机导出 / 回归脚本 / 将来别的调用方），耗时统计都**一定有**。
        """
        t = self._job.timings
        _busy = self.busy_sec
        _idle = self.idle_sec
        _stage = (self._finished_at - self._started_at) if self._finished_at \
            else 0.0
        t["tts_busy_sec"] = round(_busy, 3)
        t["tts_idle_sec"] = round(_idle, 3)
        t["tts_stage_sec"] = round(_stage, 3)
        t["wait_local_tts_sec"] = round(self._wait_sec, 3)
        # ⚠️⚠️ **O1（2026-12-01）：并行合成的事实**——
        # * ``tts_consumers`` —— 实际有**几个**消费者线程（= 用了几份 worker）；
        # * ``tts_wall_busy_sec`` —— 「至少一个线程在合成」的**墙钟**时长。
        #
        # ⚠️ **为什么两个都要**——``tts_busy_sec`` 是各线程耗时**之和**
        # ⇒ N 个线程并行时它**大于**墙钟时间 ⇒ 单看它不知道「墙钟省了多少」。
        # ⇒ 要看 ``tts_wall_busy_sec``（墙钟）才能算并行收益。
        with self._lock:
            t["tts_consumers"] = len(self._threads)
            t["tts_pool_size"] = len(self._pool)
            t["tts_wall_busy_sec"] = round(self._wall_busy_sec, 3)
        # ⚠️ **重叠** = 生产者还在跑的时候，消费侧也在干活的那段墙钟。
        _overlap = 0.0
        if self._producer_done_at and self._started_at:
            _overlap = max(0.0, self._producer_done_at - self._started_at)
        t["pipeline_overlap_sec"] = round(_overlap, 3)
        # ⚠️ **比串行省了多少** —— 串行要「生产者的时间 + 等 TTS 就绪 + 合成的忙时间」，
        #    流水线只要「两段并行后的墙钟」。
        #
        # ⚠️⚠️ **必须把「等 TTS 就绪」也算进串行口径**（2026-12-01 真机复核）——
        #    串行版里那段等待是**实打实**发生的（在 ASR 之后）⇒ 它**不是**
        #    流水线省下来的 ⇒ 不算进串行口径 ⇒ 会把「省了多少」**算小**。
        #    （流水线里这段等待被**藏进**生产者的运行窗口 ⇒ 不占总时长。）
        _serial = self._producer_sec + self._wait_sec + _busy
        t["serial_equivalent_sec"] = round(_serial, 3)
        t["saved_by_overlap_sec"] = round(max(0.0, _serial - _stage), 3)

    def join(self, timeout: float = 3600.0) -> None:
        """等**所有**消费线程结束；**异常在这里抛回主线程**。"""
        with self._lock:
            threads = list(self._threads)
        deadline = time.time() + timeout
        for th in threads:
            remain = max(0.0, deadline - time.time())
            th.join(timeout=remain)
            if th.is_alive():
                raise RuntimeError("合成线程没有在 %.0f 秒内结束" % timeout)
        self._finished_at = time.time()
        with self._lock:
            err = self._error
        # ⚠️ **耗时事实在这里落盘**（哪怕后面抛异常 ⇒ 也有数据可查）。
        self._publish_timings()
        if err is not None:
            raise err

    @property
    def items(self) -> Dict[int, Tuple[float, float, float, Any]]:
        with self._lock:
            return dict(self._items)

    @property
    def done(self) -> int:
        with self._lock:
            return int(self._done)

    @property
    def rate(self) -> int:
        with self._lock:
            return int(self._rate)

    @property
    def busy_sec(self) -> float:
        with self._lock:
            return float(self._busy_sec)

    @property
    def idle_sec(self) -> float:
        with self._lock:
            return float(self._idle_sec)

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _refresh_pool(self) -> None:
        """刷新「本机 TTS 会话池」（**只增不减**）。

        ⚠️⚠️ **为什么只增不减**（O1）—— ``self._pool[i]`` 是**消费者 i
        专属**的会话（绑定到某个 worker）⇒ 一旦分配就**不能换** ⇒
        否则两个线程可能同时用同一个 worker ⇒ 并行变成串行 + 互相踩
        （同一个 worker 同时只能跑一个推理）。
        ⇒ 池子排序是**稳定的**（``list_sessions`` 按「本机优先 → 卡号
        升序 → 副本号升序」排）⇒ 新增的实例只会**追加**在后面 ⇒ 已有
        索引不会漂移。
        """
        try:
            from app.core.audio.tts_bridge import tts_sessions
            pool = tts_sessions()
        except Exception as exc:  # noqa: BLE001 —— 拿不到就退回单份
            LOG.debug("dub: 取 TTS 会话池失败: %s", exc)
            return
        if not pool:
            return
        with self._lock:
            if len(pool) <= len(self._pool):
                return
            self._pool.extend(pool[len(self._pool):])
            LOG.info("dub: TTS 会话池 %d → %d 份（并行合成）",
                     len(self._pool), len(pool))

    def _maybe_grow(self) -> None:
        """会话池长大了 ⇒ **加一个消费线程**（并行合成）。

        ⚠️ **为什么是「长到哪儿加到哪儿」**（O1）—— 第 2 份 TTS 是
        **导出启动时后台**拉起来的（要 ~30 s 才加载完）⇒ 一开始**只有
        1 份**就绪 ⇒ **不能**在 ``start()`` 里就按 2 开线程（那样第 2
        个线程会空等）。
        ⇒ 改成「**每干完一件事看一眼**」⇒ 第 2 份一就绪就自动加线程 ⇒
        **零等待**。

        ⚠️⚠️ **为什么 ``_closed`` **不**挡扩容**（2026-12-01 差点踩坑）——
        ``_closed`` 的意思是「**不再接新活**」，**不是**「队列空了」。
        ⇒ 生产者（ASR+翻译，46 s）通常**远早于**合成（190 s）结束 ⇒
        ⇒ 合成队列里**还堆着几十句**时 ``close()`` 就已经被调了
        ⇒ ⇒ 若拿 ``_closed`` 当「别扩容了」的闸门 ⇒ **恰好在最该并行
        的那段时间里不并行** ⇒ 白做。
        ⇒ 所以扩容**不看** ``_closed``；新消费者自己会取哨兵/空队列退出。

        ⚠️ **池子没长 ⇒ 什么都不做** ⇒ 第 2 份没起来也不影响导出
        （退化成原来的单份串行）。
        """
        with self._lock:
            n_threads = len(self._threads)
        if n_threads >= _DUB_MAX_TTS_CONSUMERS:
            return
        self._refresh_pool()
        with self._lock:
            if len(self._pool) <= len(self._threads):
                return
            if len(self._threads) >= _DUB_MAX_TTS_CONSUMERS:
                return
            idx = len(self._threads)
            th = threading.Thread(
                target=self._worker, args=(idx,),
                name="dub-tts-stage-%d" % idx, daemon=True)
            self._threads.append(th)
            # ⚠️ **在锁内 start** ⇒ ``join()`` 拿到的线程**一定已启动**。
            th.start()
        LOG.info("dub: 加第 %d 个合成消费者（并行）", idx + 1)

    def _acquire_session(self, idx: int) -> Any:
        """消费者 ``idx`` 领自己的底层 TTS 会话（``None`` = 退回单例）。

        ⚠️ **第 0 个消费者要等本机 TTS 就绪**（第一次加载 ~30 s）——
        见 ``_wait_local_tts`` 那段注释（不等的话会拿到**对端板子**的
        TTS ⇒ 「session not loaded」）。

        ⚠️ **第 1 个及以后的消费者不用等** —— 它们是「池子长了」才开的
        ⇒ 池子里的会话**一定是 running 的**（``list_sessions`` 只返回
        running 的实例）。
        """
        if idx == 0:
            _wt0 = time.time()
            # ⚠️ **set_phase=False**（2026-12-01）—— 阶段名归**生产者**所有
            #    ⇒ 消费线程不抢 ⇒ 页面上的阶段名**不闪烁**。
            self._engine._wait_local_tts(self._job, set_phase=False)
            with self._lock:
                self._wait_sec = time.time() - _wt0
                self._tts_ready = True
        self._refresh_pool()
        with self._lock:
            if idx < len(self._pool):
                return self._pool[idx]
        # ⚠️ **拿不到就退回单例**（旧行为：按能力现查）⇒ 行为退化而不是
        #    报错 ⇒ 第 2 份没起来也不影响导出。
        return None

    def _mark_active(self, delta: int) -> None:
        """维护「正在合成的线程数」与**墙钟忙碌时间**。"""
        now = time.time()
        with self._lock:
            self._active += delta
            if self._active > 0:
                if self._active == 1:
                    self._busy_since = now
            elif self._busy_since:
                self._wall_busy_sec += now - self._busy_since
                self._busy_since = 0.0

    def _worker(self, idx: int = 0) -> None:
        """消费线程：取一句 → 合成 → 存结果。

        ⚠️ ``idx`` = 这个消费者在**会话池**里的位置 ⇒ 它**只用**
        ``self._pool[idx]`` ⇒ **每个线程占一份 worker** ⇒ 真并行。
        """
        import numpy as np

        from app.core.audio.tts_bridge import synthesize_pcm

        try:
            sess = self._acquire_session(idx)
        except BaseException as exc:  # noqa: BLE001
            with self._lock:
                if self._error is None:
                    self._error = exc
            return

        last_end = time.time()
        while True:
            try:
                task = self._q.get(timeout=0.1)
            except queue.Empty:
                # ⚠️ **空等**（翻译还没产出下一句）—— 这段时间**不是**合成耗时。
                now = time.time()
                with self._lock:
                    self._idle_sec += max(0.0, now - last_end)
                last_end = now
                if self._closed:
                    return
                continue
            if task is None:
                return
            seq, text, orig_start, orig_end = task
            self._mark_active(1)
            try:
                if self._engine._cancelled():
                    raise RuntimeError("用户取消了")
                _t0 = time.time()
                _st: Dict[str, Any] = {}
                pcm, sr = synthesize_pcm(
                    text=text,
                    language=self._tts_lang or "auto",
                    ref_speaker=self._job.ref_speaker,
                    volume=0.6,
                    stats=_st,
                    model_id=str(getattr(self._job, "tts_model_id", "") or ""),
                    # ⚠️⚠️ **指定用哪一份**（O1）—— 若用户显式选了目标算力，则走指定 target_id。
                    session=None if getattr(self._job, "tts_model_id", "") else sess,
                )
                _wall = time.time() - _t0
                arr = np.frombuffer(pcm, dtype="<f4")
                # ⚠️ **裁掉 TTS 自带的首尾静音**（见 ``_trim_silence``）——
                # 否则配音会比字幕慢半拍。
                arr = _trim_silence(arr, sr)
                dur = len(arr) / float(max(1, sr))
                with self._lock:
                    self._items[seq] = (orig_start, orig_end, dur, arr)
                    self._done += 1
                    self._busy_sec += _wall
                    self._rate = int(sr)
                    # ⚠️ **每句的耗时证据**（与顺序合成**同一个口径**）——
                    #    「合成慢」到底是**模型慢**还是**排队白等**？
                    _tt = self._job.timings.get("tts_per_sentence")
                    if not isinstance(_tt, list):
                        _tt = []
                    _tt.append({
                        "chars": len(text),
                        "wall_sec": round(_wall, 3),
                        "audio_sec": round(dur, 3),
                        "infer_sec": round(float(_st.get("infer_sec") or 0.0), 3),
                        "waited_sec": round(float(_st.get("waited_sec") or 0.0), 3),
                        "retries": int(_st.get("retries") or 0),
                        # ⚠️ **哪个消费者干的**（O1）—— 并行时能看出「是不是
                        #    真分到了两个 worker」。
                        "consumer": idx,
                    })
                    self._job.timings["tts_per_sentence"] = _tt
                # ⚠️ **报一次真实进度**（2026-12-01）—— 排空阶段页面上的
                #    进度条**不能是死数字**（用户报：「一直显示合成语音中
                #    50%」⇒ 以为卡死了）。
                self._notify_progress()
                if not self._first_task_at:
                    self._first_task_at = _t0
                last_end = time.time()
            except BaseException as exc:  # noqa: BLE001 —— 记下来，抛回主线程
                with self._lock:
                    if self._error is None:
                        self._error = exc
                return
            finally:
                self._mark_active(-1)
            # ⚠️⚠️ **每干完一件事看一眼「池子长没长」**（O1）—— 第 2 份
            #    TTS 加载完（约 30 s）⇒ 这时候自动加第 2 个消费者 ⇒
            #    **不用**在开头等它。
            self._maybe_grow()


class DubEngine:
    """配音导出的作业管理器（单例）。

    ⚠️ **同一时刻只跑一个作业** —— ASR 是**全局单例**（一个实例只能跑
    一条流）⇒ 两个导出作业会互相踩。⇒ 新的 ``start`` 会**顶掉**旧的。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._job: Optional[DubJob] = None
        self._thread: Optional[threading.Thread] = None
        self._cancel = threading.Event()
        self._seq = 0
        #: ⚠️⚠️ **第 2 份 TTS 的状态**（2026-12-01，O1）——
        #: ``unknown``（还没试）/ ``trying`` / ``ok``（能并行）/ ``failed``
        #: （**这块板子装不下两份 TTS** ⇒ 本进程内**不再试**）。
        #:
        #: ⚠️ **为什么要记**——真机实测：RK182X 协卡上第 2 份 Qwen3-TTS
        #: 在 ``rknn3_model_init`` 阶段 ``MODEL_SETUP fail`` ⇒ 每次导出都
        #: 白试 = 白烧 ~30 s + 设备上多占 815 MB 残留 ⇒ **试一次就够**。
        self._replica2_state = "unknown"
        #: **产物清单**（落盘 ⇒ 重启不消失）。
        self._store = DubArtifactStore()

    # ------------------------------------------------------------------ #
    # 对外接口
    # ------------------------------------------------------------------ #
    def start(self, *, kind: str, source_path: str, target_lang: str,
              ref_speaker: str = "", tts_model_id: str = "") -> Dict[str, Any]:
        """起一次配音导出。

        ⚠️⚠️ **严格互斥**（2026-11-27 用户要求）—— 页面上**有识别在跑**时，
        **直接拒**（抛 :class:`DubBusyError` ⇒ HTTP **409**）⇒
        **不打断它、也不等它跑完**。

        ⇒ 上一版是「等它跑完（最多 1800 s）」⇒ 用户明确说**不要等**：
        按了「生成配音版」却卡在「等页面上的识别跑完」，看着像没反应。
        ⇒ 现在改成「**要么识别先停，要么导出先来**」。

        ⚠️ **以前这里是**直接掐断**它**（``svc.stop(reason="dub")``）⇒
        用户自己的识别被**掐断** ⇒ 页面上的「实时结果」停在**半截**
        ⇒ 用户报「实时结果只显示了一部分」⇒ **掐断**和**等待**都不对，
        正确做法是**互斥**（两边都不动）。
        """
        if kind not in DUB_KINDS:
            raise ValueError("配音导出只支持音频文件 / 含音轨的视频")
        src = Path(source_path)
        if not src.is_file():
            raise ValueError("源文件不存在: {}".format(source_path))

        # ⚠️⚠️ **互斥检查**（**必须在建作业之前**）——
        #    识别在跑 ⇒ 直接拒（409）⇒ **不打断、不等待**。
        #
        #    ⚠️ 判据用 ``file_busy()`` —— 只认**文件/视频**那条识别；麦克风的
        #    **实时**会话在**另一个服务**里（``get_live_asr_service``）⇒ 不占
        #    ASR 单例 ⇒ **不该拦**。
        #
        #    ⚠️ **要在建作业之前查** —— 否则这次调用会把**上一个**作业顶掉
        #    （``start()`` 里会 ``self._cancel.set()`` + 新建作业）⇒ 明明
        #    这次没起成，却把上一个搞没了。
        self._assert_page_asr_idle()

        # ⚠️⚠️ **磁盘闸**（2026-11-28 用户要求：「防止生成的文件可能占满
        #    本地磁盘」）—— 产物目录已经**超过上限** ⇒ **直接拒**（507）
        #    ⇒ 用户得先删几个文件（或一键清空）才能再导出。
        #
        #    ⇒ 拦在**建作业之前** —— 否则这次调用会把上一个作业顶掉
        #    （``start()`` 里会 ``self._cancel.set()``）⇒ 明明没起成，
        #    却把上一个搞没了。
        self._assert_quota()

        # ⚠️ **主事件循环** —— API 层是 async ⇒ 这里能抓到。译文广播要靠它
        # 回到主循环（``asyncio.Queue`` 不是线程安全的）。
        try:
            import asyncio
            main_loop = asyncio.get_running_loop()
        except RuntimeError:
            main_loop = None

        with self._lock:
            self._cancel.set()
            self._job = None
            self._thread = None
            self._cancel = threading.Event()
            self._seq += 1
            job = DubJob(
                id="dub-{}".format(self._seq),
                kind=kind,
                source_path=str(src),
                source_name=src.name,
                target_lang=(target_lang or "").strip(),
                ref_speaker=(ref_speaker or "").strip(),
                tts_model_id=(tts_model_id or "").strip(),
                state="running",
                phase="准备中",
                started_at=time.time(),
                loop=main_loop,
            )
            self._job = job

        # ① **页面上有识别在跑 ⇒ 已经在上面拒了**（严格互斥，见
        #    :meth:`_assert_page_asr_idle`）⇒ 这里没有「等它跑完」那套了。
        #    （作业线程里还有**第二道**检查：``_check_page_asr`` —— 那是防
        #    「起作业之后、真正用 ASR 之前」用户又起了识别。）

        # ② 起翻译模型（**不动页面的开关和目标语言** ——
        #    见 :meth:`_ensure_translation`）
        try:
            self._ensure_translation(job)
        except Exception as exc:  # noqa: BLE001
            job.state = "error"
            job.error = "翻译模型起不来: {}".format(exc)
            job.finished_at = time.time()
            return job.as_dict()

        # ③ TTS 模型（后台加载，不挡）
        self._ensure_tts()

        self._thread = threading.Thread(
            target=self._run, args=(job,), name="qwen3-asr-dub", daemon=True)
        self._thread.start()
        return job.as_dict()

    def running(self) -> bool:
        """现在有导出作业在跑吗。

        ⚠️ **给「识别」那边的互斥判断用**（2026-11-27 用户要求）——
        「实时翻译」和「配音导出」**都可能用到 ASR + 翻译** ⇒ 两者互斥：
        导出在跑时，**不允许**再发起一次识别（否则同一个 ASR 单例被搅坏）。

        ⚠️ **整个作业期间都算「在跑」** —— 包括它**等页面上的识别跑完**
        那段（那时它还没占 ASR，但也还没结束 ⇒ 不该让识别插进来）。
        """
        with self._lock:
            job = self._job
        return bool(job is not None and job.state == "running")

    def status(self) -> Dict[str, Any]:
        with self._lock:
            job = self._job
        if job is None:
            return {"state": "idle", "phase": "", "progress": 0.0,
                    "message": "", "error": "", "sentences": [],
                    "audio_path": "", "video_path": "", "warnings": []}
        return job.as_dict()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            job = self._job
            self._cancel.set()
        if job is not None and job.state == "running":
            job.phase = "已取消"
            job.message = "用户取消了"
        return self.status()

    def reset(self) -> Dict[str, Any]:
        """清掉上一个作业的**结果**（逐句原文 / 译文）。

        ⚠️ **为什么必须服务端清**（2026-11-27 用户要求）——
        页面进的时候会拉一次**最新那个作业**的状态（``GET /dub/status``）
        ⇒ 只在前端清 DOM 的话，用户**一刷新页面**，上次的逐句结果又回来了。

        ⚠️ **产物文件不删** —— 生成的配音文件在**产物目录**里（用户还要
        拿去播 / 拿去用）⇒ 「清空」只清**结果**，不动文件。

        ⇒ 要删文件 ⇒ 用「生成的文件」那一栏的**「删除」/「全部清除」**
        （那是**另一个**动作，见 :meth:`delete_output` / :meth:`clear_outputs`）。

        ⚠️ **正在跑的时候不清** —— 否则会清出一个「半截」的作业状态
        （句子清了、作业还在跑）⇒ 拒掉，让用户先点「停止」。

        ⚠️⚠️ **但「已经点过停止」的不算「正在跑」**（2026-11-27 踩到）——
        ``stop()`` 只是**置一个取消标志**（``self._cancel``）⇒ 作业线程要
        等到下一个检查点才会退出 ⇒ 状态**在那几秒里还是 ``running``** ⇒
        用户明明点了「停止」，却清不掉 ⇒ 提示还写着「先点停止」（已经点过了！）
        ⇒ **取消标志已置 ⇒ 允许清**（那个线程已经在收尾，作业对象会被丢开）。

        ⇒ 清完 = **作业记录也扔掉**（``self._job = None``）⇒ 状态回到
        ``idle`` ⇒ 页面刷新时拉不到作业 ⇒ 结果不会复活。
        """
        with self._lock:
            job = self._job
            if job is None:
                return {"ok": True, "cleared": False, "reason": "没有可清的作业"}
            if job.state == "running" and not self._cancel.is_set():
                return {"ok": False, "cleared": False,
                        "reason": "配音导出还在跑，先点「停止」"}
            self._job = None
            self._thread = None
        return {"ok": True, "cleared": True}

    def list_outputs(self, source_path: str = "") -> List[Dict[str, Any]]:
        """列出**已经生成**的配音产物（供页面下拉选择）。

        ⚠️ **2026-11-28 起是全局的**（不再按源文件筛）—— 产物统一落在
        本卡专属的产物目录（``app/uploads/qwen3_asr/dub/``）⇒ 清单就是
        那一个目录里的东西 ⇒ 跟当前源文件**无关**。

        ⚠️ ``source_path`` **保留但不再使用** —— 旧调用方（回归脚本 /
        旧前端）还会传 ⇒ 别让它报错。

        ⇒ 「重启不消失」靠的是**清单落盘**（见 :class:`DubArtifactStore`），
        不是靠扫目录猜。
        """
        return self._store.list()

    def list_artifacts(self) -> Dict[str, Any]:
        """产物列表 + 占用量（页面「生成的文件」那一栏要的就是这个）。"""
        items = self._store.list()
        total = int(sum(int(it.get("size") or 0) for it in items))
        return {
            "items": items,
            "count": len(items),
            "total_size": total,
            "total_size_text": _format_size(total),
            "limit": _DUB_MAX_TOTAL_BYTES,
            "limit_text": _format_size(_DUB_MAX_TOTAL_BYTES),
            "dir": str(dub_output_root()),
        }

    def output_path(self, artifact_id: str) -> Optional[Path]:
        """产物 id ⇒ 真实路径（**只在产物目录内**；不在 / 不存在 ⇒ None）。

        ⚠️ API 层用它来**回放**文件 ⇒ 它是「不收用户给的路径」的那道闸
        （只认清单里的裸文件名）。
        """
        return self._store.path_of(artifact_id)

    def delete_output(self, artifact_id: str) -> Dict[str, Any]:
        """删掉**一个**产物（文件 + 清单项）。

        ⚠️ **只认清单里的 id**（= 产物目录里的一个裸文件名）⇒ 端点
        没有鉴权，这道闸不能松。
        """
        p = self._store.path_of(artifact_id)
        if p is None:
            return {"ok": False, "deleted": False,
                    "reason": "找不到这个文件（可能已经被删了）"}
        ok = self._store.delete(artifact_id)
        return {"ok": bool(ok), "deleted": bool(ok),
                "id": artifact_id, "name": p.name}

    def clear_outputs(self) -> Dict[str, Any]:
        """**一键清空**：产物目录里所有产物 + 清单。"""
        res = self._store.clear()
        return {
            "ok": True,
            "removed": res.get("removed", 0),
            "freed": res.get("freed", 0),
            "freed_text": _format_size(res.get("freed", 0)),
        }

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _cancelled(self) -> bool:
        return self._cancel.is_set()

    def _ensure_translation(self, job: DubJob) -> None:
        """把翻译模型拉起来（**不动页面的开关和目标语言**）。

        ⚠️ ``ensure()`` 是**慢操作**（要等模型加载完，~30 s）⇒ 起作业前
        就做掉，别让作业跑起来才发现没翻译。

        ⚠️⚠️ **绝不能** ``configure(enabled=True, target_lang=...)`` ——
        翻译服务是**单例**，「开关」和「目标语言」都是**全局**的 ⇒ 那样会
        把页面上「实时翻译」的开关**顶开**、把「显示语言」改成导出要的那个
        （用户实测：点「生成配音版」⇒「实时翻译」自己开了、显示语言也变了）。

        ⇒ 导出那一批**自带目标语言**（``strict_target``）⇒ 它自己会翻
        ⇒ **不需要**动全局。
        """
        from app.core.translate.npu_manager import get_npu_translate_instances

        mgr = get_npu_translate_instances()
        status = mgr.status()
        if not status.get("running"):
            mgr.ensure()

    def _assert_quota(self) -> None:
        """产物目录**已超上限**吗 ⇒ 超了就**拒**（抛 :class:`DubQuotaError`）。

        ⚠️ **为什么要这道闸**（2026-11-28 用户原话：「这样做的目的是为了
        防止说生成的文件可能占满本地磁盘的风险」）——
        产物是「点一次生成一次」⇒ 用户不盯着就能堆几十 G ⇒ 光有
        「删除 / 一键清除」按钮不够，得**在源头**拦住。

        ⚠️ **拦在起作业之前** ⇒ 不会把上一个正在跑的作业顶掉。
        """
        try:
            used = self._store.total_size()
        except Exception as exc:  # noqa: BLE001 — 算不出来就放行
            LOG.debug("dub: 算产物占用失败（放行）: %s", exc)
            return
        if used >= _DUB_MAX_TOTAL_BYTES:
            raise DubQuotaError(
                "配音产物目录已经用了 {}（上限 {}）⇒ 先在「生成的文件」"
                "那里删掉几个，或点「全部清除」，再导出".format(
                    _format_size(used), _format_size(_DUB_MAX_TOTAL_BYTES)))

    def _assert_page_asr_idle(self) -> None:
        """页面上**有识别在跑**吗 ⇒ 有就**拒**（抛 :class:`DubBusyError`）。

        ⚠️ **严格互斥**（2026-11-27 用户要求）—— 上一版是「等它跑完」
        （最多 1800 s，超时才停掉它）⇒ 用户明确说**不要等**。

        ⇒ 「生成配音版」要么**先**开始（识别没在跑），要么用户**先停掉**
        识别 ⇒ 不再出现「按了没反应、卡在『等页面上的识别跑完』」。

        ⚠️ **只认「文件路径」的识别**（``file_busy()``）—— 麦克风那种
        **实时**会话在**另一个服务**里（``get_live_asr_service``）⇒ 不占
        ASR 单例 ⇒ **不拦**。
        """
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.service import (
                get_asr_service,
            )
            svc = get_asr_service()
        except Exception as exc:  # noqa: BLE001
            LOG.debug("dub: 取 ASR 服务失败（best-effort）: %s", exc)
            return
        if svc.file_busy():
            LOG.info("dub: 页面上的识别还在跑 ⇒ 配音导出起不来（互斥）")
            raise DubBusyError(
                "识别还在跑 ⇒ 配音导出起不来（互斥）：先点「停止」停掉识别，"
                "或等它跑完再来导出")

    def _check_page_asr(self, job: DubJob) -> None:
        """页面上**还有识别在跑**吗 ⇒ 有就**拒**（**不打断、也不等**）。

        ⚠️ **2026-11-27 用户要求：严格互斥** —— 上一版这里是「**等**它跑完
        （上限 1800 s，超时才停掉它）」⇒ 用户明确说**不要等** ⇒ 改成
        **直接失败**。

        ⇒ 「生成配音版」要么**先**开始（识别没在跑），要么**先停掉识别**
        ⇒ 不再出现「按了没反应、卡在『等页面上的识别跑完』」。

        ⚠️ **为什么还要留这一层**（``start()`` 里已经拒过一次了）——
        ``start()`` 的拒是**给调用方**看的（HTTP 409）；这里是**给作业本身**
        看的（作业失败 + 人话）⇒ 因为 ``start()`` 之后、作业线程真正去用
        ASR 之间还有**时间窗** ⇒ 那时候用户可能又起了识别 ⇒ 这一刻必须
        再挡一次（否则两个流会搅坏同一个增量解码器）。

        ⚠️ **只认「文件路径」的识别**（``file_busy()``）—— 麦克风那种
        **实时**会话在**另一个服务**里（``get_live_asr_service``）⇒ 不占
        这个单例 ⇒ **不拦**。
        """
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.service import (
                get_asr_service,
            )
            svc = get_asr_service()
        except Exception as exc:  # noqa: BLE001
            LOG.debug("dub: 取 ASR 服务失败（best-effort）: %s", exc)
            return
        if svc.file_busy():
            LOG.info("dub: 页面上的识别还在跑 ⇒ 配音导出起不来（互斥）")
            raise RuntimeError(
                "识别还在跑 ⇒ 配音导出起不来（互斥）：先停掉识别，或等它跑完")

    def _ensure_tts(self) -> None:
        """确保本机有一个跑着的 TTS 实例（**后台**，不挡）。

        ⇒ 复用同传引擎那套「本机优先 + 记 autostart」的逻辑（见
        ``interp.py::InterpEngine._ensure_tts_model``）—— 不想在两处
        抄一遍。
        """
        def _run() -> None:
            try:
                from wdnapps_audio_chat.cards.qwen3_asr.interp import (
                    get_interp_engine,
                )
                get_interp_engine().ensure_tts_model()
            except Exception as exc:  # noqa: BLE001
                LOG.warning("dub: TTS 模型启动失败: %s", exc)

        threading.Thread(target=_run, name="dub-tts-ensure", daemon=True).start()
        # ⚠️⚠️ **再拉一份**（O1：同卡第 2 份 TTS ⇒ 并行合成）。
        self._ensure_tts_replica2()

    def _ensure_tts_replica2(self) -> None:
        """**后台**拉起**同一张卡上的第 2 份 TTS**（O1）。

        ⚠️⚠️ **为什么要它**——「一个 worker 进程同时只能跑一个推理」
        （``LLMRPCSession`` 的 RPC 执行器是 ``ThreadPoolExecutor
        (max_workers=1)``）⇒ **同一个模型跑多份**（每份一个独立 worker
        = 独立的 NPU 上下文）才能**真并行**。
        ⇒ 同卡 2 份的加速比**估** ~**1.21×**（3 分钟片子 ⇒ TTS 段 191 s
        → ~158 s）—— ⚠️ **本板达不到**（见下）。

        ⚠️⚠️ **失败即熔断**（2026-12-01 真机实测）——
        RK182X 协卡（5120 MB）上**装不下两份 Qwen3-TTS**：
        实测一份实占 **1942 MB**（`rknn-smi info -t memory`）⇒ 两份
        3884 MB **总量够**，但第 2 份在 ``rknn3_model_init`` 阶段
        **拿不到 862 MB 的连续块** ⇒ ``MODEL_SETUP fail`` ⇒
        ``AssertionError: init talker runtime failed``。
        ⇒ 每次导出都白试一次 = **白烧 ~30 s + 设备上多占 815 MB 残留**
        ⇒ ⇒ **试过一次失败就记住，本进程内不再试**。

        ⚠️⚠️ **为什么在后台拉、而不是在合成前等**——模型加载要 ~30 s ⇒
        挡在前面就是**纯浪费**。
        ⇒ 利用 **ASR+翻译那 46 s** 的窗口 ⇒ 等它加载完，合成段正好用上。
        ⇒ **第 1 个文件也不多花墙钟时间**（加载被 ASR 段掩盖）。

        ⚠️⚠️ **为什么不用 ``compute.autostart``**——autostart 的 schema
        只允许 ``{model, npu_index}`` ⇒ **表达不了**「同卡的第 2 份」
        ⇒ ⇒ 这里按需拉起。
        ⇒ 拉起来之后 worker **常驻**（不会退出）⇒ **之后的导出直接就能
        用** ⇒ 只有**第 1 个文件**付这 30 s（且被 ASR 段掩盖）。

        ⚠️ **失败不影响导出**——第 2 份起不来就退化成单份串行（旧行为）。
        """
        with self._lock:
            if self._replica2_state != "unknown":
                return
            # ⚠️ **先占位「trying」** —— 不然两次导出挨得近时会**各起一个
            #    线程**、各拉一份第 2 份（⇒ 两个 worker 抢同一块卡 ⇒ 更糟）。
            self._replica2_state = "trying"

        def _run() -> None:
            try:
                self._spawn_tts_replica2()
            except Exception as exc:  # noqa: BLE001
                LOG.warning("dub: 第 2 份 TTS 启动失败（不影响导出）: %s", exc)
                with self._lock:
                    self._replica2_state = "failed"

        threading.Thread(target=_run, name="dub-tts-replica2",
                         daemon=True).start()

    def _spawn_tts_replica2(self) -> None:
        """真正把**第 2 份** TTS 拉起来（跑在后台线程里）。"""
        from app.core.compute.registry import get_registry

        reg = get_registry()
        cap = "swcap_text_to_speech"

        def _local_handles():
            try:
                return reg.list_sessions(cap, include_remote=False)
            except Exception as exc:  # noqa: BLE001
                LOG.debug("dub: 查本机 TTS 实例失败: %s", exc)
                return []

        # ① 已经有 ≥2 份 ⇒ 什么都不用做。
        handles = _local_handles()
        if len(handles) >= 2:
            with self._lock:
                self._replica2_state = "ok"
            return

        # ② 找 TTS 的 model_id。
        model_id = ""
        try:
            for m in reg.list_supported_models():
                if cap in (m.get("capability_types") or []) \
                        and m.get("exists"):
                    model_id = str(m.get("id") or "")
                    break
        except Exception as exc:  # noqa: BLE001
            LOG.debug("dub: 列模型失败: %s", exc)
        if not model_id:
            LOG.info("dub: 本机没装 TTS 模型 ⇒ 不起第 2 份")
            with self._lock:
                self._replica2_state = "failed"
            return

        # ③ 找**卡号**——第 2 份必须跟第 1 份**同卡**（同卡才够显存：
        #    2 × 1942 MB ≤ 5120 MB；npu0 塞不下三个）。
        card = handles[0].npu_index if handles else None
        if card is None:
            # ⚠️ 本机第 1 份**还没起来**（正在加载）⇒ 等它起来再决定卡号
            #    （最多 120 s；超时就放弃 ⇒ 不影响导出）。
            deadline = time.time() + 120.0
            while time.time() < deadline:
                time.sleep(2.0)
                hs = _local_handles()
                if hs:
                    card = hs[0].npu_index
                    break
            if card is None:
                LOG.info("dub: 本机 TTS 迟迟没起来 ⇒ 不起第 2 份")
                with self._lock:
                    self._replica2_state = "failed"
                return

        # ④ 起第 2 份（``replica=1`` ⇒ 绝不复用第 1 份 ⇒ 独立 worker）。
        with reg.model_op_lock(model_id):
            inst = reg.ensure_worker_for_model(
                model_id, allow_adopt=False, npu_index=card,
                eager_load=False, replica=1)
            reg.bind_instance(inst, card)
        LOG.info("dub: 第 2 份 TTS 已在 npu%s 上拉起（并行合成）", card)

        # ⑤ ⚠️ **等它真的起来**（``bind_instance`` 是 fire-and-forget）——
        #    失败了就**熔断**（本进程内不再试）+ **把失败的实例停掉**
        #    （别在算力页留一条红色的报错行）。
        deadline = time.time() + 60.0
        while time.time() < deadline:
            time.sleep(2.0)
            status = getattr(inst, "status", "")
            if status == "running":
                with self._lock:
                    self._replica2_state = "ok"
                LOG.info("dub: 第 2 份 TTS 就绪 ⇒ 合成会走双路")
                return
            if status == "error":
                LOG.warning(
                    "dub: 第 2 份 TTS 加载失败（%s）⇒ 本板装不下两份 TTS ⇒ "
                    "合成退回单路（本进程内不再重试）",
                    getattr(inst, "error", "") or "未知原因")
                with self._lock:
                    self._replica2_state = "failed"
                try:
                    reg.stop_instance_local(model_id, card, 1)
                except Exception as exc:  # noqa: BLE001 — best-effort
                    LOG.debug("dub: 停掉失败的第 2 份失败: %s", exc)
                return

    def _wait_local_tts(self, job: DubJob, set_phase: bool = True) -> bool:
        """等**本板**的 TTS 实例就绪（合成之前**必须**等）。

        ⚠️ **为什么必须等**（实测 2026-11-27）：
        ``synthesize_pcm`` 走 ``get_session("swcap_text_to_speech")`` ⇒
        **本机优先，本机没有就退回 LAN peer**。而本机的 TTS 实例是
        ``_ensure_tts()`` 在**后台**拉起来的（要 ~22 s 才加载完）⇒
        导出刚开始合成时本机往往**还没就绪** ⇒ ``get_session()`` 抢先拿到
        **对端板子**的 TTS ⇒ 那个对端 worker 的 session 没加载 ⇒ 合成报
        「session not loaded; send action='load' first」（实测 2026-11-27
        04:05:14，整个作业失败）。

        ⇒ 所以：**合成之前先等本机的 TTS 跑起来**（等期间不浪费时间 ——
        识别 + 翻译已经在前面跑过了）。

        ⇒ 而且**必须用本机的**：对端的 TTS 要把文字发过网络、把 PCM 拉回来
        ⇒ 又慢又不稳（同传那边早就因此规定「语音必须本机出」）。

        ⚠️ **``set_phase=False``**（2026-12-01）—— **消费线程**调用时传它
        ⇒ **不改阶段名/进度**。
        ⇒ 原因：流水线里**阶段名归生产者（主线程）所有** ⇒ 消费线程要是
        也去写「等语音模型就绪」⇒ 会把「识别中（同时合成语音）」**盖掉**
        ⇒ 两个线程**来回抢**阶段名 ⇒ 页面上的字**闪烁**。
        ⇒ 等 TTS 的时候生产者**照跑** ⇒ 阶段名「识别中（同时合成语音）」
        **既准确又有进度** ⇒ 比「等语音模型就绪」更有用。

        Returns ``True`` = 本机有 TTS；``False`` = 超时（继续，退回
        ``get_session()`` 给的那个，可能是对端的）。
        """
        cap = "swcap_text_to_speech"
        try:
            from app.core.compute.registry import get_registry
            reg = get_registry()
        except Exception as exc:  # noqa: BLE001
            LOG.debug("dub: 取 registry 失败（不挡合成）: %s", exc)
            return False

        deadline = time.time() + _DUB_WAIT_LOCAL_TTS_SEC
        while True:
            try:
                sessions = reg.list_sessions(cap, include_remote=True)
            except Exception as exc:  # noqa: BLE001
                LOG.debug("dub: 查 TTS 实例失败: %s", exc)
                sessions = []
            if sessions:
                return True
            if time.time() >= deadline:
                LOG.warning("dub: 等本机的 TTS 超时（%.0f s）⇒ 继续"
                            "（语音必须本机出 ⇒ 借不了对端的算力）",
                            _DUB_WAIT_LOCAL_TTS_SEC)
                job.warnings.append(
                    "本机的语音模型等了 {:.0f} 秒还没就绪 ⇒ 这次导出"
                    "只能等本机就绪（语音必须本机出，不借对端的算力）".format(
                        _DUB_WAIT_LOCAL_TTS_SEC))
                return False
            if set_phase:
                self._set_phase(job, "等语音模型就绪", 0.5)
            if self._cancelled():
                raise RuntimeError("用户取消了")
            time.sleep(1.0)

    # ------------------------------------------------------------------ #
    # 作业主体
    # ------------------------------------------------------------------ #
    def _run(self, job: DubJob) -> None:
        tmp_dir = None
        _t = time.time()
        try:
            # ---------- ⓪ 页面上的识别在跑？⇒ 拒（互斥） ------------------ #
            # ⚠️ **不掐断它，也不等它**（2026-11-27 用户要求：严格互斥）。
            self._check_page_asr(job)

            tmp_dir = Path(tempfile.mkdtemp(prefix="qwen3-dub-"))
            src = Path(job.source_path)

            # ---------- ① 视频：先拆音轨 -------------------------------- #
            asr_source = src
            origin_sec = 0.0
            track_dur = 0.0
            if job.kind == "video":
                self._set_phase(job, "拆音轨", 0.02)
                audio_wav = tmp_dir / "track.wav"
                _t0 = time.time()
                origin_sec, track_dur = split_audio_track(src, audio_wav)
                job.timings["split_track_sec"] = time.time() - _t0
                asr_source = audio_wav

            # ---------- ② ASR + 翻译 ------------------------------------ #
            # ⚠️ **优先复用页面上已经跑过的那次识别** —— 同一个源文件、
            # 从头跑到尾、还带译文 ⇒ 直接拿它的句子 ⇒ **不用再识别一遍**
            # （省一遍 NPU + 一遍等待）。
            #
            # ⚠️ **视频用「音轨时长」**（句子的时间轴是音轨相对时间），
            # **音频用「文件时长」**。
            if job.kind == "video":
                _dur = track_dur
            else:
                _dur = _media_duration_sec(src)
            # ⚠️ **源时长记在作业上**（2026-11-27 用户要求）—— 页面跑完要写
            #    一条完成信息「配音完成（12.34 s · 音频 15.1 s · 12 句）…」
            #    ⇒ 「音频 15.1 s」这一项就是它（与识别那条同一个口径）。
            job.duration_sec = float(_dur or 0.0)

            # ---------- ② ASR + 翻译 ＋ ③ TTS（**流水线，并行**）---------- #
            #
            # ⚠️⚠️ **等本机 TTS 就绪**放在**消费线程**里
            #    （``_DubTtsStage._worker``）—— 不放这里！
            #
            # 为什么：**主线程要同时跑 ASR+翻译**（生产者）⇒ 如果在主线程
            # 等 TTS 就绪，那段等待就是**纯浪费**（生产者白等）。
            # ⇒ 挪到消费线程 ⇒ 等 TTS 的这段时间**生产者照跑**。
            #
            # ⚠️ **但「等」必须在任何合成请求之前**（2026-11-27 实测）——
            #    不等的话 ``get_session()`` 会抢先拿到**对端板子**的 TTS ⇒
            #    那个对端 worker 的 session 没加载 ⇒ 「session not loaded」。
            stage = _DubTtsStage(self, job, self._tts_language(job.target_lang),
                                 progress_cb=self._on_tts_progress)
            stage.start()
            try:
                # ⚠️ **优先复用页面上已经跑过的那次识别** —— 同一个源文件、
                # 从头跑到尾、还带译文 ⇒ 直接拿它的句子 ⇒ **不用再识别一遍**。
                _t0 = time.time()
                sentences = self._reuse_page_result(job, src, _dur)
                job.timings["asr_translate_sec"] = time.time() - _t0
                job.timings["asr_reused"] = 1.0 if sentences else 0.0
                if sentences:
                    self._set_phase(job, "复用识别结果", 0.05)
                    # ⇒ 复用路径：句子**一次性**拿到 ⇒ 一次性提交
                    # （没有流水线收益，但走**同一条**组装路径）。
                    self._submit_all(stage, sentences, origin_sec)
                else:
                    self._set_phase(job, "识别中（同时合成语音）", 0.05)
                    _t0 = time.time()
                    sentences = self._run_asr(job, asr_source, stage=stage,
                                              origin_sec=origin_sec)
                    job.timings["asr_translate_sec"] = time.time() - _t0
                    job.timings["asr_reused"] = 0.0
            finally:
                # ⚠️ **哨兵排在队尾** ⇒ 已投递的句子都会做完。
                stage.close()
                # ⚠️ **生产者投递完了** ⇒ 记下这一刻（算重叠用）。
                stage.mark_producer_done(
                    producer_sec=job.timings.get("asr_translate_sec", 0.0))
            # ⚠️ **阶段名切到「合成语音中」**（2026-12-01）——
            #    ASR 已经跑完（生产者结束）⇒ 接下来是**合成**在跑（队列在排空）。
            #    ⚠️ **必须在这之前切** ⇒ 否则整个排空期（~190 s）页面上一直
            #    显示「识别中（同时合成语音）」⇒ 用户以为还在识别 ⇒ 以为卡住了。
            #
            # ⚠️⚠️ **这里只设「起点」**（0.5）—— 排空期的**真实进度**由
            #    ``_on_tts_progress``（每合成完一句报一次）推进到 0.84
            #    ⇒ **不再一直卡在 50%**（用户 2026-12-01 报：「合成语音中
            #    50%」一直不动 ⇒ 以为卡死）。
            self._set_phase(job, "合成语音中", 0.5)
            # ⚠️ **等合成队列排空**（异常在这里抛回主线程 ⇒ 作业失败）。
            stage.join()
            if not sentences:
                raise RuntimeError(
                    "没有识别出任何能翻译的句子（翻译模型没起来？源文件有声音吗？）")
            job.sentences = sentences

            # ⚠️ **流水线的耗时事实**（由 TTS 段自己写进 job.timings）——
            #   * ``tts_busy_sec``         —— 真正在合成的时间；
            #   * ``tts_idle_sec``         —— **队列空等**（翻译还没产出下一句）；
            #   * ``tts_stage_sec``        —— 合成段从起线程到排空的墙钟；
            #   * ``pipeline_overlap_sec`` —— 两段**并行**的那部分墙钟；
            #   * ``saved_by_overlap_sec`` —— 比「串行」省了多少。
            LOG.info("dub: 流水线 ASR+翻译=%.1fs 合成忙=%.1fs 队列空等=%.1fs "
                     "重叠=%.1fs（比串行省 %.1fs）",
                     job.timings.get("asr_translate_sec", 0.0),
                     job.timings.get("tts_busy_sec", 0.0),
                     job.timings.get("tts_idle_sec", 0.0),
                     job.timings.get("pipeline_overlap_sec", 0.0),
                     job.timings.get("saved_by_overlap_sec", 0.0))

            self._set_phase(job, "合成语音中", 0.85)
            # ⚠️ **视频**要按原句时间戳落位（音画/字幕同一时基）；
            # **纯音频**连续拼接即可。
            #
            # ⚠️⚠️ **``target_len`` = 源时长**（2026-11-30 改）——
            # 全局变速比就是拿它当目标的（「让成品与原片等长」）⇒
            # 纯音频导出（不变速、不落位）⇒ 传 0。
            src_dur = _media_duration_sec(src) if job.kind == "video" else 0.0
            pcm, sr, placements = self._synthesize_from_stage(
                job, sentences, stage, align=(job.kind == "video"),
                origin_sec=origin_sec, target_len=src_dur)

            # ⚠️⚠️ **音轨补齐到源长**（2026-11-30 用户要求「配音与原生等长」）——
            #
            # 全局变速之后，音轨停在「原声最后一句说完」的那一刻
            # ⇒ 音轨通常比源**短一点**（尾巴那几秒原声没有话）⇒ 容器里音轨
            # 比视频轨短 ⇒ 播放器到最后会突然静音。
            #
            # ⇒ 补零到**源时长** ⇒ **音轨 == 视频轨 == 源长** ⇒ 真正「等长」。
            #
            # ⚠️ **只对视频导出做** —— 纯音频导出是「连续念完」的语义，
            # 补零会让文件尾巴多出一段没声音（没必要）。
            if job.kind == "video":
                import numpy as np
                if src_dur > 0:
                    arr = np.frombuffer(pcm, dtype="<f4")
                    want = int(round(src_dur * sr))
                    if want > arr.size:
                        arr = np.concatenate(
                            [arr, np.zeros(want - arr.size, dtype="<f4")])
                        pcm = arr.astype("<f4").tobytes()

            # ---------- ④ 落盘（音频） ----------------------------------- #
            self._set_phase(job, "保存音频文件", 0.86)
            out_audio = self._output_path(job, ".wav")
            _t0 = time.time()
            write_wav(out_audio, pcm, sr)
            job.timings["write_wav_sec"] = time.time() - _t0
            job.audio_path = str(out_audio)
            # ⚠️ **登记进产物清单**（2026-11-28）—— 页面上的下拉列表靠它
            #    ⇒ 清单落盘 ⇒ **重启不消失**。
            self._register_artifact(job, out_audio, "audio",
                                    duration_sec=_wav_duration_sec(out_audio))

            # ---------- ⑤ 视频：烧双字幕 + 重新封装 ---------------------- #
            if job.kind == "video":
                self._set_phase(job, "烧字幕并重新封装", 0.88)
                _t0 = time.time()
                self._render_video(job, src, out_audio, pcm, sr, sentences,
                                   placements, origin_sec)
                job.timings["render_video_sec"] = time.time() - _t0
            job.timings["total_sec"] = time.time() - _t
            self._set_phase(job, "完成", 1.0)
            job.state = "done"
            job.message = "完成"
            # ⚠️ **超了上限就说一声**（产物已经写好了，不能扔）⇒ 页面上的
            #    「生成的文件」那一栏会把占用量显示出来 ⇒ 用户自己决定删不删。
            try:
                used = self._store.total_size()
            except Exception:  # noqa: BLE001
                used = 0
            if used >= _DUB_MAX_TOTAL_BYTES:
                job.warnings.append(
                    "配音产物目录已经用了 {}（上限 {}）⇒ 建议在「生成的文件」"
                    "那里删掉几个，或点「全部清除」".format(
                        _format_size(used), _format_size(_DUB_MAX_TOTAL_BYTES)))
        except Exception as exc:  # noqa: BLE001
            LOG.exception("dub: 作业失败")
            job.state = "error"
            job.error = "{}: {}".format(type(exc).__name__, exc)
            job.message = job.error
        finally:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            job.finished_at = time.time()

    def _register_artifact(self, job: DubJob, path: Path, kind: str,
                           duration_sec: float = 0.0) -> None:
        """把产物登记进清单（**失败不致命** —— 清单只是给人看的列表）。"""
        try:
            self._store.register(
                path,
                kind=kind,
                source_name=job.source_name or Path(job.source_path).name,
                target_lang=job.target_lang or "",
                voice=job.ref_speaker or "",
                duration_sec=duration_sec,
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("dub: 登记产物失败（%s）: %s", path, exc)

    def _set_phase(self, job: DubJob, phase: str, progress: float) -> None:
        job.phase = phase
        job.progress = float(max(0.0, min(1.0, progress)))
        job.message = phase

    # ------------------------------------------------------------------ #
    # **合成段的真实进度**（2026-12-01）
    # ------------------------------------------------------------------ #
    def _on_tts_progress(self, job: "DubJob", done: int, total: int) -> None:
        """TTS 段每合成完一句 ⇒ 报一次**真实进度**。

        ⚠️⚠️ **为什么必须有它**（用户 2026-12-01 报）——
        排空阶段（~190 s）原先**没有任何进度来源** ⇒ 页面上的进度条一直
        停在「合成语音中 50%」⇒ **用户以为卡死了**。

        ⚠️ **区间怎么分的**：

        | 区间 | 阶段 | 依据 |
        |---|---|---|
        | 0.02 → 0.50 | 识别中（同时合成语音） | ASR 的轮次（生产者还没结束） |
        | **0.50 → 0.84** | **合成语音中 N/M 句** | **本方法**：已合成 N / 共 M 句 |
        | 0.85 → 0.87 | 合成语音中 / 保存音频文件 | 变速 + 落位 + 拼轨（很快） |
        | 0.88 → 0.99 | 烧字幕并重新封装 | 逐帧进度（本来就有） |
        | 1.00 | 完成 | |

        ⇒ 排空期的进度**每合成完一句就往前跳一格** ⇒ 用户看得见在动。
        """
        if job is None:
            return
        try:
            total_i = int(total)
            done_i = int(done)
        except (TypeError, ValueError):
            return
        if total_i <= 0:
            return
        frac = max(0.0, min(1.0, float(done_i) / float(total_i)))
        # ⚠️ **阶段名带上句数** ⇒ 用户不只知道百分比，还知道「还要几句」。
        #    ⚠️ **不带内层括号** ⇒ 前端会自己拼「（百分比%）」⇒ 避免
        #    出现「合成语音中（12/47 句）（57%）」这种双括号。
        self._set_phase(job, "合成语音中 {}/{} 句".format(done_i, total_i),
                        0.5 + 0.34 * frac)

    def _output_path(self, job: DubJob, suffix: str) -> Path:
        """``<源文件名>_<目标语言>_<音色><后缀>``，落在**产物目录**里。

        ⚠️ **不再落源文件同级目录**（2026-11-28 用户要求）—— 落到
        ``app/uploads/qwen3_asr/dub/``（工程目录内，本卡专属）⇒
        ① 源目录只读也能导出；② 产物集中一处，用户找得到；
        ③ 能统一列 / 统一删 ⇒ **磁盘占用管得住**。

        ⚠️ **文件名规则没变** ⇒ 同样的源 + 语言 + 音色 ⇒ **同一个文件**
        ⇒ 重复导出是**覆盖**，不会无限堆积。
        """
        src = Path(job.source_path)
        voice = job.ref_speaker or "default"
        name = "{}_{}_{}{}".format(
            sanitize_name(src.stem, "media"),
            sanitize_name(job.target_lang or "und", "und"),
            sanitize_name(voice, "default"),
            suffix,
        )
        return dub_output_root() / name

    # ------------------------------------------------------------------ #
    # ASR + 翻译
    # ------------------------------------------------------------------ #
    def _run_asr(self, job: DubJob, source: Path,
                 stage: Optional["_DubTtsStage"] = None,
                 origin_sec: float = 0.0) -> List[DubSentence]:
        """跑一遍 ASR + 翻译，把「原文 + 译文 + 时间」收回来。

        ⚠️ **旁听翻译服务的结果**（``set_result_listener``）—— 那是**唯一**
        一份「原文 + 译文 + 时间」都齐的数据（句级翻译的载荷里三项都有）。

        ⚠️ **不改动翻译服务的行为** —— 监听器只是**多一个观察者**。

        ⚠️⚠️ **``stage`` 不为 None ⇒ 走流水线**（2026-12-01）——
        翻译回调**一收到**句子就**判一次 + 提交**给 TTS 段 ⇒
        **合成与识别/翻译并行**（ASR+翻译在 npu0、TTS 在 npu1 ⇒ 不争抢）。

        ⚠️ **判据必须与最终列表**用**同一份**（``_judge_sentence``）——
        否则「没翻出来的句子」会被拿原文去念（英文音色念中文）。
        """
        from wdnapps_audio_chat.cards.qwen3_asr.service import get_asr_service
        from wdnapps_audio_chat.cards.qwen3_asr.translation import (
            get_translation_service,
        )
        from app.core.audio.decode import iter_media_pcm

        svc = get_asr_service()
        tr = get_translation_service()
        collected: Dict[int, DubSentence] = {}
        stream_id = ""
        # ⚠️ **流水线**用的三个局部量（2026-12-01）——
        #   * ``accepted`` —— **最终进导出的句子**（顺序 = 出现顺序）⇒
        #     它的下标就是 TTS 段用的 ``seq``；
        #   * ``untranslated`` —— 「没翻出来」的计数（用 list 是为了在
        #     闭包里能改）；
        #   * ``_src_lang/_tgt_lang`` —— 判据要用的语言对。
        accepted: List[DubSentence] = []
        untranslated = [0]
        _src_lang, _tgt_lang = _lang_pair(job)

        # ⚠️⚠️ **停顿表**（2026-12-01）——
        #
        # 切句时用来判断「这个标点处说话人是不是**真的停顿过**」⇒ 切点更
        # 自然。实测：句内 86 个标点里只有 **30%** 落在真实停顿上 ⇒ 光按
        # 标点切出来的切点大多不是呼吸点。
        #
        # ⚠️ **只对视频做** —— 视频的 ``source`` 就是**抽出来的音轨 WAV**
        # （16 bit 单声道 ⇒ 直接读）⇒ 停顿表与 ASR 的时间轴**同源**
        # （音轨相对时间）；纯音频的 source 是媒体文件（不是 WAV）⇒ 跳过。
        #
        # ⚠️ **流式读**（``pauses.detect_pauses_from_wav``）⇒ 98 分钟的音轨
        # 不会把板子 OOM 掉。
        pause_spans: Optional[List[Tuple[float, float]]] = None
        if job.kind == "video":
            try:
                from wdnapps_audio_chat.cards.qwen3_asr.pauses import (
                    detect_pauses_from_wav,
                )
                pause_spans = detect_pauses_from_wav(Path(source))
                LOG.info("dub: 音轨里找到 %d 段停顿（用于切句选点）",
                         len(pause_spans))
            except Exception as exc:  # noqa: BLE001 — best-effort
                LOG.warning("停顿检测失败（切句退回纯标点）: %s", exc)
                pause_spans = None

        def _on_result(payload: Dict[str, Any]) -> None:
            sid = str(payload.get("stream_id") or "")
            if stream_id and sid and sid != stream_id:
                return          # 别的流（实时麦克风 / 行级）的译文，不管
            idx = int(payload.get("index") or 0)
            text = str(payload.get("text") or "")
            src_text = str(payload.get("source") or "")
            start = payload.get("start_sec")
            end = payload.get("end_sec")
            status = str(payload.get("status") or "done")
            if stage is None:
                collected[idx] = DubSentence(
                    orig=src_text,
                    trans=text,
                    start_sec=float(start) if start is not None else -1.0,
                    end_sec=float(end) if end is not None else -1.0,
                    status=status,
                )
                return
            # ⚠️⚠️ **流水线**（2026-12-01）——**一收到就判、就提交**。
            #
            # ⚠️ **判据用** `_judge_sentence`（**与最终列表同一份**）——
            #    否则「没翻出来」的句子会被拿原文去念。
            _s, _need, _untrans = _judge_sentence(
                _src_lang, _tgt_lang, orig=src_text, trans=text,
                status=status,
                start_sec=(float(start) if start is not None else -1.0),
                end_sec=(float(end) if end is not None else -1.0),
            )
            if _s is None:
                return          # 整句丢掉（碎片 / 空译文 / 时间不对）
            _seq = len(accepted)
            accepted.append(_s)
            if _untrans:
                untranslated[0] += 1
            if _need:
                stage.submit(_seq, _s.trans,
                             origin_sec + float(_s.start_sec),
                             origin_sec + float(_s.end_sec))

        tr.set_result_listener(_on_result)
        try:
            def _factory():
                return iter_media_pcm(str(source),
                                      filename=source.name,
                                      chunk_seconds=1.0)

            rid = svc.transcribe_stream(
                _factory,
                options={},
                append=False,
                start_sec=0.0,
                lookback_sec=0.0,
                # ⚠️⚠️ **source_info 必须是**原始**源文件，不能是临时音轨**
                # （视频作业的 ``source`` 是 ``/tmp/qwen3-dub-*/track.wav``）——
                # 它会变成 ASR 会话的「当前来源」⇒ 前端恢复会话时把来源框
                # 改成那个临时路径 ⇒ 「列产物」请求越出资源根 ⇒ 400，
                # 而且作业结束临时目录被删 ⇒ 路径变成死链。
                source_info={"kind": job.kind,
                             "name": Path(job.source_path).name,
                             "path": job.source_path},
                # ⚠️⚠️ **「后端切句」模式**（2026-11-30）——
                #
                # 为什么（真机《圆桌派》导出，170 句 vs 卡片的 296 行）：
                # * **句级**会把卡片的**三行**合成一句 ⇒ 导出的**分行**跟
                #   画面字幕对不上（用户报）；
                # * 合成后的**大单元**（41 字）翻译模型容易「把原文微调一下
                #   吐回来」⇒ 质量闸拦下 ⇒ 那句**没译文**（用户报「未翻译」）。
                #
                # ⇒ ``backend_sentence`` ⇒ **后端自己**在段尾按句末标点切句、
                # **逐句**送翻译 ⇒
                # * **翻译 / 配音的单位 = 完整的句** ⇒ 模型不猜、TTS 不念
                #   断头句（真机 10 分钟：按行切有 2% 的行是 42 列硬切出来的
                #   碎片 ⇒ 那几行译文是猜的）；
                # * 画面上的**行**由前端自己折（句内折行）⇒ 分行不变。
                tr_mode="backend_sentence",
                # ⚠️⚠️ **超长的句再按子句标点切一刀**（2026-12-01 用户要求
                # 「优化切句策略，句子比较长」）——
                #
                # 实测（真机《圆桌派》中间 3 分钟，31 句）：只按**句末**标点切
                # ⇒ 一句里全是逗号的长句会**整句**送进翻译/TTS ⇒ 最长的那句
                # **120 字 / 325 英文词** ⇒ 翻译模型容易「把原文微调一下吐
                # 回来」（质量闸拦下 ⇒ 该句没译文）、TTS 一次念 325 个词
                # 没有换气（听着像念稿）。
                #
                # ⇒ ``sentence_max_chars=30`` ⇒ 后端在句末标点之外，**再按
                # **子句标点**（，、；：）把超长的句切一刀** ⇒ **真机**实测
                # （《圆桌派》中间 3 分钟）：31 段 → **48 段**、段长中位
                # **20 字**、最长句 **120 字 → 37 字**、>40 字的句 **8 → 0**。
                #
                # ⚠️⚠️ **「>40 字的句 8 → 0」是靠 `service.py::_soft_split_words`
                # 的**硬上限**保证的**（不是「大概率」）—— 2026-12-01 第一版
                # 实现出来的切点**最长 50 字**（真机回归红）⇒ 根因是切点选择
                # 的两个缺陷（「窗口用错坐标系」+「停顿优先没有距离约束」）
                # ⇒ 已修，见 `service.py` 里那两个「坑」的注释。
                #
                # ⚠️ **只对「视频配音导出」生效** —— 纯音频导出是「连续念完」
                # 的语义、没有落位 ⇒ 切不切收益不大（用户 2026-12-01 拍板）。
                sentence_max_chars=(_DUB_SOFT_SPLIT_CHARS
                                    if job.kind == "video" else 0),
                # ⚠️⚠️ **合并小句**（2026-12-01，O3）——
                #
                # 真机实测（3 分钟片子）：**47 句 ⇒ 每句固定开销 0.44~0.50 s**
                # （墙钟 − 音频时长 ⇒ 20~24 s 是「句数税」）
                # ⇒ 每少一句就少付一次「重开推理 + 首窗」的钱。
                #
                # ⇒ 只并**短于 10 字**的句子 ⇒ 实测 **47 句 → 42 句**
                # ⇒ 端到端 **225.15 s → 213.27 s（−5.3%）**，
                # 而落位/变速的粒度基本不变（并的都是碎片）。
                #
                # ⚠️ **在切句层合并** ⇒ 翻译单元 / TTS 单元 / 字幕 cue
                # **三边一致** ⇒ 字幕与声音不会对不上。
                merge_short_chars=_DUB_MERGE_SHORT_CHARS,
                # ⚠️ **停顿表** ⇒ 切点**优先落在说话人真的停顿过**的位置。
                #
                # 实测：句内 86 个标点里只有 **30%** 落在真实停顿上 ⇒
                # 光按标点切出来的切点大多不是呼吸点 ⇒ 加上这张表能把切点
                # 换成「真的换气了」的。
                #
                # ⚠️ **停顿优先只能当「折扣」**（`_SOFT_SPLIT_PAUSE_BONUS`），
                # **不能当 veto** —— 否则远处的停顿会把切点推得很远
                # ⇒ 切出超长的段（2026-12-01 踩过）。
                pause_spans=pause_spans,
                # ⚠️ **这一批翻成导出选的语言** —— 翻译服务的目标语言是
                # 全局的（页面改下拉会带偏）⇒ 这里显式钉死。
                target_lang=job.target_lang,
                # ⚠️ **主事件循环** —— 译文要广播给 WS 订阅者，而订阅队列
                # 属于主循环 ⇒ 必须把主循环传下去（在 ``start()`` 里抓的）。
                loop=job.loop,
            )
            stream_id = "file-{}".format(rid)

            # 等 ASR 跑完 + 译文落齐
            deadline = time.time() + 3600.0
            last_count = -1
            quiet_since = 0.0
            while time.time() < deadline:
                if self._cancelled():
                    raise RuntimeError("用户取消了")
                snap = svc.snapshot()
                # ⚠️ **源语言**（2026-11-27）—— 结果面板要标
                # 「源语言 → 导出语言」⇒ 这里顺手记下来。
                _lang = str(snap.get("language") or "").strip()
                if _lang and not job.source_lang:
                    job.source_lang = _lang
                # ⚠️ **不能用 ``snap["busy"]``** —— 那个字段会被**实时（麦克风）
                # 会话**盖掉 ⇒ 浏览器开着麦克风时这里会永远等下去。
                # ⇒ 用 ``file_busy()``（只认文件路径的口径）。
                busy = svc.file_busy()
                depth = tr.queue_depth()
                count = len(collected)
                if count != last_count:
                    last_count = count
                    quiet_since = time.time()
                    # 进度：识别阶段按轮次估，翻译阶段按收到的句子数估
                    rounds = int(snap.get("round_count") or 0)
                    if busy and rounds:
                        # ⚠️ **阶段名要跟「有没有流水线」一致**（2026-12-01）——
                        #    流水线跑的时候（TTS 在另一条线程上并行合成），
                        #    这里若还写「识别中」⇒ 会把 :meth:`_run` 刚设的
                        #    「识别中（同时合成语音）」**盖掉** ⇒ 页面上看不出
                        #    流水线在生效 ⇒ 容易误判成没生效。
                        _phase = ("识别中（同时合成语音）"
                                  if stage is not None else "识别中")
                        self._set_phase(job, _phase,
                                        min(0.5, 0.05 + rounds / 400.0))
                if not busy and depth == 0:
                    if quiet_since and (time.time() - quiet_since) > 2.0:
                        break
                    if not quiet_since:
                        quiet_since = time.time()
                else:
                    quiet_since = 0.0
                time.sleep(0.25)
        finally:
            # ⚠️ **一定要摘掉监听器** —— 它挂在**全局单例**（翻译服务）上
            # ⇒ 留着的话，后面的译文也会往这个（已经结束的）作业里塞。
            tr.clear_result_listener()
        # ⚠️ **流水线**（2026-12-01）⇒ 句子是**回调里**就判好、提交好的
        # ⇒ 这里**直接交出去**（不要再筛一遍 —— 筛了会与提交的顺序脱节）。
        if stage is not None:
            if untranslated[0]:
                job.warnings.append(
                    "{} 句没翻出来（模型没给出译文）⇒ 这些句子只有原文，"
                    "没有译文也没有配音".format(untranslated[0]))
                LOG.info("dub: %d 句没翻出来 ⇒ 只保留原文（不冒充译文）",
                         untranslated[0])
            return accepted
        return self._collect_sentences(job, collected)

    def _submit_all(self, stage: "_DubTtsStage",
                    sentences: Sequence[DubSentence],
                    origin_sec: float = 0.0) -> None:
        """把**一整批**句子提交给 TTS 段（**复用页面识别结果**那条路用）。

        ⚠️ **为什么单独一个方法**（而不是复用回调那条路）——
        复用路径的句子是**一次性**拿到的（``batch_results``）⇒ 没有
        「边翻边合成」的收益 ⇒ 一次性提交即可。

        ⚠️ **seq = 句子在列表里的下标** ⇒ 与
        :meth:`_synthesize_from_stage` 的 ``items`` 索引**一一对应**。
        """
        for seq, s in enumerate(sentences):
            text = (s.trans or "").strip()
            if not text:
                continue        # 没译文的 ⇒ 不合成
            stage.submit(seq, text,
                         origin_sec + float(s.start_sec),
                         origin_sec + float(s.end_sec))

    def _collect_sentences(self, job: DubJob,
                            collected: Dict[int, DubSentence]
                            ) -> List[DubSentence]:
        """把「翻译结果」整理成**能进导出**的句子（2026-11-30 抽出来，好测）。

        ⚠️⚠️ **核心判据：没翻出来的句子不许冒充译文** ——
        翻译失败时后端广播的 ``text`` 是**原文** ⇒ 只判「非空」就会把中文
        塞进英文轨（真机实测《圆桌派》导出 1424 句里有 62 句这样 = 4.3%）。

        ⇒ 没翻出来的句子：**保留原文、译文清空** ⇒ 画面字幕只显示原文那行、
        TTS 不念它、界面标「（未翻译）」。

        ⚠️ **只有标点的碎片直接丢掉**（同批次缓存的口径）⇒ TTS 不会去念「。」

        ⚠️⚠️ **判据统一走** :func:`_judge_sentence`（2026-12-01）——
        流水线的「早合成」用的是**同一个函数** ⇒ 两边口径**永远一致**
        ⇒ 不会出现「字幕里有、配音里没有」（或反过来）的错位。
        """
        out: List[DubSentence] = []
        untranslated = 0
        src, tgt = _lang_pair(job)
        for idx in sorted(collected):
            s = collected[idx]
            judged, _need, _untrans = _judge_sentence(
                src, tgt, orig=s.orig, trans=s.trans, status=s.status,
                start_sec=s.start_sec, end_sec=s.end_sec)
            if judged is None:
                continue
            if _untrans:
                untranslated += 1
            out.append(judged)
        if untranslated:
            # ⚠️ **说清楚** —— 用户得知道「导出里有几句没有译文」。
            job.warnings.append(
                "{} 句没翻出来（模型没给出译文）⇒ 这些句子只有原文，"
                "没有译文也没有配音".format(untranslated))
            LOG.info("dub: %d 句没翻出来 ⇒ 只保留原文（不冒充译文）",
                     untranslated)
        return out

    # ------------------------------------------------------------------ #
    # 复用页面上已经跑过的那次识别
    # ------------------------------------------------------------------ #
    def _reuse_page_result(self, job: DubJob, src: Path,
                           duration_sec: float = 0.0) -> List[DubSentence]:
        """复用页面上**已经跑完**的那次识别 ⇒ **不用再识别一遍**。

        ⚠️ **什么时候能复用**：

        * ASR 服务记下了「这个源文件从头跑到尾了」（``completed_file_result``）
          —— 拖过进度条的那一遍**不算**（只覆盖了一部分）；
        * 这一批的**译文已经落地**（翻译队列排空）。

        ⚠️ **复用不了就返回空** ⇒ 调用方退回「自己再识别一遍」。

        ⚠️ **句子的时间轴是「音轨相对」** —— 与自己识别一遍得到的**完全
        同口径**（页面那次识别的输入也是同一条音轨）⇒ 字幕/配音的落位
        不用改。
        """
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.service import (
                get_asr_service,
            )
            from wdnapps_audio_chat.cards.qwen3_asr.translation import (
                get_translation_service,
            )
            svc = get_asr_service()
            rec = svc.completed_file_result(str(src))
            if not rec:
                return []
            # ⚠️ **源语言**（2026-11-27）—— 复用页面那次识别时，语种是
            # ASR 服务记下来的（``service.py::_remember_file_result``）。
            _lang = str(rec.get("language") or "").strip()
            if _lang:
                job.source_lang = _lang
            rid = str(rec.get("request_id") or "")
            tr = get_translation_service()

            # ⚠️ **等译文落地** —— 页面那次识别的译文可能**还在飞**
            # （翻译队列是串行的，识别跑完时译文未必全到；行级翻译更是
            # **前端字幕推进时才送来**）。
            #
            # ⚠️ **队列是空的 ⇒ 不会有译文了**（行级模式下前端根本没送来
            # 行译文）⇒ **立刻放弃复用** ⇒ 退回自己识别（别让用户干等）。
            rows: List[Dict[str, Any]] = tr.batch_results(rid)
            if not rows and tr.queue_depth() == 0:
                LOG.info("dub: 这次识别没有可用的译文 ⇒ 自己再识别一遍")
                return []
            deadline = time.time() + 60.0
            quiet_since = 0.0
            while time.time() < deadline:
                rows = tr.batch_results(rid)
                if rows and tr.queue_depth() == 0:
                    if not quiet_since:
                        quiet_since = time.time()
                    elif (time.time() - quiet_since) > 1.5:
                        break
                else:
                    quiet_since = 0.0
                if self._cancelled():
                    raise RuntimeError("用户取消了")
                time.sleep(0.25)
        except RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001 — 复用是 best-effort
            LOG.debug("dub: 复用识别结果失败（退回自己识别）: %s", exc)
            return []

        # ⚠️⚠️ **目标语言必须一致** —— 页面那次识别的译文是按**页面上的**
        # 「实时翻译目标语言」翻的；导出要的是**导出下拉里选的语言**。
        # ⇒ 两者不同 ⇒ **绝不能复用**（否则文件名写着 ``_en_``、内容却是
        # 中文 —— 用户实测：「配音导出选择英文，生成的文件播放是中文」）。
        want_lang = str(job.target_lang or "").strip().lower()
        got_langs = {str((r or {}).get("target_lang") or "").strip().lower()
                     for r in rows}
        got_langs.discard("")
        if want_lang and (got_langs != {want_lang}):
            LOG.info(
                "dub: 复用的译文是 %s 的，导出要 %s ⇒ 自己再识别一遍",
                "/".join(sorted(got_langs)) or "（未知）", want_lang)
            job.warnings.append(
                "页面那次识别的译文是 {} 的，与本次目标语言 {} 不同 ⇒ "
                "已重新识别并翻译".format("/".join(sorted(got_langs)) or "未知",
                                          want_lang))
            return []

        out: List[DubSentence] = []
        untranslated = 0
        # ⚠️⚠️ **别叫 ``src``**（2026-11-30 修）——
        #
        # 这里的 ``src`` 是**入参**（源文件的 ``Path``）⇒ 一旦被语言代码
        # 覆盖，后面 ``src.name`` 就变成「字符串没有 name」⇒
        # ``AttributeError: 'str' object has no attribute 'name'``
        # ⇒ **整个导出作业当场崩**（实测：走「复用页面识别结果」这条路时
        # 必崩 —— 因为只有这条路才会走到下面那句 ``src.name``）。
        src_lang, tgt_lang = _lang_pair(job)
        for r in rows:
            orig = str(r.get("orig") or "").strip()
            trans = str(r.get("trans") or "").strip()
            if not orig or not trans:
                continue
            try:
                st = float(r.get("start_sec"))
                en = float(r.get("end_sec"))
            except (TypeError, ValueError):
                continue
            status = str(r.get("status") or "done")
            # ⚠️⚠️ **判据统一走** :func:`_judge_sentence`（2026-12-01）——
            # 与「流水线早合成」「最终列表」**同一份** ⇒ 三边口径一致。
            _s, _need, _untrans = _judge_sentence(
                src_lang, tgt_lang, orig=orig, trans=trans, status=status,
                start_sec=st, end_sec=en)
            if _s is None:
                continue
            if _untrans:
                untranslated += 1
            out.append(_s)
        if not out:
            return []
        if untranslated:
            job.warnings.append(
                "{} 句没翻出来（模型没给出译文）⇒ 这些句子只有原文，"
                "没有译文也没有配音".format(untranslated))
        # ⚠️⚠️ **覆盖度检查** —— 页面那次识别的句子**不一定覆盖整段**：
        #
        # * **行级翻译**（视频来源）是**前端字幕推进到哪一行才送来哪一行**
        #   ⇒ 用户拖过进度条 / 只看了一半 ⇒ **中间缺一截** ⇒ 复用会让
        #   导出的配音**缺内容**、字幕**缺行**。
        # * 句子级（音频文件）由**后端**整段送 ⇒ 覆盖是全的。
        #
        # ⇒ 判据：**最后一句的结束时间**要接近源时长（留 10% 余量）。
        # ⇒ 不满足 ⇒ **退回自己识别一遍**（宁可慢，也不能缺内容）。
        if duration_sec and duration_sec > 0:
            covered = max(s.end_sec for s in out)
            if covered < duration_sec * 0.9:
                LOG.info(
                    "dub: 复用结果只覆盖了 %.1fs / %.1fs ⇒ 自己再识别一遍",
                    covered, duration_sec)
                return []
        # ⚠️ **按时间排一遍** —— 行级翻译（视频来源）是前端**按字幕推进**
        # 逐行送来的，顺序理论上有保证，但排一次更稳。
        out.sort(key=lambda s: s.start_sec)
        job.warnings.append(
            "复用了页面上那次识别的结果（{} 句，没有重新识别）".format(len(out)))
        LOG.info("dub: 复用识别结果 %d 句（源 %s）", len(out), Path(src).name)
        return out

    # ------------------------------------------------------------------ #
    # TTS
    # ------------------------------------------------------------------ #
    def _synthesize(self, job: DubJob,
                    sentences: Sequence[DubSentence], *,
                    align: bool, origin_sec: float,
                    target_len: float = 0.0
                    ) -> Tuple[bytes, int, List[Tuple[float, float, float]]]:
        """逐句合成译文 ⇒ 拼成一条音轨（**顺序**合成 —— 不走流水线）。

        ⚠️ **这是「顺序」那条路**（复用页面那次识别结果时走它；回归脚本
        也直接调它）⇒ **签名与行为都保持原样**。
        ⇒ 流水线那条路见 :meth:`_synthesize_from_stage`。

        ⚠️ **两种拼法**：

        * ``align=True``（**视频**配音）—— **按原句时间戳落位**，并且
          **全局统一变速**：整条音轨用**同一个**变速比（解出来让成品与
          原片等长）⇒ **语速全程一致**（固定节奏），且每句仍然**钉在
          原句的起点** ⇒ 字幕与画面对齐不变。
        * ``align=False``（**纯音频**导出）—— **连续拼接**（句间 120 ms
          静音），**不变速**。纯音频不用跟画面对齐，连续念更像人说话。

        返回 ``(pcm, sample_rate, placements)``，``placements`` 是
        ``(原句起点, 译文起点, 译文终点)``（都是**容器时间轴**，秒）。
        """
        items, item_of, rate = self._synthesize_sequential(
            job, sentences, origin_sec=origin_sec)
        return self._assemble_track(
            job, sentences, items, item_of, rate,
            align=align, origin_sec=origin_sec, target_len=target_len)

    def _synthesize_from_stage(self, job: DubJob,
                               sentences: Sequence[DubSentence],
                               stage: "_DubTtsStage", *,
                               align: bool, origin_sec: float,
                               target_len: float = 0.0
                               ) -> Tuple[bytes, int, List[Tuple[float, float, float]]]:
        """**流水线**那条路：合成**已经在后台做完了** ⇒ 这里只组装。

        ⚠️ **为什么可以这样做**（2026-12-01）：
        变速比是**整条音轨**的性质 ⇒ 必须等**全部**句子的自然时长都知道
        ⇒ 但「合成」本身可以**提前**做完（边翻边合成）⇒
        **等待被藏进合成** ⇒ 两遍的算法**一个字都不用改**。
        """
        by_seq = stage.items
        items: List[Tuple[float, float, float, Any]] = []
        item_of: List[int] = []
        for seq in range(len(sentences)):
            got = by_seq.get(seq)
            if got is None:
                # ⚠️ **没译文 / 没合成**的那句 ⇒ 不占位置（零时长）。
                item_of.append(-1)
                continue
            items.append(got)
            item_of.append(len(items) - 1)
        if not items:
            raise RuntimeError("没有句子能合成")
        return self._assemble_track(
            job, sentences, items, item_of, stage.rate,
            align=align, origin_sec=origin_sec, target_len=target_len)

    def _synthesize_sequential(self, job: DubJob,
                               sentences: Sequence[DubSentence], *,
                               origin_sec: float
                               ) -> Tuple[List[Any], List[int], int]:
        """**顺序**逐句合成 ⇒ ``(items, item_of, rate)``。

        * ``items`` —— ``(原句起点, 原句终点, 自然时长, arr)``；
        * ``item_of`` —— 每句在 ``items`` 里的下标（**-1 = 没译文**，
          不占位置）；
        * ``rate`` —— TTS 的采样率。
        """
        import numpy as np

        from app.core.audio.tts_bridge import synthesize_pcm

        tts_lang = self._tts_language(job.target_lang)
        rate = 24000
        items: List[Tuple[float, float, float, Any]] = []
        item_of: List[int] = []
        for i, s in enumerate(sentences):
            if self._cancelled():
                raise RuntimeError("用户取消了")
            self._set_phase(job, "合成语音中",
                            0.55 + 0.28 * (i / float(max(1, len(sentences)))))
            # 原句在**容器**里的起点（ASR 给的是音轨相对时间）
            orig_start = origin_sec + float(s.start_sec)
            # ⚠️⚠️ **没译文的句子不合成**（2026-11-30 修）——
            #
            # 原来写的是 ``(s.trans or s.orig)`` ⇒ 译文为空时**拿原文去念**
            # ⇒ 英文音色把中文念出来 —— 这是「导出成英文却还有中文」的
            # **另一半**（前面是屏幕上显示，这半是声音里念）。
            text = (s.trans or "").strip()
            if not text:
                item_of.append(-1)
                continue
            _tts0 = time.time()
            _st: Dict[str, Any] = {}
            pcm, sr = synthesize_pcm(
                text=text,
                language=tts_lang or "auto",
                ref_speaker=job.ref_speaker,
                volume=0.6,
                stats=_st,
                model_id=str(getattr(job, "tts_model_id", "") or ""),
            )
            _tts_wall = time.time() - _tts0
            rate = sr
            arr = np.frombuffer(pcm, dtype="<f4")
            # ⚠️ **裁掉 TTS 自带的首尾静音**（见 ``_trim_silence``）——
            # 否则配音会比字幕慢半拍。
            arr = _trim_silence(arr, rate)
            dur = len(arr) / float(max(1, rate))
            items.append((orig_start, origin_sec + float(s.end_sec), dur, arr))
            item_of.append(len(items) - 1)
            # ⚠️ **每句的耗时证据**（2026-12-01 加）——「合成慢」到底是
            #    **模型慢**（infer_sec）还是**排队白等**（waited_sec）？
            #    ⇒ 分开记，页面/回归都拿它做判据。
            _tt = job.timings.get("tts_per_sentence")
            if not isinstance(_tt, list):
                _tt = []
            _tt.append({
                "chars": len(text),
                "wall_sec": round(_tts_wall, 3),
                "audio_sec": round(dur, 3),
                "infer_sec": round(float(_st.get("infer_sec") or 0.0), 3),
                "waited_sec": round(float(_st.get("waited_sec") or 0.0), 3),
                "retries": int(_st.get("retries") or 0),
            })
            job.timings["tts_per_sentence"] = _tt
        return items, item_of, rate

    def _assemble_track(self, job: DubJob,
                         sentences: Sequence[DubSentence],
                         items: List[Tuple[float, float, float, Any]],
                         item_of: List[int], rate: int, *,
                         align: bool, origin_sec: float,
                         target_len: float = 0.0
                         ) -> Tuple[bytes, int, List[Tuple[float, float, float]]]:
        """把合成好的 PCM **拼成一条音轨**（全局变速 + 按原句起点落位）。

        ⚠️ **顺序合成与流水线共用这一段** ⇒ 两条路的**结果必须逐字节一致**
        （回归脚本会比对）。

        ⚠️⚠️⚠️ **两遍**（2026-11-30 用户实测「逐句变速没法听」⇒ 改全局）——
        #
        #   ① **先按 TTS 自然语速**把全部句子合成出来（**不做任何变速**）
        #      ⇒ 得到每句的自然时长；
        #   ② 用这些时长**解出一个全局变速比**（整条音轨**共用**）⇒ 变速
        #      ⇒ 再按「钉在原句起点」落位。
        #
        # ⚠️ **为什么必须两遍**：变速比是**整条音轨**的性质（要让成品与
        # 原片等长），而每句的时长**合成完才知道** ⇒ 不先合成就没有
        # 解比值的依据。
        #
        # ⚠️ **代价**：全部 PCM 要同时留在内存里（10 分钟 ≈ 70 MB）—— 可接受。
        """
        import numpy as np

        from wdnapps_audio_chat.cards.qwen3_asr.tempo import (
            GlobalTempo, TEMPO_MAX, TEMPO_MIN, union_length,
        )

        # ⚠️⚠️ **placements 与 sentences 一一对应**（2026-11-30 修）——
        #
        # ``_render_video`` 拿 ``zip(sentences, placements)`` 配字幕 ⇒
        # 少一个就会**整体错位**（第 i 句的字幕拿到第 i+1 句的时间）。
        # ⇒ 没译文的句子也要**占一个位**（零时长）。
        placements: List[Tuple[float, float, float]] = []
        for i, s in enumerate(sentences):
            orig_start = origin_sec + float(s.start_sec)
            placements.append((orig_start, orig_start, orig_start))
        if not items:
            raise RuntimeError("没有句子能合成")

        # ⚠️ **TTS 阶段的汇总**（2026-12-01 加）——「合成慢」要能拆成
        #    **模型真在算**（infer_sec）/ **排队白等**（waited_sec）/
        #    **每句固定开销**（wall − audio）。
        _per = job.timings.get("tts_per_sentence") or []
        if isinstance(_per, list) and _per:
            _wall = sum(float(x.get("wall_sec") or 0.0) for x in _per)
            _aud = sum(float(x.get("audio_sec") or 0.0) for x in _per)
            _inf = sum(float(x.get("infer_sec") or 0.0) for x in _per)
            _wait = sum(float(x.get("waited_sec") or 0.0) for x in _per)
            _rt = sum(int(x.get("retries") or 0) for x in _per)
            job.timings["tts_total_sec"] = round(_wall, 3)
            job.timings["tts_sentences"] = float(len(_per))
            job.timings["tts_audio_sec"] = round(_aud, 3)
            job.timings["tts_infer_sec"] = round(_inf, 3)
            job.timings["tts_waited_sec"] = round(_wait, 3)
            job.timings["tts_retries"] = float(_rt)
            # ⚠️ **每句固定开销** = 墙钟 − 音频时长。
            #    ⇒ 这是「句数越多越吃亏」的那笔账（每句都要重开一次推理）。
            job.timings["tts_fixed_sec"] = round(_wall - _aud, 3)
            job.timings["tts_fixed_per_sentence_sec"] = round(
                (_wall - _aud) / float(len(_per)), 3)
            job.timings["tts_rtf"] = round(_wall / _aud, 3) if _aud > 0 else 0.0
            LOG.info("dub: TTS 汇总 wall=%.1fs 音频=%.1fs 固定开销=%.1fs "
                     "(%.2fs/句) 重试=%d 次(白等 %.1fs)",
                     _wall, _aud, _wall - _aud,
                     (_wall - _aud) / float(len(_per)), _rt, _wait)

        # ---------- 纯音频：连续拼接（不变速）--------------------------- #
        if not align:
            gap = np.zeros(int(rate * 0.12), dtype="<f4")
            pieces: List[Any] = []
            cursor = 0.0
            for k, (_o, _oe, dur, arr) in enumerate(items):
                if k:
                    pieces.append(gap)
                pieces.append(arr)
            for idx in range(len(sentences)):
                k = item_of[idx]
                if k < 0:
                    continue
                _o, _oe, dur, _arr = items[k]
                placements[idx] = (placements[idx][0], cursor, cursor + dur)
                cursor += dur
            joined = np.concatenate(pieces).astype("<f4")
            return joined.tobytes(), rate, placements

        # ---------- 视频配音：全局统一变速 + 按原句起点落位 --------------- #
        tempo = GlobalTempo()
        try:
            ratio, plan = self._plan_global_tempo(items, target_len)
            tempo.set_ratio(ratio)
            ratio = tempo.ratio

            # ① **统一变速**（每句用**同一个**比值 ⇒ 语速全程一致）
            squeezed: List[Tuple[float, float, float, Any]] = []
            for (o_start, o_end, dur, arr) in items:
                out = tempo.apply(arr, rate)
                squeezed.append((o_start, o_end,
                                 len(out) / float(max(1, rate)), out))

            # ② **落位**：钉在原句起点 + 不叠音（落位用**变速后的真实时长**）
            positions, total = self._layout(
                [it[0] for it in squeezed], [it[2] for it in squeezed])

            # ③ 回填 placements 与每句的证据
            drift_max = 0.0
            drift_n = 0
            for idx, s in enumerate(sentences):
                k = item_of[idx]
                if k < 0:
                    continue
                o_start, _o_end, dur, _arr = squeezed[k]
                start = positions[k]
                end = start + dur
                placements[idx] = (o_start, start, end)
                s.tempo = float(ratio)
                s.drift_sec = float(start - o_start)
                s.dub_start_sec = float(start - origin_sec)
                s.dub_end_sec = float(end - origin_sec)
                if s.drift_sec > 0.05:
                    drift_n += 1
                    drift_max = max(drift_max, s.drift_sec)

            # ④ 拼轨（按落位补静音 ⇒ 音轨和画面对齐）
            pieces = []
            pos = 0.0
            for (o_start, _o_end, dur, arr), start in zip(squeezed, positions):
                if start > pos:
                    pieces.append(
                        np.zeros(int(round((start - pos) * rate)),
                                 dtype="<f4"))
                pieces.append(arr)
                pos = start + dur
            joined = np.concatenate(pieces).astype("<f4")

            # ⑤ 如实报告（作业 warnings）
            human = tempo.human()
            if human:
                job.warnings.append(human)
            if abs(ratio - 1.0) <= 0.005:
                job.warnings.append(
                    "配音与原声时长接近 ⇒ 未变速（固定节奏 = TTS 自然语速）")
            if drift_n:
                job.warnings.append(
                    "有 {} 句被前面的句子往后挤（最多 {:.2f} 秒）⇒ 这几句的"
                    "配音比原句晚开始".format(drift_n, drift_max))
            if target_len > 0 and total > target_len + 0.05:
                job.warnings.append(
                    "变速比顶到上限 {:.2f}× 仍比原片长 {:.2f} 秒 ⇒ 片尾会"
                    "冻结补尾".format(TEMPO_MAX, total - target_len))
        finally:
            tempo.close()
        return joined.tobytes(), rate, placements

    # ------------------------------------------------------------------ #
    @staticmethod
    def _layout(orig_starts: Sequence[float], durs: Sequence[float]
                ) -> Tuple[List[float], float]:
        """按「**钉在原句起点** + **不叠音**」规则算落位。

        返回 ``(每句的起点, 音轨总长)``。

        ⚠️ **落位规则**（不变）：``start = max(原句起点, 上一句的结束)``
        ⇒ 两句永远不会叠在一起念（叠音会把词拦腰盖掉 ⇒ 不可用）。

        ⚠️ **为什么钉在原句起点**（而不是「从 0 连续排」）—— 字幕是按
        **原声**节奏烧的（``_render_video``）⇒ 配音钉在原句起点 ⇒
        **字幕与配音天然同步**，画面也不会被拉长/压短。
        """
        positions: List[float] = []
        cursor = 0.0
        for o, d in zip(orig_starts, durs):
            start = max(float(o), cursor)
            positions.append(start)
            cursor = start + float(d)
        return positions, cursor

    # ------------------------------------------------------------------ #
    def _plan_global_tempo(self, items: Sequence[Tuple[float, float, float, Any]],
                           target_len: float
                           ) -> Tuple[float, Dict[str, Any]]:
        """解出**全局统一**的变速比（整条音轨共用一个）。

        ⚠️ **算法**（2026-11-30）：

        1. **自然语速落位** ⇒ 天然总长 ``natural_total``；
           装得下（``natural_total <= target_len``）⇒ **不变速**
           （固定节奏 = TTS 自然语速），尾巴补静音即可；
        2. **内容比值** ``dub_total / orig_union`` —— 配音的总语音时长
           除以**原声语音的总时长**（**并集**，因为 ASR 的窗口会重叠）⇒
           这个比值让「配音占用的时间」与「原声占用的时间」一致 ⇒
           **句间的呼吸（空隙）保持原样**；
        3. 按这个比值落位 ⇒ 还是装不下 ⇒ **再压一点**（二分）⇒ 但
           **不低于内容比值**（再慢就不是「装进去」而是「拖慢」了）。

        ⚠️ **为什么不用「整条音轨一次性 sox tempo」** —— 那会把**句间
        的空隙也一起压掉**（⇒ 呼吸感消失），而且**字幕时间轴要整体缩放**
        （⇒ 字幕会相对画面越走越偏）。逐句用**同一个**比值压缩、空隙按
        原时长保留 ⇒ 两个问题都没有。
        """
        info: Dict[str, Any] = {}
        from wdnapps_audio_chat.cards.qwen3_asr.tempo import (
            TEMPO_MAX, TEMPO_MIN, union_length,
        )
        starts = [float(it[0]) for it in items]
        durs = [float(it[2]) for it in items]

        _pos, natural_total = self._layout(starts, durs)
        info["natural_sec"] = round(float(natural_total), 3)
        if target_len <= 0 or natural_total <= target_len:
            info["ratio"] = 1.0
            info["planned_sec"] = round(float(natural_total), 3)
            return 1.0, info

        # ② 内容比值
        dub_total = float(sum(durs))
        orig_union = union_length([(float(it[0]), float(it[1])) for it in items])
        content = (dub_total / orig_union) if orig_union > 0 else 1.0
        info["dub_total_sec"] = round(dub_total, 3)
        info["orig_union_sec"] = round(orig_union, 3)
        info["content_ratio"] = round(float(content), 4)

        ratio = float(min(max(content, TEMPO_MIN), TEMPO_MAX))
        _pos, total = self._layout(starts, [d / ratio for d in durs])
        if total > target_len:
            # ③ 装不下 ⇒ 再压一点（**不低于**内容比值）
            lo, hi = ratio, float(TEMPO_MAX)
            _p, t_hi = self._layout(starts, [d / hi for d in durs])
            if hi > lo and t_hi <= target_len:
                for _ in range(24):
                    mid = (lo + hi) / 2.0
                    _p, t = self._layout(starts, [d / mid for d in durs])
                    if t <= target_len:
                        hi = mid
                    else:
                        lo = mid
                ratio = hi
            else:
                ratio = hi
            _pos, total = self._layout(starts, [d / ratio for d in durs])
        info["ratio"] = round(float(ratio), 4)
        info["planned_sec"] = round(float(total), 3)
        info["target_sec"] = round(float(target_len), 3)
        return ratio, info

    @staticmethod
    def _tts_language(target_lang: str) -> str:
        """目标语言（provider 的 key）⇒ TTS 的语言 id。"""
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.interp import (
                _TTS_LANG_BY_PROVIDER,
            )
            return _TTS_LANG_BY_PROVIDER.get(target_lang or "", "")
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------------ #
    # 视频
    # ------------------------------------------------------------------ #
    def _render_video(self, job: DubJob, source: Path, out_audio: Path,
                      pcm: bytes, sr: int, sentences: Sequence[DubSentence],
                      placements: Sequence[Tuple[float, float, float]],
                      origin_sec: float) -> None:
        """烧双字幕 + 换音轨 + 重新封装。"""
        from wdnapps_audio_chat.cards.qwen3_asr.video_burn import (
            SubtitleCue, render_dubbed_video,
        )

        # ⚠️⚠️ **字幕时间轴 = 配音的实际时间轴**（2026-11-30 改）——
        #
        # 原来用「**原句起点**」当 cue 起点 ⇒ 在**全局统一变速**下，
        # 某句被前面的句子挤后（``drift_sec`` > 0，最坏 ~3 s）⇒
        # ① 字幕会**提前好几秒**出现；② 更糟的是「相邻两条重叠时截短前一条」
        # 会把这条字幕**在它念完之前就截掉** ⇒ 观众看到的是「下一句的字幕
        # 压在当前这句的声音上」。
        #
        # ⇒ 改成用 **配音的实际起止**（``a_start`` / ``a_end``）⇒
        # **字幕出现的时刻 == 这句被念出来的时刻** ⇒ 原文与译文两行都
        # 跟着声音走（画面相对字幕最多偏 ``drift_sec``，那是配音本身的
        # 落位漂移，**已经如实报在作业的 warnings 里**）。
        #
        # ⚠️ 没译文的句子 ⇒ 配音的起止都是原句起点 ⇒ 等于「只有原文、
        # 没有译文」的那一条 ⇒ 时间轴不变。
        cues = []
        for s, (orig_start, a_start, a_end) in zip(sentences, placements):
            start = float(a_start)
            end = float(a_end)
            if end - start < _MIN_CUE_SEC:
                end = start + _MIN_CUE_SEC
            cues.append(SubtitleCue(start_sec=start, end_sec=end,
                                    orig=s.orig, trans=s.trans))
        # ⚠️ **相邻两条重叠时截短前一条**（**不**推迟后一条）——
        # 推迟会让字幕偏离声音；截短只影响「上一句多显示多久」。
        for i in range(len(cues) - 1):
            nxt = cues[i + 1].start_sec
            if cues[i].end_sec > nxt:
                cues[i].end_sec = max(cues[i].start_sec + _MIN_CUE_SEC, nxt)

        out_video = self._output_path(job, ".mp4")

        def _progress(pct: float, msg: str) -> None:
            self._set_phase(job, "烧字幕并重新封装", 0.88 + 0.11 * pct)

        result = render_dubbed_video(
            source,
            out_video,
            audio_pcm=pcm,
            audio_sample_rate=sr,
            cues=cues,
            fps=25,
            progress=_progress,
            cancel=self._cancelled,
        )
        job.video_path = str(out_video)
        # ⚠️ **登记进产物清单**（2026-11-28）—— 与音频产物同一个清单 ⇒
        #    页面的下拉里两个都在。
        self._register_artifact(job, out_video, "video",
                                duration_sec=_media_duration_sec(out_video))
        for w in result.warnings:
            job.warnings.append(w)
        if result.frames == 0:
            raise RuntimeError("视频没有解出任何画面（源文件可能不是 H.264）")


def _urlquote(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")


_ENGINE: Optional[DubEngine] = None
_ENGINE_LOCK = threading.Lock()


def get_dub_engine() -> DubEngine:
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = DubEngine()
        return _ENGINE


def close() -> None:
    """关服务时停掉正在跑的作业。"""
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is not None:
            try:
                _ENGINE.stop()
            except Exception:  # noqa: BLE001
                pass
            _ENGINE = None
