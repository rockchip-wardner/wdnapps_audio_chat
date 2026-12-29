"""Qwen3-ASR 流式语音识别服务。

链路
====

::

    浏览器上传 wav
        → POST /api/qwen3-asr/transcribe（multipart）
        → WAV 解析成 (PCM, 采样率, 声道, 位宽)
        → ComputeRegistry.get_session("swcap_audio_asr")
        → wdndds RPC（compute_worker 子进程里的 LLMLocalSession）
        → wdnai ASRBackend.run_audio(online=True)
        → 每秒一块增量解码，**每轮**通过 sink observer 发出一个 JSON 载荷
        → wdndds 的 RELIABLE delta 旁路 topic 回到主进程
        → 本服务解析后广播给浏览器（WebSocket）

为什么走 delta 旁路而不是 reply
------------------------------

一次流式识别 = N 轮 LLM（1 秒音频一块），reply 通道在推理期间是「聋」的，
只有 **全部轮次跑完**才回一句话 —— 那样就看不到「实时刷新」了。
``on_delta`` 是 SDK 唯一的一条流式通道（``LLMLocalSession`` 把它注册成
sink observer，wdndds 把它转发到 RELIABLE 旁路 topic），所以增量输出
只能走它。

worker 端不需要认识 ASR
----------------------

``wdnai`` 的 ASR backend 每轮发一个 JSON 载荷（``{"type":"asr_round",
"committed":…, "unfixed":…, "language":…, "final":…}``）。worker 只负责
把文本递出去，**不解析**它 —— 解析发生在主进程（本模块）和浏览器里。
这与「worker 只做传输、不理解 schema」的原则一致。

两种显示模式
============

* **实时单行**（对应 C demo 的 ``-s``）：一行里，已确认文本 + 蓝色未确认
  尾巴，整行原地刷新。
* **逐轮明细**（对应 C demo 的默认输出）：每轮一行，显示该轮确认的增量
  与未确认尾巴。

两种模式吃的是**同一份**数据（每轮的 committed / unfixed），只是渲染
方式不同 —— 和 C demo 一样。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.core.audio.capture import (CAPTURE_N_CHANNELS, CAPTURE_SAMPLE_RATE,
                                    CAPTURE_SAMPLE_WIDTH, PcmFeedBuffer)
from app.core.audio.endpoint import (AdaptivePauseDetector, EndpointConfig,
                                    EndpointDetector, rms_dbfs, to_mono_s16)
from app.core.config import asr_live_enabled

#: ⚠️ **停顿检测**（2026-12-01）—— 切句时用来判断「这个标点处说话人是不是
#: 真的停顿过」⇒ 切点更自然。**纯 numpy，零新依赖**（见 ``pauses.py``）。
from wdnapps_audio_chat.cards.qwen3_asr.pauses import has_pause_at

_LOG = logging.getLogger("qwen3_asr")

#: 每个 WS 订阅者最多缓存多少帧（溢出丢最旧）。
_SUB_QUEUE_MAX = 500

#: 文件 / 视频模式下，**单个 SDK 流式会话**最长音频（秒）。
#:
#: 超过就切一个新会话（新 ``asr_stream_id``）—— worker 侧的流式会话
#: 状态（``audio_embed_history`` / ``committed_token_ids``）随音频
#: **单调增长**，不切就会把内存吃满。
#:
#: ⚠️ **为什么是 60 s 而不是「一次跑到底」**
#: --------------------------------------
#: C++ 参考实现（``rknn3-model-zoo/examples/Qwen3_ASR/cpp/online_main.cc``）
#: 里有两条硬约束，SDK 的 Python 版逐条对齐了，但**主进程这一层**
#: 原先只对齐了前者：
#:
#: 1. ``ONLINE_MAX_AUDIO_SECONDS = 60`` —— 注释原文「流式模式下，最长推理
#:    60秒(音频过长会导致RTF降低)」。原因是**每轮都会把整段
#:    ``audio_embed_history`` 重新 prefill 一遍**，成本随长度线性增长。
#: 2. ``build_llm_input()`` 里有 ``MAX_CONTEXT_LEN`` 检查，超了直接返回
#:    -1 报错（SDK 侧缺这一条）。
#:
#: 所以「长音频不截断」的正确实现是 **分段会话**，不是 **单个超长会话**：
#: 段内用增量会话，段间切 ``asr_stream_id``。段边界不丢内容 ——
#: 收尾那次调用带 ``asr_stream_final=True``，末块不砍尾（对齐 C demo 的
#: ``is_last``）。
#:
#: 60 s = C++ demo 的 ``ONLINE_MAX_AUDIO_SECONDS``；实测（见
#: :data:`_STALL_ROUNDS_LIMIT` 的说明）模型在 ~26~40 s 后就可能停止
#: 推进，60 s 是留了余量的上限。
_FILE_SESSION_MAX_SEC = 60.0

#: **停滞检测阈值**（连续多少轮「已确认文本没有增长」就判定模型卡住）。
#:
#: 增量会话的推进规则（C++ ``online_main.cc:482-497`` / SDK
#: ``asr.py::_run_online_block``）：
#:
#:     stable_count = len(round_tokens) - ONLINE_ROLLBACK_TOKENS
#:
#: 即 **每轮只回退末尾 5 个 token**，其余全部提交。而模型每轮至少会
#: 重述这 5 个回退 token —— 于是当某一轮「这一秒音频没有新内容」
#: （静音 / 纯音乐 / 人声间隙）时：
#:
#: * ``len(round_tokens) == 5`` → ``stable_count == 0`` → **一个 token
#:   都不提交** → ``committed_token_ids`` 不变；
#: * 下一轮模型看到的「已确认文本」和上一轮**完全相同**，输入不变
#:   → 输出不变 → 又只吐 5 个回退 token → **永久自锁**。
#:
#: 实测（97 分钟真人访谈视频）：t≈26 s 触发自锁，之后 **395 秒零
#: 输出**；直到某一轮模型偶然多吐几个 token 才解冻，然后把积压的
#: 内容一次性倒出来（每轮 +700 字，远超语速），文本与音频彻底脱节，
#: 最后退化成 ``<小红帽>《小红帽》`` 式的无限重复。
#:
#: 判定用「已确认文本连续 N 轮长度不变」—— 这个信号在 SDK 侧等价于
#: ``stable_count == 0``，但**不需要改 SDK**（round 帧里就有）。
#:
#: 取 8 轮（8 秒）：跳过前 4 轮的「冷启动」窗口（前 4 轮本来就不提交，
#: 见 C++ 的 ``remaining_rollback_rounds``），又不至于让正常停顿
#: （几秒的沉默）误触发。
#:
#: ⚠️ **「还没确认过任何东西」不算停滞**（v0.34 实测修正）：热身期实测要
#: 到**第 10 轮**才第一次提交 ⇒ 按「连续 8 轮没增长」判，**每段开头都会
#: 误切一刀**（实测中文《圆桌派》每个会话都在 10.1 s 处被切掉），上下文
#: 白丢、还要再热身一轮。⇒ 「committed 还是空」时**不计轮数**；真正的自锁
#: 是「**确认过东西之后**停止增长」。
_STALL_ROUNDS_LIMIT = 8

#: **文件 / 视频源的回滚窗口**（SDK ``asr.py`` 的 ``online_rollback_*``）。
#:
#: ⇒ **本卡不覆盖，用 SDK 默认的「4 轮 / 5 token」**
#: （``online_rollback_rounds=4`` / ``online_rollback_tokens=5``）。
#:
#: ⚠️⚠️ **为什么不用更小的窗口**（2026-11-24 实测推翻了一个错误结论）：
#:
#: 曾有一版把文件源默认窗口收窄到 **1 轮 / 3 token**，理由是「4/5 会把句首
#: 8 个词吞掉」。**这个结论在当前 SDK 上不成立** ——
#:
#: 1. **SDK 的已确认文本是只追加的**（``asr.py`` ``_OnlineDecoder.add``：
#:    ``self.committed += delta``）⇒ 一旦提交过就**不可能**再被丢掉；
#: 2. **第一次提交发生在第 5 轮**（``chunk_idx >= rollback_rounds``），
#:    而那一轮提交的是**整段假设**（含句首）⇒ 句首**不会**丢；
#: 3. 实测（英文素材 ``asr_en.wav``，整文件一次转写，各跑两遍）：
#:
#:    ==========  =======================================  ==================
#:    轮 / token  最终文本                                  与 C++ demo
#:    ==========  =======================================  ==================
#:    4 / 5       ``Uh huh. Oh yeah, yeah! He wasn't …``    **逐字节相同** ✓
#:    1 / 3       ``Uh huh. Oh yeah, yeah. He wasn't …``    差一个标点 ✗
#:    ==========  =======================================  ==================
#:
#:    ⇒ **4/5 的输出与 C++ demo、板载 agent（``tools/asr_mic_agent.py``，
#:    走 SDK 默认）逐字节一致**；1/3 与它们**不一致**（``yeah!``→``yeah.``）。
#:    长中文素材（``asr_zh_seek_test.mp4``）上两者**措辞显著不同**
#:    （214 字 vs 177 字）⇒ 不是「标点差异」，是**实打实的转写差异**。
#:
#: 4. **全仓的标定都是按「热身 4 轮」算的**，收窄窗口会让它们集体失配：
#:    * 切会话策略（:data:`_FILE_SESSION_MIN_SEC` = 40 s）按「热身期占比
#:      4/40 = 10%」权衡（见下）；
#:    * 停滞检测硬编码「前 ``rollback_rounds``（**4**）轮不允许提交」；
#:    * 前端拖动回看的 ``SUB_SEEK_LEAD_IN_SEC`` = 8 s 也是按 4 轮热身补偿。
#:
#: ⇒ **保留 SDK 默认**（一个窗口、一套标定、一份答案）。
#: ⚠️ 调用方**显式传了**仍然优先（``/transcribe`` 的 form 字段
#: ``rollback_rounds`` / ``rollback_tokens``）—— 需要对比时随时能切。
#:
#: ⚠️ **实时流也一样用 SDK 默认**（麦克风要的是「低延迟 + 模型能自我纠正」）。


#: **停顿检测阈值**：连续多少轮「模型当前的假设文本**完全没变**」算说话停顿。
#:
#: 为什么需要它（声学检测不够用）：真实视频/录音的底噪往往很高 ——
#: 实测《圆桌派》片段的每秒 RMS 中位数 **-23.6 dBFS**、最低才 -58.7，
#: 低于 -40 dBFS 的秒数 150 秒里只有 2 秒 → **绝对能量门限根本切不出停顿**。
#:
#: 而「模型没有产出新内容」是**零延迟**的说话停顿信号：假设文本
#: （``unfixed``）是模型对**当前这一秒**的猜测，说话停了它就不增长。
#:
#: ⚠️ **``unfixed`` 到底是什么**（SDK ``asr.py:1076`` / ``1339-1396``）
#: ---------------------------------------------------------------
#: 它**不是**累积的假设，而是**当前轮输出的尾巴**：
#:
#:     stable_count = len(round_tokens) - rollback_tokens   # 回退末尾 5 个
#:     new_unfixed  = round_tokens[stable_count:]          # ← 就是这 5 个
#:
#: 也就是说 ``unfixed`` ≈ 「**模型刚说到的前沿那 5 个 token**」。
#: 人在说话 → 每轮都有新 token 涌进前沿 → 尾巴**每轮都变**；
#: 人停下了 → 模型没有新东西可说，只是把同一段文本再吐一遍 → 尾巴
#: **一字不差**。所以「尾巴内容完全相同」= 「模型这一秒什么都没产出」。
#:
#: ⚠️ **必须比「内容」，不能只比「长度」**（v0.32 实测修正）
#: --------------------------------------------------------
#: 最初实现比的是「假设文本的**长度**」没变。实测中文《圆桌派》150 秒里
#: 这样的「等长」出现了 **21 次**，但其中只有 **1 次**内容也相同
#: （t=124，真静音，dB=-58.7）；其余 **20 次都是模型在改写**（内容变了、
#: 长度恰好一样）。按长度判 → 在 41 秒处误切一刀，切口落在句子中间 →
#: 新会话开头就是残句「要缩短在一分钟以内。」
#:
#: 改成比「**内容完全相同**」之后，误报全部消失：只剩那 1 处真静音。
#: 这也符合 ``unfixed`` 的真实语义（见上）—— 说话停了，前沿那 5 个 token
#: 就一字不差地重复。
#:
#: 取 2 轮：即「**连续 2 轮假设文本一字不差**」≈ 说话停了约 1 秒。
#: 1 轮太弱（模型偶尔会重复），2 轮实测与真实停顿吻合。
#:
#: ⚠️ 这个信号**没有**「已确认文本滞后」的问题 —— 它看的是**假设**
#: （实时），不是 confirmed（滞后 4~5 轮）。
#:
#: ⚠️ 反过来也成立：**连续讲话（访谈/播客）里真停顿很少** ——
#: 《圆桌派》150 秒只有 1 处。这类内容下「找不到停顿」的切口只能落在
#: 60 s 硬上限上（见 :data:`_FILE_SESSION_MAX_SEC`），仍会有碎片 ——
#: 要根治得靠「回看（look-back）」，见 AGENTS.md。
_PAUSE_ROUNDS_LIMIT = 2

#: **回看窗口**（秒）：切会话时把**最近这么多秒**的音频再喂一遍给新会话。
#:
#: 为什么必须回看
#: --------------
#: SDK 的增量会话里，**音频历史就是上下文**（``asr.py:1043`` 的
#: ``prefix + audio_embed_history + postfix + committed_segment``）。
#: 换 ``stream_id`` ⇒ 新会话 ⇒ **音频历史清零** ⇒ 新会话是「零上下文」。
#:
#: 零上下文的直接后果（实测，中文音频）：
#:
#: * **语种判错** —— 模型每轮都吐 ``language <lang>``（``asr.py:1391``
#:   保留**最新**的猜测），零上下文时把中文判成 **English** ⇒
#:   整段输出变成英文（用户报「拖动后全是英文输出」）；
#: * **文本与音频脱节** —— 没有上下文，模型只能瞎猜 ⇒ 同一句英文重复
#:   二十多次（用户报「中间有概率出现停滞」）。
#:
#: ⇒ 切会话时把末尾的音频**再喂一遍**，新会话就有上下文了：语种判对、
#: 文本接得上。
#:
#: ⚠️ **重复文本不用额外去重** —— 前端的时间轴有重叠守卫
#: （``app.js::_buildSubTimeline`` 的 ``guardEnd``）⇒ 回看那一段的行
#: 会被自动丢掉（前端时间轴是**绝对**时间 ⇒ 重叠判定天然成立）。
#:
#: ⚠️ **回看的轮次不参与停滞 / 停顿检测** —— 那是在**重放旧音频**，
#: ``committed`` 的增长不代表「当前音频有新内容」。
#:
#: ⚠️ **句子级翻译要跳过回看区间**（``_tr_emit``）—— 回看的文本上一段
#: 已经翻过一遍，再翻一次就是重复译文。
#:
#: 取 10 秒：够模型判准语种（连续语音 8~10 秒足够），代价也小
#: （RTF≈0.18 ⇒ 一次回看多花 1.8 秒墙钟）。
_LOOKBACK_SEC = 10.0

#: **模型「重复自己」的判定阈值**（字符数）。
#:
#: Qwen3-ASR 的提示词里 **system 是空的**（见 SDK 的 ``_build_chat_embeds``
#: —— 只有 ``<|im_start|>system\n<|im_end|>``，没有「请转写」这类指令）。
#: ⇒ 音频里一旦出现**问句**，模型会**当成问答**来回答：先答一遍（有时
#: 答成英文），再**把自己的答案复述一遍** ⇒ 已确认文本里出现整段重复。
#:
#: 实测《圆桌派》（一整集，114 段 / 4280 轮）里「新增文本与更早文本的
#: 最长公共子串」的分布**极其干净**：
#:
#: ==============  ======  ==========================================
#: 公共子串长度      轮数    说明
#: ==============  ======  ==========================================
#: < 4               4004   正常
#: 4 / 5 / 6 / 7 / 8  111/47/14/6/3   真人重复（"那个，那个"、"multitasking，"）
#: 11 / 13           1/6    **真人重复**（"《红楼梦》里边有好多的悲剧啊！"）
#: **≥ 14**          **87**   **全是模型退化**（17~76 字）
#: ==============  ======  ==========================================
#:
#: ⇒ 阈值取 **14**（13 那一档还有真人重复 ⇒ 不能更低）。
#:
#: ⚠️ 阈值不能更低：13 字那一档里混着**真人**的重复（说话人真的又说
#: 了一遍）⇒ 误判会把真话剪掉。
#: ⚠️ 也不能更高：模型退化的第一轮往往只是**改写**（公共子串只有 6~12
#: 字），要等它**复述**到足够长才认得出 ⇒ 那一两轮的胡话已经在屏幕上了。
_REPEAT_MIN_CHARS = 14

#: **「同一段里自我复读」**的判定阈值（字符数）。
#:
#: 比 :data:`_REPEAT_MIN_CHARS` 更严（同一段里出现**两次**才算）⇒ 阈值
#: 可以小一些。实测《圆桌派》EP01 整集（4280 轮）：阈值 12 命中 **7 轮，
#: 全是退化**、**0 误报**。
#:
#: ⇒ 它兜的是「与更早文本重复」那条判据的盲区：模型把同一句**在同一轮
#: 里**说两遍时，与更早文本的公共子串可能只有 17 字（实测
#: ``Human Rights Watch（人权观察）：Human Rights Watch（《人类权利观察》）``）
#: ⇒ 达不到 20 ⇒ 靠这条兜住。
_SELF_REPEAT_MIN_CHARS = 12

#: **「模型在说英文」**的判定阈值（连续非中文字符数）。
#:
#: Qwen3-ASR 的提示词里 **system 是空的** ⇒ 音频里出现**问句**时，模型会
#: **当成问答**来回答，而且**用英文**回答（它自己知道这段是中文）。
#: 实测《圆桌派》EP01 一整集（5303 轮）里，这种「英文回答」出现 **36 次**，
#: 内容全是百科腔：
#:
#: * ``Human Rights Watch is a non-profit organization that advocates for
#:   human rights``（出现了 9 次，每次措辞略不同）
#: * ``Human Rights and Democracy: A History of the Global Movement…``
#: * ``The following is a question: What are the main problems``（模型自己
#:   写出来了！）
#: * 甚至有 ``<img alt="https://www.cheerleader.com/2019-548367" …>``
#:   （模型在编 HTML）
#:
#: ⇒ 判据：模型**自报语种是中文**，但新增文本里有一整段**连续的非中文**
#: （≥ 阈值）⇒ 它不是在转写，是在**回答** ⇒ 那一截要剪掉。
#:
#: ⚠️ **阈值怎么定的**（同一集，5303 轮）：「新增文本里最长的一段连续非
#: 中文」的分布是 —— **< 8 字：4206 轮**（正常）；8~18 字：29 轮（**真人
#: 的英文**："to crazy啊"、"multitasking，"、"around the world."）；
#: **≥ 20 字：36 轮（全是臆造）**。⇒ 阈值取 **20**（18 与 20 之间没有
#: 样本，取 20 ⇒ 真人英文一律不动）。
#:
#: ⚠️ **为什么不是「模型说了英文就整段剪」**：媒体本身就是英文时，模型
#: 自报的语种也是 English ⇒ 判据不成立 ⇒ 不会误伤 ✓。
_LATIN_RUN_MIN = 20

#: 自报语种是这些 ⇒ 才做「英文臆造」判定（中文 / 粤语 / 日文 / 韩文）。
_CJK_LANGUAGES = frozenset((
    "chinese", "mandarin", "cantonese", "yue", "zh", "zh-cn", "zh-tw",
    "japanese", "ja", "korean", "ko",
))

#: 模型跑偏时吐出的**网页标记**（实测 2026-11-23，用户报「翻译中途冒出
#: ``<font size="10"> </ font></``」）。
#:
#: ⚠️ **为什么单独判**：``_latin_cut`` 的阈值是「**连续 20 个**非中文字符」
#: ⇒ 一段**短的**网页标记（``<font size="10">`` = **16 字**）**够不着**
#: ⇒ 溜进公开文本 ⇒ 进字幕、进翻译、被 TTS 念出来（实测用户那轮 TTS
#: 队列里就是 ``', approval by the boss. Now, Xu老师先说来开 徐老'``）。
#:
#: ⇒ **真人说话不会打出 ``<标签>``** ⇒ 见到就是模型在胡话 ⇒ 剪。
#:
#: ⚠️ **判据必须够窄**（不然会误伤数学讲座）：
#:
#: * **只认「完整标签」**（``<font size="10">``）—— 真人说话不会有
#:   ``<`` 后面跟字母又紧跟 ``>``；
#: * **只认「已知 HTML 标签名」或「带引号属性」** —— ``<b>`` / ``<i>`` /
#:   ``<p>`` 这些**单字母**标签和数学式（``a<b>c``）撞车 ⇒ **不算**；
#: * **「没闭合的标签头」（``<font``）一律不剪** —— 它和 ``a<b`` 没法
#:   区分 ⇒ 宁可放过（真垃圾会被前一轮的完整标签判据带走）。
_MARKUP_TAG_RE = re.compile(
    r"<[A-Za-z/!?][A-Za-z0-9_:-]*"
    r"(?:\s+[A-Za-z0-9_:-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+))*"
    r"\s*/?>")
#: 已知 HTML 标签（**去掉单字母的** —— ``b`` / ``i`` / ``p`` / ``a`` 会和
#: 数学式、英文缩写撞车）。
_HTML_TAGS = frozenset((
    "font", "img", "div", "span", "table", "thead", "tbody", "html", "body",
    "script", "style", "meta", "link", "video", "audio", "source", "track",
    "iframe", "canvas", "svg", "strong", "em", "code", "pre", "title", "head",
    "center", "input", "button", "select", "option", "label", "ul", "ol",
    "li", "td", "th", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "br", "hr",
    "form", "section", "header", "footer", "nav", "aside", "main", "figure",
    "small", "big", "sub", "sup", "cite", "kbd", "samp", "var", "dfn",
    "ins", "del", "abbr", "address", "article", "blockquote", "caption",
    "col", "colgroup", "dl", "dt", "dd", "fieldset", "legend", "optgroup",
    "output", "progress", "meter", "details", "summary", "dialog",
    "template", "picture", "data", "time", "mark", "ruby", "bdi", "bdo",
))


def _is_cjk_language(lang: str) -> bool:
    """这个语种是不是「以中文为主」的那一类。"""
    return (lang or "").strip().lower() in _CJK_LANGUAGES


def _text_has_cjk(text: str) -> bool:
    """正文里有没有**汉字**（用来判「模型把中文说成了英文」）。

    ⚠️ **为什么要单独判**（实测 2026-11-23，用户报「翻译中途冒出
    ``<font size="10"> </ font></``」）：模型跑偏时**自报的语种会跟着跑偏**
    ⇒「自报 English + 正文全是汉字」就是跑偏的指纹 ⇒ 不能采信那个语种。
    """
    for ch in text or "":
        if "一" <= ch <= "鿿":
            return True
    return False


def _text_has_letters(text: str) -> bool:
    """正文里有没有**字母**（任何文字系统的字母都算）。

    ⚠️ 与 :func:`_text_has_cjk` 配对：判「自报中文系但正文是**别的文字**」
    时不能只看汉字 —— 日文（假名）/ 韩文（谚文）**一个字汉字都没有** ⇒
    只能问「有没有字母」。
    """
    return any(ch.isalpha() for ch in (text or ""))


def _language_to_lock(lang: str, text: str) -> str:
    """这一轮能不能把「**这段媒体**的语种」锁成 ``lang``？

    返回采信后的语种；``""`` = **现在还不能锁**（等下一轮）。

    ⚠️ **为什么不能一见自报就锁**（实测 2026-11-24，M36，用户报「音频文件
    的**前两句没翻译**，而且**每句显示两遍**」）：

    英文素材（``asr_en.wav``）的**第 1 轮**长这样::

        round=1  language=Chinese  committed=""      ← 一个字都还没提交

    ⇒ 那一轮的语种**只是模型在猜**（音频开头是音乐 ⇒ 猜成中文）⇒ 采信它
    ⇒ 这段媒体被**永久**标成中文（``_language`` 是「只填一次」的）⇒
    前两句送去翻译时源语=中文、目标语=中文 ⇒ **「源语与目标语相同」**
    ⇒ **直接跳过** ⇒ 面板上只剩原文（还显示两遍）。

    ⇒ **两条规则**：

    1. **没有「已确认的正文」⇒ 不锁** —— 零上下文时模型只是在猜；
    2. **自报中文系但正文是拉丁字母 ⇒ 不锁** —— 自相矛盾 ⇒ 等一个
       **自洽**的轮次（自报中文 + 正文有汉字）。

    ⚠️ 规则 2 按**文种**判，不按语言名 ⇒ 日文（假名）/ 韩文（谚文）
    不会被误伤（它们没有汉字，但也不是拉丁字母）。

    ⚠️ **「自报非中文系 + 正文全是汉字」仍然按正文来**（模型跑偏 ⇒ 标成
    中文）—— 与既有口径一致。
    """
    lang = _valid_language(lang)
    if not lang:
        return ""
    text = (text or "").strip()
    if not text:
        # 规则 1 —— 还没有「已确认的正文」⇒ 模型只是在猜 ⇒ 不锁。
        return ""
    if _is_cjk_language(lang):
        # 自报中文 / 日文 / 韩文 ⇒ 正文得是**同一族**的文种才算自洽。
        detected = ""
        try:
            # ⚠️ **文种判据只有一份** —— 放宿主（见
            # ``app/core/translate/npu_provider.py``）⇒ 这里 import 复用。
            from app.core.translate.npu_provider import detect_text_language
            detected = detect_text_language(text) or ""
        except Exception:  # noqa: BLE001 — 宿主不在 ⇒ 按「不是 CJK」处理
            detected = ""
        if detected in ("zh-CN", "ja", "ko") or _text_has_cjk(text):
            return lang
        if _text_has_letters(text):
            # 规则 2 —— 正文是拉丁/西里尔… ⇒ 与「中文系」自相矛盾 ⇒ 不锁。
            return ""
        # 还没有文种证据（只有数字/标点）⇒ 等下一轮。
        return ""
    if _text_has_cjk(text):
        # 模型跑偏（自报非中文系、正文全是汉字）⇒ 按正文来（既有口径）。
        return "Chinese"
    return lang


def _markup_cut(growth: str) -> Optional[int]:
    """新增文本里有没有**网页标记**（模型跑偏的指纹）？返回它的起点。

    ⚠️ **为什么要有**（实测 2026-11-23，用户报「ASR+翻译中途出现
    ``<font size="10"> </ font></ 语言翻译，徐老师。」」）：模型跑偏时会把
    **训练数据里的网页片段**吐出来 ⇒ 那不是人话 ⇒ 必须剪。

    ⚠️ **为什么 ``_latin_cut`` 拦不住**：它判的是「**连续 20 个**非中文
    字符」⇒ ``<font size="10">`` 只有 **16 字** ⇒ 够不着阈值 ⇒ 漏网
    （而它的另一段 `` </ font></`` 是 11 字 ⇒ 拆到两轮更够不着）。

    ⇒ 这里按「**标签**」判（不是按长度）⇒ 短标签也拦得住。

    ⚠️ **判据要窄**（否则误伤数学讲座）：只认**完整标签**，且它的标签名
    是**已知 HTML 标签**（去掉 ``b`` / ``i`` / ``p`` / ``a`` 这些会撞数学式
    的单字母）或**带引号属性** ⇒ ``a<b>c`` / ``x<y`` 一律不动。
    """
    if not growth or "<" not in growth:
        return None
    for m in _MARKUP_TAG_RE.finditer(growth):
        tag = m.group(0)
        nm = re.match(r"</?([A-Za-z][A-Za-z0-9_:-]*)", tag)
        if nm is None:
            continue
        name = nm.group(1).lower()
        if name in _HTML_TAGS:
            return m.start()
        if '"' in tag or "'" in tag:
            # 带引号属性（``size="10"`` / ``alt="https://…"``）⇒ 一定是标记
            return m.start()
    return None


def _non_cjk_run(text: str) -> int:
    """最长的一段「连续非中文字符」的长度，以及它在哪儿开始。

    返回 ``(长度, 起点)``；没有连续段则返回 ``(0, -1)``。

    ⚠️ 中文**标点**（，。？！「」……）也算中文 —— 它们会把英文段落切开，
    正合适：``他引用了"To be…"`` 里那段英文是一个独立的连续段。
    """
    best = 0
    best_at = -1
    run = 0
    run_at = 0
    for i, ch in enumerate(text):
        if _CJK_CHAR_RE.match(ch):
            run = 0
            continue
        if run == 0:
            run_at = i
        run += 1
        if run > best:
            best = run
            best_at = run_at
    return best, best_at


#: 「中文字符」的判定（含中文标点 / 全角符号）。
_CJK_CHAR_RE = re.compile(r"[　-〿㐀-䶿一-鿿"
                          r"豈-﫿＀-￯]")

#: **自适应静音阈值**：某一秒的 RMS 低于「最近 30 秒电平的中位数 - 本值」
#: 才算停顿。
#:
#: 为什么不能用绝对门限：真实视频的底噪差多 —— 实测《圆桌派》片段的
#: 每秒 RMS 中位数 **-23.6 dBFS**，150 秒里低于 -30 dBFS 的只有 2 秒；
#: 而英文讲座的中位数是 -21.1 dBFS。绝对门限要么切不出、要么误切。
#:
#: 相对门限能同时覆盖两种内容：实测真停顿处的电平是
#: -35.3 / -42.1 / -45.5 / -47.3 / -58.7 dBFS（比中位数低 12~35 dB），
#: 而说话中的秒基本都在中位数 ±3 dB 之内 → 12 dB 的余量分得很开。
#:
#: 实现见 :class:`app.core.audio.endpoint.AdaptivePauseDetector`。
#:
#: ⚠️ 停顿的**个数**由内容决定：连续讲话（访谈/播客）里真停顿很少 ——
#: 《圆桌派》150 秒只有 1 处真静音。这种内容下「找不到停顿」的切口
#: 只能落在 60 s 硬上限上（见 :data:`_FILE_SESSION_MAX_SEC`），仍会有碎片 ——
#: 要根治得靠「回看（look-back）」，见 AGENTS.md。
_PAUSE_DROP_DB = 12.0

#: 自适应门限用的**滑动窗口**（秒）。
_PAUSE_LEVEL_WINDOW = 30

#: 自适应门限的**最小历史**（秒）—— 开头电平样本太少，中位数不可信。
_PAUSE_MIN_HISTORY_SEC = 5.0

#: **切会话的最短时长**（秒）—— 不到这个长度不因为「说话停顿」而切。
#:
#: 为什么要有下限：切会话 = 新 SDK 会话 = **前 4 轮不允许提交**
#: （SDK ``asr.py:1067`` 的 ``chunk_idx < rollback_rounds``）→ 新会话
#: 头几秒的文本是模型的**纯猜测**。切得越勤，这种「热身期」占比越高。
#: 40 s 时热身期约占 4/40 = 10%，60 s 时约 6.7%。
#:
#: 为什么不需要更长的上限：:data:`_FILE_SESSION_MAX_SEC` = 60 s 是 **C++
#: demo 的硬约束**（``ONLINE_MAX_AUDIO_SECONDS``，每轮都要把整段历史重新
#: prefill 一遍，成本随长度线性增长）—— **不能突破**。所以本方案是
#: 「**在 40~60 s 这个窗口里挑一个停顿点切**」，而不是「把上限拉长」。
#: 窗口越宽，越容易找到停顿（实测英文样本的停顿间隔 7~12 秒，20 秒的
#: 窗口命中率很高），但窗口越宽 → 会话越多 → 热身期占比越高。
_FILE_SESSION_MIN_SEC = 40.0

#: ASR RPC session 的**进程级互斥**。
#:
#: ``LLMRPCSession`` 只有**一个** delta 桥（``wdndds/ai_session.py`` 的
#: ``self._active``）—— 两次并发的 ``respond()`` 会互相抢走对方的
#: 流式通道：文件路径那一轮的增量会被实时路径吞掉（反之亦然）。
#: 文件路径与实时路径共用同一个 RPC session（同一个 provider），所以
#: 两条路径必须**串行**。
#:
#: 用 ``threading.Lock`` 而不是 ``asyncio.Lock``：文件路径在**另一个
#: 线程**里跑自己的事件循环（``asyncio.run``），跨事件循环的
#: ``asyncio.Lock`` 不可用。实时路径用非阻塞拿锁 + 让出事件循环的方式
#: 等它（见 :meth:`_LiveAsrSession._rpc_call`）。
_ASR_RPC_LOCK = threading.RLock()

#: ``stop()`` 之后**等 worker 线程真的退出**的上限（秒）。
#:
#: ⚠️ **为什么要等**（2026-12-02）：「拖动进度条 → 重开识别」= 「停 →
#: 立刻重开」⇒ 停完就返回的话，新的一轮会**堵在** :data:`_ASR_RPC_LOCK`
#: 上（锁被还没退出的旧线程占着）⇒ 新的一轮迟迟产不出轮次 ⇒ 页面上的
#: 状态一直亮着。
#:
#: ⇒ 有界地 join 一下 ⇒ 返回时旧的那一轮已经死了。
#:
#: ⚠️ 上限不能太大 —— ``stop()`` 是**同步**端点（见 ``api.py``）⇒ 它跑在
#: FastAPI 的线程池里 ⇒ 等太久会拖慢别的请求。
#:
#: ⇒ 5 秒足够：**取消令牌**已经置位 ⇒ 旧线程最迟在**下一块音频**就退出
#: （大文件解码一块 ≈ 1 s + 一次 RPC ≈ 1 s）。
_STOP_JOIN_TIMEOUT_SEC = 5.0


def _drain_translation() -> None:
    """丢掉排队待译的句子（识别停了 ⇒ 别在后台接着烧 NPU）。

    ⚠️ **best-effort**：翻译模块没加载 / 抛异常都不许影响识别。
    """
    try:
        from wdnapps_audio_chat.cards.qwen3_asr.translation import (
            get_translation_service,
        )
        get_translation_service().drain()
    except Exception as e:  # noqa: BLE001
        _LOG.debug("drain translation failed (best-effort): %s", e)


def _clear_translation() -> None:
    """清空译文统计与队列（「清空」按钮）。"""
    try:
        from wdnapps_audio_chat.cards.qwen3_asr.translation import (
            get_translation_service,
        )
        get_translation_service().clear()
    except Exception as e:  # noqa: BLE001
        _LOG.debug("clear translation failed (best-effort): %s", e)


# --------------------------------------------------------------------------- #
# 文件 / 视频路径的**自己断句**（实时翻译用）
# --------------------------------------------------------------------------- #
#
#: **句末标点** —— 切句的第一依据。
#:
#: ⚠️ 英文句点 ``.`` **单独不算**（小数 3.14、缩写 Mr. 会误切）⇒ 走
#: :func:`_ascii_sentence_end` 那套带护栏的判定。
_TR_SENTENCE_END = "。！？!?"

#: **收尾符号** —— 跟在句末标点后面、属于同一句的引号 / 括号。
#:
#: 「他说『好。』然后走了」→ 这一句到 ``』`` 才算完。
_TR_SENTENCE_CLOSE = "」』”’》】）)]}\""

#: **一句至少多少个字符**才算一句（英文句点判定用）。
#:
#: 「Mr.」「Dr.」这种缩写只有两三个字符 ⇒ 不够长 ⇒ 不切。
_TR_MIN_SENTENCE_CHARS = 12

#: **常见英文缩写**（后面跟着 ``.`` 时**不**当句末）。
_TR_ABBREV = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc",
    "e.g", "i.e", "fig", "no", "vol", "inc", "ltd", "co", "approx", "dept",
}

#: **强制切句长度**（字符）—— **上限**，不是目标。
#:
#: 一段话里连一个句末标点都没有时（口语、歌词、字幕）⇒ 攒够这么多字符
#: 就先切一刀送去翻译 —— 宁可句子短一点，也不能「一直等下去」。
#:
#: ⚠️ **这只是一个上限** —— 实际切点由 :func:`_soft_sentence_end` 决定
#: （优先切在**子句标点** / **词边界**上 ⇒ **绝不把一个词劈成两半**）。
_TR_MAX_SENTENCE_CHARS = 60

#: **子句标点**（句中标点）—— 兜底切句时**优先**切在这些标点之后。
#:
#: ⚠️ **集合与前端的画面字幕一致**（``static/app.js`` 的 ``SUB_SOFT_END``）
#: —— 两边都是「句中标点够长就断句」⇒ 句子的粒度一致。
_TR_CLAUSE_END = ",;:，；、"

# --------------------------------------------------------------------------- #
# 快档（同传）专用
# --------------------------------------------------------------------------- #
#: **快档**的子句标点 —— 快档在**子句**处就切 ⇒ 比稳档（句末标点）更早出句。
#:
#: ⚠️ **不含顿号「、」** —— 顿号分隔的是**并列成分** ⇒ 切在那里会碎成
#: 「苹果、香蕉、橘子」这种没法独立翻译的碎片。
_FAST_CLAUSE_END = "，；：,;:"

#: **快档**的最小切句长度（字符）—— 太碎的句子翻不准。
_FAST_MIN_CHARS = 8

#: **快档**的强制切句长度（字符）—— 比稳档的 60 短 ⇒ 更早出句 ⇒ 滞后更小。
_FAST_MAX_CHARS = 24

#: **快档**的「停顿」判据：连续多少轮 ``committed`` **没有增长** ⇒ 模型停了。
#:
#: ⚠️ 实时流每轮 ≈ 1 秒音频 ⇒ 2 轮 ≈ 2 秒静音（与 endpoint 的 1200 ms
#: 同量级，但**不需要等满 1200 ms 的电平门限** ⇒ 少等半秒）。
_FAST_PAUSE_ROUNDS = 2

#: 兜底切句时，子句标点至少要在这个位置之后才认 —— 否则切出来的会是
#: 「Hi, ok」这种两三个字的碎句（切太碎 ⇒ 译文也碎）。
#:
#: ⚠️ 与前端的 ``SUB_MIN_SOFT_CHARS``（10 **列**）不是同一个口径 ——
#: 那边按**显示列**算（中文占两列），这边按**字符**算。
_TR_MIN_CLAUSE_CHARS = 12

#: **能结束一句话的标点**（比 :data:`_TR_SENTENCE_END` 多一个英文句点）。
#:
#: ⚠️ 英文句点单独用 :func:`_ascii_sentence_end` 那套带护栏的判定（要看到
#: 后面是大写字母才知道是句末）⇒ 这里只在「**这个词是最后一个词**」
#: 时才认（后面已经没有别的词了 ⇒ 不会再跟数字）。
_TR_TRAILING_END = "。！？!?.…"

#: 兜底切句时，为了「不把句末标点落在下一段」，最多往后多带这么多字符
#: （一个词 + 它的句末标点）。
_TR_MAX_EXTEND_CHARS = 24

#: **强制切句的最小长度**（字符）—— 切点回退到词边界之后如果不足这么多
#: ⇒ 说明这一刀正好落在短词后面 ⇒ 改成「**往前扩**到下一个词边界」。
#:
#: ⚠️ **为什么要有下限**（实测 2026-11-24，用户报「``ell`` 明显和 ``w``
#: 连成一个词」）：切点回退到词边界后如果只剩两三个字符 ⇒ 那一切出来的是
#: **碎片**（「w」）⇒ 碎片会被**单独翻译** ⇒ 听起来就是一个孤零零的词。
_TR_MIN_CUT_CHARS = 12

#: **文件 / 视频路径的译文序号基准**。
#:
#: 实时路径的句序号是 1、2、3……（每个 live 会话从 1 重新数）；文件路径
#: 要用**另一个区间**，否则两条路径的序号会撞 —— 前端是**按序号覆盖**
#: 同一条译文的（见 ``static/app.js`` 的 ``translation`` 帧处理）⇒ 撞了
#: 就会互相顶掉。
#:
#: ⇒ 文件路径用 ``请求号 × 本基准 + 句序号``（请求号每次识别 +1）⇒
#: 同一路径的多次识别之间也不会撞。
_TR_FILE_INDEX_BASE = 100000

#: **行级译文的序号基准**（视频来源的双语字幕）。
#:
#: ⚠️ 行级翻译是**前端驱动**的（前端才知道行是怎么排的，见
#: ``api.py::post_translate_line``）⇒ 序号由前端给（``seq``），后端只
#: 加上这个基准 ⇒ 和句子级的序号区间**不撞**（前端是按序号覆盖同一条
#: 译文的，撞了就互相顶掉）。
#:
#: ⇒ 取一个大得离谱的基准：句级是 ``请求号 × 100000 + 句序号``，请求号
#: 会一直涨 ⇒ 行级用 ``10^9`` 起，短时间内不可能撞上。
_TR_LINE_INDEX_BASE = 1000000000


def _ascii_sentence_end(text: str, dot: int) -> int:
    """英文句点 ``.``（在 ``text[dot]``）算不算句末？算的话返回切点。

    英文句点有两个坑：**小数**（``3.14``）和**缩写**（``Mr.``）⇒ 三道闸：

    * 后面必须是**空白或文本结束**（小数里的点后面是数字）；
    * 空白之后的第一个字符必须**是大写字母**（句子的开头）；
    * 这一句（从上一个切点算起）至少 :data:`_TR_MIN_SENTENCE_CHARS`
      个字符，且点前面那个词**不是常见缩写**。

    ⚠️ 「后面没了」时**不切** —— 还不知道后面是不是有下一个句子 ⇒ 等
    下一轮文本来了再判断（这就是「实时」：宁可晚半秒，不要切错）。
    """
    j = dot + 1
    if j < len(text) and not text[j].isspace():
        return -1                     # 小数 / 词中间的点
    k = j
    while k < len(text) and text[k].isspace():
        k += 1
    if k >= len(text):
        return -1                     # 后面还没来 ⇒ 先不切
    if not text[k].isupper():
        return -1
    if (dot + 1) < _TR_MIN_SENTENCE_CHARS:
        return -1                     # 太短 ⇒ 「Mr.」「Dr.」这类缩写
    words = text[:dot].split()
    if words and words[-1].lower() in _TR_ABBREV:
        return -1
    return dot + 1


def _first_sentence_end(text: str) -> int:
    """``text`` 里**第一处**句末标点之后的切点；没有则返回 -1。

    切点 = 「这一句到这里为止」的下标（**含**标点本身）。

    ⚠️ 为什么取**第一处**而不是最后一处：实时翻译要的是**尽快**把已经
    完整的那一句送出去 —— 一轮里攒下三句时，按第一处切能一句一句地译，
    按最后一处切会把三句合成一条（延迟 + 译出来也是一段长文本）。
    """
    # ⚠️ **先去掉开头的空白** —— 上一句切完之后剩下的分隔空格。
    # 不去掉的话，英文句点的「这句有多长」判定会**多算/少算**那几个空格
    # （「This is a test.」会被当成 11 个字符 → 误判成缩写 → 不切）。
    lead = len(text) - len(text.lstrip())
    if lead:
        text = text[lead:]
    for i, ch in enumerate(text):
        if ch in _TR_SENTENCE_END:
            cut = i + 1
            # 收尾的引号 / 括号跟着这一句走
            while cut < len(text) and text[cut] in _TR_SENTENCE_CLOSE:
                cut += 1
            return cut + lead
        if ch == ".":
            cut = _ascii_sentence_end(text, i)
            if cut > 0:
                return cut + lead
    return -1


def _ends_with_sentence_end(text: str) -> bool:
    """``text`` 的末尾（去掉尾随空白 / 收尾符号后）是不是句末标点。

    ⚠️ **用来判断「这一句其实已经说完了，只是后面还没有下一句」** ——
    :func:`_ascii_sentence_end` 拒切的理由就是「后面还不知道有没有下一个
    句子」（「3.」后面可能是「14」）⇒ 此时**不能硬切**，要**等下一轮**。
    """
    s = (text or "").rstrip()
    while s and s[-1] in _TR_SENTENCE_CLOSE:
        s = s[:-1]
    return bool(s) and s[-1] in _TR_TRAILING_END


def _safe_cut(text: str, cut: int) -> int:
    """切点**别落在代理对中间**（emoji / 扩展汉字被劈成两半 ⇒ 乱码）。"""
    if 0 < cut < len(text):
        c = ord(text[cut - 1])
        if 0xD800 <= c <= 0xDBFF:
            cut -= 1
    return cut


def _extend_with_trailing_end(text: str, start: int) -> Optional[int]:
    """``start`` 之后那个词**后面就是句末标点**时 ⇒ 返回「词 + 标点」一起
    带上的新切点；否则返回 ``None``。

    ⚠️ 只在「那个词是**最后一个**词」时才成立 —— 后面还有别的词，说明
    句子还没结束，不该在这里切。

    ⚠️ **为什么需要**：兜底切句落在**词边界**上时，**句末标点会落在下一段**
    （「…for other people」| 「.」⇒ 下一段只剩一个句号 ⇒ 翻译出来是一句
    莫名其妙的「嗯，」）⇒ 把「词 + 句末标点」一起带上。
    """
    n = len(text)
    i = start
    while i < n and text[i].isspace():
        i += 1
    if i >= n:
        return None
    j = i
    while j < n and not text[j].isspace():
        j += 1
    word = text[i:j]
    if not word or word[-1] not in _TR_TRAILING_END:
        return None
    stem = word[:-1]
    # ⚠️ 小数不算句末（「3.」后面还有数字时是 3.14）
    if stem.isdigit():
        return None
    # ⚠️ 缩写不算句末（「Mr.」「Dr.」）
    if stem.lower() in _TR_ABBREV:
        return None
    k = j
    # 收尾的引号 / 括号跟着这一句走
    while k < n and text[k] in _TR_SENTENCE_CLOSE:
        k += 1
    # ⚠️ 带的太多就不带（保持「切出来的句子不要太长」）
    if (k - start) > _TR_MAX_EXTEND_CHARS:
        return None
    return k


def _soft_sentence_end(text: str, limit: int) -> int:
    """``text`` 里找一个**不把词劈开**的切点（下标，相对 ``text``）。

    切点 = 这一句到哪里为止（**含**标点本身）。找不到合适的切点时返回
    ``limit``（按长度硬切 —— 和旧行为一样）；**该等下一轮**时返回 -1。

    ⚠️ **为什么要有它**：旧的兜底是 ``cut = _TR_MAX_SENTENCE_CHARS`` ——
    **纯按字符数切** ⇒ 切点常常落在**词中间**。实测（英文样本）：

    .. code-block:: text

        He wasn't even that big when I started listening to him, bu
        t in his solo music, didn't do overly well, but he did very
        well when he started writing for other people.

    ⇒ ① 界面上看到的是**半个词**（「bu」/「t」）；② 送进翻译模型的是
    **半个词** ⇒ 译文跟着错位（「well」被当成独立的一句 ⇒ 翻成「嗯，」）。

    优先级：

    1. **子句标点**（:data:`_TR_CLAUSE_END`）—— 语义完整，首选；
    2. **词边界**（空白）—— 至少不劈开词；
    3. 都没有 ⇒ 按 ``limit`` 硬切（没有边界的超长词 / 纯中文）。

    ⚠️ **子句标点的集合与前端的画面字幕一致**（``static/app.js`` 的
    ``SUB_SOFT_END``）—— 两边都是「按词 / 子句断」⇒ 粒度一致。

    ⚠️ 文本末尾**就是**句末标点时返回 -1（**等下一轮**）—— 理由见
    :func:`_ends_with_sentence_end`。
    """
    # ⚠️ **末尾就是句末标点 ⇒ 别硬切** ——
    #    这一句其实已经说完了，只是后面还没有下一句（「3.」后面可能是
    #    「14」）⇒ 硬切会把它劈开。⇒ 这一轮**等下一轮**：下一轮有更多
    #    文本时句末判定自然生效；真的没有下一轮了，收尾 flush 会把整段
    #    提交（**不会漏**）。
    if _ends_with_sentence_end(text):
        return -1
    window = text[:limit]
    # ① 子句标点（从后往前找最近的一个）
    idx = -1
    for i in range(len(window) - 1, -1, -1):
        if window[i] in _TR_CLAUSE_END:
            idx = i
            break
    if idx >= _TR_MIN_CLAUSE_CHARS:
        return _safe_cut(text, idx + 1)
    # ② 词边界（空白）—— 拉丁文按空格分词 ⇒ 不劈开词
    idx = -1
    for i in range(len(window) - 1, -1, -1):
        if window[i].isspace():
            idx = i
            break
    if idx >= _TR_MIN_CLAUSE_CHARS:
        cut = idx + 1
        # ⚠️ 别把**句末标点**落在下一段 ⇒ 词后面紧跟着句末标点时，
        #    把那个词和标点一起带上。
        ext = _extend_with_trailing_end(text, cut)
        if ext is not None:
            cut = ext
        return _safe_cut(text, cut)
    # ③ 没有边界（超长词 / 纯中文）⇒ **往前扩**到下一个空白
    #
    # ⚠️ **为什么不是直接按上限硬切**（实测 2026-11-24，用户报「``ell``
    #    明显和 ``w`` 连成一个词」）：硬切会落在**词中间** ⇒ 两段各自
    #    翻译 ⇒ 译文里出现「嗯，」（"ell" 被翻成了语气词）。
    #    ⇒ 宁可**多带一点**（超过 limit 一点点），也不要切在词中间。
    #    ⚠️ 扩得太远（超过 :data:`_TR_MAX_EXTEND_CHARS`）就算了 ⇒ 硬切。
    j = min(limit, len(text))
    while j < len(text) and not text[j].isspace():
        j += 1
    if j < len(text) and (j - limit) <= _TR_MAX_EXTEND_CHARS:
        return _safe_cut(text, j + 1)
    # ④ 实在扩不动（纯中文 / 超长词）⇒ 硬切（但别劈开代理对）
    return _safe_cut(text, limit)


# --------------------------------------------------------------------------- #
# 字幕「行」的切分（配音导出用）—— 与前端 ``static/app.js`` **同口径**
# --------------------------------------------------------------------------- #
#
# ⚠️ **为什么后端也要切行**：字幕的**显示单位是「行」**，配音导出要烧的
# 字幕**也应该是行** —— 否则导出里三行中文会被合成一句（真机《圆桌派》
# 导出：170 句 vs 卡片的 296 行 ⇒ **少 126 行**），而且合成后的大单元
# （41 字）会让翻译模型「把原文微调一下吐回来」⇒ 那句**没译文**。
#
# ⚠️ **口径必须与前端一字不差**（``static/app.js`` 的 ``_splitWords`` +
# ``_epochLines``）⇒ 两边各写一份 ⇒ **必须有一条一致性回归**
# （``scripts/verify_sub_line_split.py``：同一段文本 ⇒ 两边切出的行
# **逐行相等**）。
#
# ⚠️ **只对齐「行的边界」，不对齐「行的时间」**：前端的 ``_spaceOutLines``
# 会把挨太近的行**往后挪**（显示上不闪）⇒ 那是**显示**的事；配音的
# 落位必须跟着**原声**走 ⇒ 后端用**原始**时间，不做那个挪动。

#: 前端 ``static/app.js`` 的 ``CJK_RE``。
#:
#: ⚠️⚠️ **2026-11-30 改口径**：**中文标点也算 CJK**（U+3000-303F 与
#: U+FF00-FFEF）。
#:
#: 为什么：全角标点（U+FF00-FFEF 里的「，。：；！？」）原先**不算** CJK
#: ⇒ 它们被当成普通字符 ⇒ **被并进相邻的「词」** ⇒ 断行判据（看词的**末尾**）
#: 因此**看不见**句末标点 ⇒ 出现两类坏行：
#:
#: * **该断没断**：``财富黑卡。OK，``（「。」被吞进「。OK，」这个词）；
#: * **切在词中间**：``所以让我每次要问你们一个问题：你这一年来有什`` /
#:   ``么新的见地？OK。``（用户报的那两行）—— 因为全角「：」既不在软断点
#:   集合里、又被吞进词里 ⇒ 一路排到 42 列硬切 ⇒ 切在「什|么」中间。
#:
#: ⇒ 现在中文标点**各自成词** ⇒ 句末标点一定能被断行判据看见。
#:
#: ⚠️ **别用**本模块的 ``_CJK_CHAR_RE``（那个含 U+3000-303F 但**不含**
#: U+FF00-FFEF ⇒ 全角标点还是被漏掉 ⇒ 口径不同）。
_SUB_CJK_RE = re.compile("[぀-ヿ㐀-䶿一-鿿豈-﫿가-힯"
                         "　-〿＀-￯]")

#: 前端 ``SUB_MAX_LINE_COLS`` —— 一行最多多少「列」（CJK 占两列）。
_SUB_MAX_LINE_COLS = 42
#: 前端 ``SUB_MIN_SOFT_CHARS`` —— 逗号断行至少要攒这么多「列」。
_SUB_MIN_SOFT_CHARS = 10
#: 前端 ``SUB_MAX_LINE_SEC`` —— 一行最多跨多少秒。
_SUB_MAX_LINE_SEC = 7.0
#: 前端 ``SUB_HARD_END`` —— 句末标点（后面可带收尾引号）。
_SUB_HARD_END_RE = re.compile("[.!?。！？…][\"'”’)\\]】」』]*$")
#: 前端 ``SUB_SOFT_END`` —— 句中标点。
#:
#: ⚠️⚠️ **2026-11-30 加了全角「：」**（U+FF1A）—— 用户报的那行
#: 「所以让我每次要问你们一个问题：…」就是**没有**在「：」处断开才切在
#: 「什|么」中间的 ⇒ 全角冒号是中文里最常见的停顿点之一，**必须**在集合里。
_SUB_SOFT_END_RE = re.compile("[,;:，；、：]$")

#: **软切段长的硬上限**（字）—— ``cap`` 的 4/3（cap=30 ⇒ **40 字**）。
#:
#: ⚠️ **为什么是 4/3** —— 这是「验收判据 1：**没有一段超过 cap**」的
#: **硬保证**（策略报告 §6.2 / §7 决策点 1：cap=30 ⇒ >40 字的句归零）。
#: ⇒ 它是**上界**，不是「期望」：切点再离谱也不会切出 >40 字的段。
_SOFT_SPLIT_HARD_NUM = 4
_SOFT_SPLIT_HARD_DEN = 3

#: **「切点有真实停顿」的折扣**（字，× cap）。
#:
#: ⚠️ **只能是折扣，不能是 veto**（2026-12-01 修的「坑 2」）——
#: 原写法 ``pick = with_pause or near`` ⇒ 远处只要有停顿就无视距离去用
#: ⇒ 实测把切点从「离目标 2 字」推到「离目标 20 字」⇒ 切出 50 字的段。
#:
#: ⇒ 0.25 × cap（cap=30 ⇒ 7.5 字）：停顿能让切点挪动**一点点**，
#: 但挪不出「硬上限」那一圈。
_SOFT_SPLIT_PAUSE_BONUS = 0.25

#: **收尾引号 / 括号** —— 跟在句末标点后面走（``。”`` 里的 ``”``）。
_SUB_CLOSERS = "\"'”’)]】」』"

#: **只含标点**的词 —— 用来判断「后面那个词是不是光标点」。
#:
#: ⚠️ 为什么要这个：按 42 列**硬切**时，句末标点可能正好落在切口后面
#: ⇒ 那一行会以「要求」结尾、下一行只剩一个「。」⇒ **一行只有一个句号**
#: ⇒ 难看，而且这一行的译文也是那个孤零零的句号。
#: ⇒ 硬切时把后面的**纯标点**也带进这一行 ⇒ 宁可超宽，也不把标点甩下去。
_SUB_PUNCT_ONLY_RE = re.compile(
    "^[。，、；：？！…—–·「」『』【】（）《》〈〉“”‘’"
    ",.!?;:\"']+$")


def _split_sub_words(text: str) -> List[Dict[str, Any]]:
    """把文本切成「词」—— 与前端 ``_splitWords`` 同口径。

    * **CJK 逐字**（一个汉字 = 一个词）；
    * **拉丁按空白**（一串非空白非 CJK = 一个词）；
    * 词里**带上尾随空白**（前端渲染时原样输出）。

    ⚠️ 与前端同名的那个函数是 **JavaScript** —— 这里是一份**镜像**
    ⇒ 两边改了都要改对方 ⇒ 有 ``scripts/verify_sub_line_split.py`` 盯着。
    """
    out: List[Dict[str, Any]] = []
    i, n = 0, len(text or "")
    while i < n:
        if text[i].isspace():
            i += 1
            continue
        start = i
        if _SUB_CJK_RE.match(text[i]):
            i += 1
        else:
            while (i < n and not text[i].isspace()
                   and not _SUB_CJK_RE.match(text[i])):
                i += 1
        while i < n and text[i].isspace():
            i += 1
        out.append({"text": text[start:i], "i0": start, "i1": i})
    return out


def _timed_sub_words(words: List[Dict[str, Any]], time_at
                     ) -> List[Tuple[Dict[str, Any], float, float]]:
    """给词挂上时间（表内插值）。

    拿不到时间的词**不上屏**（与前端 ``_epochLines`` 同口径：``continue``）。
    """
    out: List[Tuple[Dict[str, Any], float, float]] = []
    for w in words:
        s = time_at(w["i0"])
        e = time_at(w["i1"])
        if s is None or e is None:
            continue
        s = float(s)
        e = float(e)
        out.append((w, s, e if e >= s else s))
    return out


def _fold_sub_lines(timed: List[Tuple[Dict[str, Any], float, float]]
                    ) -> List[Dict[str, Any]]:
    """把**带时间的词**折成「字幕行」—— 前端 ``_epochLines`` 的镜像。

    ⚠️ **只在句内折行**（调用方负责切句）⇒ **行不跨句** ⇒ 一行永远是一句
    的一个片段 ⇒ 「翻译 / 配音的单位 = 句」时，画面上这一行对应的内容是
    明确的。

    返回 ``[{"text":…, "start":…, "end":…}, …]``。
    """
    lines: List[Dict[str, Any]] = []
    cur: List[Any] = []
    cols = 0

    def _flush() -> None:
        nonlocal cur, cols
        if not cur:
            return
        lines.append({
            "text": "".join(c[0]["text"] for c in cur),
            "start": cur[0][1],
            "end": cur[-1][2],
        })
        cur = []
        cols = 0

    def _take_punct_only(j: int) -> int:
        """把 ``timed[j:]`` 开头那些**纯标点**的词吃进当前行。

        ⇒ 返回吃到的位置（第一个不是纯标点的词的下标）。

        ⚠️ **为什么**：按 42 列**硬切**时，句末标点可能正好落在切口**后面**
        ⇒ 那一行以「要求」结尾、下一行只剩一个「。」⇒ 一行只有一个句号
        ⇒ 难看，而且那一行的译文也是那个孤零零的句号。
        ⇒ 宁可**超宽**，也不把标点甩下去。
        """
        while j < len(timed):
            t = (timed[j][0]["text"] or "").strip()
            if not t or not _SUB_PUNCT_ONLY_RE.match(t):
                break
            cur.append(timed[j])
            j += 1
        return j

    i = 0
    n_words = len(timed)
    while i < n_words:
        w, s, e = timed[i]
        i += 1
        cur.append((w, s, e))
        trim = w["text"].strip()
        # ⚠️ CJK 占**两列**（前端同口径：``trim.length + (CJK_RE.test(trim) ? 1 : 0)``）。
        cols += len(trim) + (1 if _SUB_CJK_RE.search(trim) else 0)
        dur = cur[-1][2] - cur[0][1]
        if _SUB_HARD_END_RE.search(trim):
            # ⚠️ **收尾引号 / 括号跟着这一行走** —— 「。”」不能被拆到两行。
            while i < n_words:
                t = (timed[i][0]["text"] or "").strip()
                if not t or not all(c in _SUB_CLOSERS for c in t):
                    break
                cur.append(timed[i])
                i += 1
            _flush()
        elif _SUB_SOFT_END_RE.search(trim) and cols >= _SUB_MIN_SOFT_CHARS:
            _flush()
        elif cols >= _SUB_MAX_LINE_COLS or dur >= _SUB_MAX_LINE_SEC:
            # ⚠️ 硬切 ⇒ 把后面的**纯标点**也带上（宁可超宽，不甩标点）。
            i = _take_punct_only(i)
            _flush()
    _flush()
    return lines


def _split_sub_lines(text: str, time_at) -> List[Dict[str, Any]]:
    """按**前端口径**把一段文本切成「字幕行」。

    ``time_at`` —— 字符下标 → 音频时间（:meth:`_AsrManager._tr_time_at`）。

    返回 ``[{"text":…, "start":…, "end":…}, …]``。

    ⚠️ **一个词都拿不到时间**（没有 chunk 时间戳）⇒ 前端走的是「退化」
    分支：**整段当一行** ⇒ 这里也返回**同样的一行**（``start``/``end``
    是 ``None``）⇒ 两边的**行**永远一致。

    ⚠️ **行的边界与前端一致**（这是重点）；**时间**用原始锚点插值出来的
    ⇒ 与前端**显示**用的时间可能差一个「最短显示时长」的挪动
    （``_spaceOutLines``）⇒ 那是显示的事，配音落位要跟原声走 ⇒ 不挪。
    """
    words = _split_sub_words(text or "")
    if not words:
        return []
    timed = _timed_sub_words(words, time_at)
    if not timed:
        # ⚠️⚠️ **拿不到时间戳** ⇒ 前端 ``_epochLines`` 走的是「退化」分支：
        # **整段当一行**（不是切行）⇒ 后端必须**一模一样**，否则
        # 「导出与画面字幕」在这种素材上又不一致了。
        #
        # ⇒ 前端口径 = **一行 = 整段文本**（时间 0/0）。
        return [{"text": "".join(w["text"] for w in words),
                 "start": None, "end": None}]
    return _fold_sub_lines(timed)


def _soft_split_words(sent: List[Any], max_chars: int,
                      pause_spans: Optional[Sequence[Tuple[float, float]]] = None
                      ) -> List[List[Any]]:
    """把一个**超长的句**按**子句标点**再切成几段（2026-12-01）。

    ⚠️ **为什么需要第二刀**（用户实测：「配音导出结果中，句子比较长」）——
    只按**句末**标点切 ⇒ 一句里全是逗号的长句会**原封不动**地成为一个单元
    （真机《圆桌派》中间 3 分钟实测：最长的那句 **120 字 / 325 英文词**）⇒
    翻译模型要一次翻一个巨单元、TTS 要一次念 325 个词。

    ⚠️ **切点规则**（2026-12-01 修过一轮，见下面「⚠️⚠️ 修过的两个坑」）：

    1. **子句标点**（:data:`_SUB_SOFT_END_RE`：，、；：,;:）—— 语义完整；
    2. 切点**优先选「说话人真的停顿过」的位置**（``pause_spans``）——
       实测只有 30% 的标点落在真实停顿上 ⇒ 这一条能把切点从「标点合成的」
       换成「真的换气了」的；⚠️ 但**停顿优先只能当「折扣」**，不能当「veto」
       （见下面「坑 2」）；
    3. 没有停顿可依 ⇒ 取**离目标长度最近**的子句标点；
    4. **每段至少 :data:`_TR_MIN_CLAUSE_CHARS` 个字** ⇒ 不切出碎片；
    5. **找不到子句标点就不切** ⇒ **绝不切词、绝不切出断头句**；
    6. **每段不超过「硬上限」**（:data:`_SOFT_SPLIT_HARD_NUM` /
       :data:`_SOFT_SPLIT_HARD_DEN` = cap 的 4/3，cap=30 ⇒ **40 字**）⇒
       这是「没有一段超过 40 字」那条验收判据的**硬保证**（不是「大概率」）。

    ⚠️⚠️ **修过的两个坑**（2026-12-01 真机实测：最长段 **50 字 > 40**）：

    * **坑 1：窗口用错了坐标系** —— 「离目标太远」的窗口写成了
      ``cum[i] <= int(target * 1.4)``，而 ``target = base + max_chars``
      是**绝对累计位置** ⇒ 窗口随 ``base`` 一起长大（第 3 段时允许到 100 字）
      ⇒ 段长上限被**稀释**。⇒ 改成**相对长度** ``cum[i] - base <= hard_max``。
    * **坑 2：停顿优先没有距离约束** —— ``pick = with_pause or near``
      ⇒ 只要**任何**远处有停顿的切点，就**无视距离**去用它（实测切点从
      「离目标 2 字」被推到「离目标 20 字」⇒ 切出 50 字的段）。
      ⇒ 改成给停顿一个**有限的折扣**（:data:`_SOFT_SPLIT_PAUSE_BONUS` 字），
      折扣不足以抵消距离 ⇒ 停顿优先，但不会把段撑爆。
    * **附带修的**：切点若会留下一个**碎片尾巴**（< 12 字）⇒ 重罚
      ⇒ 宁可把切点**前移**（让尾巴够长）⇒ 实测把「38 字 + 5 字尾巴」
      变成「25 字 + 13 字」，而不是并回成 38 字。

    ⚠️ **按字（不是按词）量长度** —— 中文一个字就是一个「词」
    （:func:`_split_sub_words`）⇒ 汉字数就是长度。

    ``sent`` —— ``[(word, start, end), …]``（:func:`_timed_sub_words` 的产物）。
    """
    if max_chars <= 0 or not sent:
        return [sent]
    # 累计字数（词里带尾随空白 ⇒ 量的是「显示出来的长度」）
    cum: List[int] = []
    acc = 0
    for w, _s, _e in sent:
        acc += len(w["text"] or "")
        cum.append(acc)
    total = acc
    if total <= max_chars:
        return [sent]

    # 候选切点：词尾是**子句标点**、且离段首够远
    cands: List[int] = []
    for i, (w, _s, _e) in enumerate(sent):
        text = (w["text"] or "").strip()
        if not text or not _SUB_SOFT_END_RE.search(text):
            continue
        if cum[i] < _TR_MIN_CLAUSE_CHARS:
            continue
        cands.append(i)
    if not cands:
        return [sent]

    # ⚠️ **段长硬上限**（字）—— cap 的 4/3（cap=30 ⇒ 40）。
    hard_max = max(_TR_MIN_CLAUSE_CHARS,
                   int(max_chars * _SOFT_SPLIT_HARD_NUM / _SOFT_SPLIT_HARD_DEN))
    # ⚠️ **「有停顿」的折扣**（字）—— 只够把切点挪动一点点，不足以撑爆段长
    pause_bonus = max_chars * _SOFT_SPLIT_PAUSE_BONUS

    out: List[List[Any]] = []
    start = 0
    base = 0
    prev_base = 0
    while (total - base) > max_chars:
        target = base + max_chars
        # ⚠️ **窗口按相对长度算**（相对本段起点 ``base``）—— 见「坑 1」
        pool = [i for i in cands
                if i >= start
                and cum[i] >= base + _TR_MIN_CLAUSE_CHARS
                and (cum[i] - base) <= hard_max]
        if not pool:
            # 候选离得太远 ⇒ 宁可超长，也**绝不切词**
            pool = [i for i in cands
                    if i >= start and cum[i] >= base + _TR_MIN_CLAUSE_CHARS]
            if not pool:
                break

        def _cost(i: int, _target: int = target) -> float:
            d = float(abs(cum[i] - _target))
            if has_pause_at(sent[i][2], pause_spans):
                d -= pause_bonus          # ⚠️ **折扣**，不是「veto」—— 见「坑 2」
            rest = total - cum[i]
            if rest < _TR_MIN_CLAUSE_CHARS:
                # 会留下**碎片尾巴** ⇒ 重罚 ⇒ 宁可把切点前移
                d += (_TR_MIN_CLAUSE_CHARS - rest) * 3.0
            return d

        best = min(pool, key=lambda i: (_cost(i), -cum[i]))
        if best is None or best < start:
            break
        out.append(sent[start:best + 1])
        prev_base = base
        start = best + 1
        base = cum[best]
    out.append(sent[start:])

    # ⚠️⚠️ **太短的尾巴并回前一段**（2026-12-01）——
    #
    # 实测（真机《圆桌派》3 分钟）：切完会有 1~2 段**尾巴短到 6~7 字**
    # （「精简的能力。」「那是不靠谱的。」）⇒ 单独送去翻译时上下文太少
    # ⇒ 译文容易「猜」。
    #
    # ⇒ 尾巴短于 :data:`_TR_MIN_CLAUSE_CHARS`、且并回去还不超过
    # **硬上限**（:data:`_SOFT_SPLIT_HARD_NUM` / :data:`_SOFT_SPLIT_HARD_DEN`）
    # ⇒ **并回前一段**（宁可这一段略超，也不切出碎片）。
    # ⚠️ 上面的「碎片尾巴重罚」已经让这条很少触发
    # （它只剩「并回去也超上限」时才会用）。
    if len(out) >= 2:
        tail_len = total - base
        last_len = base - prev_base
        if (tail_len < _TR_MIN_CLAUSE_CHARS
                and (last_len + tail_len) <= hard_max):
            out[-2] = out[-2] + out[-1]
            out.pop()
    return [seg for seg in out if seg]


def _split_sub_sentences(text: str, time_at, *,
                         max_chars: int = 0,
                         merge_short_chars: int = 0,
                         pause_spans: Optional[Sequence[Tuple[float, float]]] = None
                         ) -> List[Dict[str, Any]]:
    """把一段文本切成**句**（句 = 翻译 / 配音的语义单元）。

    ⚠️⚠️ **为什么要有「句」这一层**（2026-11-30 用户问「是否完整的句子比较
    合理」）：

    * **显示**的单位是**行**（要受 42 列 / 7 秒约束）⇒ 行**可以**是句子
      的一部分；
    * **翻译 / 配音**的单位必须是**完整的句** ⇒ 模型看到半句只能**猜**
      （实测：「么新的见地？OK。」⇒ 译文被猜成 "No new ideas?"）⇒
      TTS 也会念一个断头句。

    ⇒ 三种身份，三个单元：

    ==============  ==============  ==========================
    身份            单元             谁用
    ==============  ==============  ==========================
    显示            **行**（句内折行）  画面字幕 / 烧字幕的排版
    翻译            **句**            MT 模型
    配音            **句**            TTS
    ==============  ==============  ==========================

    ⇒ 真机《圆桌派》10 分钟：按**行**切 ⇒ 98% 的行是完整句或完整意群、
    **2% 是被 42 列硬切的碎片**（比如「本节目由近视幼老花蔡司有办法的蔡司
    渐进眼镜」+「赞助播出。」）⇒ 那几行的译文是猜的 ⇒ 正是用户报的
    「未翻译」。

    切句规则：**句末标点**（。！？… + 收尾引号）⇒ 一个句；没有标点的尾巴
    ⇒ 最后一个句（不丢）。

    ⚠️ **``max_chars``**（2026-12-01）—— **超长的句再按子句标点切一次**
    （见 :func:`_soft_split_words`）。动机：只按句末标点切 ⇒ 一句里全是
    逗号的长句会**整句**送进翻译/TTS（实测《圆桌派》中间 3 分钟最长的
    一句 **120 字 / 325 英文词**）⇒ 翻译模型容易「把原文微调一下吐回来」
    ⇒ TTS 也没有换气。
    ⇒ ``max_chars = 0`` ⇒ **不切**（现状；实时 / 同传路径一直走这条）。

    ⚠️ **``pause_spans``** —— 停顿表（``[(起, 止), …]``，**音轨相对时间**）
    ⇒ 切点**优先选说话人真的停顿过**的位置。

    返回 ``[{"text":…, "start":…, "end":…, "lines":[…]}, …]`` ——
    ``lines`` 是**句内**折出来的显示行（前端 ``_epochLines`` 同口径）。
    """
    words = _split_sub_words(text or "")
    if not words:
        return []
    timed = _timed_sub_words(words, time_at)
    if not timed:
        # 退化（没有时间戳）⇒ 整段当一句、也是一行。
        whole = "".join(w["text"] for w in words)
        return [{"text": whole, "start": None, "end": None,
                 "lines": [{"text": whole, "start": None, "end": None}]}]

    # ---- 切句 ---------------------------------------------------------- #
    sents: List[List[Any]] = []
    cur: List[Any] = []
    i = 0
    n_words = len(timed)
    while i < n_words:
        w, s, e = timed[i]
        i += 1
        cur.append((w, s, e))
        trim = w["text"].strip()
        if _SUB_HARD_END_RE.search(trim):
            # ⚠️ 收尾引号 / 括号跟着这一句走。
            while i < n_words:
                t = (timed[i][0]["text"] or "").strip()
                if not t or not all(c in _SUB_CLOSERS for c in t):
                    break
                cur.append(timed[i])
                i += 1
            sents.append(cur)
            cur = []
    if cur:
        sents.append(cur)

    out: List[Dict[str, Any]] = []
    for sent in sents:
        # ⚠️⚠️ **超长的句再按子句标点切一次**（2026-12-01）——
        #
        # 只按句末标点切 ⇒ 一句里全是逗号的长句会**整句**送进翻译/TTS
        # （实测最长的 120 字 / 325 英文词）⇒ 翻译容易复读、TTS 没有换气。
        # ⇒ ``max_chars > 0`` 时按 :func:`_soft_split_words` 补切。
        pieces = (_soft_split_words(sent, max_chars, pause_spans)
                  if max_chars else [sent])
        for piece in pieces:
            stext = "".join(c[0]["text"] for c in piece)
            out.append({
                "text": stext,
                "start": piece[0][1],
                "end": piece[-1][2],
                # ⚠️ **句内折行** ⇒ 行不跨句。
                "lines": _fold_sub_lines(piece),
            })
    # ⚠️⚠️ **合并小句**（2026-12-01，O3）——
    #
    # ⚠️ **为什么**——真机实测（3 分钟片子）：**47 句 ⇒ 每句固定开销
    #    0.44~0.50 s**（墙钟 − 音频时长）⇒ **20~24 s 是「句数税」**。
    # ⇒ 每少一句，就少付一次「重开推理 + 首窗」的钱。
    #
    # ⚠️ **为什么只并「小句」**——并得越多，落位/变速的粒度越粗 ⇒
    #    字幕漂移越大 ⇒ 只并**短于阈值**的句子（默认 10 字）⇒
    #    实测 **47 句 → 42 句** ⇒ 端到端 **225.15 s → 213.27 s（−5.3%）**，
    #    而粒度基本不变（原文一个字没丢）。
    #
    # ⚠️ **为什么在「切句这一层」做**（而不是在配音导出那层）——
    #    合并后的句子要**同时**是：翻译的单元、TTS 的单元、字幕的 cue。
    #    三边不一致 ⇒ 字幕与声音对不上（这正是用户报过的问题）。
    #
    # ⚠️ **只对配音导出生效**（``merge_short_chars > 0`` 才走）⇒
    #    实时 / 同传 / 页面那条路的切句**一个字都没变**。
    if merge_short_chars > 0:
        out = _merge_short_sentences(out, merge_short_chars, max_chars)
    return out


def _merge_short_sentences(sents: List[Dict[str, Any]],
                            threshold: int,
                            max_chars: int = 0) -> List[Dict[str, Any]]:
    """把**短句**并进**下一句**（O3）。

    ⚠️ **规则**：
    * 短句 = 字数 < ``threshold``；
    * 短句并进**下一句**（不是上一句）⇒ 开头那句太短时也能并掉；
    * 合并后**不得超过硬上限**（与 :func:`_soft_split_words` **同一个口径**：
      ``max_chars * 4 / 3``，cap=30 ⇒ **40 字**）⇒ 不会造出「超长句」；
    * **不许链式合并**（短+短+短 不并成一句）⇒ 一次只吃两句。

    ⚠️ **合并后 ``lines`` 是两边的行接起来** ⇒ 显示行**不被拆散**
    ⇒ 画面上还是原来那些行，只是它们**同属一条 cue**了。

    ⚠️ **时间跨度**：``start`` 取前一句的、``end`` 取后一句的 ⇒
    这一条 cue 覆盖两句话的时长 ⇒ 与「一句一次 TTS」的声音**对齐**。
    """
    hard_cap = max(_TR_MIN_CLAUSE_CHARS,
                   int(int(max_chars or 0) * _SOFT_SPLIT_HARD_NUM
                       / _SOFT_SPLIT_HARD_DEN)) if max_chars else 0
    out: List[Dict[str, Any]] = []
    i = 0
    n = len(sents)
    while i < n:
        cur = sents[i]
        nxt = sents[i + 1] if (i + 1) < n else None
        cur_len = len((cur.get("text") or "").strip())
        if (nxt is not None and cur_len < int(threshold)
                and hard_cap
                and cur_len + len((nxt.get("text") or "").strip()) <= hard_cap):
            merged = dict(cur)
            merged["text"] = ((cur.get("text") or "")
                              + (nxt.get("text") or ""))
            merged["end"] = nxt.get("end")
            merged["lines"] = list(cur.get("lines") or []) + \
                list(nxt.get("lines") or [])
            out.append(merged)
            i += 2
            continue
        out.append(dict(cur))
        i += 1
    return out


class _SentenceSplitter:
    """把「累积的已确认文本」切成句子 —— 文件 / 视频路径的实时翻译。

    为什么要自己断句
    --------------
    实时路径（麦克风）有 ``endpoint`` 帧 —— 端点检测命中就是一句结束。
    文件 / 视频路径**没有** endpoint：只有 ``round`` 帧的
    ``committed``（当前 epoch 内累积的已确认文本）和 ``unfixed``
    （还在改写的尾巴）⇒ 要出逐句译文，只能自己断句。

    断句规则
    --------
    * **主**：句末标点（:data:`_TR_SENTENCE_END`）—— 标点就是句号，
      语义最准；
    * **兜底 1**：epoch 切换（decoder 重置）→ 把上一段剩下的尾巴切出来
      （否则那一段永远不成句 ⇒ 永远没有译文）；
    * **兜底 2**：超过 :data:`_TR_MAX_SENTENCE_CHARS` 还没切 → 强制切
      （一段没标点的长音频也能边播边出译文）。
      ⚠️ **切点不是「数 60 个字符」** —— 那样会落在**词中间**
      （实测英文：「…listening to him, bu」+「t in his solo music…」）
      ⇒ 界面看到半个词、译文也跟着错位。
      ⇒ 实际切点由 :func:`_soft_sentence_end` 决定：**子句标点**优先、
      **词边界**其次 ⇒ **绝不把一个词劈成两半**；
      ⇒ 连词边界都找不到时，**往前扩**到下一个词边界（见该函数的 ③）
      ⇒ 宁可多带一点，也不切在词中间；
    * **收尾**：识别结束时把剩余的提交。

    记账用「已提交的字符数」：``committed`` 是**当前 epoch 内**的累积
    文本，且是**已确认**部分（不会像 ``unfixed`` 那样回滚）⇒ 按长度
    记账是安全的。
    """

    def __init__(self, max_chars: int = 0, hold_tail: bool = False) -> None:
        self._done = 0        # 当前 epoch 内已提交的字符数
        self._last = ""       # 上一轮的 committed
        self._index = 0       # 本次识别的句子序号（1 起，跨 epoch 递增）
        #: **强制切句长度**（0 = 用全局 :data:`_TR_MAX_SENTENCE_CHARS`）。
        #:
        #: ⚠️ 为什么要做成参数（2026-11-21）：同传的「快档」要**更早出句**
        #: （24 字而不是 60 字 ⇒ 跟播滞后更小）⇒ 需要一个**独立的**切句器
        #: 用更短的长度 ⇒ **不能改全局常量**（会影响字幕翻译的切句）。
        self._max_chars = int(max_chars or 0)
        #: **暂存最后一段**（等下一段 / 收尾再定）—— 见 :meth:`feed`。
        #:
        #: ⚠️ **只有「强制切」出来的段才暂存**（标点切出来的段是**确认**
        #: 的 ⇒ 立刻交出去）；⚠️ **只给「离线一次性转写」的路径开**
        #: （文件 / 视频源）⇒ 实时流**不暂存**（多等一句 = 多一秒滞后）。
        self._hold_tail = bool(hold_tail)
        #: **暂存的段** —— ``(text, index, c0, c1)``。
        self._held: Optional[tuple] = None

    @property
    def limit(self) -> int:
        """本次实际用的强制切句长度。"""
        return self._max_chars or _TR_MAX_SENTENCE_CHARS

    def set_max_chars(self, max_chars: int) -> None:
        """改强制切句长度（0 = 用全局 :data:`_TR_MAX_SENTENCE_CHARS`）。

        ⚠️ 同传的档位会切（快档 24 / 稳档 60）⇒ 每轮喂之前按当前档位调。
        """
        self._max_chars = int(max_chars or 0)

    def reset_request(self) -> None:
        """**新一次识别**开始（句子序号归零）。"""
        self._done = 0
        self._last = ""
        self._index = 0
        self._held = None

    def reset_epoch(self) -> None:
        """**epoch 切换**（decoder 重置）—— 只清文本记账，句子序号继续。"""
        self._done = 0
        self._last = ""
        self._held = None

    def feed(self, committed: str, emit) -> None:
        """喂一轮 ``committed``，切出的句子交给 ``emit(text, index, c0, c1)``。

        ⚠️ 一轮里可能攒下**好几句**（模型停顿之后一口气补一大段）⇒
        这里是个**循环**，不是「一刀切一句」。

        ``c0`` / ``c1`` = 这句在**当前 epoch 的 committed 文本**里的字符
        区间（半开区间 ``[c0, c1)``）—— 有了它才能把这句话换算成**音频
        时间**（前端要靠时间把译文挂到字幕行上）。
        """
        committed = committed or ""
        # epoch 切换的**兜底检测**：decoder 重置后 committed 从头开始
        # （长度变短）。正常切换由调用方显式 flush，这里只是防止漏掉。
        if len(committed) < len(self._last):
            self.flush(emit)
            self.reset_epoch()
        self._last = committed
        while True:
            rest = committed[self._done:]
            if not rest:
                return
            cut = _first_sentence_end(rest)
            forced = False
            if cut < 0:
                if len(rest) < self.limit:
                    # 还没攒够一个长句 ⇒ 等下一轮
                    return
                # 兜底 2：太长还没标点 ⇒ 强制切（保证「实时」）
                # ⚠️ **不能按字符数硬切** —— 那样会落在词中间（实测英文：
                #    「…listening to him, bu」+「t in his solo music…」）
                #    ⇒ 界面看到半个词、译文也跟着错位。
                #    ⇒ `_soft_sentence_end` 优先切在**子句标点**上，其次切在
                #    **词边界**上 ⇒ 绝不把词劈开。
                #
                # ⚠️ **用 `self.limit` 而不是全局常量** —— 同传的「快档」要
                #    **更早出句**（24 字而不是 60 字 ⇒ 跟播滞后更小）⇒ 用
                #    **独立的切句器实例** + 更短的长度 ⇒ **不改全局常量**
                #    （改了会影响字幕翻译那条链的切句）。
                cut = _soft_sentence_end(rest, self.limit)
                if cut < 0:
                    # ⚠️ 末尾就是句末标点 ⇒ **等下一轮**（见
                    #    `_soft_sentence_end` 的说明）⇒ 这一轮不切。
                    #    （真的没有下一轮了 ⇒ 收尾 flush 会把整段提交。）
                    return
                # ⚠️ **这一刀是「猜的」**（没有标点、靠长度兜底切出来的）
                #    ⇒ 标记出来 ⇒ 「暂存」机制据此判断要不要先压住它
                #    （见 :attr:`_hold_tail`）。
                forced = True
            sentence = rest[:cut].strip()
            c0 = self._done
            self._done += cut
            if not sentence:
                continue
            self._index += 1
            if self._hold_tail and forced:
                # ⚠️ **强制切出来的段是「猜的」** ⇒ **暂存** ⇒ 等下一段
                # （或收尾）再定 —— 否则收尾时剩下的尾巴会变成**孤句**
                # （实测 2026-11-24，用户报「最后一个 ``people`` 明显是和上
                # 一个句子连成完整的话，为什么都单独再翻译了」）。
                if self._held is not None:
                    h_text, h_index, h_c0, h_c1 = self._held
                    self._held = None
                    emit(h_text, h_index, h_c0, h_c1)
                self._held = (sentence, self._index, c0, self._done)
                continue
            if self._held is not None:
                h_text, h_index, h_c0, h_c1 = self._held
                self._held = None
                emit(h_text, h_index, h_c0, h_c1)
            emit(sentence, self._index, c0, self._done)

    def flush(self, emit) -> None:
        """收尾 / epoch 切换：把剩下的尾巴提交。

        ⚠️ **暂存的段与尾巴合并**（实测 2026-11-24）—— 强制切出来的最后
        一段是「猜的」⇒ 它后面剩下的尾巴（常常只有几个字）**本来就是它
        的一部分** ⇒ 分开提交 ⇒ 「尾巴」被**单独翻译**（用户报
        「``people`` 单独再翻译」）。
        ⇒ 合并成一段 ⇒ 尾巴不再独立成句。
        """
        tail = (self._last or "")[self._done:].strip()
        if self._held is not None:
            h_text, h_index, h_c0, h_c1 = self._held
            self._held = None
            if tail:
                emit("%s %s" % (h_text, tail), h_index, h_c0, len(self._last))
            else:
                emit(h_text, h_index, h_c0, h_c1)
            self._done = len(self._last)
            return
        if tail:
            self._index += 1
            emit(tail, self._index, self._done, len(self._last))
        self._done = len(self._last)

    def done_offset(self) -> int:
        """当前 epoch 里**已经切成句**的字符数。

        ⚠️ **只给服务端自己用** —— 前端**不**拿它去切 ``committed``
        （那是**段内**文本，跨段切不对）⇒ 尾巴由
        :meth:`_AsrManager._sent_tail_text` 算好再发给前端。
        """
        return self._done


class _FastCommittedSegmenter:
    """快档切句器 —— **committed 增量**驱动，**子句级**出句。

    为什么不能看 ``unfixed``（滑动尾巴）
    ------------------------------------
    SDK 的 ``unfixed`` 是**回退窗口的滑动尾巴**（``wdnai/backends/asr.py``：
    ``new_unfixed = round_tokens[stable_count:]`` ⇒ 每轮只保留最后
    ``rollback_tokens`` 个 token）⇒ **连续说话时每轮都在滑动** ⇒ 任何
    「这一轮文本没变」的判据都**永远不成立** ⇒ 老快档切句器
    （``StablePrefixSegmenter``）在连续讲话时**一句都切不出来**：

    .. code-block:: text

        实测 2026-11-25：15 s 连续讲话里，前 14.34 s 零句 ⇒ 首声 17.77 s
        （稳档同样素材 5.3 s 就出句 ⇒ 「快档」反而比「稳档」慢一倍）

    ⇒ 改看 **committed 增量**：``committed`` 是**已确认**文本且**单调增长**
    （SDK：``self.committed += delta`` ⇒ 不回滚）⇒ 每轮都能算出
    **「这一轮新确认了多少」**：

    * ``delta > 0`` ⇒ 模型还在说；
    * ``delta == 0`` ⇒ **模型停了**（停顿 / 静音）⇒ 尾巴可以切了。

    判据（优先级从高到低）
    --------------------
    1. **子句标点**（:data:`_FAST_CLAUSE_END`）⇒ 立即切 —— **子句级**
       ⇒ 连续说话也能出句 ⇒ 比稳档（只认句末标点）**早**；
    2. **句末标点**（:data:`_TR_SENTENCE_END`）⇒ 立即切；
    3. **停顿**：连续 ``pause_rounds`` 轮 ``committed`` 没增长 ⇒ 切尾巴
       （≥ ``min_chars``）；
    4. **长度兜底**：pending ≥ ``max_chars`` ⇒ 软切（**不劈词**，见
       :func:`_soft_sentence_end`）。

    ⚠️ **碎片不丢**：切点太靠前（不足 ``min_chars``）⇒ **不切、不记账**
    ⇒ 等下一轮把它带长 ⇒ 绝不会「切出两三个字」丢在中间。
    """

    def __init__(self, max_chars: int = _FAST_MAX_CHARS,
                 min_chars: int = _FAST_MIN_CHARS,
                 pause_rounds: int = _FAST_PAUSE_ROUNDS) -> None:
        self._max_chars = int(max_chars or _FAST_MAX_CHARS)
        self._min_chars = int(min_chars or 0)
        self._pause_rounds = max(1, int(pause_rounds or 1))
        self._done = 0        # 当前 epoch 内已切成句的字符数
        self._last = ""       # 上一轮的 committed
        self._idle = 0        # 连续「committed 没增长」的轮数
        self._index = 0       # 句子序号（1 起，跨 epoch 递增）

    # ------------------------------------------------------------------ #
    def reset_request(self) -> None:
        """**新一次识别**开始（句子序号归零）。"""
        self._done = 0
        self._last = ""
        self._idle = 0
        self._index = 0

    def reset_epoch(self) -> None:
        """**epoch 切换**（decoder 重置）—— 只清文本记账，句子序号继续。"""
        self._done = 0
        self._last = ""
        self._idle = 0

    # ------------------------------------------------------------------ #
    def feed(self, committed: str, emit) -> None:
        """喂一轮 ``committed``，切出的句子交给 ``emit(text, index, c0, c1)``。

        ⚠️ 一轮里可能攒下**好几句** ⇒ 这里是**循环**，不是「一刀切一句」。
        """
        committed = committed or ""
        # epoch 切换的兜底检测：decoder 重置 ⇒ committed 从头开始（变短）。
        if len(committed) < len(self._last):
            self.flush(emit)
            self.reset_epoch()
        # ⚠️⚠️ **增量信号**：这一轮 committed 比上一轮长了多少。
        # 「没增长」= 模型这轮没吐出新 token = **停顿**（或静音）。
        if len(committed) > len(self._last):
            self._idle = 0
        else:
            self._idle += 1
        self._last = committed
        while True:
            rest = committed[self._done:]
            if not rest.strip():
                return
            cut = self._find_cut(rest)
            if cut < 0:
                return
            sentence = rest[:cut].strip()
            if not sentence:
                return
            # ⚠️ **这里不再做「太短就不切」的判断** —— 那是 :meth:`_find_cut`
            # 的职责（它知道这个切点是**句末**（短句也是完整句）还是**子句**
            # （太短就跳过、往后找下一个切点））⇒ 两处都判会互相打架
            # （曾把「第一句。」这种 4 个字的完整句也挡掉 ⇒ 一句都出不来）。
            c0 = self._done
            self._done += cut
            self._index += 1
            emit(sentence, self._index, c0, self._done)

    def flush(self, emit) -> None:
        """收尾 / epoch 切换：把剩下的尾巴提交。"""
        tail = (self._last or "")[self._done:].strip()
        if tail:
            self._index += 1
            emit(tail, self._index, self._done, len(self._last))
        self._done = len(self._last)

    def done_offset(self) -> int:
        """当前 epoch 里**已经切成句**的字符数。"""
        return self._done

    # ------------------------------------------------------------------ #
    def _candidates(self, body: str):
        """按位置顺序产出 ``(切点, 是不是句末标点)``。"""
        for i, ch in enumerate(body):
            if ch in _FAST_CLAUSE_END:
                yield (i + 1, False)
            elif ch in _TR_SENTENCE_END:
                yield (i + 1, True)
            elif ch == ".":
                # ⚠️ 英文句点要过护栏（缩写 / 小数 / 后面还没来）⇒ 走
                # `_ascii_sentence_end`（与稳档同一套判定 ⇒ 口径一致）。
                cut = _ascii_sentence_end(body, i)
                if cut > 0:
                    yield (cut, True)

    def _find_cut(self, rest: str) -> int:
        """在 ``rest`` 里找切点（下标，相对 ``rest``）；找不到返回 -1。

        规则
        ----
        * **句末标点** ⇒ 立即切（**不论长短** —— 一句话完整就是完整，
          「你好。」只有 3 个字也是一句）；
        * **子句标点** ⇒ 切，但**片段太短就跳过** ⇒ 往后找下一个切点
          ⇒ 「Hi,」不会被单独切出去，**也不会丢** —— 它被并进下一句；
        * 都没有 ⇒ **停顿**（``committed`` 连续 N 轮没增长）⇒ 切尾巴；
        * 还没有 ⇒ **长度兜底**（≥ ``max_chars``）⇒ 软切（**不劈词**）。
        """
        # ⚠️ 去掉开头的空白 —— 上一句切完之后剩下的分隔空格。
        lead = len(rest) - len(rest.lstrip())
        body = rest[lead:]
        for cut, is_sentence in self._candidates(body):
            # 收尾的引号 / 括号跟着这一句走
            end = cut
            while end < len(body) and body[end] in _TR_SENTENCE_CLOSE:
                end += 1
            frag = body[:end].strip()
            if is_sentence or len(frag) >= self._min_chars:
                return _safe_cut(rest, end + lead)
        # ⚠️ **停顿** ⇒ 切尾巴（模型停了 ⇒ 剩下的就是一句完整的话）。
        if (self._idle >= self._pause_rounds
                and len(rest.strip()) >= self._min_chars):
            return len(rest)
        # 长度兜底 ⇒ 软切（**不劈词**）。
        if len(rest) >= self._max_chars:
            cut = _soft_sentence_end(rest, self._max_chars)
            if cut > 0:
                return cut
        return -1


class _CancelToken:
    """**一次识别**的取消令牌 —— **每个请求一份**。

    ⚠️⚠️⚠️ **为什么不能是管理器上的一个布尔量**（2026-12-02 实测踩坑）：

    「拖动进度条 → 重开识别」= 「**停掉旧的那一轮** + **立刻开新的一轮**」
    —— 这两步是**连着**的（前端等「后端不忙了」就发下一次请求，而
    :meth:`_AsrManager.stop` 会**立刻**把状态置成 stopped ⇒ 前端几乎马上
    就把下一次请求发出去了）。

    布尔量（``self._cancel``）的写法：

    1. ``stop()`` → ``_cancel = True``；
    2. 新的 ``transcribe_stream()`` → ``_cancel = False``（**重置**）；
    3. 旧 worker 线程正好**不在 RPC 里**（在解码下一块 —— 大文件解码很慢，
       这个窗口很宽）⇒ 它下一轮循环 ``if self._cancel: break`` 读到的是
       **False** ⇒ **它不退出**；
    4. 旧线程**继续跑**，还占着 :data:`_ASR_RPC_LOCK` ⇒ **新的一轮堵在
       锁上**，一条轮次都产不出来；
    5. ⇒ 状态永远停在「识别中」、没有新轮次 ⇒ 没有字幕、没有译文
       （用户实测：「来回拖动进度条 ⇒ 状态一直亮着、视频不播、不翻译」）。

    ⇒ 所以改成**每个请求一份**的令牌：新的请求发**新的**令牌 ⇒ 旧请求的
    令牌仍然是「已取消」⇒ **旧线程一定会退出** ⇒ 锁会释放 ⇒ 新的一轮
    能真的跑起来。

    ⚠️ **令牌还要带「谁喊的停」**（``reason``）—— 它跟取消是**同一次
    动作**的两面。理由跟取消标志一样**不能是全局的**：新的请求会把全局的
    ``_stop_reason`` 清空 ⇒ 旧线程收尾时读到空串 ⇒ 回给前端的
    ``reason`` 变成 ``"user"`` ⇒ 前端以为「用户喊停」⇒ **把画面也冻住**
    （视频停住）—— 而那次停其实只是前端为了「重开识别」而停的。
    """

    __slots__ = ("cancelled", "reason")

    def __init__(self) -> None:
        self.cancelled = False
        self.reason = ""

    def cancel(self, reason: str = "user") -> None:
        """请求取消（幂等）。"""
        self.cancelled = True
        self.reason = reason or "user"


class _AsrManager:
    """流式 ASR 服务；单例（:func:`get_asr_service`）。"""

    STATE_IDLE = "idle"
    STATE_RUNNING = "running"
    STATE_DONE = "done"
    STATE_ERROR = "error"
    STATE_STOPPED = "stopped"

    #: 本板 ASR 模型的 model_id。``get_session(capability)`` 在装了
    #: Omni 的机器上会按「本地优先 + 卡号升序」挑一个 provider，能力名
    #: 已经把两者分开了（``swcap_audio_asr`` vs ``swcap_audio_chat``），
    #: 所以这里直接按能力取，不用按 model_id。
    CAPABILITY = "swcap_audio_asr"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state: str = self.STATE_IDLE
        self._error: str = ""
        self._current_request_id: Optional[int] = None
        self._last_result: Optional[Dict[str, Any]] = None
        self._language: str = ""
        #: 最近一次模型**自报**的语种（**弱信号**）——
        #:
        #: ⚠️ 媒体语种 ``_language`` 是「**只填一次**」的（见
        #: :func:`_language_to_lock`）⇒ 头几轮模型只是在**猜**的时候它是
        #: 空的 ⇒ 送去翻译的源语就空了 ⇒ 翻译直接报「认不出源语言」。
        #: ⇒ 兜底用这个（模型对**音频**的判断）⇒ 见 :meth:`_media_language`。
        self._last_reported_language: str = ""
        self._rounds: List[Dict[str, Any]] = []
        #: **这批轮次归属哪个来源**（页面刷新后要靠它把历史恢复回来）。
        #:
        #: ``{"kind": "video"|"audio", "name": str, "path": str}`` ——
        #: * ``kind`` —— 媒体是**含音轨的视频**还是**纯音频**。前端按它决定
        #:   把轮次算作「视频来源」还是「音频文件来源」。
        #: * ``path`` —— 设备端路径（浏览器上传的没有路径 → 空串）。
        #:
        #: ⚠️ **归属必须由后端记，不能由前端猜**：页面刷新后前端不知道这批
        #: 轮次是哪一路来的，靠当前页签猜就会把「音频文件」的轮次画到视频
        #: 画面上（U15 那个「切来源串台」的坑）。后端是唯一知道真相的地方。
        self._rounds_source: Dict[str, Any] = {}
        #: **最近一次「完整跑完」的文件识别**（配音导出复用）。
        #:
        #: ``{"path": 源路径, "request_id": rid, "completed_at": 时间戳}``
        #:
        #: ⚠️ 这里只记「**谁**跑完了、跑的哪个源」；**句子本身**去翻译
        #: 服务按 ``request_id`` 取（见 ``TranslationService.batch_results``）
        #: —— 因为译文可能**比识别晚落地**（翻译队列）⇒ 在识别收尾那一刻
        #: 拍快照会**拍不全**。
        #:
        #: ⚠️ **只在「从头跑到尾」时写**（见 :meth:`_remember_file_result`）
        #: ⇒ 拖过进度条的那一遍不会被当成完整结果。
        self._last_file_result: Dict[str, Any] = {}
        #: 上一次停止的**发起方**（``user`` / ``internal``）—— 见
        #: :meth:`stop`。前端据此决定「画面要不要跟着停」。
        self._stop_reason: str = ""
        #: 「清空」之后要不要**丢掉迟到的轮次帧**。
        #:
        #: ⚠️ 不能拿「当前没有请求」当条件（``_current_request_id is
        #: None``）—— 那个条件在**从来没有请求过**的实例上也成立，而
        #: 停滞 / 停顿检测的单元测试正是直接调 ``_on_delta()``（没有请求
        #: 上下文）→ 帧会被全丢掉，计数永远不涨（L12/L13 直接挂）。
        #: ⇒ 用一个**只在 reset 时置位**的专用标志。
        self._drop_frames: bool = False
        self._last_started: float = 0.0
        self._id_seq = 0
        #: 本次识别用的流式参数（透传给 SDK 的 respond）。
        self._options: Dict[str, Any] = {}
        #: **当前**这一次识别的取消令牌（见 :class:`_CancelToken`）。
        #:
        #: ⚠️ **必须是「每个请求一份」** —— 不能是管理器上的一个布尔量。
        #: 理由见 :class:`_CancelToken` 的说明（一句话：布尔量会被**新的一轮
        #: 重置成 False** ⇒ **旧的那轮被复活** ⇒ 状态永远「识别中」）。
        self._cancel_token = _CancelToken()
        #: **当前** worker 线程（``stop()`` 要等它真的退出）。
        self._worker_thread: Optional[threading.Thread] = None
        #: **音轨在容器里的起点**（秒）。容器里音轨可能晚于画面起点，
        #: 前端要靠它把「播放头时间」换算成「音频时间」才能对齐字幕。
        #: 文件路径在**第一个块**解出来时就能知道（WAV 恒为 0）。
        self._audio_origin_sec: float = 0.0
        #: **停滞检测**：连续多少轮「已确认文本没有增长」。
        #: 见 :data:`_STALL_ROUNDS_LIMIT` 的说明 —— 模型一旦自锁
        #: （``stable_count == 0``），已确认文本就不再增长。
        self._stall_rounds: int = 0
        #: 上一轮已确认文本的长度（停滞检测的比对基准）。
        self._last_committed_len: int = -1
        #: **停顿检测**：上一轮的**假设文本**（比对基准）。
        #: 见 :data:`_PAUSE_ROUNDS_LIMIT` —— 必须比「内容」而不是「长度」。
        self._last_unfixed: str = ""
        #: 连续多少轮「假设文本**内容**没有变化」→ 说话停顿。
        self._pause_rounds: int = 0
        #: 本轮是否命中停顿（文件主循环消费后即失效）。
        self._pause_hit: bool = False
        #: **回看区间的结束时刻**（绝对音频时间）。
        #:
        #: 两个用途：
        #:
        #: * **判定回看轮次** —— ``chunk_start_sec`` 落在它之前的轮次是
        #:   「重放旧音频」的那几轮 ⇒ 停滞 / 停顿检测**不算**它们；
        #: * **句子级翻译** —— 完全落在回看区间里的句子**不翻**（上一段
        #:   已经翻过一遍 ⇒ 再翻就是重复译文）。
        self._lookback_until_sec: float = -1.0
        #: 本次识别最前面那段**纯上下文**有多长（秒）—— 拖动后重开识别
        #: 时，调用方多解了前面一段给它当上下文（见 :data:`_LOOKBACK_SEC`）。
        self._first_lookback_sec: float = 0.0
        #: 回看期间**已确认**文本的长度 —— 用来把回看那部分从这一段的
        #: 最终文本里**砍掉**（否则同一句话在「实时结果」里出现两次）。
        self._lookback_committed_len: int = 0
        #: **本 epoch 的公开文本**（= 真正要给用户看的内容）。
        #:
        #: = 模型的原始输出 **去掉** 两样东西：
        #:
        #: 1. **回看前缀** —— 回看是「把旧音频再喂一遍」，新会话的开头
        #:    就是那段**重放的旧内容**（上一段已经显示过）⇒ 不该再出现；
        #: 2. **模型重复自己的那一截**（模型退化，见 :data:`_REPEAT_MIN_CHARS`
        #:    与 :meth:`_AsrManager._repeat_cut`）。
        #:
        #: ⚠️ **公开文本是唯一事实来源** —— 轮次帧、切句、时间锚点、
        #: 最终文本全都用它 ⇒ 前端拿到的和后端汇总出来的**是同一份**，
        #: 不会出现「字幕是一份、结果框是另一份」。
        self._epoch_text: str = ""
        #: 本 epoch 的**原始**已确认文本（模型自己说的，含回看前缀）。
        #: 只用来算「这一轮**新增**了多少」⇒ 回看那几轮不贡献 ⇒ 前缀
        #: 自动被排除（见 :meth:`_AsrManager._on_delta`）。
        self._epoch_raw: str = ""
        #: 模型**退化**了（它在重复自己）？⇒ 请求换一段会话。
        #: 见 :meth:`_AsrManager._repeat_cut`。
        self._degenerate: bool = False

        #: **切句器**（文件 / 视频路径的实时翻译用，见 :class:`_SentenceSplitter`）。
        #:
        #: ⚠️ ``hold_tail=True`` —— **暂存强制切出来的最后一段**（实测
        #: 2026-11-24，用户报「最后一个 ``people`` 明显是和上一个句子连成
        #: 完整的话，为什么都单独再翻译了」）：文件 / 视频源是**离线一次性
        #: 转写** ⇒ 不怕多等 ⇒ 收尾时把尾巴并进最后一段 ⇒ 不出「孤句」。
        self._splitter = _SentenceSplitter(hold_tail=True)
        #: **同传专用**的切句器 —— 与字幕翻译那套**分开**，两条互不干扰
        #: （同传的快档要用更短的强制切句长度 ⇒ 不能共用一个）。
        self._interp_splitter = _SentenceSplitter(max_chars=0, hold_tail=True)
        #: 当前这次文件识别对应的流 id（同传引擎按它对播放头）。
        self._interp_stream_id = ""
        #: **主事件循环** —— 译文要广播给 WS 订阅者，而订阅队列属于
        #: **主循环**（WS handler 在那儿）。
        #:
        #: ⚠️ 文件路径的识别跑在**另一个线程**的**自己的**事件循环里
        #: （``asyncio.run``）⇒ 那个循环在识别结束时就被关掉，不能用它
        #: 广播（``call_soon_threadsafe`` 会抛 / 帧会丢）。
        #: ⇒ 由 API 层（async 端点）把主循环传进来。
        self._main_loop: Optional[asyncio.AbstractEventLoop] = None
        #: 当前这次文件识别的**翻译上下文**；``None`` = 没有文件识别在跑。
        #:
        #: ``{"rid", "stream_id", "base", "loop"}`` —— ``base`` 是句序号的
        #: 基准（见 :data:`_TR_FILE_INDEX_BASE`）。
        self._tr_ctx: Optional[Dict[str, Any]] = None
        #: **「后端切行」模式**下的**行序号**（跨段递增 ⇒ 同一批里唯一）。
        #:
        #: ⚠️ 只有「后端切句」模式用（``_tr_ctx["backend_sentences"]``）——
        #: 导出的翻译单位是**句**（见
        #: :meth:`_AsrManager._emit_backend_sentences`）。
        self._tr_sent_seq: int = 0
        #: **本轮新增的句子**（切句器的产出）—— 随 round 帧发给前端。
        #:
        #: 前端的结果框按「一句一句」排版（原文 + 译文成对）⇒ 它需要知道
        #: **句子边界**。边界由**后端**切（前端不自己断句 ⇒ 断句口径只有
        #: 一份，见 :class:`_SentenceSplitter`）。
        #:
        #: ⚠️ 切句**不看翻译开关** —— 没开翻译时也要切（前端照样按句排版）；
        #: 开关只管「送不送去翻译」（见 :meth:`_AsrManager._sent_emit`）。
        self._sent_pending: List[Dict[str, Any]] = []
        #: **本次识别**切出来的**全部句子**（页面刷新后恢复用）。
        #:
        #: ⚠️ ``_sent_pending`` 是「本轮新增」（随帧发给前端）⇒ 刷新后就没了
        #: ⇒ 结果框会**空掉**（用户看到「刚才识别出来的内容全没了」）。
        #: 这份是**累积**的，随 ``GET /rounds`` 一起返回 ⇒ 前端能还原。
        self._sent_log: List[Dict[str, Any]] = []
        #: **当前 epoch 内**的已确认文本（逐轮更新）。
        #:
        #: ⚠️ ``committed`` 是**段内**累积的（换 epoch 就从头开始）⇒ 前端
        #: 不能自己拿它算「还没成句的尾巴」（跨段就对不上）⇒ **服务端算好**
        #: 再发（见 :meth:`_AsrManager._sent_tail_text`）。
        self._sent_committed: str = ""
        #: **epoch 内**的「字符数 → 音频时间」锚点表（懒算，见
        #: :meth:`_tr_time_table`）。
        #:
        #: 用途：把切出来的一句（epoch 内的字符区间）换算成**音频时间** ——
        #: 前端要靠时间把译文挂到**字幕行**上（画面字幕要显示双语）⇒ 译文
        #: 必须带时间。
        #:
        #: ⚠️ **epoch 内**的 committed 是段内累积文本 ⇒ 字数与时间都是段内
        #: 坐标；换段要归零（见 :meth:`_tr_time_reset`）。
        self._tr_epoch_rounds: List[Dict[str, Any]] = []
        self._tr_time_cache: List[List[float]] = []
        #: 缓存键 = 轮次数（这张表只依赖轮次，见 :meth:`_tr_time_table`）。
        self._tr_time_key: Optional[int] = None

        self._session = None
        self._model_id: Optional[str] = None

        self._subs_lock = threading.Lock()
        self._subs: List[asyncio.Queue] = []

    # -------------------------------------------------------------- WS
    def register_subscriber(self, q: asyncio.Queue) -> None:
        with self._subs_lock:
            self._subs.append(q)

    def unregister_subscriber(self, q: asyncio.Queue) -> None:
        with self._subs_lock:
            try:
                self._subs.remove(q)
            except ValueError:
                pass

    def _broadcast(self, payload: dict) -> None:
        """跨线程 push；每个 subscriber 一个 asyncio.Queue，溢出丢最旧。"""
        with self._subs_lock:
            queues = list(self._subs)
        for q in queues:
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(payload)
            except Exception as e:  # noqa: BLE001
                _LOG.warning("broadcast failed: %s", e)

    def broadcast(self, payload: dict) -> None:
        """广播一帧给所有 WS 订阅者。

        实时路径（:class:`_LiveAsrSession`）复用**同一个**订阅池 ——
        浏览器只有一条 WS，文件路径与实时路径的帧走同一条线。
        调用方必须**已经回到事件循环线程**再调（实时路径的 delta 回调
        在 cshim 线程上，它会先 ``call_soon_threadsafe`` 切回来）。
        """
        self._broadcast(payload)

    # -------------------------------------------------------------- 状态
    def _resolve_model_id(self) -> str:
        """当前能提供 ASR 能力的模型 id（没有就空串）。

        ⚠️ **不能**只在跑过一次识别之后才有值。

        向导的「等能力就绪」判据就是 ``snapshot.model_id``
        （``static/app.js`` 的 ``isReady: (s) => !!(s && s.model_id)``）。
        若 ``model_id`` 只在 ``_select_session()`` 里被填（而那要等
        **一次识别跑起来**），那么**刚重启服务**时这个判据永远为假
        → 向导的「完成配置」等满 20 s 就超时 → **走完向导却什么都没跑**。

        所以这里从 registry 里查「当前谁在提供这个能力」——语义也更对：
        前端那个「模型未启用」横幅要表达的是「能力不可用」，而不是
        「还没识别过」。

        用 :func:`peek_registry` 而不是 :func:`get_registry`：快照每 5 秒
        轮询一次，不能因为轮询就把整个 registry 拉起来。
        """
        if self._model_id:
            return self._model_id
        try:
            from app.core.compute.registry import peek_registry
            reg = peek_registry()
            if reg is None:
                return ""
            handles = reg.list_sessions(self.CAPABILITY, include_remote=True)
        except Exception:  # noqa: BLE001 — 查不到就当没启用
            return ""
        return (handles[0].model_id or "") if handles else ""

    def snapshot(self) -> dict:
        with self._lock:
            snap = {
                "state": self._state,
                "busy": self._state == self.STATE_RUNNING,
                # ⚠️ **只认「文件 / 视频」那条识别**（2026-11-27 用户要求）——
                #    ``busy`` 会被**实时（麦克风）会话**盖掉（见本方法末尾）
                #    ⇒ 拿 ``busy`` 判「配音导出能不能点」的话，用户只要开着
                #    麦克风，「生成配音版」就永远是灰的（可它俩其实不冲突 ——
                #    实时会话在**另一个服务**里）。
                # ⇒ 这里给一个**精确**的口径：文件/视频的识别自己还在跑吗。
                "file_busy": self._state == self.STATE_RUNNING,
                "error": self._error,
                "language": self._language,
                "model_id": self._model_id or self._resolve_model_id(),
                "current_request_id": self._current_request_id,
                "round_count": len(self._rounds),
                "rounds_source": dict(self._rounds_source),
                "last_result": self._last_result,
                "last_started": self._last_started,
                "options": dict(self._options),
                "audio_origin_sec": self._audio_origin_sec,
            }
        # 实时会话共用同一条 WS / 同一个能力 —— 快照要能看到它。
        live = get_live_asr_service()
        active = live.active()
        snap["live_enabled"] = asr_live_enabled()
        snap["live"] = active.snapshot() if active is not None else {
            "active": False,
        }
        if active is not None and not snap["busy"]:
            # 实时会话在跑 → 对外呈现「运行中」，DemoGuard 才会拦离开。
            snap["state"] = self.STATE_RUNNING
            snap["busy"] = True
        return snap

    def rounds(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._rounds)

    def file_busy(self) -> bool:
        """**文件 / 视频路径**的识别自己还在跑吗。

        ⚠️ **不能用** ``snapshot()["busy"]`` —— 那个字段会被**实时（麦克风）
        会话**盖掉（见 :meth:`snapshot` 末尾）⇒ 配音导出那个线程拿它判断
        「识别跑完了没」时，只要浏览器还开着麦克风就会**永远等下去**。

        ⇒ 这里给一个**只认文件路径**的口径（内部状态，不受实时会话影响）。
        """
        with self._lock:
            return self._state == self.STATE_RUNNING

    def rounds_source(self) -> Dict[str, Any]:
        """这批轮次归属的来源（见 :attr:`_rounds_source`）。"""
        with self._lock:
            return dict(self._rounds_source)

    def sentences(self) -> List[Dict[str, Any]]:
        """本次识别切出来的**全部句子**（页面刷新后还原句子流用）。

        ⚠️ 与 :meth:`rounds` 同一个理由 —— 轮次能恢复，句子也得能恢复，
        否则结果框刷新后是空的（用户看到「刚才识别出来的内容全没了」）。
        """
        with self._lock:
            return [dict(s) for s in self._sent_log]

    # ------------------------------------------------------------------ #
    # 文件识别的结果缓存（配音导出复用）
    # ------------------------------------------------------------------ #
    def current_request_id(self) -> int:
        """当前识别请求号（rid）—— 行级翻译归批次用。

        ⚠️ **没有请求时是 0**（不是 None）⇒ 调用方不用判空。
        """
        with self._lock:
            return int(self._current_request_id or 0)

    def completed_file_result(self, path: str) -> Dict[str, Any]:
        """「某个源文件最近一次**完整**识别」的完成记录。

        ⚠️ **只有源路径完全一致才给** —— 否则导出会拿别的文件的句子。

        返回 ``{"path":…, "request_id": rid, "completed_at":…}``；
        句子本身用 ``TranslationService.batch_results(rid)`` 取。
        """
        want = str(path or "")
        with self._lock:
            rec = dict(self._last_file_result)
        if not want or str(rec.get("path") or "") != want:
            return {}
        return rec

    def _remember_file_result(self, rid: int, path: str,
                              start_sec: float) -> None:
        """记下「这次识别跑完了、跑的是哪个源」。

        ⇒ 配音导出（``dub.py``）用它去翻译服务取这批句子 ⇒ **不用再
        识别一遍**（省一遍 NPU，也省一遍等待）。

        ⚠️ **只在「从头跑到尾」的会话上记**：

        * ``start_sec > 0`` ⇒ 用户**拖过进度条** ⇒ 这一遍只覆盖了源的
          一部分 ⇒ 复用会让导出的字幕**缺一截** ⇒ 不记。

        ⚠️ **这里只记「跑完了」，不记句子** —— 译文可能**比识别晚落地**
        （翻译队列是串行的；行级翻译更是**前端字幕推进时才送来**）⇒
        句子要**用的时候再去取**（``TranslationService.batch_results``）。
        """
        want = str(path or "")
        if not want or float(start_sec or 0.0) > 0.0:
            return
        with self._lock:
            self._last_file_result = {
                "path": want,
                "request_id": int(rid),
                "completed_at": time.time(),
                # ⚠️ **语种一起记**（2026-11-27）—— 配音导出的结果面板要标
                # 「源语言」⇒ **复用**页面那次识别时也得知道那是什么语
                # （不记的话，复用路径就没有源语言可显示）。
                "language": self._language,
            }
        _LOG.info("asr: 记住这次识别（源 %s，rid=%s，配音导出可复用）",
                  want, rid)

    def _set_state(self, state: str, *, error: str = "") -> None:
        with self._lock:
            self._state = state
            self._error = error

    # -------------------------------------------------------------- REST
    def transcribe(
        self,
        pcm: bytes,
        *,
        sample_rate: int,
        n_channels: int,
        sample_width: int,
        options: Optional[Dict[str, Any]] = None,
    ) -> int:
        """发起一次流式识别；返回 request_id。上一轮还在跑抛 ValueError。

        ``options`` —— 流式参数（``online_chunk_seconds`` /
        ``online_max_new_tokens`` / ``online_rollback_tokens`` /
        ``online_rollback_rounds``），原样透传给 SDK 的 ``respond()``。
        这些是 **C demo 的同名常量**（ONLINE_CHUNK_MS 等），透传后
        「与 C demo 一致」这条性质对任意参数组合都成立。
        """
        if not pcm:
            raise ValueError("音频内容为空")
        with self._lock:
            if self._state == self.STATE_RUNNING:
                raise ValueError("上一条识别还在进行中")
            self._id_seq += 1
            rid = self._id_seq
            self._current_request_id = rid
            self._requested_model_id = ""
            self._last_started = time.time()
            self._rounds = []
            self._language = ""
            self._last_reported_language = ""
            self._last_result = None
            self._options = dict(options or {})
            # ⚠️ **每一次识别一份令牌**（见 :class:`_CancelToken`）。
            self._cancel_token = _CancelToken()
            self._set_state(self.STATE_RUNNING)
            # ⚠️ **令牌在锁内取** —— 它就是「这一次识别」的那一份 ⇒
            #    线程必须拿到**自己**那一份（见 :class:`_CancelToken`）。
            token = self._cancel_token

        self._broadcast({"type": "state", "state": self.snapshot()})
        worker = threading.Thread(
            target=self._run,
            args=(rid, pcm, sample_rate, n_channels, sample_width, token),
            name="qwen3-asr-run",
            daemon=True,
        )
        with self._lock:
            self._worker_thread = worker
        worker.start()
        return rid

    def stop(self, reason: str = "user") -> None:
        """停止正在跑的识别（当前轮丢弃）。

        ⚠️ **「停止」是正常收尾，不是失败** —— 状态必须落成
        ``stopped``（徽标显示「已停止」），**不能**落成 ``error``：
        取消会让在飞的那次 RPC 抛 ``generation stopped``，那条异常会被
        当成「识别失败」→ 徽标变「出错」，还把 RPC 原文抛给用户
        （实测：点一次「停止」就看到「出错：识别失败:
        LLMRPCSession[...]: generation stopped」）。

        这里**立刻**把状态置成 stopped 并广播 —— 不等后台线程收尾
        （那个线程随后还会再广播一次，带上已识别到的文本）。

        ``reason`` —— **谁喊的停**：
        * ``user`` —— 用户点了「停止」⇒ 画面也要停（字幕别再滚）；
        * ``internal`` —— **前端内部**为了「拖动进度条 → 重开识别」
          而停的那一次 ⇒ **画面不能停**（用户正在看视频，停了就没法
          看了；字幕还要继续跟着播放头走）。

        这个区别**必须由调用方说**，后端猜不出来 —— 两个动作在后端看
        起来一模一样（都是「停掉正在跑的识别」）。

        ⚠️⚠️ **停完要等 worker 线程真的退出**（2026-12-02 加）——
        「拖动进度条 → 重开识别」是「停 → 立刻重开」⇒ 如果停完就返回，
        新的一轮会**堵在** :data:`_ASR_RPC_LOCK` 上（锁被还没退出的旧线程
        占着）⇒ 新的一轮迟迟产不出轮次。
        ⇒ 这里**有界地 join** 一下（最多 :data:`_STOP_JOIN_TIMEOUT_SEC`
        秒）⇒ 返回时旧的那一轮**已经死了** ⇒ 新的一轮能立刻开跑。
        """
        with self._lock:
            if self._state != self.STATE_RUNNING:
                return
            # ⚠️ **取消「当前」这一次识别的令牌** —— 不是全局的布尔量。
            #    （见 :class:`_CancelToken` 的说明。）
            token = self._cancel_token
            token.cancel(reason)
            session = self._session
            self._stop_reason = reason or "user"
            self._set_state(self.STATE_STOPPED)
            worker = self._worker_thread
        if session is not None:
            try:
                session.stop()
            except Exception as e:  # noqa: BLE001 — cancel is best-effort
                _LOG.debug("session.stop() failed (best-effort): %s", e)
        # ⚠️ **等 worker 真的退出**（有界）—— 不然新一轮会堵在 RPC 锁上。
        if worker is not None and worker.is_alive():
            worker.join(timeout=_STOP_JOIN_TIMEOUT_SEC)
            if worker.is_alive():
                _LOG.warning(
                    "asr: stop 后 worker 线程还没退出（等 %.1f s），"
                    "新一轮可能要等它让出 RPC 锁", _STOP_JOIN_TIMEOUT_SEC)
        # 识别停了 ⇒ 别在后台接着烧 NPU（丢掉排队待译的句子）
        _drain_translation()
        self._broadcast({"type": "state", "state": self.snapshot()})

    def _stopped(self, rid: int, *, text: str = "", language: str = "",
                 model_id: str = "", audio_sec: float = 0.0,
                 segments: int = 0, epochs: int = 1, epoch_errors: int = 0,
                 elapsed_sec: float = 0.0, reason: str = "") -> None:
        """用户喊停 → 状态 ``stopped``，**已识别的内容保留**。

        ⚠️ 不能复用 :meth:`_fail` —— 那是「识别崩了」的语义（徽标
        「出错」+ 把 RPC 原文抛给用户）。用户点「停止」是**提前收尾**：
        已识别的那部分必须留下（转写框 / 单行结果都要能看到）。
        """
        with self._lock:
            self._language = language or self._language
            self._last_result = {
                "request_id": rid,
                "model_id": model_id or self._model_id or "",
                "language": language or self._language,
                "text": text,
                "raw": text,
                "elapsed_sec": round(elapsed_sec, 3),
                "audio_sec": audio_sec,
                "segments": segments,
                "epochs": epochs,
                "epoch_errors": epoch_errors,
                "stopped": True,
            }
            self._set_state(self.STATE_STOPPED)
        # 收尾时切出来的**最后一句** —— 跟着 ``stopped`` 帧发给前端，
        # 否则那句话永远不出现（没有下一帧可以搭便车了）。
        #
        # ⚠️ **尾巴要一起发**（``sentence_tail``）—— 收尾把尾巴切成了句子
        # ⇒ 前端手里那份「尾巴」得**清掉**，否则那句话在屏幕上出现两遍。
        with self._lock:
            pending = self._sent_pending
            self._sent_pending = []
        stopped_frame = {
            "type": "stopped",
            "request_id": rid,
            "language": language or self._language,
            "text": text,
            "elapsed_sec": round(elapsed_sec, 3),
            "audio_sec": audio_sec,
            # 「谁喊的停」—— 前端据此决定要不要把画面也停住。
            #
            # ⚠️ **用「这一次识别」的令牌上的 reason**（``reason`` 形参）
            # —— 不能用全局的 ``self._stop_reason``：新的请求会把它清空
            # ⇒ 旧线程收尾时读到空串 ⇒ 回给前端的是 ``"user"`` ⇒ 前端
            # 以为「用户喊停」⇒ **把画面冻住**（那次停其实只是前端为了
            # 「重开识别」而停的 ⇒ 画面该继续播）。见 :class:`_CancelToken`。
            "reason": reason or self._stop_reason or "user",
            "sentence_tail": self._sent_tail_text(),
        }
        if pending:
            stopped_frame["sentences"] = pending
        self._broadcast(stopped_frame)
        self._broadcast({"type": "state", "state": self.snapshot()})

    def _partial_text(self) -> str:
        """已识别到哪算哪 —— 取消时兜底用。

        ⚠️ 单轮的 ``committed`` 是**段内累计**的（跨 epoch 会归零），
        所以它只是**兜底**；正常路径用 ``_stream_main`` 返回的
        segments 拼接（那是跨段的完整文本）。
        """
        with self._lock:
            if not self._rounds:
                return ""
            return (self._rounds[-1].get("committed") or "").strip()

    # ------------------------------------------------- 实时翻译（文件路径）
    def _tr_time_reset(self) -> None:
        """换 epoch / 新请求 ⇒ 时间表归零（段内坐标，不能跨段用）。"""
        with self._lock:
            self._tr_epoch_rounds = []
            self._tr_time_cache = []
            self._tr_time_key = None

    def _tr_time_note(self, committed: str, unfixed: str,
                      end_sec: Optional[float]) -> None:
        """记一轮：「这一轮**结束**时，音频里已经说出了多少字」。

        ⚠️ 只在**有 chunk 时间戳**时记 —— 没有时间戳就没法把译文挂到
        字幕行上（前端会退回「不挂译文」）。
        """
        if end_sec is None:
            return
        try:
            t = float(end_sec)
        except (TypeError, ValueError):
            return
        if t != t or t in (float("inf"), float("-inf")):
            return
        with self._lock:
            self._tr_epoch_rounds.append({
                # **假设文本** = 已确认 + 还在改写的尾巴（前端同一个口径）
                "hyp": (committed or "") + (unfixed or ""),
                "end": t,
            })
            # ⚠️ 这里**不再**留「已确认文本」—— 2026-11-29 锚点改成
            # 「假设文本的长度」⇒ 它没有任何读取方了 ⇒ 删掉（留着会让人
            # 以为时间表还依赖它 ⇒ 两边口径迟早漂移）。

    def _tr_time_table(self) -> List[List[float]]:
        """epoch 内的「字符数 → 音频时间」锚点表。

        ⚠️ **锚点必须与前端一致** —— 前端（``static/app.js`` 的
        ``_epochTable``）用的是「**假设文本的长度**」，不是「已确认字数」，
        也不是「假设文本与最终文本的最长公共前缀长度」。

        口径与前端同步改掉了（2026-11-29）—— 原来两边都用「最长公共
        前缀」，那个口径**系统性偏晚**：尾巴（``unfixed``）恰恰是最容易
        被改写的地方（改标点、补字、整句推翻）⇒ 公共前缀一截断，计数
        就偏小 ⇒ 插值出来的时间偏晚 ⇒ 字幕比声音慢、译文也跟着晚。

        ⇒ 现在用「假设文本的长度」：SDK 每轮都把整段音频重转一遍 ⇒
        ``committed + unfixed`` **就是**模型到这一轮为止听到的总字数
        ⇒ 这条曲线**就是**「这个字大概在第几秒被说出来」。

        实测（真机，中文对谈 + 拖动后重开识别）：
        「公共前缀」比「假设长度」平均晚 **0.85 s**（p90 2.0 s、最坏
        6.75 s）；改成「假设长度」后滞后 **0.00 s**。

        ⚠️ 这张表**只依赖轮次**（假设文本的长度 + chunk 终点）⇒ 缓存键
        就是「轮次数」⇒ 与前端的缓存键（``_buildSubTimeline`` 的
        ``rounds.length``）**同口径** ⇒ 两边**逐帧一致**。
        """
        with self._lock:
            rounds = list(self._tr_epoch_rounds)
            key = len(rounds)
            if self._tr_time_key == key:
                return self._tr_time_cache
        mono: List[List[float]] = []
        hi = -1
        for r in rounds:
            x = len(r["hyp"])
            if x < hi:
                x = hi
            if mono and mono[-1][0] == x:
                continue                    # 同样的字数 ⇒ 保留**最早**的时间
            hi = x
            mono.append([float(x), float(r["end"])])
        with self._lock:
            self._tr_time_cache = mono
            self._tr_time_key = key
        return mono

    def _tr_time_at(self, char_idx: int) -> Optional[float]:
        """epoch 内「第几个字」→ 音频时间（表内线性插值）。

        没有表（没有 chunk 时间戳）⇒ 返回 ``None`` ⇒ 译文不带时间。
        """
        tbl = self._tr_time_table()
        if not tbl:
            return None
        if char_idx <= tbl[0][0]:
            return tbl[0][1]
        for i in range(1, len(tbl)):
            x0, t0 = tbl[i - 1]
            x1, t1 = tbl[i]
            if char_idx <= x1:
                if x1 <= x0:
                    return t1
                return t0 + (char_idx - x0) * (t1 - t0) / (x1 - x0)
        return tbl[-1][1]

    def _latin_cut(self, growth: str, language: str) -> Optional[int]:
        """新增文本里是不是混进了一整段**英文**（模型在「回答问题」）？

        返回那一段的起点（``growth`` 里的下标）；没有则返回 ``None``。

        ⚠️ **背景**：Qwen3-ASR 的提示词里 **system 是空的**（见 SDK 的
        ``_build_chat_embeds``）⇒ 音频里出现**问句**时，模型会**当成问答**
        来回答，而且**用英文**回答 —— 吐出来的是一整段百科（实测《圆桌派》
        EP01 出现 36 次：``Human Rights Watch is a non-profit organization
        that advocates for human rights``、``The following is a question:
        What are the main problems``、甚至 ``<img
        alt="https://www.cheerleader.com/…"``）。

        ⚠️ **模型自报的语种也会跟着跑偏** —— 实测拖动重开识别后，模型连着
        10 轮自报 English（而这段媒体明明是中文）⇒ **不能用它当判据** ⇒
        用「**这段媒体的语种**」（:attr:`_language`，跨请求沿用）。

        ⇒ 判据：**这段媒体的语种是中文** + 新增文本里有**一整段连续的非中文**
        （≥ :data:`_LATIN_RUN_MIN`）⇒ 它不是在转写 ⇒ 从那一段起剪掉。

        ⚠️ **阈值 20 是量出来的**：同一集 5303 轮里，「新增文本里最长的一段
        连续非中文」< 8 字的有 4206 轮（正常）、8~18 字的有 29 轮
        （**真人的英文**："multitasking，"、"around the world."）、
        **≥ 20 字的有 36 轮（全是臆造）** ⇒ 取 20，真人英文一律不动。

        ⚠️ **媒体本身就是英文时不会误伤**：那时媒体语种是 English
        ⇒ 判据不成立 ✓。
        """
        if not growth or not _is_cjk_language(language):
            return None
        length, at = _non_cjk_run(growth)
        if length < _LATIN_RUN_MIN:
            return None
        return at

    def _self_repeat_cut(self, growth: str) -> Optional[int]:
        """这一轮**新增**的文本里，模型是不是**在同一段里重复自己**？

        返回第二次出现的起点（``growth`` 里的下标）；没有则返回 ``None``。

        ⚠️ **比「与更早文本重复」更严的判据**：同一段新增文本里，一个
        ≥ :data:`_SELF_REPEAT_MIN_CHARS` 字的片段出现了**两次** ⇒ 模型
        在自我复读。

        实测《圆桌派》EP01 整集（4280 轮）：命中 **7 轮，全是退化** ——
        ``Human Rights International (HRI) is a non-profit international
        organization…``（``nternational`` 出现两次）、``但它是大人物小人物``
        等；阈值 12 时 **0 误报**。

        ⇒ 它补的是「与更早文本重复」那条判据的**盲区**：模型把同一句
        **在同一轮里**说两遍时，与更早文本的公共子串可能只有 17 字
        （实测 "Human Rights Watch（人权观察）：Human Rights Watch（…）"）
        ⇒ 达不到 :data:`_REPEAT_MIN_CHARS` ⇒ 靠这条兜住。
        """
        n = _SELF_REPEAT_MIN_CHARS
        if len(growth) < 2 * n:
            return None
        seen = {}
        for i in range(len(growth) - n + 1):
            key = growth[i:i + n]
            if key in seen:
                return i
            seen[key] = i
        return None

    def _repeat_cut(self, growth: str, earlier: str) -> Optional[int]:
        """这一轮**新增**的文本里，模型是不是在**重复自己**？

        返回重复的起点（``growth`` 里的下标）；没有重复则返回 ``None``。

        ⚠️ **为什么模型会重复自己**：Qwen3-ASR 的提示词里 **system 是空的**
        （见 SDK 的 ``_build_chat_embeds`` —— 只有 ``<|im_start|>system\\n
        <|im_end|>``，没有「请转写」这类指令）⇒ 音频里一旦出现**问句**，
        模型就**当成问答**来回答：先答一遍（有时答成英文），再**把自己的
        答案复述一遍**。

        实测《圆桌派》EP01 一整集（109 段、4280 轮）：「新增文本与更早文本
        的最长公共子串」在正常轮次里中位数 **0**、p90 **0**；模型退化时是
        **20~76** 字 ⇒ 阈值 :data:`_REPEAT_MIN_CHARS` = **14**（真人重复的
        那一档只有 4~13 字 —— 13 那一档还有真人的重复 ⇒ 不能更低）。

        ⇒ 判定：**新增文本里有一段**（≥ 阈值）在**更早的文本**里出现过
        ⇒ 从那里截断（那一截是复述，不该出现在字幕里）。
        """
        if len(growth) < _REPEAT_MIN_CHARS or not earlier:
            return None
        for i in range(len(growth) - _REPEAT_MIN_CHARS + 1):
            if earlier.find(growth[i:i + _REPEAT_MIN_CHARS]) >= 0:
                return i
        return None

    def _sent_lookback(self, c0: int, c1: int) -> bool:
        """这句是不是**回看**里切出来的（重放的旧音频）？

        回看是「把上一段的音频再喂一遍」⇒ 模型会把同一句话**再转写一遍**
        ⇒ 这句话在结果框里会**出现两遍**（上一段已经显示过）⇒ 要丢掉。

        判据用**时间**：这句的结束时间落在回看窗口里（见
        :data:`_LOOKBACK_SEC`）。
        """
        end_sec = self._tr_time_at(c1)
        with self._lock:
            lb_until = self._lookback_until_sec
        return bool(end_sec is not None and lb_until >= 0.0
                    and end_sec <= lb_until + 1e-6)

    def _media_language(self, text: str = "") -> str:
        """这段媒体的语种（**已锁定**的优先；没锁定过就用最近一次自报）。

        ⚠️ **为什么要兜底**（M36）：媒体语种是「**只填一次**」的 ⇒ 头几轮
        没锁定（模型零上下文时只是在**猜**）时它是空的 ⇒ 送去翻译的源语
        就空了 ⇒ 翻译直接报「认不出源语言」⇒ 这一句没译文。

        ⇒ 兜底用**最近一次自报**（模型对**音频**的判断）⇒ 至少能翻。
        ⚠️ 兜底**不参与**「英文臆造」判定（那个只看已锁定的媒体语种 ⇒
        见 :meth:`_on_delta`）。
        """
        with self._lock:
            lang = self._language
            last = self._last_reported_language
        if lang:
            return lang
        return last

    def _interp_emit(self, text: str, seq: int, c0: int = 0, c1: int = 0) -> None:
        """**同传引擎**的句子出口（文件 / 视频路径）。

        与字幕翻译的出口（:meth:`_sent_emit`）**分开**：同传要的是
        「更早出句 + 带时间轴」，字幕翻译要的是「按标点成句」。

        ⚠️ 没开同传时**直接返回**（不打扰识别，也不占内存）。
        """
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.interp import (
                get_interp_engine,
            )
            engine = get_interp_engine()
            if not engine.running:
                return
        except Exception as exc:  # noqa: BLE001 — 同传是 best-effort
            # ⚠️ **记 WARNING 不记 DEBUG** —— DEBUG 在生产日志里看不到
            # ⇒ best-effort 的钩子一旦抛异常，整条同传链路会**静默失效**
            # （踩过：文件源同传一条句子都没进来，日志里 0 行痕迹）。
            _LOG.warning("同传出口取引擎失败（best-effort）: %s", exc)
            return
        start_sec = self._tr_time_at(c0)
        end_sec = self._tr_time_at(c1)
        with self._lock:
            stream_id = self._interp_stream_id
            # ⚠️ **带上这一轮 ASR 报的语种** —— 文件路径的语种要等
            # ``asr_final`` 才最终确定，而句子是**识别过程中**就切出来
            # 的 ⇒ 不带语种的话，翻译会在「认不出源语言」上失败。
            lang = self._media_language(text)
        engine.on_file_segment(
            text, seq,
            start_sec if start_sec is not None else -1.0,
            end_sec if end_sec is not None else -1.0,
            stream_id, time.time(),
            lang=lang,
        )

    def current_text(self, stream_id: str) -> str:
        """这条流**当前**的公开文本（播前复核用）。

        * 实时流（``live-...``）⇒ 那个会话的 ``committed + unfixed``；
        * 文件流 ⇒ 当前 epoch 的公开文本（``_epoch_text``）。
        """
        if not stream_id:
            return ""
        if stream_id.startswith("live-"):
            sess = get_live_asr_service().get(stream_id)
            if sess is None:
                return ""
            return sess.public_text()
        with self._lock:
            return self._epoch_text or ""

    def _sent_emit(self, text: str, seq: int, c0: int = 0, c1: int = 0) -> None:
        """切出来的一句 ⇒ ① 记进「本轮新增句子」 ②（开了翻译）送去翻译。

        ⚠️ **切句与翻译解耦** —— 前端的结果框按「一句一句」排版（原文 +
        译文成对），所以**句子边界必须一直有** ⇒ 切句器**不看**翻译开关；
        开关只管「送不送去翻译」这一步。

        ⚠️ **先送翻译、再记账** —— 「这句真的送去翻译了吗」要跟着这条句子
        一起发给前端（``tr`` 字段）⇒ 前端才知道译文位该显示「翻译中」还是
        空着（翻译开关可能是**识别过程中**才打开的 ⇒ 开关打开前切出来的
        句子永远不会有译文）。
        """
        if self._sent_lookback(c0, c1):
            return
        # ⚠️ ``_tr_emit`` 自己判断「有没有翻译上下文 / 开关开没开」⇒ 没开
        # 翻译时它直接返回 ``False``（不送，也不报错）。
        sent = self._tr_emit(text, seq, c0, c1)
        with self._lock:
            entry = {"i": int(seq), "t": text, "tr": bool(sent)}
            self._sent_pending.append(entry)
            # ⚠️ **累积一份** —— 页面刷新后靠它还原句子流（见 ``_sent_log``）。
            self._sent_log.append(dict(entry))

    def _tr_emit(self, text: str, seq: int, c0: int = 0, c1: int = 0, *,
                 start_sec: Optional[float] = None,
                 end_sec: Optional[float] = None) -> bool:
        """把切出来的一句送去翻译（文件 / 视频路径）。

        ⚠️ ``start_sec`` / ``end_sec`` **给了就不按字符下标算** —— 「后端
        切行」模式下，字幕行的时间是切行时算好的（前端同口径）⇒ 直接
        用，别再从 ``c0``/``c1`` 插值一次（会差一点点）。
        """
        ctx = self._tr_ctx
        if not ctx:
            return False
        if start_sec is None:
            start_sec = self._tr_time_at(c0)
        if end_sec is None:
            end_sec = self._tr_time_at(c1)
        with self._lock:
            lb_until = self._lookback_until_sec
        if (end_sec is not None and lb_until >= 0.0
                and end_sec <= lb_until + 1e-6):
            return False
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.translation import (
                get_translation_service,
            )
            svc = get_translation_service()
            # ⚠️ **自带目标语言的那一批 = 配音导出那一批** ⇒ 它**自己**翻
            # ⇒ 不受页面上的「实时翻译」开关管（用户实测：点「生成配音版」
            # ⇒「实时翻译」自己开了 ⇒ 页面上的译文和导出要的又不是一回事）。
            #
            # ⇒ **只有**这一批绕过开关；页面那条路（没有 target_lang）仍然
            #    老老实实看开关。
            _forced = bool(str(ctx.get("target_lang") or "").strip())
            # ⚠️ **开关没开 ⇒ 根本不会进队列**（``translation.py`` 的
            # ``submit`` 直接返回）⇒ 别让前端以为「正在翻译」。
            if not _forced and not svc.settings().get("enabled"):
                return False
            svc.submit(
                index=int(ctx["base"]) + int(seq),
                text=text,
                lang=self._media_language(text),
                stream_id=str(ctx["stream_id"]),
                loop=ctx.get("loop"),
                # ⚠️ **批次号 = rid** —— 这一批的句子会被归到一起 ⇒
                # 识别跑完时整份取走 ⇒ 配音导出**复用**这次识别。
                batch_id=str(ctx.get("rid") or ""),
                # ⚠️ **这一批要翻成的语言**（配音导出显式指定 ⇒ 不受
                # 「页面改了全局目标语言」影响）。
                target_lang=str(ctx.get("target_lang") or ""),
                # ⚠️ **不受全局开关管**（见上）。
                force=_forced,
                # ⚠️ **时间**是给「画面字幕显示双语」用的：前端要靠它把
                # 译文挂到对应的字幕行上（按时间重叠匹配）。
                start_sec=start_sec,
                end_sec=end_sec,
            )
            return True
        except Exception as exc:  # noqa: BLE001 — 翻译是 best-effort
            _LOG.debug("文件路径送去翻译失败（best-effort）: %s", exc)
            return False

    def _emit_backend_sentences(self) -> int:
        """把当前 epoch 的最终文本切成**句**并逐句送去翻译。

        只有**「后端切句」模式**会走这里（``_tr_ctx["backend_sentences"]``）。

        ⚠️ **为什么翻译的单位是「句」而不是「行」**（2026-11-30）：

        * **显示**的单位是**行**（42 列 / 7 秒的约束）⇒ 行**可以**是句子
          的一部分；
        * **翻译 / 配音**的单位必须是**完整的句** ⇒ 模型看到半句只能**猜**
          （实测：「么新的见地？OK。」⇒ 译文被猜成 "No new ideas?"），
          TTS 也会念一个断头句。

        ⇒ 翻译按**句**走 ⇒ 每句都是完整的话 ⇒ 译文准、配音自然。
        ⇒ 显示仍然是**行**（见 :func:`_split_sub_sentences` 的 ``lines``）⇒
        画面上的分行不受影响。

        ⚠️ **为什么在「段尾」才切**：句要断在句末标点上 ⇒ 需要**这一段的
        最终文本**（边长边切会切出半句）⇒ 而这一段的最终文本在段尾才定下来
        （``_sent_flush`` 的两个调用点都是段尾）。

        ⚠️ **时间用原始锚点**（``_tr_time_at``）⇒ 配音落位跟着原声走
        ⇒ 不做前端那个「最短显示时长」的挪动（那是显示的事）。

        返回送出去的句数。
        """
        ctx = self._tr_ctx
        if not ctx:
            return 0
        with self._lock:
            text = self._epoch_text or ""
        if not text.strip():
            return 0
        try:
            ctx = self._tr_ctx or {}
            sents = _split_sub_sentences(
                text, self._tr_time_at,
                # ⚠️ **超长句按子句标点补切**（2026-12-01）—— 配音导出要
                # 「一句一句」都念得自然 ⇒ 太长的句（实测 120 字）会被切开。
                max_chars=int(ctx.get("sentence_max_chars") or 0),
                # ⚠️ **合并小句**（2026-12-01，O3）—— 配音导出专用：
                #    「每句固定开销 0.44~0.50 s」⇒ 句数就是钱 ⇒ 把 <10 字的
                #    小句并进下一句 ⇒ 实测 47 句 → 42 句（端到端 −5.3%）。
                merge_short_chars=int(ctx.get("merge_short_chars") or 0),
                # ⚠️ **停顿表** ⇒ 切点优先落在「说话人真的停顿过」的位置。
                pause_spans=ctx.get("pause_spans"),
            )
        except Exception as exc:  # noqa: BLE001 — 切句是 best-effort
            _LOG.warning("切句失败（best-effort）: %s", exc)
            return 0
        n = 0
        for sent in sents:
            with self._lock:
                seq = self._tr_sent_seq
                self._tr_sent_seq += 1
            if self._tr_emit(sent["text"], seq,
                             start_sec=sent["start"], end_sec=sent["end"]):
                n += 1
        _LOG.info("asr: 本段切成 %d 句送去翻译（共 %d 句）", len(sents), n)
        return n

    def _sent_flush(self) -> None:
        """把当前 epoch **剩下的尾巴**切成一句。

        调用点有两个（都是「这一段不会再有新的已确认文本了」的时刻）：
        * epoch 切换（``_rotate_epoch``）—— 上一段的尾巴不带标点，
          不主动切出来就永远不成句；
        * 识别收尾（``_stream_main`` 末尾）。

        ⚠️ **「清空」之后不切** —— ``_drop_frames`` 的语义就是
        「清空之后迟到的轮次一律丢掉」；尾巴那句同理，否则用户刚点完
        「清空」，页面上又冒出一行。
        """
        with self._lock:
            if self._drop_frames:
                return
        # ⚠️⚠️ **「后端切行」模式**（配音导出）⇒ 这一段的**行**在这里切出来
        # （段尾 = 文本已定）⇒ 而不是逐句切。
        if (self._tr_ctx or {}).get("backend_sentences"):
            try:
                self._emit_backend_sentences()
            except Exception as exc:  # noqa: BLE001 — 切行是 best-effort
                _LOG.warning("导出切行失败（best-effort）: %s", exc)
            return
        try:
            self._splitter.flush(self._sent_emit)
        except Exception as exc:  # noqa: BLE001 — 切句是 best-effort
            _LOG.debug("文件路径切句失败（best-effort）: %s", exc)
        try:
            self._interp_splitter.flush(self._interp_emit)
        except Exception as exc:  # noqa: BLE001 — 同传是 best-effort
            # ⚠️ **记 WARNING 不记 DEBUG**（理由同 ``_interp_emit``）。
            _LOG.warning("同传切句收尾失败（best-effort）: %s", exc)

    def _sent_tail_text(self) -> str:
        """当前 epoch 里「**已确认但还没成句**」的尾巴。

        ⚠️ **服务端算，不让前端自己切** —— 前端拿到的 ``committed`` 是
        **段内**累积文本（换 epoch 就从头数）⇒ 前端拿「已切成句的字符数」
        去切 ``committed``，**跨段就对不上**（切出来是空的，或者是别的段
        的话）⇒ 尾巴会忽有忽无。

        ⚠️ **公开文本里本来就没有回看那一截**（见 :meth:`_on_delta`）⇒
        这里**不需要**再减去「回看长度」—— 减了会把新内容削掉一截。
        """
        done = self._splitter.done_offset()
        with self._lock:
            committed = self._epoch_text or ""
        if done <= 0:
            return committed
        return committed[done:]

    def reset(self) -> None:
        """清空本轮结果，回到 idle。

        ⚠️ **必须把正在跑的那一轮也停掉** —— 只清结果不停识别的话，
        那个线程会继续推轮次 → 结果**又长回来**（实测：识别中点「清空」，
        0.5 s 后轮次 32 → 3，4.5 s 后又涨回 26 —— 「清空」等于没点）。

        ⇒ ``_cancel`` + ``session.stop()`` 把那一轮打断；线程收尾时靠
        :meth:`_superseded` 认出「自己已经被清空作废了」→ **不写回**
        ``last_result``、**不改**状态、**不广播**（否则会把「清空」撤销）。
        """
        with self._lock:
            # ⚠️ **取消「当前」这一次识别的令牌**（不是全局布尔量 ——
            #    见 :class:`_CancelToken`）。
            self._cancel_token.cancel("user")
            self._drop_frames = True   # 之后迟到的轮次帧一律丢掉
            # ⚠️⚠️ **只有在跑的时候才去停 worker**（2026-11-28 加）——
            #    ``session.stop()`` 在 wdndds 那边是「往 side topic **重发 5
            #    次** stop 信号，每次间隔 0.25 s」⇒ **1.25 s 的阻塞**。
            #    而「空闲」时那个 stop 本来就是**空转**（worker 那边没有在跑
            #    的轮次 ⇒ 空 target 的 stop 会被丢弃）⇒ 白付 1.25 s。
            #:
            #    ⇒ 空闲时**根本不用停** ⇒ 早退。
            #    对照 ``stop()``：它本来就有 ``if self._state != RUNNING:
            #    return`` 这一道 ⇒ 「停止」按钮从来没中过这个招。
            #:
            #    ⚠️ **真在跑时那 1.25 s 省不掉**（要真把 worker 停掉 ⇒ 否则
            #    轮次又长回来）⇒ 但那时**不该占着事件循环** ⇒ 端点已改成
            #    **同步**（见 ``api.py::post_asr_reset``）⇒ 板子不会被冻。
            running = (self._state == self.STATE_RUNNING)
            session = self._session if running else None
            self._rounds = []
            self._rounds_source = {}
            self._sent_log = []      # 句子流也要清（否则刷新后又冒出来）
            self._language = ""
            self._last_reported_language = ""
            self._last_result = None
            self._current_request_id = None
            self._set_state(self.STATE_IDLE)
        if session is not None:
            try:
                session.stop()
            except Exception as e:  # noqa: BLE001 — cancel is best-effort
                _LOG.debug("session.stop() failed (best-effort): %s", e)
        # 「清空」⇒ 译文也一起清（统计 + 队列）
        _clear_translation()
        self._broadcast({"type": "state", "state": self.snapshot()})

    def _superseded(self, rid: int) -> bool:
        """这次识别是不是**已经被作废**了（被「清空」或被新的一批顶替）。

        作废的判据是 ``_current_request_id``：
        * 「清空」把它置成 ``None``；
        * 新的识别把它换成新的 rid。

        ⇒ 作废的那一轮在收尾时**什么都不做**（不写 ``last_result``、
        不改状态、不广播 done/stopped）—— 否则「清空」会被它撤销
        （文本又冒出来、状态又变「已停止」）。
        """
        with self._lock:
            return self._current_request_id != rid

    # -------------------------------------------------------------- 推理
    def _select_session(self, model_id: Optional[str] = None):
        """拿 ASR 的 session（支持本机及局域网远端 target_id）；没启用就抛 RuntimeError。"""
        from app.core.compute.registry import get_registry

        registry = get_registry()
        req_mid = (model_id or getattr(self, "_requested_model_id", "") or "").strip()
        if req_mid:
            sess = registry.get_session_for_model(
                self.CAPABILITY, req_mid, include_remote=True)
            with self._lock:
                self._session = sess
                self._model_id = req_mid
            return req_mid, sess
        handles = registry.list_sessions(self.CAPABILITY, include_remote=True)
        if not handles:
            raise RuntimeError("功能未启用: {}".format(self.CAPABILITY))
        chosen = handles[0]
        with self._lock:
            self._session = chosen.session
            self._model_id = chosen.model_id
        return chosen.model_id, chosen.session

    # -------------------------------------------------------------- 流式识别
    def transcribe_stream(
        self,
        chunk_factory,
        *,
        options: Optional[Dict[str, Any]] = None,
        append: bool = False,
        start_sec: float = 0.0,
        lookback_sec: float = 0.0,
        source_info: Optional[Dict[str, Any]] = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        tr_mode: str = "sentence",
        target_lang: str = "",
        sentence_max_chars: int = 0,
        merge_short_chars: int = 0,
        pause_spans: Optional[Sequence[Tuple[float, float]]] = None,
        model_id: Optional[str] = None,
    ) -> int:
        """发起一次**流式**识别（文件 / 视频）。返回 request_id。

        与 :meth:`transcribe`（一次性喂整段）的区别：

        ==================  ==========================  ==========================
                            ``transcribe``              ``transcribe_stream``
        ==================  ==========================  ==========================
        内存                 整段 PCM 进内存              **边解边喂**，不落全量
        时长                 截断到 60 s（见下）          **不截断**
        解码                 调用前一次性完成            worker 线程里边解边喂
        ==================  ==========================  ==========================

        ⚠️ **为什么文件路径不再截断到 60 s**：60 s 是 C demo 的
        ``ONLINE_MAX_AUDIO_SECONDS`` —— 那条路径把**整段**音频反复重喂
        给 LLM，音频越长 RTF 越差（C demo 用截断兜底）。这里走的是
        **增量会话**（每 1 秒一块，历史单调增长），长录音的代价是线性
        的，不该再砍尾巴。

        ``chunk_factory`` —— 无参可调用对象，返回
        ``Iterator[MediaPcmChunk]``。⚠️ 它做的是**阻塞 I/O**（PyAV 解码 /
        读文件）→ 由 worker 线程调用，不占事件循环。

        ``start_sec`` —— 从**容器的第几秒**开始识别（秒）。这是「拖动
        进度条 → 字幕跟过去」的后端支点：不用每次都从头解一遍 98 分钟
        的音轨。轮次的时间戳仍是**绝对**音频时间（音轨相对起点），
        前端的时间轴不用改。

        ``append`` —— **保留**已有的轮次（而不是清空）。拖动后重开识别
        时用它：前面已经识别过的部分要留在字幕时间轴上。

        ``lookback_sec`` —— **回看**（秒）：本次识别最前面这一段是
        **纯上下文**（调用方多解了它，但不算识别起点）。
        为什么需要它：拖动后重开识别 ⇒ 新会话**零上下文** ⇒ 模型会
        **重新判语种**（中文被判成 English / Russian）⇒ 头几轮的外文
        臆测还会让那一段的**译文**失败（源语种认不出来）。
        ⇒ 调用方（API 层）多解 ``_LOOKBACK_SEC`` 秒喂给它当上下文 ✓。

        ⚠️ 这一段**不参与**停滞 / 停顿检测，也不参与句子级翻译
        （它上一段已经翻过一遍了）—— 见 :data:`_LOOKBACK_SEC`。

        ⚠️⚠️ **回滚窗口用 SDK 默认的「4 轮 / 5 token」**（本卡**不覆盖**）——
        ⇒ **新会话的头 4 秒一个字都不提交**（那 4 秒是模型的纯猜测）。
        ⚠️ 这 4 轮热身是**全仓统一的口径**（切会话策略 / 停滞检测 / 前端
        拖动回看都按它标定）⇒ **不要在文件源上私自收窄**：
        收窄会让卡片与 C++ demo / 板载 agent **转写结果不一致**
        （实测 2026-11-24：4/5 与 C++ demo **逐字节相同**，1/3 差一个标点；
        长中文素材上措辞显著不同）—— 见本模块顶部的说明。

        ``source_info`` —— 这批轮次归属的来源（见 :attr:`_rounds_source`）：
        ``{"kind": "video"|"audio", "name": ..., "path": ...}``。
        * **不是 append**（新的一批）→ 记下来（覆盖旧的）；
        * **append**（拖动后重开，还是同一段媒体）→ **保持原来的** ——
          拖动重开的是同一个视频，来源当然不变。

        ``loop`` —— **主事件循环**（由 API 层传进来）。译文要广播给 WS
        订阅者，而订阅队列属于主循环 ⇒ 译文只能从主循环发出去。
        ⚠️ 文件识别自己跑在另一个线程的另一个循环里（``asyncio.run``），
        那个循环识别一结束就关掉 ⇒ 不能拿它广播。

        ``tr_mode`` —— **翻译的单位**：

        * ``"sentence"``（默认）—— 后端自己按标点断句、逐句送去翻译。
          音频文件用这个（没有字幕行，译文只出现在「译文面板」里）。
        * ``"line"`` —— **不做**句子级翻译；译文由**前端**逐行来要
          （见 ``api.py::post_translate_line``）。

          ⚠️ 为什么视频必须是这个：字幕的**显示单位是「行」**，译文必须
          **逐行**跟着（YouTube 的 cue 对 cue）。句子级做不到 —— 一句跨
          3 行时译文只挂得上最后那行，中间两行光秃秃，而且译文永远慢
          半拍（实测字幕行 ~1.5 s 一行、译文 3~9 s 一句 ⇒ 看着像「不是
          实时翻译」）。
        """
        with self._lock:
            if self._state == self.STATE_RUNNING:
                raise ValueError("上一条识别还在进行中")
            self._id_seq += 1
            rid = self._id_seq
            self._current_request_id = rid
            self._requested_model_id = (model_id or "").strip()
            self._last_started = time.time()
            if not append:
                self._rounds = []
                self._rounds_source = dict(source_info or {})
            elif source_info and not self._rounds_source:
                # append 但还没有归属（例如服务重启后第一次就是拖动重开）
                self._rounds_source = dict(source_info)
            if not append:
                # ⚠️ **append（拖动后重开识别）不重置语种** —— 那是**同一段
                # 媒体** ⇒ 语种不变 ⇒ 后面那些轮次才能拿它当「这段媒体是
                # 中文」的凭据，去判「模型在自说自话」（见 ``_latin_cut``）。
                #
                # ⇒ 拖动重开后的那一段，模型若突然改说英文（实测《圆桌派》
                #    拖到 41 s 后连着 10 轮吐英文且**卡住不动**），我们
                #    仍然知道「这段媒体是中文」⇒ 那 10 轮会被剪掉 ✓。
                self._language = ""
                # ⚠️ **弱信号也一起清** —— 换素材了 ⇒ 最近一次自报也不能留。
                self._last_reported_language = ""
            self._last_result = None
            # ⚠️ **回滚窗口用 SDK 默认的「4 轮 / 5 token」**（本卡不覆盖）——
            # 新会话的头 4 秒一个字都不提交（那 4 秒是模型的纯猜测）⇒
            # 这是**全仓统一的口径**（切会话策略 / 停滞检测 / 前端回看都按
            # 它标定）⇒ 文件源也**不私自收窄**（收窄会让卡片与 C++ demo /
            # 板载 agent 的转写结果不一致）—— 详见本模块顶部那段说明。
            # 调用方**显式传了**仍然优先。
            self._options = dict(options or {})
            # ⚠️⚠️ **新的请求 ⇒ 新的取消令牌**（2026-12-02 修）——
            #
            # 原来这里是 ``self._cancel = False``（**全局**布尔量）⇒
            # 「拖动进度条 → 停掉旧的那轮 → 立刻开新的一轮」时，**旧的
            # 那一轮被复活**：它的 worker 线程正好不在 RPC 里（在大文件
            # 解码 ⇒ 窗口很宽）⇒ 读到 ``_cancel == False`` ⇒ **它不退出**
            # ⇒ 它继续占着 :data:`_ASR_RPC_LOCK` ⇒ **新的一轮堵在锁上**、
            # 一条轮次都产不出来 ⇒ 状态永远「识别中」、没有字幕、没有译文。
            #
            # ⇒ 现在**每个请求一份令牌** ⇒ 新请求发新令牌 ⇒ 旧请求的令牌
            # 仍然是「已取消」⇒ 旧线程一定会退出。
            #
            # ⚠️ 同理 ``_stop_reason`` 也不能是全局的（新的请求会清空它
            # ⇒ 旧线程收尾时回给前端的 ``reason`` 变成 ``"user"`` ⇒
            # 前端把画面也冻住）⇒ 改由**令牌**带着（见 :class:`_CancelToken`）。
            self._cancel_token = _CancelToken()
            self._stop_reason = ""
            self._drop_frames = False  # 新的一批 → 轮次帧照收
            self._audio_origin_sec = 0.0
            # 本次识别最前面那段**纯上下文**有多长（秒）—— 拖动后重开
            # 识别时，调用方多解了前面一段给它当上下文（见
            # :data:`_LOOKBACK_SEC`）。
            self._first_lookback_sec = float(lookback_sec or 0.0)
            # 新的一次识别 ⇒ 本 epoch 的**公开文本**归零（还没识别出东西）。
            self._epoch_text = ""
            self._epoch_raw = ""
            self._degenerate = False
            self._set_state(self.STATE_RUNNING)
            # ---- 实时翻译（文件 / 视频路径）上下文 -------------------- #
            self._main_loop = loop
            # 新的一次识别 ⇒ 切句器归零（句序号从头数）。
            #
            # ⚠️ 句序号**只在请求内**从头数，但**请求号**每次 +1 ⇒ 译文的
            # 序号落在不同区间（见 :data:`_TR_FILE_INDEX_BASE`）⇒ 不会和
            # 上一次识别的译文撞车（前端是**按序号覆盖**同一条译文的）。
            self._splitter.reset_request()
            self._interp_splitter.reset_request()
            with self._lock:
                self._interp_stream_id = "file-{}#0".format(rid)
            # ⚠️ **新一轮识别 ⇒ 同传里上一轮的待播/在队译文作废**
            # （实测 2026-11-22：用户又点了一次「开始识别」⇒ 同一个文件
            # 再转写一遍 ⇒ **同一批句子再进一次队列** ⇒ 实测一轮 4 句的
            # 文件按 3~4 次「开始识别」⇒ 同传收到 14 句（10 句重复）⇒
            # TTS 队列堆了 3.5 倍音频 ⇒ 面板显示「滞后 13.9 秒」）。
            try:
                from wdnapps_audio_chat.cards.qwen3_asr.interp import (
                    get_interp_engine,
                )
                _eng = get_interp_engine()
                if _eng.running:
                    _eng.on_new_stream(self._interp_stream_id)
            except Exception as exc:  # noqa: BLE001 — best-effort
                _LOG.debug("同传: 新一轮识别复位失败（best-effort）: %s", exc)
            # 新的一次识别 ⇒ 上一轮的句子作废（前端会拿到新一轮的句子）。
            with self._lock:
                self._sent_pending = []
                self._sent_log = []
            # ⚠️ ``tr_mode == "line"`` ⇒ **不建**句子级翻译上下文 ⇒ 后端
            # 不会自己断句、不会送翻译（译文由前端逐行来要）。否则两句
            # 译文会**同时**挂在同一行上（句子级 + 行级各一份）。
            self._tr_ctx = None
            if tr_mode != "line":
                self._tr_ctx = {
                    "rid": rid,
                    "stream_id": "file-{}".format(rid),
                    "base": rid * _TR_FILE_INDEX_BASE,
                    "loop": loop,
                    # ⚠️ **这一批要翻成的语言**（配音导出显式指定）
                    "target_lang": str(target_lang or ""),
                    # ⚠️⚠️ **「后端切句」模式**（2026-11-30）——
                    # 配音导出要烧的字幕**就是行** ⇒ 但**翻译 / 配音的单位
                    # 必须是句**（完整的话 ⇒ 模型不猜、TTS 不念断头句）。
                    #
                    # ⇒ ``"backend_sentence"`` ⇒ **后端自己**在段尾按句末
                    # 标点切句、自己逐句送翻译（不走前端的 ``/translate/line``）。
                    # ⇒ 画面上的**行**仍然由前端自己折（句内折行）⇒ 两边
                    # 的行一致、句也一致。
                    "backend_sentences": tr_mode == "backend_sentence",
                    # ⚠️⚠️ **超长句的补切参数**（2026-12-01）——
                    #
                    # 配音导出实测：一句里全是逗号的长句会**整句**送进翻译 /
                    # TTS（最长的 120 字 / 325 英文词）⇒ 翻译易复读、TTS 没换气。
                    # ⇒ ``sentence_max_chars`` > 0 ⇒ 后端在**句末标点**之外，
                    # 再按**子句标点**把超长的句切一刀（每段 ≥ 12 字）。
                    #
                    # ⚠️ ``pause_spans`` 是**音轨相对时间**的停顿表 ⇒ 切点
                    # 优先落在「说话人真的停顿过」的位置（实测只有 30% 的
                    # 标点落在真实停顿上 ⇒ 这一条能把切点换得更自然）。
                    "sentence_max_chars": int(sentence_max_chars or 0),
                    # ⚠️⚠️ **合并小句**（2026-12-01，O3）——
                    #
                    # 真机实测：47 句 ⇒ **每句固定开销 0.44~0.50 s**（墙钟 −
                    # 音频时长）⇒ **20~24 s 是「句数税」**。
                    # ⇒ ``merge_short_chars`` > 0 ⇒ 把**短于这个字数**的
                    # 句子并进**下一句**（一次只吃两句 ⇒ 不链式）。
                    #
                    # ⚠️ **合并在「切句这一层」做** ⇒ 合并后的句子**同时**
                    # 是翻译单元 / TTS 单元 / 字幕 cue ⇒ 三边一致 ⇒
                    # 字幕与声音不会对不上。
                    #
                    # ⚠️ **默认 0 = 不合并** ⇒ 实时 / 同传 / 页面那条路
                    # 的切句**一个字都没变**。
                    "merge_short_chars": int(merge_short_chars or 0),
                    "pause_spans": list(pause_spans) if pause_spans else None,
                }
            # 新的一段 ⇒ 时间表归零（段内坐标）
            self._tr_time_reset()
            # 新的一次识别 ⇒ 句序号归零（同一批里唯一 ⇒ 跨段递增）
            with self._lock:
                self._tr_sent_seq = 0
            # ⚠️ **令牌在锁内取** —— 它就是「这一次识别」的那一份 ⇒
            #    线程必须拿到**自己**那一份（见 :class:`_CancelToken`）。
            token = self._cancel_token

        self._broadcast({"type": "state", "state": self.snapshot()})
        # ⚠️ **令牌跟着线程走** —— 线程只认**自己**那一份 ⇒ 新的请求不会
        #    把旧的请求「复活」（见 :class:`_CancelToken`）。
        worker = threading.Thread(
            target=self._run_stream,
            args=(rid, chunk_factory, start_sec, token),
            name="qwen3-asr-stream",
            daemon=True,
        )
        with self._lock:
            self._worker_thread = worker
        worker.start()
        return rid

    def _run_stream(self, rid: int, chunk_factory,
                    start_sec: float = 0.0,
                    token: Optional[_CancelToken] = None) -> None:
        """worker 线程：流式解码 → 增量会话 → 逐轮 delta → 收尾。

        收尾统一在 :meth:`_run_stream_inner` 的 ``finally`` 里做 ——
        这次识别结束 ⇒ **翻译上下文作废**（迟到的 delta 不该再被切句）。
        """
        try:
            self._run_stream_inner(rid, chunk_factory, start_sec, token)
        finally:
            with self._lock:
                if self._tr_ctx and self._tr_ctx.get("rid") == rid:
                    self._tr_ctx = None
                # ⚠️ **这一轮结束了** ⇒ 别让后来的 ``stop()`` 去 join 一个
                #    已经退出的线程（也无害，但别留着旧引用）。
                if self._worker_thread is threading.current_thread():
                    self._worker_thread = None

    def _run_stream_inner(self, rid: int, chunk_factory,
                          start_sec: float = 0.0,
                          token: Optional[_CancelToken] = None) -> None:
        """真正跑一次流式识别（见 :meth:`_run_stream`）。"""
        # ⚠️ **令牌兜底** —— 没有传就用「当前」那一份（老调用方兼容）。
        if token is None:
            with self._lock:
                token = self._cancel_token
        # ⚠️ **停滞计数器必须在新请求开始时清零**。
        #
        # 它平时只在 :meth:`_stream_main` 的 ``_rotate_epoch()`` 里重置 ——
        # 如果上一条请求是**以 stall 收尾**的（那次轮换把计数清零了，
        # 但紧接着的最后一轮又把它加回去了），计数就会**跨请求泄漏**。
        # 于是新请求的**第一个块**就被判成「卡住」→ 立刻切会话 →
        # 第一段只有 1 秒 → 开头就是一句没头没尾的碎片。
        #
        # 实测（英文 CS229 讲座 132 s）：连着跑两条时，第二条的第一段
        # 只有 1 秒（``epoch rotated: reason=stall audio_sec=1.0``），
        # 它的文本 "The reason why we say." 后面接着另一段从
        # "Language models…" 开始 —— 同一句话被劈成两半。
        with self._lock:
            self._stall_rounds = 0
            self._last_committed_len = -1
            self._pause_rounds = 0
            self._last_unfixed = ""
            self._pause_hit = False
            # ⚠️ **回看状态也要归零** —— 上一条识别留下的「回看区间」会
            # 让这一条的头几轮被误判成「回看轮次」（按**时间**判定 ⇒
            # 上一条的区间恰好覆盖这一条的开头）。
            self._lookback_until_sec = -1.0
            # 回看期间已确认了多长 —— 用来把回看那部分从最终文本里砍掉
            # （上一条识别留下的长度会让这一条**开头**被砍掉一截 ✗）。
            self._lookback_committed_len = 0
            # 本 epoch 的**公开文本**也归零 —— 上一条识别留下的会让这一条
            # **开头**带上一批的尾巴 ✗。
            self._epoch_text = ""
            self._epoch_raw = ""
            self._degenerate = False
            # 本 epoch 的已确认文本（尾巴按它算）—— 新的一条 ⇒ 归零。
            self._sent_committed = ""
        try:
            model_id, session = self._select_session()
        except RuntimeError as e:
            self._fail(rid, str(e))
            return
        except Exception as e:  # noqa: BLE001
            self._fail(rid, "取 ASR session 失败: {}".format(e))
            return

        t0 = time.perf_counter()
        try:
            # 与实时路径共用同一个 RPC session → 必须串行（见
            # ``_ASR_RPC_LOCK`` 的说明）。
            with _ASR_RPC_LOCK:
                result = asyncio.run(
                    self._stream_main(rid, session, chunk_factory,
                                      start_sec, token))
        except Exception as e:  # noqa: BLE001
            if self._superseded(rid):
                # 已被「清空」作废 → 什么都不做（别把「清空」撤销）。
                return
            if token.cancelled:
                # 用户喊停 → 不是失败（取消会把在飞的 RPC 打断成
                # 「generation stopped」）。走 stopped 路径，保留已识别的。
                #
                # ⚠️ **reason 跟着令牌走** ⇒ 前端能分清「用户喊停」与
                #    「前端为了重开识别而停」（后者画面**不该**冻住）。
                self._stopped(rid, text=self._partial_text(),
                              model_id=model_id, reason=token.reason,
                              elapsed_sec=time.perf_counter() - t0)
                return
            self._fail(rid, "识别失败: {}".format(e))
            return
        elapsed = time.perf_counter() - t0

        if self._superseded(rid):
            # 已被「清空」作废 → 什么都不做。
            return

        if result.get("cancelled"):
            # 用户喊停 → **正常收尾**：状态 stopped，已识别的文本留下。
            self._stopped(
                rid,
                text=result.get("text") or self._partial_text(),
                language=result.get("language") or "",
                model_id=model_id,
                audio_sec=float(result.get("audio_sec") or 0.0),
                segments=int(result.get("segments") or 0),
                epochs=int(result.get("epochs") or 1),
                epoch_errors=int(result.get("epoch_errors") or 0),
                elapsed_sec=elapsed,
                reason=token.reason,
            )
            return

        # ⚠️ **语种要过滤**（「None」不是语种）——
        #
        # 模型在**纯静音 / 开头还没说话**上会吐 ``language = "None"`` ⇒
        # 不滤掉的话 ``self._language`` 就变成字符串 ``"None"`` ⇒ 前端把它
        # 原样发给翻译端点 ⇒ 翻译那边判「**认不出源语言: 'None'**」⇒
        # 那一句**翻不出来**（译文 = 原文）⇒ **字幕上只有中文、没有译文**
        # （用户报：「勾着实时翻译，字幕却只有中文」）。
        #
        # ⇒ 跟 round 帧那条路**同一个口径**（见 :func:`_valid_language`）。
        language = _valid_language(result.get("language") or "")
        body = result.get("text") or ""
        with self._lock:
            self._language = language or self._language
            self._last_result = {
                "request_id": rid,
                "model_id": model_id,
                "language": language or self._language,
                "text": body,
                "raw": body,
                "elapsed_sec": elapsed,
                "audio_sec": result.get("audio_sec", 0.0),
                "segments": result.get("segments", 1),
                "epochs": result.get("epochs", 1),
                "epoch_errors": result.get("epoch_errors", 0),
            }
            self._set_state(self.STATE_DONE)
        # ⚠️ **记住这次识别的句级结果**（配音导出**复用**，不重识别一遍）——
        # 只在「跑完了」的路径上记（拖过进度条的那一遍不记）。
        try:
            with self._lock:
                _src_path = str((self._rounds_source or {}).get("path") or "")
            self._remember_file_result(rid, _src_path, float(start_sec or 0.0))
        except Exception as exc:  # noqa: BLE001 — 缓存是 best-effort
            _LOG.debug("记住文件识别结果失败（best-effort）: %s", exc)
        # 收尾时切出来的**最后一句**（没有下一帧可以搭便车了）—— 跟着
        # ``done`` 帧发给前端，否则那句话永远不出现。
        #
        # ⚠️ **尾巴要一起发**（``sentence_tail``）—— 收尾把尾巴切成了句子
        # ⇒ 前端手里那份「尾巴」得**清掉**，否则那句话在屏幕上出现两遍
        # （一次是尾巴，一次是句子）。
        with self._lock:
            pending = self._sent_pending
            self._sent_pending = []
        done_frame = {
            "type": "done",
            "request_id": rid,
            "language": language or self._language,
            "text": body,
            "elapsed_sec": elapsed,
            "audio_sec": result.get("audio_sec", 0.0),
            "sentence_tail": self._sent_tail_text(),
        }
        if pending:
            done_frame["sentences"] = pending
        self._broadcast(done_frame)
        self._broadcast({"type": "state", "state": self.snapshot()})

    async def _stream_main(self, rid: int, session, chunk_factory,
                           start_sec: float = 0.0,
                           token: Optional[_CancelToken] = None) -> dict:
        """增量会话的主体（在一个事件循环里跑完整个文件）。

        ⚠️ ``token`` —— **这一次识别自己的取消令牌**（见
        :class:`_CancelToken`）。线程只认**自己**那一份 ⇒ 新的请求不会
        把旧的请求「复活」。

        ⚠️ **源格式透传，不在主进程侧重采样**
        ----------------------------------
        SDK 的增量会话**自己负责重采样与切块**（``asr.py`` 的
        ``_run_online_stream``，注释原文：「The incremental path owns the
        resampling」）：

        * 它的 ``_StreamResampler`` **按会话保持状态** → 跨块相位对齐；
        * 它在 **16 kHz 网格**上切块 → 与「整段一次性」的切块边界
          **完全一致**（这正是 SDK 承诺的「两条路径文本一致」的地基）；
        * 它在 ``asr_stream_final=True`` 时 flush 自己的重采样尾巴。

        所以主进程侧**只负责按帧对齐地切块 + 透传**。主进程再重采样
        一遍会带来两个真实问题：

        1. **24-bit WAV 直接崩** —— 主进程的 ``StreamResampler`` 只认
           s16le（``np.frombuffer(..., dtype="<i2")``），而 C demo 的
           ``asr_en.wav`` 是 **s24le**（PCM 长度 2167377 = 奇数）→
           ``ValueError: buffer size must be a multiple of element size``。
           SDK 侧 ``_pcm_to_mono_float32`` 本来就支持 2/3/4 字节。
        2. **多一次量化** —— 主进程把 float 夹回 s16 再交给 SDK，多一次
           ±1 LSB 的误差机会。

        分块喂与整段喂的**逐字节等价性**靠两条不变式保证：

        * 块边界按**帧**对齐（``PcmFeedBuffer`` 的 ``frame_bytes``）→
          SDK 的逐采样转换（s24le / s16le → f32）分块做与整段做结果相同；
        * ``PcmFeedBuffer`` **留住最后 1 个采样** → 收尾那次调用一定带
          得下音频 → SDK 能把末块标成 ``is_last``（末块不回滚，
          与 C demo 一致）。
        """
        from wdnai import AudioAttachment

        segments: List[str] = []
        languages: List[str] = []
        audio_sec = 0.0
        epoch = 0
        stream_id = "file-{}#0".format(rid)
        epoch_sec = 0.0
        epoch_origin = 0.0
        #: 本次识别从**容器的第几秒**开始（拖动进度条 → 识别跟过去）。
        #: 0 = 从头开始。它只在**第一个块**到达时用来把时间轴的起点
        #: 对到绝对位置（见下面的 ``media_start_sec``）。
        container_start_sec = max(0.0, float(start_sec or 0.0))
        # 源格式（采样率 / 声道 / 位宽）—— 第一个块到达时确定；同一个
        # 文件里所有块的格式一致。
        src_rate = CAPTURE_SAMPLE_RATE
        src_channels = CAPTURE_N_CHANNELS
        src_width = CAPTURE_SAMPLE_WIDTH
        feed: Optional[PcmFeedBuffer] = None
        # **回看缓冲**（源格式 PCM）—— 切会话时把最近 ``_LOOKBACK_SEC``
        # 秒**再喂一遍**给新会话（见 :data:`_LOOKBACK_SEC`）。
        #
        # 只存**源格式**（不解码、不重采样）⇒ 切会话时零成本地取出来
        # 重新切块即可。⚠️ 源格式在**第一个块**到达后才是确定的 ⇒ 那之前
        # 缓冲是空的（``lb_bps`` 也还是 0）。
        lb_buf = bytearray()
        lb_bps = 0
        # 自适应停顿检测 —— 用来把切会话的切口对齐到**说话停顿**。
        #
        # ⚠️ 这个检测器看的是**音频信号**（不是 SDK 会话）→ 电平参照要
        # **跨会话连续**，所以换会话时**不** reset（与 EndpointDetector 相反）。
        detector = AdaptivePauseDetector(
            drop_db=_PAUSE_DROP_DB,
            window_sec=_PAUSE_LEVEL_WINDOW,
            min_history_sec=_PAUSE_MIN_HISTORY_SEC,
        )

        # ⚠️ **令牌兜底**（老调用方没传）—— 用「当前」那一份。
        if token is None:
            with self._lock:
                token = self._cancel_token

        def _on_delta_for_this_request(raw: str) -> None:
            """**这一次识别**的 delta 回调。

            ⚠️⚠️ **为什么不能直接用 ``self._on_delta``**（2026-12-02 修）：

            ``_on_delta`` 是**管理器上的共享方法** ⇒ 它不知道「这条轮次是
            哪一次识别产的」⇒ **被顶替的那一次的轮次会混进新的一轮的
            时间轴**（拖动后重开识别时，页面上的字幕会出现**旧位置**的
            文字 + **旧时间戳** ⇒ 字幕跟播放头对不上）。

            ⇒ 这里**按请求**过滤：令牌已取消（这次被停了）或已经被新一轮
            顶替（``_current_request_id`` 变了）⇒ 它的轮次**一律丢掉**。
            """
            if token.cancelled:
                return
            with self._lock:
                if self._current_request_id != rid:
                    return
            self._on_delta(raw)

        async def _submit(pcm: bytes, *, final: bool) -> str:
            """把一块**源格式** PCM 喂进增量会话。"""
            attachment = AudioAttachment(pcm, mime_type="audio/pcm")
            options = dict(self._options)
            options["asr_stream_id"] = stream_id
            options["asr_stream_final"] = bool(final)
            options["asr_stream_origin_sec"] = epoch_origin
            return await session.respond(
                attachment=[attachment],
                sample_rate=src_rate,
                n_channels=src_channels,
                sample_width=src_width,
                on_delta=_on_delta_for_this_request,
                **options,
            )

        def _absorb(raw: str) -> None:
            """把一次 final 调用的返回文本并进结果。"""
            lang, body = _split_language(raw if isinstance(raw, str)
                                         else str(raw))
            lang = _valid_language(lang)
            # ⚠️ **用「公开文本」，不用 SDK 的原文** ——
            #
            # SDK 的原文 = 模型的原始输出，它**包含**两样我们**不要**的东西：
            #   ① **回看重放**的那一段（旧内容 —— 上一段已经显示过）；
            #   ② 模型**重复自己**的那一截（模型退化）。
            #
            # ⇒ 公开文本（``_epoch_text``）已经把这两样剔掉了 ⇒ 最终文本
            # 与字幕、结果框**是同一份**。
            #
            # ⚠️ 时机：``_submit(...)`` 返回时这一轮的 delta **已经投递完**
            # （SDK 保证）⇒ 公开文本已经含收尾那块确认下来的字 ✓。
            with self._lock:
                body = self._epoch_text or ""
            body = (body or "").strip()
            if body:
                segments.append(body)
            if lang:
                languages.append(lang)

        def _new_feed() -> PcmFeedBuffer:
            return PcmFeedBuffer(
                sample_rate=src_rate,
                n_channels=src_channels,
                sample_width=src_width,
                block_seconds=1.0,
            )

        # ---- 段的收尾容错 ---------------------------------------------- #
        # 一段（epoch）收尾时的那次 ``asr_stream_final=True`` 调用**可能**
        # 失败（worker 抛异常 / RPC 断了）。对 97 分钟的识别来说，一段收尾
        # 失败就整场报废，代价太大（17 分钟算力 + 前面所有文本一起丢）。
        #
        # 所以：**单段收尾失败 → 记日志 + 丢掉这一段的尾巴（≤ 1 s）+ 继续
        # 下一段**。但下面两种情况仍然直接报错：
        #
        # * **连续 2 段都收不动** → worker 本身坏了（模型没起来 / RPC 断
        #   了 / NPU 掉了）→ 继续跑只是白烧算力；
        # * **整场一段文本都没产出** → 交一份空结果比报错更没用。
        epoch_count = 0
        epoch_errors = 0
        consecutive_errors = 0
        last_error: Optional[BaseException] = None
        #: 用户喊停了没。取消会让在飞的那次 RPC 抛 ``generation stopped``
        #: —— 那是**预期内**的收尾，不是「识别失败」（见 ``_stopped``）。
        cancelled = False

        async def _close_epoch(reason: str) -> bool:
            """收掉当前会话（带尾块）。返回 False = 收尾失败（已记日志）。

            失败时**不抛**（除非判定 worker 整体坏了）—— 调用方继续下一段。
            """
            nonlocal epoch_count, epoch_errors, consecutive_errors, last_error
            if token.cancelled:
                # 用户喊停 → 不再向**已停的**会话提交收尾调用（那必然抛
                # 「generation stopped」）。不计入 epoch_errors：这不是
                # worker 的错。
                return False
            epoch_count += 1
            tail = feed.flush()
            try:
                _absorb(await _submit(tail, final=True))
            except Exception as e:  # noqa: BLE001 — 单段失败不毁全场
                if token.cancelled:
                    # 收尾正好撞上用户喊停 → 同上，不算 epoch 错误。
                    return False
                epoch_errors += 1
                consecutive_errors += 1
                last_error = e
                _LOG.warning(
                    "asr stream epoch %s 收尾失败（%s）：本段尾部丢弃，"
                    "继续下一段: %s", epoch, reason, e)
                if consecutive_errors >= 2:
                    raise
                return False
            consecutive_errors = 0
            return True

        async def _rotate_epoch(reason: str) -> None:
            """收掉当前会话，开一个新的。

            **段边界不丢内容**：收尾那次调用带 ``asr_stream_final=True``，
            SDK 把末块标成 ``is_last``（不砍尾）→ 这一段的最后一个
            token 也会被确认 —— 对齐 C demo 的 ``is_last`` 语义。

            调用点有两种：

            * ``length`` —— 段太长（> :data:`_FILE_SESSION_MAX_SEC`）。
              worker 侧的流式状态（``audio_embed_history`` /
              ``committed_token_ids``）随音频**单调增长**，不切就会吃满
              内存，而且每轮都要重新 prefill 整段历史（RTF 随长度劣化）。
            * ``stall`` —— **模型输出卡住**（已确认文本连续
              :data:`_STALL_ROUNDS_LIMIT` 轮没有增长）。这是必须兜底
              的：SDK 的回退策略（``stable_count = len - rollback_tokens``）
              在「这一秒没有新内容」时会让 ``stable_count == 0`` →
              committed 不前进 → 模型输入不变 → 输出不变 → **永久
              自锁**。切一个新会话（音频历史清零）能立刻解开。
            * ``silence`` —— 说话停顿（切口对齐到停顿处）。
            * ``repeat`` —— **模型在重复自己**（模型退化，见
              :data:`_REPEAT_MIN_CHARS` 与 :meth:`_AsrManager._repeat_cut`）。
              退化中的模型会**一直**重复下去 ⇒ 换一个新会话最有效。

            **新会话带上下文（回看）**
            --------------------------
            新会话的音频历史是**空的** ⇒ 模型「零上下文」⇒ 它会**重新判
            语种**（中文音频被判成 English ⇒ 整段英文输出），文本也和音频
            脱节（同一句英文重复二十多次）。

            ⇒ 切会话时把最近 :data:`_LOOKBACK_SEC` 秒的音频**再喂一遍**
            给新会话 ⇒ 新会话有上下文了。
            """
            nonlocal stream_id, epoch, epoch_sec, epoch_origin, feed
            # ⚠️ **先**把回看状态清零 —— 收尾那次 final 调用会投递**上一段**
            # 的最后几轮（它们不是回看轮次）。
            with self._lock:
                self._lookback_until_sec = -1.0
            await _close_epoch(reason)
            # ⚠️ **这一段到此为止** ⇒ 把剩下的尾巴切出来送去翻译。
            #
            # 为什么必须在这里显式提交：``committed`` 是**段内累计**的，
            # 换段后 decoder 重置、文本从头开始 ⇒ 上一段末尾那半句（通常
            # 没有标点）**再也不会出现在任何一轮里** ⇒ 不切出来就永远不成句。
            #
            # 放在 ``_close_epoch`` **之后** —— 那次 final 调用会投递最后
            # 一轮的 delta（``respond()`` 返回前保证投递完），先把新确认的
            # 文本切完，再把尾巴兜底提交。
            self._sent_flush()
            # 换段 ⇒ 切句器的**文本记账**归零（句子序号继续，见
            # ``_SentenceSplitter.reset_epoch``）。
            self._splitter.reset_epoch()
            # 换段 ⇒ 本 epoch 的已确认文本也归零（``committed`` 是**段内**
            # 累积的 ⇒ 新段从头数，尾巴按新段算）。
            with self._lock:
                self._sent_committed = ""
                # 换段 ⇒ 本 epoch 的**公开文本**归零（新的会话从头开始说）。
                self._epoch_text = ""
                self._epoch_raw = ""
                # 换段 ⇒ 「模型退化」的标记也归零（新会话是干净的）。
                self._degenerate = False
            # 换段 ⇒ 时间表也归零（段内坐标，不能跨段用）
            self._tr_time_reset()
            # ⚠️ 回看的文本长度归零（**在收尾之后** —— 收尾那次 final
            # 调用还要用它把回看那部分从最终文本里砍掉）。
            with self._lock:
                self._lookback_committed_len = 0
            epoch += 1
            stream_id = "file-{}#{}".format(rid, epoch)
            # 同传引擎按流 id 对播放头 ⇒ 换段要跟着换。
            with self._lock:
                self._interp_stream_id = stream_id
            # ⚠️ **回看**：新会话的音频历史是空的 ⇒ 零上下文 ⇒ 语种判错、
            # 文本脱节 ⇒ 把最近 ``_LOOKBACK_SEC`` 秒**再喂一遍**。
            #
            # 时间轴的补偿：新会话的起点要**往前挪**回看窗口那么长
            # （``epoch_origin = audio_sec - lb_dur``）⇒ 回看那几秒落在
            # **真实绝对时间**上 ⇒ 前端的时间轴 / 重叠守卫都还成立。
            lookback = bytes(lb_buf)
            lb_dur = (len(lookback) / float(lb_bps)) if lb_bps > 0 else 0.0
            epoch_origin = audio_sec - lb_dur
            # 会话长度**含**回看（回看也是喂给模型的音频 ⇒ 同样占历史）。
            epoch_sec = lb_dur
            feed = _new_feed()
            with self._lock:
                self._stall_rounds = 0
                self._last_committed_len = -1
                # 换会话 → decoder 重置 → 假设文本从头开始 → 停顿计数归零
                self._pause_rounds = 0
                self._last_unfixed = ""
                self._pause_hit = False
            if lookback and lb_dur > 0.0:
                # ⚠️ **回看的轮次不参与停滞 / 停顿检测** —— 那是在重放旧
                # 音频，``committed`` 的增长不代表「当前有新内容」。
                #
                # 判定用**绝对时间**（``chunk_start_sec < 回看区间终点``，
                # 见 ``_on_delta``）—— 用轮次编号分不开「请求起点的回看」
                # 和「轮换时的回看」（两者的轮次编号都从 1 开始）。
                blocks = list(feed.push(lookback))
                with self._lock:
                    self._lookback_until_sec = audio_sec
                for blk in blocks:
                    await _submit(blk, final=False)
            _LOG.info(
                "asr stream epoch rotated: rid=%s epoch=%s reason=%s "
                "audio_sec=%.1f lookback=%.1fs", rid, epoch, reason, audio_sec,
                lb_dur)

        for chunk in chunk_factory():
            # ⚠️⚠️ **这一行是整个卡死的根**（2026-12-02 修）——
            #
            # 原来读的是**全局**的 ``self._cancel`` ⇒ 「停掉旧的那轮 →
            # 立刻开新的一轮」时，新的请求把它**重置成 False** ⇒ 这里读到
            # False ⇒ **旧线程不退出** ⇒ 它继续占着 :data:`_ASR_RPC_LOCK`
            # ⇒ **新的一轮堵在锁上、一条轮次都产不出来** ⇒ 状态永远
            # 「识别中」、没有字幕、没有译文。
            #
            # ⇒ 现在读**自己那一份令牌** ⇒ 旧线程一定会在下一块退出。
            if token.cancelled:
                cancelled = True
                break
            if feed is None:
                src_rate = int(chunk.sample_rate or CAPTURE_SAMPLE_RATE)
                src_channels = int(chunk.n_channels or CAPTURE_N_CHANNELS)
                src_width = int(chunk.sample_width or CAPTURE_SAMPLE_WIDTH)
                feed = _new_feed()
                # 音轨起点（容器里音轨可能晚于画面起点）→ 告诉前端，
                # 它要靠这个把「播放头时间」换算成「音频时间」才能对齐字幕。
                with self._lock:
                    self._audio_origin_sec = float(
                        getattr(chunk, "origin_sec", 0.0) or 0.0)
                # ⚠️ **从中间位置开始识别**（拖动进度条 → 识别跟过去）时，
                # 时间轴的起点不是 0：``audio_sec`` / ``epoch_origin`` 要
                # 对到**绝对音频时间**（音轨相对起点），否则字幕会整体错位。
                #
                # ``media_start_sec`` = 解码出来的**第一块**在容器时间轴上
                # 的位置（seek 只能落到最近的包边界 → 不一定正好等于
                # 请求的 ``start_sec``，实测偏差 ±20 ms）。
                media_start = float(
                    getattr(chunk, "media_start_sec", 0.0) or 0.0)
                audio_sec = media_start - self._audio_origin_sec
                epoch_origin = audio_sec
                if container_start_sec > 0:
                    _LOG.info(
                        "asr stream start offset: rid=%s container=%.1fs "
                        "audio=%.1fs", rid, container_start_sec, audio_sec)
                # ⚠️ **请求起点的回看**（拖动后重开识别）：调用方多解了
                # 前面 ``_first_lookback_sec`` 秒 ⇒ 这一段是**纯上下文**
                # （不算识别起点，也不参与停滞 / 停顿检测）。
                #
                # ⇒ 回看区间的**结束时刻** = 第一个块的音频时刻 + 回看长度
                # （= 真正开始识别的那一点）。
                first_lb = float(self._first_lookback_sec or 0.0)
                if first_lb > 0.0:
                    with self._lock:
                        self._lookback_until_sec = audio_sec + first_lb
                    _LOG.info(
                        "asr stream lookback: rid=%s from=%.1fs until=%.1fs",
                        rid, audio_sec, audio_sec + first_lb)
            frame_bytes = max(1, src_channels * src_width)
            dur = len(chunk.pcm) / float((src_rate or 1) * frame_bytes or 1)
            audio_sec += dur
            # ⚠️ **回看缓冲**：留住最近 ``_LOOKBACK_SEC`` 秒的**源格式** PCM
            # —— 切会话时再喂一遍给新会话（见 :data:`_LOOKBACK_SEC`）。
            #
            # 只存源格式（不解码、不重采样）⇒ 切会话时直接重新切块即可。
            lb_bps = int(src_rate or 0) * frame_bytes
            if lb_bps > 0 and chunk.pcm:
                lb_buf.extend(chunk.pcm)
                keep = int(_LOOKBACK_SEC * lb_bps)
                if len(lb_buf) > keep:
                    del lb_buf[:len(lb_buf) - keep]
            # 这一块里有没有「说话停顿」—— 只在**这一块**成立时才算数
            # （否则标记会一直挂着，等到后面某个跟停顿无关的位置才切）。
            chunk_paused = False
            for blk in feed.push(chunk.pcm):
                try:
                    await _submit(blk, final=False)
                except Exception:
                    # ⚠️ 用户喊停 → 在飞的那次 RPC 被 session.stop() 打断
                    # （「generation stopped」）。这是**预期内**的收尾，
                    # 不是识别失败 → 跳出循环，把已识别的部分交回去。
                    #
                    # ⚠️ **读自己那一份令牌**（不是全局布尔量）—— 否则
                    #    「停 → 立刻重开」会把这次取消**抹掉** ⇒ 这里抛出去
                    #    ⇒ 这一轮被当成「识别失败」（徽标变「出错」）。
                    if not token.cancelled:
                        raise
                    cancelled = True
                    break
                if cancelled:
                    break
                # **自适应停顿检测**（**只观察**）：这一块是不是「说话停顿」。
                #
                # 为什么要它：切会话的切口如果落在句子中间，新会话就是
                # **零上下文 + 半个句子** → 模型只能转写出语法不通的碎片
                # （实测英文 "In the past, so of the context."、中文
                # "甚至可以剪接，把我五分钟、…"），而且碎片会被确认下来
                # 进入最终文本。切在**停顿**处就没有这个问题。
                #
                # 判据是**相对**的：这一块的电平低于「最近 30 秒电平的中位数
                # - 12 dB」→ 算停顿。绝对门限（-40 dBFS）在有背景音乐的
                # 访谈里完全失效（实测《圆桌派》150 秒里只有 2 秒低于它）。
                #
                # ⚠️ 检测器假定输入是 s16le，而文件来源的位深不固定
                # （媒体 → s16le；wav 可能是 s24le）→ 先归一化。
                blk_dur = len(blk) / float((src_rate or 1) * frame_bytes or 1)
                if blk_dur <= 0.0:
                    continue
                mono = to_mono_s16(blk, sample_width=src_width,
                                   n_channels=src_channels)
                if detector.feed(rms_dbfs(mono), blk_dur):
                    chunk_paused = True
            # **模型侧停顿**（零延迟）：这一轮模型的假设文本**内容完全没变**
            # → 模型没产出新内容 → 说话停了。
            #
            # 声学检测在「背景音乐 / 底噪很高」的内容上会失效（实测
            # 《圆桌派》150 秒里只有 1 处真静音），模型侧则不受底噪影响 ——
            # 见 _PAUSE_ROUNDS_LIMIT。
            with self._lock:
                if self._pause_hit:
                    chunk_paused = True
            if cancelled:
                # 用户喊停 → 这一块剩下的活（停顿检测 / 切会话）都不做了。
                break
            epoch_sec += dur
            # 切会话的理由（按优先级）：
            #   repeat  —— **模型在重复自己**（模型退化，见 _REPEAT_MIN_CHARS）
            #   silence —— 说话停顿（切在停顿处 → 新会话从句子开头开始）
            #   length  —— 段太长（C++ demo 的 60 s 硬上限，兜底）
            #   stall   —— 模型输出卡住（自锁兜底，见 _STALL_ROUNDS_LIMIT）
            #
            # ⚠️ **repeat 排第一** —— 退化中的模型会**一直**重复下去（实测
            # 《圆桌派》有一段连续 25 轮都在复述同一句）⇒ 越早换会话越好。
            reason = None
            with self._lock:
                degenerate = self._degenerate
            if degenerate:
                reason = "repeat"
            elif chunk_paused and epoch_sec >= _FILE_SESSION_MIN_SEC:
                reason = "silence"
            elif epoch_sec >= _FILE_SESSION_MAX_SEC:
                reason = "length"
            else:
                with self._lock:
                    stalled = self._stall_rounds
                if stalled >= _STALL_ROUNDS_LIMIT:
                    reason = "stall"
            if reason:
                await _rotate_epoch(reason)
                # ⚠️ **不** reset 电平检测器：它看的是音频信号，电平参照要
                # 跨会话连续（否则每个新会话的头几秒没有参照 → 中位数乱跳）。

        if feed is None:
            # 一个块都没解出来（空文件 / 解码失败）→ 仍然收一次尾，
            # 让 SDK 把会话正常关掉。
            feed = _new_feed()
        # 收尾：末块（``PcmFeedBuffer`` 留住了最后 1 个采样）必须带上 ——
        # 否则最后几个 token 不会被确认（末块要标 is_last）。
        await _close_epoch("final")
        # ⚠️ **收尾也要切一刀** —— 最后一句通常没有句末标点（说话说到
        # 一半就停了）⇒ 不主动切出来，它就永远不成句（也就永远没有译文）。
        self._sent_flush()
        if epoch_errors and not segments:
            # 一段文本都没产出 → 报错比交一份空结果有用（见 ``_close_epoch``）。
            if last_error is not None:
                raise last_error
            raise RuntimeError("识别失败: 没有任何一段成功")
        return {
            "text": " ".join(s for s in segments if s),
            "language": languages[-1] if languages else "",
            "audio_sec": audio_sec,
            "segments": len(segments),
            #: 用户喊停了没 —— 调用方据此决定是「完成」还是「已停止」。
            "cancelled": cancelled,
            # 真实分段数（含空段）。``segments`` 只数「有正文」的段，
            # 纯静音段的收尾文本是空的 → 会被漏掉；回归脚本要判断
            # 「长音频确实被拆成了多个会话」得看这个。
            "epochs": epoch_count,
            "epoch_errors": epoch_errors,
        }

    def _on_delta(self, raw: str) -> None:
        """worker 发来的一轮载荷 —— 解析后广播给浏览器。

        解析只发生在这里（主进程侧）；worker 端不认识这个 schema。
        """
        try:
            payload = json.loads(raw)
        except Exception:  # noqa: BLE001 — 非 JSON 的 delta 一律忽略
            _LOG.debug("ignoring non-JSON delta: %r", raw[:120])
            return
        if not isinstance(payload, dict):
            return
        kind = payload.get("type")
        if kind == "asr_final":
            # 收尾载荷：完整结果。
            #
            # ⚠️ **只填一次**（与 ``asr_round`` 同一口径，M36）——
            # 收尾的语种自报**也可能**是猜的 ⇒ 不能让它**覆盖**已经锁好的
            # 媒体语种（那会让整段素材的译文全部走错源语）。
            #
            # ⚠️ 没锁过才用收尾的报告 ⇒ 但仍要**核对**（正文全是拉丁字母却
            # 自报中文 ⇒ 自相矛盾 ⇒ 不锁）。
            lang = _valid_language(payload.get("language") or "")
            if lang:
                with self._lock:
                    self._last_reported_language = lang
                    if not self._language:
                        locked = _language_to_lock(lang, self._epoch_text)
                        if locked:
                            self._language = locked
            return
        if kind != "asr_round":
            return
        frame = {
            "round": int(payload.get("round") or 0),
            "committed": payload.get("committed") or "",
            "unfixed": payload.get("unfixed") or "",
            "language": payload.get("language") or "",
        }
        # 时间戳是**加法式**扩展 —— 老消费方忽略这两个键即可。
        start = payload.get("chunk_start_sec")
        if start is not None:
            try:
                frame["chunk_start_sec"] = float(start)
                frame["chunk_end_sec"] = (
                    float(start)
                    + float(payload.get("chunk_samples") or 0)
                    / float(CAPTURE_SAMPLE_RATE or 1))
            except (TypeError, ValueError):
                pass
        # ⚠️ **原始**已确认文本（**段内**累积）—— 切句 / 时间锚点 / 尾巴
        # 全部用它。公开给前端的那份是**剥掉回看前缀**的（见下面）。
        raw_committed = frame["committed"]
        with self._lock:
            if self._drop_frames:
                # 「清空」之后才到的迟到轮次 → 丢掉（否则清空不干净）。
                return
            origin = self._audio_origin_sec
            # ⚠️ **回看轮次** = 「重放旧音频」的那几轮（见
            # :data:`_LOOKBACK_SEC`）。判定用**时间**：回看区间的轮次
            # ``chunk_start_sec`` 落在回看窗口里。
            #
            # ⇒ 为什么不用轮次编号：请求起点那段回看（拖动后重开识别）
            # 的轮次编号也是从 1 开始，而**轮换**时的回看轮次编号同样
            # 从 1 开始（两者会互相串）⇒ 只有**绝对时间**能分开。
            #
            # 回看期间**不算**停滞 / 停顿 —— 那是在重放旧音频，
            # ``committed`` 的增长不代表「当前音频有新内容」。
            is_lookback = False
            lb_until = self._lookback_until_sec
            if lb_until >= 0.0:
                cstart = frame.get("chunk_start_sec")
                if cstart is not None and float(cstart) < lb_until - 1e-6:
                    is_lookback = True
            degenerate = self._degenerate
            if is_lookback:
                # ⚠️ **回看轮次不进公开输出** ——
                #
                # 回看 = 「把旧音频再喂一遍」⇒ 它的输出有两处污染：
                #
                # 1. **语种**：重放的头几轮只有 ~1 秒音频、**零上下文**
                #    ⇒ 模型会**重新判语种**，中文被判成 English，还会
                #    **臆造**出英文内容（实测《圆桌派》重放第 1 轮：
                #    ``lang=English u='You used to go old guys.'`` ⇒ 整段
                #    结果被标成英文）。
                #    ⇒ 回看轮次**不更新** ``_language``。
                # 2. **文本**：重放的那段内容**上一段已经显示过** ⇒ 它
                #    既不该进轮次列表，也不该留在字幕时间轴里（同一段
                #    音频出现两遍、措辞不同 ⇒ 看着像「重复 / 错乱」）。
                #
                # ⇒ 回看轮次只做一件事：把**原始文本**记进 ``_epoch_raw``
                #    ⇒ 下一轮算「新增」时从它算起 ⇒ **回看那一截自动
                #    不进公开文本**（不用另外算前缀长度）。
                self._epoch_raw = raw_committed
            else:
                # ⚠️ **公开文本**（``_epoch_text``）= 这一段真正要给用户看的
                #    内容 = 原始文本 **去掉**：
                #      ① 回看前缀（重放的旧内容 —— 上一段已经显示过）；
                #      ② 模型**重复自己**的那一截（模型退化）。
                #
                # ⇒ 用「**新增**」累加：新增 = 原始文本相对上一轮的增量
                #    ⇒ 回看那几轮不贡献 ⇒ 前缀自动被排除 ✓。
                if raw_committed.startswith(self._epoch_raw):
                    growth = raw_committed[len(self._epoch_raw):]
                else:
                    # 原始文本**变短**了（模型回滚 / 会话重置）⇒ 整段重来。
                    growth = raw_committed
                earlier = self._epoch_raw
                self._epoch_raw = raw_committed
                if degenerate:
                    # ⚠️ **已经在退化** ⇒ 这一轮模型说的**一个字都不进**
                    # 公开文本（它说的全是胡话 —— 实测退化期间还会漏出
                    # 一个孤零零的 "."）⇒ 等换会话后重新开始说。
                    growth = ""
                else:
                    # ⚠️ **四种「模型跑偏」都要剪掉**（取**最早**的切点）：
                    #   ① **重复自己**（复述更早的内容）；
                    #   ② **说英文**（自报中文却吐一整段英文 —— 它在「回答」）；
                    #   ③ **吐网页标记**（``<font size="10"> </ font></`` ——
                    #      实测 2026-11-23，用户报「翻译中途冒出这个」）；
                    #   ④ **同一段里复读**（把同一句说了两遍）。
                    cuts = []
                    c = self._repeat_cut(growth, earlier)
                    if c is not None:
                        cuts.append(c)
                    # ⚠️ **用「媒体语种」判**，不用这一轮自报的那个 ——
                    # 模型跑偏时**自报的语种也跟着跑偏**（实测拖动重开后
                    # 连着 10 轮自报 English，而这段媒体明明是中文）⇒
                    # 用自报语种判 = 永远判不出来。
                    # ⚠️ **兜底也要核对**（M36）—— 这一轮自报「中文」但正文是
                    # 拉丁字母（英文素材第 1 轮）⇒ 那是**猜**的 ⇒ 不能拿它
                    # 当「这段媒体是中文」的凭据 ⇒ 否则真英文会被当成
                    # 「模型臆造英文」剪掉（实测《圆桌派》的中文媒体靠这个
                    # 守卫才没被剪）。
                    media_lang = self._language or _language_to_lock(
                        frame["language"], growth)
                    c = self._latin_cut(growth, media_lang)
                    if c is not None:
                        cuts.append(c)
                    # ⚠️ **网页标记**（短标签也拦得住 —— ``_latin_cut`` 的
                    # 20 字阈值拦不住 ``<font size="10">`` 这种 16 字的）。
                    c = _markup_cut(growth)
                    if c is not None:
                        cuts.append(c)
                    c = self._self_repeat_cut(growth)
                    if c is not None:
                        cuts.append(c)
                    if cuts:
                        # 假的 ⇒ 剪掉，并换一段会话（见 :meth:`_repeat_cut`）。
                        degenerate = True
                        self._degenerate = True
                        growth = growth[:min(cuts)]
                self._epoch_text += growth
                frame["committed"] = self._epoch_text
                # ⚠️ **退化期间「假设」也是假的** ⇒ 一并丢掉 ——
                # 不丢的话「实时结果」那一行仍会显示模型的胡话（实测
                # 拖动重开后连着 10 轮吐英文且卡住不动）。
                if degenerate:
                    frame["unfixed"] = ""
                self._rounds.append(frame)
                lang = _valid_language(frame["language"])
                if lang and not degenerate:
                    # 最近一次**自报**（弱信号）—— 媒体语种还没锁上时
                    # （头几轮模型只是在猜）⇒ 送去翻译的源语用它兜底
                    # （见 :meth:`_media_language`）。
                    self._last_reported_language = lang
                # ⚠️ **退化那一轮不更新语种** —— 模型退化时常伴随「转成
                #    英文」（实测退化里出现 "human rights violations"）
                #    ⇒ 采信它会把**整段**结果标成英文。
                #
                # ⚠️⚠️ **语种突变也不更新**（实测 2026-11-23，用户报
                # 「ASR+翻译中途出现 ``<font size="10"> </ font></``、
                # 中英夹杂」）：
                # 模型跑偏时**自报的语种会跟着跑偏** —— 《圆桌派》中文视频
                # 里连着 10 轮自报 English（而这段媒体明明是中文）⇒ 一旦
                # 把 ``_language`` 改成 English ⇒ ``_latin_cut`` 的守卫
                # （「这段媒体是中文」）**永久失效** ⇒ 模型吐的英文垃圾 /
                # 网页标记（``<font size="10"> </ font></`` = **32 个连续
                # 非中文字符**，早够 ``_LATIN_RUN_MIN`` = 20 的阈值）**再也
                # 剪不掉** ⇒ 直接进公开文本 ⇒ 进字幕、进翻译、被 TTS 念
                # 出来（实测用户那轮 TTS 队列里就是这一段：
                # ``', approval by the boss. Now, Xu老师先说来开 徐老'``）。
                #
                # ⇒ ``_language`` 是「**这段媒体**的语种」⇒ **只填一次**，
                #    之后单轮自报**不改它**（真换了素材会在新请求里重置 ⇒
                #    见 :meth:`transcribe_stream` 的 ``not append`` 分支）。
                if lang and not degenerate and not self._language:
                    # ⚠️ **锁之前先核对**（M36）——
                    # 模型可能**一上来就在猜**（实测英文素材第 1 轮自报
                    # Chinese、``committed`` 还是空的）⇒ 采信它 ⇒ 这段媒体
                    # 被**永久**标成中文 ⇒ 前两句的翻译全被「源语与目标语
                    # 相同」跳过 ⇒ 面板上只剩原文（还显示两遍）。
                    #
                    # ⇒ 锁的条件：这一轮**自洽**（自报的语种与正文对得上）
                    #    且**有已确认的正文**（见 :func:`_language_to_lock`）。
                    #    不自洽就**等下一轮** ⇒ 下一轮自报 English ⇒ 锁上。
                    locked = _language_to_lock(lang, growth)
                    if locked:
                        self._language = locked
            # **停滞检测**：已确认文本（epoch 内累积）连续 N 轮长度不变
            # → 模型输出卡住了（SDK 侧等价于 ``stable_count == 0``）。
            # 见 :data:`_STALL_ROUNDS_LIMIT`。
            #
            # 注意 ``committed`` 是**当前会话内**的累积文本 —— 切 epoch
            # 后 decoder 重置，长度会变小 → 计数器自动归零。
            clen = len(raw_committed)
            if is_lookback:
                # 回看轮次：只更新基准，不计轮数。
                self._last_committed_len = clen
                # 回看期间**已确认**了多长 —— 用来把回看那部分从最终
                # 文本里砍掉（见 ``_absorb``）。
                if clen > self._lookback_committed_len:
                    self._lookback_committed_len = clen
            elif clen == 0:
                # ⚠️ **还没确认过任何东西** ⇒ 这是**热身期**，不是「卡住」。
                #
                # SDK 的回退策略在前 ``rollback_rounds``（4）轮里**不允许
                # 提交**（``asr.py:1067``）⇒ 新会话的头几轮 ``committed``
                # 恒为空。实测中文《圆桌派》**第 10 轮**才第一次提交 ⇒
                # 「连续 8 轮 committed 没增长」这条判据在**每段开头**都会
                # 命中 ⇒ 每段都被误切一刀，白白丢掉上下文（还要再热身一次）。
                #
                # ⇒ **committed 还是空的时候不计停滞轮数**（真正的自锁是
                # 「确认过东西之后**停止增长**」，见 :data:`_STALL_ROUNDS_LIMIT`）。
                self._stall_rounds = 0
                self._last_committed_len = clen
            elif clen == self._last_committed_len:
                self._stall_rounds += 1
            else:
                self._stall_rounds = 0
                self._last_committed_len = clen
            # **停顿检测**（模型侧，零延迟）：假设文本**内容**连续不变 →
            # 模型这一秒没产出新内容 → 说话停了。见 _PAUSE_ROUNDS_LIMIT。
            #
            # 用假设（unfixed）而不是已确认（committed）：后者滞后 4~5 轮，
            # 用它判停顿会把切口推到停顿之后好几秒 → 又切回句子中间了。
            #
            # ⚠️ **必须比「内容」，不能只比「长度」**：实测中文《圆桌派》
            # 150 秒里「等长」出现 21 次，但只有 1 次内容也相同（其余 20 次
            # 是模型在改写）→ 按长度判会在句子中间误切一刀，新会话开头
            # 就是残句。按内容判之后只剩真停顿。
            #
            #   ⚠️ 计的是「**内容连续相同的轮数**」（含第一轮），不是「不变
            #   的次数」—— 「连续 2 轮相同」只对应 **1 次**不变 ≈ 1 秒没说话。
            utxt = frame["unfixed"]
            if is_lookback:
                # 回看轮次：只更新基准，不计轮数。
                self._last_unfixed = utxt
                self._pause_rounds = 0
            elif not utxt:
                self._pause_rounds = 0
            elif utxt == self._last_unfixed:
                self._pause_rounds += 1
            else:
                self._pause_rounds = 1
            self._last_unfixed = utxt
            self._pause_hit = self._pause_rounds >= _PAUSE_ROUNDS_LIMIT
        # ---- 断句（**总是**做） ---------------------------------------- #
        #
        # 文件路径**没有** endpoint 帧（那是实时路径的端点检测）⇒ 只能拿
        # ``committed``（当前 epoch 内累积的已确认文本）自己切句。
        #
        # ⚠️ **切句不看翻译开关** —— 前端的结果框按「一句一句」排版
        # （原文 + 译文成对）⇒ 句子边界必须一直有；开关只管「送不送去
        # 翻译」（见 ``_sent_emit``）。
        #
        # ⚠️ 这一步在 **cshim 读线程**上（delta 是从 DDS 那边过来的），
        # 而 ``_rotate_epoch`` 的 flush 在**识别线程**上 —— 两者不会撞：
        # ``respond()`` 返回前保证这一轮的 delta **已经投递完**
        # （见 ``wdndds/ai_session.py`` 的 ``bridge.done.wait``）⇒
        # flush 一定发生在本轮 feed 之后。
        #
        # ⚠️ **必须在这一帧广播之前切完** —— 本轮新切出的句子要**跟着
        # 这一帧**发给前端（``sentences``），前端才知道「哪句到哪了」。
        # 时间锚点也是**先记再切** —— 这一轮的「已确认字数 → 结束时间」
        # 是下一句换算时间的依据。
        if is_lookback:
            # ⚠️ **回看轮次不记时间锚点、不切句** ——
            #
            # 公开文本里**没有**回看那一截（见上面）⇒ 公开文本的第 0 个字
            # 就在「回看之后」⇒ 时间锚点只能从回看**之后**那一轮开始记，
            # 否则「字 → 时间」会整体错 10 秒。
            #
            # ⇒ 直接返回：这一轮不进公开输出（不广播），也不进切句器。
            return
        # ⚠️ 切句 / 时间锚点 / 尾巴全都用**公开文本**（``_epoch_text``）——
        # 它是唯一事实来源 ⇒ 前端（按 ``committed`` 算时间）与后端
        # （按 ``_epoch_text`` 算时间）**逐帧一致**。
        pub_text = self._epoch_text
        self._tr_time_note(pub_text, frame.get("unfixed") or "",
                           frame.get("chunk_end_sec"))
        # ⚠️ **先记下本轮的已确认文本** —— 「尾巴」按它算（见
        # :meth:`_sent_tail_text`）。
        with self._lock:
            self._sent_committed = pub_text
        try:
            # ⚠️⚠️ **「后端切句」模式**（配音导出）⇒ **不**走流式切句 ——
            # 这一批的句在**段尾**统一切（见
            # :meth:`_AsrManager._emit_backend_sentences`）⇒ 翻译 / 配音的
            # 单位是**完整的句**。
            # ⇒ 走流式切句的话，句级译文会跟段尾的句级译文**同时**挂在同一
            #    批上（两套口径）。
            if not (self._tr_ctx or {}).get("backend_sentences"):
                self._splitter.feed(pub_text, self._sent_emit)
        except Exception as exc:  # noqa: BLE001 — 切句是 best-effort
            _LOG.debug("文件路径切句失败（best-effort）: %s", exc)
        try:
            # 同传**独立**的切句器（快档用更短的强制切句长度）。
            # ⚠️ 长度常量在**本模块**（``_FAST_MAX_CHARS``）—— 与实时流
            # 快档切句器（``_FastCommittedSegmenter``）**共用一份** ⇒ 口径
            # 不会漂移。
            from wdnapps_audio_chat.cards.qwen3_asr.interp import (
                get_interp_engine,
            )
            _eng = get_interp_engine()
            self._interp_splitter.set_max_chars(
                _FAST_MAX_CHARS if _eng.mode == "fast" else 0)
            self._interp_splitter.feed(pub_text, self._interp_emit)
        except Exception as exc:  # noqa: BLE001 — 同传是 best-effort
            # ⚠️ **记 WARNING 不记 DEBUG**（理由同 ``_interp_emit``）。
            _LOG.warning("同传切句失败（best-effort）: %s", exc)
        with self._lock:
            pending = self._sent_pending
            self._sent_pending = []
        if pending:
            frame["sentences"] = pending
        # 「**已确认但还没成句**」的尾巴 —— **服务端算好**再发。
        #
        # ⚠️ 不让前端自己切：``committed`` 是**段内**累积文本（换 epoch 就
        # 从头数）⇒ 前端切不对（理由见 :meth:`_sent_tail_text`）。
        frame["sentence_tail"] = self._sent_tail_text()
        # 音轨起点（容器里音轨可能晚于画面起点）——前端要靠它换算
        # 「播放头时间 → 音频时间」才能让字幕跟着画面走。
        # 常见情况是 0，就不带这个键（省一点带宽）。
        if abs(origin) > 1e-6:
            frame["audio_origin_sec"] = origin
        self._broadcast({"type": "round", **frame})

    def _run(
        self,
        rid: int,
        pcm: bytes,
        sample_rate: int,
        n_channels: int,
        sample_width: int,
        token: Optional[_CancelToken] = None,
    ) -> None:
        """worker 线程：拿 session → RPC → 收 delta → 收最终文本。"""
        if token is None:
            with self._lock:
                token = self._cancel_token
        try:
            model_id, session = self._select_session()
        except RuntimeError as e:
            self._fail(rid, str(e))
            return
        except Exception as e:  # noqa: BLE001
            self._fail(rid, "取 ASR session 失败: {}".format(e))
            return

        from wdnai import AudioAttachment
        attachment = AudioAttachment(pcm, mime_type="audio/pcm")

        def _on_delta_for_this_request(raw: str) -> None:
            """这一次的 delta 回调（被顶替 / 已取消 ⇒ 丢掉）。"""
            if token.cancelled:
                return
            with self._lock:
                if self._current_request_id != rid:
                    return
            self._on_delta(raw)

        async def _call():
            return await session.respond(
                attachment=[attachment],
                sample_rate=sample_rate,
                n_channels=n_channels,
                sample_width=sample_width,
                on_delta=_on_delta_for_this_request,
                **self._options,
            )

        t0 = time.perf_counter()
        try:
            # 与实时路径共用同一个 RPC session → 必须串行（见
            # ``_ASR_RPC_LOCK`` 的说明）。
            with _ASR_RPC_LOCK:
                result = asyncio.run(_call())
        except Exception as e:  # noqa: BLE001
            # ⚠️ **取消不是失败**（见 :meth:`stop` 的说明）—— 取消会让在飞
            #    的 RPC 抛「generation stopped」⇒ 走 stopped 路径（已识别的
            #    文本留下、徽标显示「已停止」），**不是**「出错」。
            if self._superseded(rid):
                return
            if token.cancelled:
                self._stopped(rid, text=self._partial_text(),
                              model_id=self._model_id, reason=token.reason,
                              elapsed_sec=time.perf_counter() - t0)
                return
            self._fail(rid, "识别失败: {}".format(e))
            return
        elapsed = time.perf_counter() - t0

        text = result if isinstance(result, str) else str(result)
        language = ""
        body = text
        if "\n" in text:
            head, body = text.split("\n", 1)
            if head.lower().startswith("language "):
                language = head[len("language "):].strip()
                body = body
        with self._lock:
            self._language = language or self._language
            self._last_result = {
                "request_id": rid,
                "model_id": model_id,
                "language": language or self._language,
                "text": body,
                "raw": text,
                "elapsed_sec": elapsed,
            }
            self._set_state(self.STATE_DONE)
        # 收尾时切出来的最后一句（没有下一帧可以搭便车了）—— 跟着
        # ``done`` 帧发给前端，否则那句话永远不出现。
        with self._lock:
            pending = self._sent_pending
            self._sent_pending = []
        done_frame = {
            "type": "done",
            "request_id": rid,
            "language": language or self._language,
            "text": body,
            "elapsed_sec": elapsed,
            "sentence_tail": self._sent_tail_text(),
        }
        if pending:
            done_frame["sentences"] = pending
        self._broadcast(done_frame)
        self._broadcast({"type": "state", "state": self.snapshot()})
        # ⚠️ **这一轮结束了** ⇒ 别让后来的 ``stop()`` 去 join 一个已经
        #    退出的线程（也无害，但别留着旧引用）。
        with self._lock:
            if self._worker_thread is threading.current_thread():
                self._worker_thread = None

    def _fail(self, rid: int, detail: str) -> None:
        _LOG.warning("asr request %s failed: %s", rid, detail)
        with self._lock:
            self._set_state(self.STATE_ERROR, error=detail)
        self._broadcast({"type": "error", "request_id": rid, "detail": detail})
        self._broadcast({"type": "state", "state": self.snapshot()})


# --------------------------------------------------------------------------- #
# 实时（麦克风）会话
# --------------------------------------------------------------------------- #

#: 服务端有界缓冲的块数上限（清单 §6 L3）。超过就丢**最旧**的块。
_LIVE_MAX_BUFFER_CHUNKS = 3

#: 连续丢块达到这个数就熔断 —— 会话状态已经不可信了。
_LIVE_MAX_CONSECUTIVE_DROPS = 5

#: 实时会话的时长上限（秒）。**不套用**文件路径的 60 s 截断 ——
#: 官方 Python 流式路径完全不做时长检查，1200 s 的上限只管离线路径。
_LIVE_MAX_SESSION_SEC = 300.0

#: 会话空闲回收（秒）—— 采集端崩了也不会永远占着 SDK 会话。
_LIVE_SESSION_TTL_SEC = 600.0

#: 端点检测参数（清单 §7.1）。
_LIVE_ENDPOINT_CONFIG = EndpointConfig(
    silence_threshold_dbfs=-45.0,
    endpoint_silence_ms=1200,
    max_silence_sec=30.0,
    min_speech_sec=0.3,
    action_on_endpoint=True,
)


def _split_language(text: str) -> tuple:
    """把 SDK 的 ``"language English\\n<正文>"`` 拆成 ``(语种, 正文)``。

    SDK 的 ``final_text`` 返回的就是这个形状（与离线路径的
    ``run_audio`` 一致）。文件路径在 :meth:`_AsrManager._run` 里把它
    拆开 —— 实时路径要**同样**拆，否则前端会拿到带前缀的正文。

    ⚠️ **还有第二种形状**：SDK 的 ``final_text`` 在「committed token 里
    还没出现语言分隔符 ``[PAD151704]``」时**原样返回**已提交 token 的
    文本 —— 那可能**只有语言头本身**（``language None`` /
    ``language Chinese``），后面**没有正文、也没有换行**。

    早先没处理这个形状，于是切会话（epoch 轮换）时，一个静音段的收尾
    返回 ``"language None"`` 被**当成正文**并进转写文本 ——
    实测在 120 s 样本里混进了 6 处 ``language None``。

    ⚠️ **第三种形状（粘连）**：模型输出的是 ``language`` + 分隔符 + 正文，
    但**分隔符那个 token 恰好落在回退区**（没进 ``committed``）→
    SDK 找不到分隔符 → 原样返回 ``"language" + 正文``（**没有空格、
    没有换行**）。实测在 97 分钟视频里出现过一段
    ``languageThe second, let's start...``。
    """
    text = text or ""
    head, sep, body = text.partition("\n")
    if sep:
        if head.lower().startswith("language "):
            return head[len("language "):].strip(), body
        return "", text
    # 没有换行 —— 只有两种可能：整个就是语言头，或「语言头 + 正文」粘连。
    low = text.lower()
    if low.startswith("language"):
        rest = text[len("language"):].lstrip()
        if not rest or rest.lower() in ("none", "null", "unknown", "und",
                                        "n/a"):
            # 只有语言头（语种识别失败）→ 没有正文。
            return "", ""
        if not any(ch.isspace() for ch in rest):
            # ``language <语种>`` 后面没有正文 —— 语种名是**单个词**。
            # （正文里也会有单个词，但这一段只有语言头时才可能这样。）
            return "", ""
        # 「language」直接粘着正文 → 剥掉语言头，只剥**开头**这一个
        # —— 正文中间出现的 "language" 不受影响。
        return "", rest
    return "", text


def _valid_language(lang: str) -> str:
    """过滤掉「没有语种」的返回值。

    模型在**纯静音**上会吐 ``language None`` —— 那不是语种，是「这段
    音频里没有语音」。不滤掉的话，一段静音就会把上一句的语种冲掉，
    还会往转写文本里塞一句 ``language None``。
    """
    lang = (lang or "").strip()
    if not lang:
        return ""
    if lang.lower() in ("none", "null", "unknown", "und", "n/a"):
        return ""
    return lang


@dataclass
class _LiveItem:
    """队列里的一项：一块 PCM + 等它处理完的 future。"""

    seq: int
    pcm: bytes
    future: Any
    enqueued_at: float = field(default_factory=time.monotonic)


class _LiveAsrSession:
    """一次实时识别会话（浏览器麦克风 / 板载 ALSA）。

    生命周期
    --------

    ``start`` → （若干次 ``submit``）→ ``finish`` / ``stop``

    三层背压（清单 §6）
    ------------------

    * **L1 采集层**（浏览器）：队列上限 2 块，满则丢最旧 —— 在前端。
    * **L2 传输层**：客户端串行 ``await`` 响应 —— 在前端。
    * **L3 服务端**（本类）：单 worker 串行提交 + 有界缓冲
      :data:`_LIVE_MAX_BUFFER_CHUNKS` 块 + 连续丢
      :data:`_LIVE_MAX_CONSECUTIVE_DROPS` 块熔断 + 会话上限
      :data:`_LIVE_MAX_SESSION_SEC` 强制重置。

    端点联动（清单 §7）
    ------------------

    端点命中 → 提交 ``final=True`` → 关 SDK 会话 → 广播 ``endpoint`` 帧
    → **自动开新会话**（新的 ``asr_stream_id`` + 新的原点）。已确认文本
    在 SDK 侧清零，前端负责把多句拼起来（用 ``endpoint.index`` 编号）。
    """

    CAPABILITY = "swcap_audio_asr"

    def __init__(
        self,
        manager: "_LiveAsrManager",
        stream_id: str,
        *,
        source: str = "browser",
        sample_rate: int = CAPTURE_SAMPLE_RATE,
        n_channels: int = CAPTURE_N_CHANNELS,
        sample_width: int = CAPTURE_SAMPLE_WIDTH,
        chunk_ms: int = 500,
        endpoint_config: Optional[EndpointConfig] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._manager = manager
        self.stream_id = stream_id
        self.source = source
        self.sample_rate = int(sample_rate)
        self.n_channels = int(n_channels)
        self.sample_width = int(sample_width)
        self.chunk_ms = int(chunk_ms)
        self._options = dict(options or {})
        self._detector = EndpointDetector(endpoint_config or
                                          _LIVE_ENDPOINT_CONFIG)
        # 喂送缓冲：永远留住最后 1 个采样做收尾（见 PcmFeedBuffer 的说明）
        self._feed = PcmFeedBuffer(
            sample_rate=self.sample_rate,
            n_channels=self.n_channels,
            sample_width=self.sample_width,
            block_seconds=1.0,
        )
        self._queue: asyncio.Queue = asyncio.Queue(
            maxsize=_LIVE_MAX_BUFFER_CHUNKS)
        self._worker: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        self._session = None
        self._model_id: str = ""
        self._sdk_epoch = 0
        self._sdk_stream_id = ""
        self._origin_sec = 0.0
        self._timeline_sec = 0.0

        self._last_round = 0
        self._last_seq = 0
        self._committed = ""
        self._unfixed = ""
        self._language = ""
        self._final_text = ""
        self._segments: List[str] = []
        #: **同传稳档**的切句器 —— **标点断句**（与文件路径同一口径）。
        #:
        #: ⚠️ **为什么不用 endpoint（静音 1200 ms）**：连续讲话时**永远**
        #: 触发不了 ⇒ 稳档一句都出不来（实测：25 s 连续音频 ⇒
        #: ``segments=0``，译文要等到整段结束才出来 ⇒ 滞后几十秒）。
        #: ⇒ 改成「句末标点一出现就成句」⇒ 滞后 ≈ 0.5~1 s。
        self._interp_splitter = _SentenceSplitter()
        #: **同传快档**的切句器 —— **committed 增量**驱动的**子句级**切句。
        #:
        #: ⚠️ **与稳档分开**（两个独立实例）—— 快档要在**子句**处就切、
        #: 强制切句长度 24（稳档是 60）⇒ 两个口径互不干扰。
        self._interp_fast_splitter = _FastCommittedSegmenter()
        #: 当前 SDK 会话里**有没有说过话**。
        #:
        #: 纯静音的会话，模型会吐 ``language None`` —— 那不是转写内容，
        #: 拼进文本里就是「…for other people. language None」。所以只有
        #: 「这一段确实有语音」的会话才允许贡献文本。
        self._session_had_speech = False
        self._lag_ms = 0
        self._dropped_chunks = 0
        self._consecutive_drops = 0
        self._duplicate_chunks = 0
        self._expected_seq = 0
        #: **正在处理**的那一块（已出队、还在等推理）。
        #:
        #: ⚠️ 它**不在队列里** ⇒ :meth:`stop` 扫队列时扫不到它 ⇒ 它的
        #: ``future`` 永远没人 resolve ⇒ 那个 ``POST /live/chunk`` 请求
        #: **挂死**（实测 15 s 超时才断）。
        #:
        #: ⇒ 浏览器的那个 ``fetch`` 永不返回 ⇒ 客户端的 ``sending`` 标志
        #: 永远为 true ⇒ 下一轮「开始实时识别」的 ``_livePump()`` 直接
        #: return（没人上行）⇒ 队列（只容 2 块）溢出 ⇒ **「有音频丢失」**。
        #:
        #: ⇒ :meth:`stop` 必须**单独**把它捞出来 resolve 掉。
        self._inflight: Optional[_LiveItem] = None
        self._endpoint_index = 0
        self._endpoint_hit = False
        self._closed = False
        self._finished = False
        self._error = ""
        self._rounds: List[Dict[str, Any]] = []
        self._created_at = time.monotonic()
        self._last_seen = time.monotonic()

    # -------------------------------------------------------------- 生命周期
    def select_session(self, model_id: Optional[str] = None):
        """拿 ASR 的 session（支持本机及局域网远端 target_id）；没启用就抛 RuntimeError。"""
        from app.core.compute.registry import get_registry

        registry = get_registry()
        req_mid = (model_id or "").strip()
        if req_mid:
            sess = registry.get_session_for_model(
                self.CAPABILITY, req_mid, include_remote=True)
            self._session = sess
            self._model_id = req_mid
            return sess
        handles = registry.list_sessions(self.CAPABILITY, include_remote=True)
        if not handles:
            raise RuntimeError("功能未启用: {}".format(self.CAPABILITY))
        chosen = handles[0]
        self._session = chosen.session
        self._model_id = chosen.model_id
        return chosen

    async def start(self) -> None:
        """起 worker 协程。"""
        self._loop = asyncio.get_running_loop()
        self._sdk_epoch += 1
        self._sdk_stream_id = "{}#{}".format(self.stream_id, self._sdk_epoch)
        self._worker = asyncio.create_task(
            self._worker_loop(), name="asr-live-{}".format(self.stream_id))
        _LOG.info("live session %s started (source=%s model=%s)",
                  self.stream_id, self.source, self._model_id)

    async def submit(self, pcm: bytes, seq: int) -> dict:
        """提交一块 PCM，返回这一块的识别结果。

        客户端**串行 await** 本方法 → 服务端的处理速率自动被推理速率钳住
        （L2 传输层背压）。

        丢块记账在**入队时**做（不是在 worker 里）：采集端丢的块只有
        「下一个块的序号」能证明它丢了，而那个序号在入队时就已经看到了。
        """
        if self._closed:
            raise RuntimeError("会话已结束: {}".format(self.stream_id))
        loop = asyncio.get_running_loop()
        fut = loop.create_future()

        # 1) 序号判定 + 丢块记账。
        kind, from_seq, to_seq = self._classify_seq(seq)
        if kind == "dup":
            # 重复送来的旧块：音频已经在模型里了，再喂一遍就是重复。
            _LOG.warning("live %s: 重复块 seq=%s（已丢弃）",
                         self.stream_id, seq)
            self._duplicate_chunks += 1
            res = self._result_payload(seq)
            fut.set_result(res)
            return res
        if kind == "gap":
            n = to_seq - from_seq + 1
            self._dropped_chunks += n
            self._consecutive_drops += n
            self._publish({
                "type": "gap",
                "stream_id": self.stream_id,
                "dropped_chunks": n,
                "from_seq": from_seq,
                "to_seq": to_seq,
            })
            _LOG.warning("live %s: 音频丢失 %s 块（seq %s..%s）",
                         self.stream_id, n, from_seq, to_seq)
            if self._consecutive_drops >= _LIVE_MAX_CONSECUTIVE_DROPS:
                self._fail("连续丢失 {} 块音频，会话已中止（识别结果不可信）"
                           .format(self._consecutive_drops))
                await self.stop()
                res = self._result_payload(seq)
                fut.set_result(res)
                return res

        # 2) 入队 —— 有界缓冲：满了丢**最旧**的块（保实时性优先）。
        item = _LiveItem(seq=seq, pcm=pcm, future=fut,
                         enqueued_at=time.monotonic())
        while True:
            try:
                self._queue.put_nowait(item)
                break
            except asyncio.QueueFull:
                try:
                    old = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    continue
                self._drop_item(old)
        self._last_seen = time.monotonic()
        return await fut

    async def finish(self) -> dict:
        """结束会话：把尾巴喂给 SDK（final=True）→ 返回最终文本。"""
        if not self._closed:
            try:
                await asyncio.wait_for(self._queue.join(), timeout=120.0)
            except asyncio.TimeoutError:
                _LOG.warning("live %s: 收尾等待超时", self.stream_id)
            if not self._finished:
                await self._finalize(reason="finish")
        # 收尾完成 → worker 协程没活干了，**收掉它**。
        # 不收的话它会一直挂在 ``await self._queue.get()`` 上，等会话被
        # GC 掉时抛 "Task was destroyed but it is pending"（实测见过）。
        await self._stop_worker()
        return {
            "ok": True,
            "language": self._language,
            "text": self.transcript(),
            "elapsed_sec": round(self._timeline_sec, 3),
            "endpoint_hit": self._endpoint_hit,
            "segments": len(self._segments),
        }

    async def stop(self) -> dict:
        """立即中止：停掉 worker、丢掉队列、释放 SDK 会话。"""
        self._closed = True
        # ⚠️ **先抓住在途的那一块** —— 它已经出队了，扫队列扫不到。
        #    worker 被 cancel 时它的 ``future`` 没人 resolve ⇒ 那个
        #    ``POST /live/chunk`` 请求会**永久挂死**（实测 15 s 才超时）。
        #    ⇒ 浏览器那个 fetch 永不返回 ⇒ 客户端 ``sending`` 永远为
        #    true ⇒ 下一轮「开始实时识别」没人上行 ⇒ 「有音频丢失」。
        inflight = self._inflight
        await self._stop_worker()
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not item.future.done():
                item.future.set_result(self._result_payload(item.seq))
        if inflight is not None and not inflight.future.done():
            inflight.future.set_result(self._result_payload(inflight.seq))
        self._feed.reset()
        _LOG.info("live session %s stopped (dropped=%s)",
                  self.stream_id, self._dropped_chunks)
        return {"ok": True, "dropped_chunks": self._dropped_chunks}

    async def _stop_worker(self) -> None:
        """收掉 worker 协程（幂等）。"""
        worker = self._worker
        self._worker = None
        if worker is None:
            return
        worker.cancel()
        try:
            await worker
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    def cancel_worker_sync(self) -> None:
        """**同步**收掉 worker 协程（不 await）。

        给「没有事件循环上下文也能调」的路径用 —— 目前是 TTL 回收
        （:meth:`_LiveAsrManager._reap`），它可能在 cshim 线程上被调到。

        ⚠️ ``Task.cancel()`` **不是线程安全的** → 不在事件循环线程时
        改用 ``call_soon_threadsafe``。
        """
        worker = self._worker
        if worker is None:
            return
        self._worker = None
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            worker.cancel()
            return
        try:
            loop.call_soon_threadsafe(worker.cancel)
        except RuntimeError:  # pragma: no cover — 循环已关闭
            pass

    # -------------------------------------------------------------- 状态
    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def elapsed_sec(self) -> float:
        return self._timeline_sec

    @property
    def dropped_chunks(self) -> int:
        return self._dropped_chunks

    @property
    def endpoint_index(self) -> int:
        return self._endpoint_index

    def snapshot(self) -> dict:
        return {
            "stream_id": self.stream_id,
            "source": self.source,
            "model_id": self._model_id,
            "state": "error" if self._error else ("done" if self._finished
                                                  else "running"),
            "active": not self._closed,
            "language": self._language,
            "committed": self._committed,
            "unfixed": self._unfixed,
            "round_count": len(self._rounds),
            "elapsed_sec": round(self._timeline_sec, 3),
            "dropped_chunks": self._dropped_chunks,
            "duplicate_chunks": self._duplicate_chunks,
            "endpoint_index": self._endpoint_index,
            "endpoint_hit": self._endpoint_hit,
            "error": self._error,
            "chunk_ms": self.chunk_ms,
        }

    # -------------------------------------------------------------- worker
    async def _worker_loop(self) -> None:
        """单 worker：保证同一会话内 ``respond()`` 严格串行。"""
        while True:
            item = await self._queue.get()
            try:
                if item is None:
                    return
                # ⚠️ **记住「正在处理的那一块」** —— :meth:`stop` 要靠它
                #    给这个请求一个回应（否则它永久挂死，见 ``_inflight``）。
                self._inflight = item
                await self._handle(item)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                _LOG.warning("live %s: 处理失败: %s", self.stream_id, e)
                self._fail("实时识别失败: {}".format(e))
                if not item.future.done():
                    item.future.set_result(self._result_payload(item.seq))
                return
            finally:
                self._inflight = None
                self._queue.task_done()

    async def _handle(self, item: _LiveItem) -> None:
        """处理一块 PCM（丢包判定已经在入队时做完了）。"""
        # ⚠️ 会话已经被中止 ⇒ 别再喂模型、别再广播。
        #    推理是**不可中断**的（在途那次 RPC 跑完才回来）⇒ 中止之后
        #    这一块还会「晚到」；不挡住的话，它会把已死的会话又播一帧
        #    endpoint 出去（前端会以为又识别了一句）。
        if self._closed:
            if not item.future.done():
                item.future.set_result(self._result_payload(item.seq))
            return
        pcm = item.pcm
        dur = len(pcm) / float(
            self.sample_rate * self.n_channels * self.sample_width or 1)

        # 1) 端点检测。**静音照样要喂给模型** —— 端点只决定何时收尾。
        ev = self._detector.feed(
            pcm, duration_sec=dur, sample_rate=self.sample_rate,
            sample_width=self.sample_width, n_channels=self.n_channels)
        if ev.has_speech:
            self._session_had_speech = True

        # 2) 喂给 SDK（整秒块；留住最后 1 个采样做收尾）
        for blk in self._feed.push(pcm):
            await self._submit(blk, final=False)
        # 成功喂进去一块 → 「连续丢块」计数清零。
        self._consecutive_drops = 0

        # 3) 端点 / 纯静音超时 / 会话上限
        if ev.action:
            await self._finalize(reason="endpoint")
        elif ev.force_end:
            _LOG.info("live %s: 纯静音 %.1fs，强制结束",
                      self.stream_id, ev.elapsed_sec)
            await self._finalize(reason="silence_timeout")
        elif self._timeline_sec >= _LIVE_MAX_SESSION_SEC:
            _LOG.info("live %s: 达到会话上限 %.0fs，强制重置",
                      self.stream_id, _LIVE_MAX_SESSION_SEC)
            await self._finalize(reason="session_limit")

        self._last_seen = time.monotonic()
        self._lag_ms = int((time.monotonic() - item.enqueued_at) * 1000)
        if not item.future.done():
            item.future.set_result(self._result_payload(item.seq))

    # -------------------------------------------------------------- SDK
    async def _submit(self, pcm: bytes, *, final: bool) -> str:
        """把一块 PCM 喂给 SDK；返回它回传的文本。"""
        if self._session is None:
            raise RuntimeError("功能未启用: {}".format(self.CAPABILITY))
        from wdnai import AudioAttachment

        attachment = AudioAttachment(pcm, mime_type="audio/pcm")
        options = dict(self._options)
        options["asr_stream_id"] = self._sdk_stream_id
        options["asr_stream_final"] = bool(final)
        options["asr_stream_origin_sec"] = self._origin_sec

        async def _call():
            return await self._session.respond(
                attachment=[attachment],
                sample_rate=self.sample_rate,
                n_channels=self.n_channels,
                sample_width=self.sample_width,
                on_delta=self._on_delta,
                **options,
            )

        text = await self._rpc_call(_call)
        self._timeline_sec += len(pcm) / float(
            self.sample_rate * self.n_channels * self.sample_width or 1)
        if final:
            raw = text if isinstance(text, str) else str(text)
            lang, body = _split_language(raw)
            self._final_text = body
            lang = _valid_language(lang)
            if lang:
                self._language = lang
        return text or ""

    async def _rpc_call(self, factory):
        """在进程级互斥下调用 RPC（见 ``_ASR_RPC_LOCK``）。"""
        while True:
            if _ASR_RPC_LOCK.acquire(blocking=False):
                break
            # 另一条识别正在跑 → 让出事件循环，别把整个 Web 服务卡住。
            await asyncio.sleep(0.05)
        try:
            return await factory()
        finally:
            _ASR_RPC_LOCK.release()

    def _on_delta(self, raw: str) -> None:
        """worker 发来的一轮载荷 —— 解析后广播给浏览器。

        解析只发生在这里（主进程侧）；worker 端不认识这个 schema。
        回调在 cshim 线程上跑 → 广播要切回事件循环（见 :meth:`_publish`）。
        """
        try:
            payload = json.loads(raw)
        except Exception:  # noqa: BLE001 — 非 JSON 的 delta 一律忽略
            return
        if not isinstance(payload, dict):
            return
        kind = payload.get("type")
        if kind == "asr_final":
            lang = _valid_language(payload.get("language") or "")
            if lang:
                self._language = lang
            return
        if kind != "asr_round":
            return
        frame = {
            "type": "round",
            "stream_id": self.stream_id,
            "round": int(payload.get("round") or 0),
            "committed": payload.get("committed") or "",
            "unfixed": payload.get("unfixed") or "",
            "language": payload.get("language") or "",
        }
        # 时间戳是**加法式**扩展 —— 老消费方忽略这两个键即可。
        start = payload.get("chunk_start_sec")
        if start is not None:
            try:
                frame["chunk_start_sec"] = float(start)
                frame["chunk_end_sec"] = (
                    float(start)
                    + float(payload.get("chunk_samples") or 0)
                    / float(CAPTURE_SAMPLE_RATE or 1))
            except (TypeError, ValueError):
                pass
        self._last_round = frame["round"]
        self._committed = frame["committed"]
        self._unfixed = frame["unfixed"]
        lang = _valid_language(frame["language"])
        if lang:
            self._language = lang
        self._rounds.append(frame)
        self._publish(frame)
        # ---- 同传切句：快档 / 稳档都看 **committed 增量** --------------- #
        # ⚠️ **必须用已确认文本**（``committed``）而不是「假设」——
        #    ``unfixed`` 是 SDK 回退窗口的**滑动尾巴**（每轮都在移）⇒
        #    用它当稳定信号 ⇒ 连续讲话时永远切不出句（实测 14.34 s 零句）。
        # ⚠️ **不要用 endpoint** —— 它要等 1200 ms 静音 ⇒ 连续讲话时永远
        #    不触发 ⇒ 一句都出不来（用户实测：滞后 18.5 秒）。
        #
        # 快档（:class:`_FastCommittedSegmenter`）：**子句级**切 ⇒ 更早出句；
        # 稳档（:class:`_SentenceSplitter`）：**句末标点**切 ⇒ 句子完整。
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.interp import (
                get_interp_engine,
            )
            engine = get_interp_engine()
            if engine.mode == "fast":
                self._interp_fast_splitter.feed(
                    self._committed, self._interp_fast_emit)
            else:
                self._interp_splitter.feed(
                    self._committed, self._interp_steady_emit)
        except Exception as exc:  # noqa: BLE001 — 同传是 best-effort
            _LOG.warning("同传切句失败（best-effort）: %s", exc)

    def _interp_steady_emit(self, text: str, seq: int, c0: int = 0,
                            c1: int = 0) -> None:
        """稳档切出的一句 ⇒ 交给同传引擎。"""
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.interp import (
                get_interp_engine,
            )
            engine = get_interp_engine()
            if not engine.running:
                return
            engine.on_segment(text, self._language, self.stream_id,
                              time.time(), mode="steady")
        except Exception as exc:  # noqa: BLE001 — 同传是 best-effort
            _LOG.warning("同传稳档出口失败（best-effort）: %s", exc)

    def _interp_fast_emit(self, text: str, seq: int, c0: int = 0,
                          c1: int = 0) -> None:
        """快档切出的一句 ⇒ 交给同传引擎（``mode="fast"``）。"""
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.interp import (
                get_interp_engine,
            )
            engine = get_interp_engine()
            if not engine.running:
                return
            engine.on_segment(text, self._language, self.stream_id,
                              time.time(), mode="fast")
        except Exception as exc:  # noqa: BLE001 — 同传是 best-effort
            _LOG.warning("同传快档出口失败（best-effort）: %s", exc)

    def _interp_flush_steady(self, text: str = "") -> None:
        """收尾：把切句器里的**尾巴**（最后那句没标点的）交出去。

        ⚠️ **不能**用 ``on_endpoint(self._final_text)`` —— 那是**整个会话
        的文本** ⇒ 会把已经播过的句子**再播一遍**。
        """
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.interp import (
                get_interp_engine,
            )
            engine = get_interp_engine()
            if not engine.running:
                return
            # ⚠️ **按当前档位**收尾 —— 快档 / 稳档用的是**两个**切句器。
            if engine.mode == "fast":
                if text:
                    self._interp_fast_splitter.feed(
                        text, self._interp_fast_emit)
                self._interp_fast_splitter.flush(self._interp_fast_emit)
                return
            if text:
                self._interp_splitter.feed(text, self._interp_steady_emit)
            self._interp_splitter.flush(self._interp_steady_emit)
        except Exception as exc:  # noqa: BLE001 — 同传是 best-effort
            _LOG.warning("同传收尾失败（best-effort）: %s", exc)

    def public_text(self) -> str:
        """这条流**当前**的公开文本（``committed`` + ``unfixed``）。

        同传的「播前复核」要拿它 —— 译文回来前源文可能被模型改写 ⇒
        不一致就重译。
        """
        with self._lock:
            return (self._committed or "") + (self._unfixed or "")

    async def _finalize(self, *, reason: str) -> None:
        """收尾：尾巴喂给 SDK（final=True）→ 关会话 → 广播。"""
        if self._finished:
            return
        # ⚠️ 会话已被 :meth:`stop` 中止 ⇒ **不要再收尾、不要再广播**。
        #    推理不可中断 ⇒ 中止后那次推理还会「晚到」；不挡住的话它会把
        #    已死的会话又播一帧 endpoint 出去。
        if self._closed:
            return
        tail = self._feed.flush()
        try:
            if tail:
                await self._submit(tail, final=True)
        except Exception as e:  # noqa: BLE001
            _LOG.warning("live %s: 收尾失败: %s", self.stream_id, e)
            self._fail("收尾失败: {}".format(e))
            return
        self._finished = True

        if reason == "endpoint":
            # 一句话结束 → 广播 endpoint 帧 → **自动开新会话**。
            self._endpoint_hit = True
            self._endpoint_index += 1
            if self._final_text.strip() and self._session_had_speech:
                self._segments.append(self._final_text.strip())
            self._publish({
                "type": "endpoint",
                "stream_id": self.stream_id,
                "language": self._language,
                "text": self._final_text,
                "index": self._endpoint_index,
                "elapsed_sec": round(self._timeline_sec, 3),
            })
            # 译文（流式同传）—— 送去做翻译，**不阻塞**这里。
            self._submit_translation()
            # ---- 同传（稳档）：**静音 = 这句话说完了** ⇒ 把尾巴交出去 --- #
            # ⚠️ 现有字幕翻译**保留不动**（它走自己的队列）；
            # 同传是**另一条**通道（翻完还要播报）。
            #
            # ⚠️ **只 flush 尾巴，不交整段** —— 稳档的句子已经由「标点断句」
            # 交出去了（见 ``_on_delta``）⇒ 再把 ``_final_text`` 整段交一次
            # ⇒ **同一段话播两遍**。
            self._interp_flush_steady(self._final_text)
            self._rotate()
            self._finished = False
        else:
            self._closed = True
            # ⚠️ **最后一句也要翻** —— 端点（=句子结束）只在**静音停顿**时
            # 触发；用户「说完就停」时最后一句没有端点，不补这一下它就永远
            # 拿不到译文（``_rotate()`` 会把上一句的文本清掉，所以这里不会
            # 和端点分支重复提交）。
            self._submit_translation()
            # ---- 同传（稳档）：**最后一句也要交出去** -------------------- #
            # ⚠️ **必须补这一下** —— 用户「说完就停」（``finish``）时最后
            # 一句可能**没有句末标点** ⇒ 不 flush ⇒ 那句话**永远不成句**
            # ⇒ 同传**丢最后一句** ⇒ 直接违反「一句话都不能丢」。
            #
            # ⚠️ ``reason == "endpoint"`` 走的是上面的分支 ⇒ 这里**不会**
            # 与它重复（不会把同一句交两次）。
            self._interp_flush_steady(self._final_text)
            self._publish({
                "type": "live_done",
                "stream_id": self.stream_id,
                "reason": reason,
                "language": self._language,
                "text": self._final_text,
                "elapsed_sec": round(self._timeline_sec, 3),
                "dropped_chunks": self._dropped_chunks,
            })

    def _submit_translation(self) -> None:
        """把刚结束的这一句送去翻译（流式同传）。

        ⚠️ **翻译出问题不许影响识别** —— 这里吞掉所有异常，翻译链路
        自己的降级（显示原文 + 标「未翻译」）在 ``translation.py`` 里做。
        """
        try:
            from wdnapps_audio_chat.cards.qwen3_asr.translation import (
                get_translation_service,
            )
            text = (self._final_text or "").strip()
            if not text:
                return
            get_translation_service().submit(
                index=self._endpoint_index,
                text=text,
                lang=self._language,
                stream_id=self.stream_id,
                loop=self._loop,
            )
        except Exception as exc:  # noqa: BLE001
            # ⚠️ 这里是 ``_LOG``（模块 logger）—— 原来写成 ``LOG`` ⇒
            # 送翻译失败时这行自己先炸（NameError），把「翻译出错」变成
            # 「识别崩了」。
            _LOG.debug("live %s: 送去翻译失败: %s", self.stream_id, exc)

    def transcript(self) -> str:
        """**累积**的转写文本（端点切出的各句 + 当前句）。

        端点会把 SDK 会话重置，已确认文本在 SDK 侧清零 —— 但对用户
        来说那是一**整段话**，所以这里把各句拼起来。浏览器端也做同样
        的拼接（靠 ``endpoint`` 帧），两条路径读到的文本因此一致。
        """
        parts = list(self._segments)
        cur = self._final_text.strip()
        if cur and self._session_had_speech:
            parts.append(cur)
        return " ".join(p for p in parts if p)

    def _rotate(self) -> None:
        """端点之后开新 SDK 会话：新的 ``asr_stream_id`` + 新的原点。"""
        self._sdk_epoch += 1
        self._sdk_stream_id = "{}#{}".format(self.stream_id, self._sdk_epoch)
        self._origin_sec = self._timeline_sec
        self._detector.reset()
        self._session_had_speech = False
        self._last_round = 0
        self._committed = ""
        self._unfixed = ""
        self._final_text = ""      # 上一句已经进 _segments，别重复计入
        _LOG.info("live %s: 端点 → 新会话 %s（原点 %.2fs）",
                  self.stream_id, self._sdk_stream_id, self._origin_sec)

    # -------------------------------------------------------------- 杂项
    def _classify_seq(self, seq: int) -> tuple:
        """比对块序号。返回 ``(kind, from_seq, to_seq)``。

        kind: ``"ok"`` / ``"gap"``（缺号）/ ``"dup"``（重复或乱序）。

        ⚠️ 这里推进 ``_expected_seq`` —— 所以**入队时**就该调用它：
        采集端丢的块只有「下一个块的序号」能证明，而那是在入队时看到的。
        在 worker 里判定会晚一步（而且会和「服务端缓冲丢最旧」重复计数）。
        """
        if seq == self._expected_seq:
            self._expected_seq = seq + 1
            return ("ok", seq, seq)
        if seq > self._expected_seq:
            from_seq = self._expected_seq
            to_seq = seq - 1
            self._expected_seq = seq + 1
            return ("gap", from_seq, to_seq)
        return ("dup", seq, seq)

    def _drop_item(self, item: _LiveItem) -> None:
        """丢掉队列里最旧的一块（缓冲满时）。"""
        self._dropped_chunks += 1
        self._consecutive_drops += 1
        self._publish({
            "type": "gap",
            "stream_id": self.stream_id,
            "dropped_chunks": 1,
            "from_seq": item.seq,
            "to_seq": item.seq,
        })
        _LOG.warning("live %s: 服务端缓冲满，丢弃最旧的块 seq=%s",
                     self.stream_id, item.seq)
        if not item.future.done():
            item.future.set_result(self._result_payload(item.seq))

    def _fail(self, detail: str) -> None:
        self._error = detail
        self._closed = True
        _LOG.warning("live %s: %s", self.stream_id, detail)
        self._publish({
            "type": "error",
            "stream_id": self.stream_id,
            "detail": detail,
        })

    def _result_payload(self, seq: int) -> dict:
        return {
            "ok": not self._error,
            "seq": seq,
            "round": self._last_round,
            "committed": self._committed,
            "unfixed": self._unfixed,
            "language": self._language,
            "lag_ms": self._lag_ms,
            "buffered_chunks": self._queue.qsize(),
            "dropped_chunks": self._dropped_chunks,
            "error": self._error,
        }

    # -------------------------------------------------------------- 广播
    def _publish(self, payload: dict) -> None:
        """广播一帧给浏览器（线程安全）。

        delta 回调在 cshim 线程上 → 必须切回事件循环再 ``put_nowait``
        （``asyncio.Queue`` 不是线程安全的）。
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._publish_now(payload)
            return
        try:
            loop.call_soon_threadsafe(self._publish_now, payload)
        except RuntimeError:  # pragma: no cover — 循环已关闭
            pass

    def _publish_now(self, payload: dict) -> None:
        try:
            get_asr_service().broadcast(payload)
        except Exception as e:  # noqa: BLE001
            _LOG.debug("live broadcast failed: %s", e)


class _LiveAsrManager:
    """实时会话管理器（单例）。

    负责：建会话 / 找会话 / 回收空闲会话 / 全部停掉。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: Dict[str, _LiveAsrSession] = {}

    # ------------------------------------------------------------------ #
    def create(self, *, source: str, sample_rate: int, n_channels: int,
               sample_width: int, chunk_ms: int,
               options: Optional[Dict[str, Any]] = None) -> _LiveAsrSession:
        """建一个新会话（stream_id 自动生成）。"""
        import uuid

        self._reap()
        stream_id = "live-{}".format(uuid.uuid4().hex[:12])
        session = _LiveAsrSession(
            self, stream_id, source=source, sample_rate=sample_rate,
            n_channels=n_channels, sample_width=sample_width,
            chunk_ms=chunk_ms, options=options)
        with self._lock:
            self._sessions[stream_id] = session
        return session

    def get(self, stream_id: str) -> Optional[_LiveAsrSession]:
        with self._lock:
            return self._sessions.get(stream_id)

    def drop(self, stream_id: str) -> None:
        with self._lock:
            self._sessions.pop(stream_id, None)

    def sessions(self) -> List[_LiveAsrSession]:
        with self._lock:
            return list(self._sessions.values())

    def active(self) -> Optional[_LiveAsrSession]:
        """当前活跃的会话（有几个算几个；前端只展示一个）。"""
        self._reap()
        for s in self.sessions():
            if not s.closed:
                return s
        return None

    def has_active(self) -> bool:
        return self.active() is not None

    async def stop_all(self) -> None:
        for s in self.sessions():
            try:
                await s.stop()
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            self._sessions.clear()
        # 实时会话全停了 ⇒ 别在后台接着烧 NPU 翻译
        _drain_translation()

    def _reap(self) -> None:
        """回收空闲超时的会话（采集端崩了也不会永远占着）。"""
        now = time.monotonic()
        stale = []
        for s in self.sessions():
            if (now - s._last_seen) > _LIVE_SESSION_TTL_SEC:
                stale.append(s)
        for s in stale:
            # ⚠️ 直接 ``drop`` 会把 worker 协程留在那儿悬着（会话没了，
            # 协程还挂在 ``queue.get()`` 上）→ GC 时抛 "Task was destroyed
            # but it is pending"。回收要**连 worker 一起收**。
            s.cancel_worker_sync()
            self.drop(s.stream_id)
            _LOG.info("live session %s reaped (idle)", s.stream_id)


# --------------------------------------------------------------------------- #
# Singleton
# --------------------------------------------------------------------------- #
_asr_manager: Optional[_AsrManager] = None
_asr_manager_lock = threading.Lock()
_live_manager: Optional[_LiveAsrManager] = None
_live_manager_lock = threading.Lock()


def get_asr_service() -> _AsrManager:
    """Return the ASR service singleton (lazy)."""
    global _asr_manager
    if _asr_manager is None:
        with _asr_manager_lock:
            if _asr_manager is None:
                _asr_manager = _AsrManager()
    return _asr_manager


def get_live_asr_service() -> _LiveAsrManager:
    """Return the live-ASR session manager singleton (lazy)."""
    global _live_manager
    if _live_manager is None:
        with _live_manager_lock:
            if _live_manager is None:
                _live_manager = _LiveAsrManager()
    return _live_manager


def close() -> None:
    """Release the singleton (shutdown hook)."""
    global _asr_manager
    with _asr_manager_lock:
        if _asr_manager is not None:
            try:
                _asr_manager.stop()
            except Exception:  # noqa: BLE001
                pass
        _asr_manager = None
    # 实时会话也要停 —— 否则 SDK 侧的流式会话会挂到 TTL 才回收。
    global _live_manager
    with _live_manager_lock:
        mgr = _live_manager
        _live_manager = None
    if mgr is not None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        try:
            if loop is not None:
                # 已经在事件循环里（FastAPI 的 shutdown 钩子）→ 不能
                # ``asyncio.run``（会抛 "cannot be called from a running
                # event loop"）。挂成任务，让循环自己收尾。
                loop.create_task(mgr.stop_all())
            else:
                asyncio.run(mgr.stop_all())
        except Exception:  # noqa: BLE001
            pass
