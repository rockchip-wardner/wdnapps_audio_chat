#!/usr/bin/env python3
"""回归：**配音导出走「翻译 → 合成」流水线**（2026-12-01）。

为什么要有这个
--------------
导出原来是**严格串行**的 —— ASR+翻译**全部跑完**才开 TTS ⇒
真机《圆桌派》中间 3 分钟实测：ASR+翻译 46.7 s（**纯等待**）+
TTS 191.2 s ⇒ **266 s**。

⇒ 改成流水线：翻译回调**一收到**句子就送去合成 ⇒ 而 **ASR+翻译在
npu0、TTS 在 npu1** ⇒ **两张卡天然不争抢** ⇒ 那 46.7 s 被**藏进** TTS。

这个脚本**不占 NPU**（``synthesize_pcm`` 被换成假实现）⇒ 可以随时跑。

跑法::

    .venv/bin/python scripts/verify_dub_pipeline.py
"""
from __future__ import annotations

import re
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
#: 宿主仓库根（``wdnwebui``）—— ``app.core.*`` 在那儿。
_HOST = REPO.parent.parent.parent
for p in (str(_HOST), str(REPO / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

_FAILS: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" —— {extra}" if extra else ""))
    if not cond:
        _FAILS.append(name)


def section(title: str) -> None:
    print(f"\n{title}")


# --------------------------------------------------------------------------- #
# A. 源码级：流水线的骨架在位                                               #
# --------------------------------------------------------------------------- #
def part_a() -> None:
    section("A. 源码级：流水线骨架")
    src = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "qwen3_asr"
           / "dub.py").read_text(encoding="utf-8")
    check("有 _DubTtsStage（流水线段：队列 + 消费线程）",
          "class _DubTtsStage" in src)
    check("翻译回调里**当场**提交给 TTS 段",
          "stage.submit(" in src)
    check("判据统一走 _judge_sentence（早合成与最终列表同一份）",
          "def _judge_sentence" in src
          and src.count("_judge_sentence(") >= 3,
          "调用点 = %d" % src.count("_judge_sentence("))

    # ⚠️⚠️ **「等本机 TTS 就绪」必须在**消费线程**里**（2026-12-01）——
    #    主线程要同时跑 ASR+翻译（生产者）⇒ 在主线程等 ⇒ 那段等待是**纯浪费**。
    #    （只数**调用点**——``def _wait_local_tts(...)`` 是定义，不算。）
    _wait_calls = [m.start() for m in
                   re.finditer(r"_wait_local_tts\(", src)
                   if not src[max(0, m.start() - 8):m.start()].endswith("def ")]
    # ⚠️ **下界 = 消费者侧那个类**（``_DubTtsStage``）—— 2026-12-01（O1）
    #    起「等 TTS 就绪」搬进了 ``_acquire_session()``（**也在**这个类里）
    #    ⇒ 只框 ``def _worker`` 那一段会把合法的调用点判成「在主线程」。
    _w0 = src.index("class _DubTtsStage")
    _w1 = src.index("class DubEngine")
    check("「等本机 TTS 就绪」**只在消费线程**里调（主线程不等）",
          bool(_wait_calls)
          and all(_w0 < p < _w1 for p in _wait_calls),
          "调用点 %d 个，全在消费线程内 = %s"
          % (len(_wait_calls),
             bool(_wait_calls) and all(_w0 < p < _w1 for p in _wait_calls)))
    check("耗时统计记了「重叠」与「省了多少」",
          "pipeline_overlap_sec" in src and "saved_by_overlap_sec" in src)
    check("串行口径把「等 TTS 就绪」也算进去（否则省得少算）",
          "self._producer_sec + self._wait_sec + _busy" in src)
    # ⚠️ 阶段名：排空期（~190 s）不能还挂着「识别中」⇒ 用户以为卡住了。
    _synth_phase = src.find('self._set_phase(job, "合成语音中"')
    _join_at = src.find("stage.join()")
    check("排空队列**之前**就把阶段名切到「合成语音中」",
          _synth_phase > 0 and _join_at > 0 and _synth_phase < _join_at,
          "phase@%d join@%d" % (_synth_phase, _join_at))
    # ⚠️ **排空期的进度不能是死数字**（用户 2026-12-01 报：「合成语音中
    #    50%」一直不动 ⇒ 以为卡死）⇒ 必须接上**真实**的合成进度。
    check("TTS 段有进度回调（progress_cb）",
          "progress_cb" in src and "_notify_progress" in src)
    check("消费线程每合成完一句就报一次进度",
          "self._notify_progress()" in src)
    check("引擎侧按「已合成 N/共 M 句」算进度（0.5 → 0.84）",
          "def _on_tts_progress" in src
          and "0.5 + 0.34 * frac" in src)
    check("阶段名里带句数（用户知道还剩几句）",
          "合成语音中 {}/{} 句" in src)
    # ⚠️ **消费线程不许抢阶段名** ⇒ 阶段名归生产者 ⇒ 不闪烁。
    check("消费线程等 TTS 时**不改**阶段名（set_phase=False）",
          "_wait_local_tts(self._job, set_phase=False)" in src)
    # ⚠️⚠️ **O1（2026-12-01）：并行合成**——
    #    并行**只能**靠「多个 worker 进程」（同一个 worker 的 RPC 执行器
    #    是 ``max_workers=1`` ⇒ 一个 worker 同时只能跑一个推理）。
    check("O1：合成时**指定用哪一份**会话（session=sess）",
          "session=sess" in src)
    check("O1：会话池**长了就加消费者线程**（_maybe_grow）",
          "def _maybe_grow" in src and "_maybe_grow()" in src)
    check("O1：消费线程**按索引领自己那一份**（_pool[idx]）",
          "self._pool[idx]" in src)
    check("O1：消费者有**上限**（不会无限开线程）",
          "_DUB_MAX_TTS_CONSUMERS" in src)


# --------------------------------------------------------------------------- #
# B. 行为级：流水线真的「重叠」了                                             #
# --------------------------------------------------------------------------- #
def _fake_tts_factory(record, delay=0.05):
    """造一个假的 ``synthesize_pcm``（记下每次调用 + 时刻）。"""
    import numpy as np

    def _fake(text="", language="auto", speaker="", ref_speaker="",
              volume=0.6, first_window_frames=0, busy_wait_sec=90.0,
              stats=None, session=None):
        record["calls"].append({"text": text, "at": time.time(),
                                 "session": getattr(session, "idx", None)})
        if stats is not None:
            stats["retries"] = 0
            stats["waited_sec"] = 0.0
            stats["infer_sec"] = delay
        time.sleep(delay)
        return (np.zeros(int(24000 * delay), dtype="<f4").tobytes(), 24000)

    return _fake


def _no_wait(eng):
    """把「等本机 TTS 就绪」**短路掉**。

    ⚠️ **为什么必须短路**（2026-12-01 真机踩到）：真实现会
    ``reg.list_sessions(...)`` 找本板的 TTS 实例 ⇒ **板子上没有 TTS 时**
    会**干等 180 秒**（``_DUB_WAIT_LOCAL_TTS_SEC``）⇒ 回归脚本跑到哪
    取决于**板子的状态** ⇒ 别人的板子上会「跑到一半卡住」。
    ⇒ 这里直接返回 True ⇒ 回归**不占 NPU、不等板子**、到处都能跑。
    """
    eng._wait_local_tts = lambda job, set_phase=True: True
    return eng


def part_b() -> None:
    section("B. 行为级：合成与识别/翻译**重叠**")
    import app.core.audio.tts_bridge as bridge
    from wdnapps_audio_chat.cards.qwen3_asr import dub as dub_mod
    from wdnapps_audio_chat.cards.qwen3_asr.dub import (
        DubEngine, DubJob, DubSentence, _DubTtsStage, _judge_sentence,
    )

    record = {"calls": []}
    real = bridge.synthesize_pcm
    bridge.synthesize_pcm = _fake_tts_factory(record, delay=0.05)
    try:
        eng = _no_wait(DubEngine())
        job = DubJob(id="p-1", kind="audio", source_path="/tmp/x.wav",
                     source_name="x.wav", target_lang="en")

        # ⇒ 造 4 句译文，**逐句投递**（模拟「翻译一句到一句」）。
        stage = _DubTtsStage(eng, job, "English")
        stage.start()
        t0 = time.time()
        for i in range(4):
            s = DubSentence(orig="原文%d" % i, trans="Translation %d" % i,
                            start_sec=float(i), end_sec=float(i + 1))
            stage.submit(i, s.trans, s.start_sec, s.end_sec)
            # ⚠️ **每投一句就睡一下** ⇒ 模拟「翻译产出比合成慢」。
            time.sleep(0.05)
        t_submit_done = time.time()
        stage.close()
        stage.join()
        t_all_done = time.time()

        check("4 句都合成过了", len(record["calls"]) == 4,
              "实际 %d 句" % len(record["calls"]))
        check("**第一个合成请求在投递期间就发出了**（不是等全部投完）",
              bool(record["calls"]) and record["calls"][0]["at"] < t_submit_done,
              "第 1 次合成 @%.3f，投递结束 @%.3f"
              % (record["calls"][0]["at"] if record["calls"] else -1,
                 t_submit_done))
        check("流水线段把活干完了（合成忙 %d 句）", stage.done == 4,
              "done=%d" % stage.done)
        check("耗时统计里有「重叠」与「省了多少」",
              "pipeline_overlap_sec" in job.timings
              and "saved_by_overlap_sec" in job.timings,
              "timings=%s" % sorted(job.timings))
        check("**队列空等**被单独记下来了（≠ 合成耗时）",
              "tts_idle_sec" in job.timings)
    finally:
        bridge.synthesize_pcm = real


# --------------------------------------------------------------------------- #
# C. 行为级：**没翻出来的句子绝不会被念**                                     #
# --------------------------------------------------------------------------- #
def part_c() -> None:
    section("C. 行为级：没翻出来的句子**不合成**（早合成最容易踩的坑）")
    import app.core.audio.tts_bridge as bridge
    from wdnapps_audio_chat.cards.qwen3_asr.dub import (
        DubEngine, DubJob, _DubTtsStage, _judge_sentence,
    )

    # ① 判据本身：源语中文、目标语英文 ⇒ 译文 == 原文 ⇒ 「没翻出来」。
    s, need, untrans = _judge_sentence(
        "Chinese", "English", orig="你好世界", trans="你好世界",
        status="done", start_sec=0.0, end_sec=2.0)
    check("译文 == 原文（跨语种）⇒ 判为「没翻出来」",
          s is not None and not need and untrans,
          "句子=%s need=%s untrans=%s" % (s is not None, need, untrans))
    check("「没翻出来」⇒ **译文被清空**（不冒充译文）",
          s is not None and s.trans == "", "trans=%r" % (s.trans if s else None))

    # ② 只有标点的碎片 ⇒ 整句丢掉。
    s2, need2, _u2 = _judge_sentence(
        "Chinese", "English", orig="。", trans="。", status="done",
        start_sec=0.0, end_sec=2.0)
    check("只有标点的碎片 ⇒ 整句丢掉", s2 is None and not need2)

    # ③ 正常的译文 ⇒ 要合成。
    s3, need3, _u3 = _judge_sentence(
        "Chinese", "English", orig="你好世界", trans="Hello world",
        status="done", start_sec=0.0, end_sec=2.0)
    check("正常译文 ⇒ 要合成", s3 is not None and need3)

    # ④ **端到端**：把「没翻出来」的句子投进去 ⇒ **不许**真的合成它。
    record = {"calls": []}
    real = bridge.synthesize_pcm
    bridge.synthesize_pcm = _fake_tts_factory(record, delay=0.01)
    try:
        eng = _no_wait(DubEngine())
        job = DubJob(id="p-2", kind="audio", source_path="/tmp/x.wav",
                     source_name="x.wav", target_lang="en")
        stage = _DubTtsStage(eng, job, "English")
        stage.start()
        # ⇒ 模拟「翻译回调」：先判，再决定要不要提交。
        accepted = []
        seq = 0
        for orig, trans in (("你好世界", "你好世界"), ("再见", "Goodbye")):
            _s, _need, _un = _judge_sentence(
                "Chinese", "English", orig=orig, trans=trans,
                status="done", start_sec=float(seq), end_sec=float(seq + 1))
            if _s is None:
                continue
            accepted.append(_s)
            if _need:
                stage.submit(seq, _s.trans, _s.start_sec, _s.end_sec)
            seq += 1
        stage.close()
        stage.join()

        spoken = [c["text"] for c in record["calls"]]
        check("**没翻出来那句没有被合成**（英文音色不念中文）",
              spoken == ["Goodbye"], "实际念了 %r" % (spoken,))
        check("没翻出来那句**仍留在字幕列表里**（只有原文）",
              len(accepted) == 2 and accepted[0].trans == "",
              "accepted=%d 第一句 trans=%r"
              % (len(accepted), accepted[0].trans if accepted else None))
    finally:
        bridge.synthesize_pcm = real


# --------------------------------------------------------------------------- #
# D. 等价性：流水线与顺序合成**结果一致**                                     #
# --------------------------------------------------------------------------- #
def part_d() -> None:
    section("D. 等价性：流水线的产物 == 顺序合成的产物")
    import app.core.audio.tts_bridge as bridge
    from wdnapps_audio_chat.cards.qwen3_asr.dub import (
        DubEngine, DubJob, DubSentence, _DubTtsStage,
    )

    sents = [
        DubSentence(orig="一", trans="One.", start_sec=0.0, end_sec=2.0),
        DubSentence(orig="二", trans="Two.", start_sec=2.0, end_sec=4.0),
        DubSentence(orig="三", trans="", start_sec=4.0, end_sec=6.0),
        DubSentence(orig="四", trans="Four.", start_sec=6.0, end_sec=8.0),
    ]
    eng = _no_wait(DubEngine())
    job = DubJob(id="p-3", kind="audio", source_path="/tmp/x.wav",
                 source_name="x.wav", target_lang="en")

    # ① 顺序合成
    real = bridge.synthesize_pcm
    bridge.synthesize_pcm = _fake_tts_factory({"calls": []}, delay=0.005)
    try:
        pcm_seq, sr_seq, pl_seq = eng._synthesize(
            job, sents, align=True, origin_sec=0.0)
    finally:
        bridge.synthesize_pcm = real

    # ② 流水线
    rec2 = {"calls": []}
    bridge.synthesize_pcm = _fake_tts_factory(rec2, delay=0.005)
    try:
        stage = _DubTtsStage(eng, job, "English")
        stage.start()
        eng._submit_all(stage, sents, origin_sec=0.0)
        stage.close()
        stage.join()
        pcm_pipe, sr_pipe, pl_pipe = eng._synthesize_from_stage(
            job, sents, stage, align=True, origin_sec=0.0)
    finally:
        bridge.synthesize_pcm = real

    check("采样率一致", sr_seq == sr_pipe, "%s vs %s" % (sr_seq, sr_pipe))
    check("PCM **逐字节**一致", pcm_seq == pcm_pipe,
          "长度 %d vs %d" % (len(pcm_seq), len(pcm_pipe)))
    check("placements 一致", pl_seq == pl_pipe,
          "%r vs %r" % (pl_seq, pl_pipe))
    check("placements 与 sentences 一一对应",
          len(pl_pipe) == len(sents),
          "%d vs %d" % (len(pl_pipe), len(sents)))
    check("没译文那句不占位置（零时长）",
          abs(pl_pipe[2][0] - 4.0) < 1e-6 and pl_pipe[2][1] == pl_pipe[2][0],
          "第 3 句 = %r" % (pl_pipe[2],))


# --------------------------------------------------------------------------- #
# E. 取消：流水线能被取消                                                   #
# --------------------------------------------------------------------------- #
def part_e() -> None:
    section("E. 取消：流水线能被用户取消")
    import app.core.audio.tts_bridge as bridge
    from wdnapps_audio_chat.cards.qwen3_asr.dub import (
        DubEngine, DubJob, _DubTtsStage,
    )

    eng = _no_wait(DubEngine())
    job = DubJob(id="p-4", kind="audio", source_path="/tmp/x.wav",
                 source_name="x.wav", target_lang="en")

    real = bridge.synthesize_pcm
    bridge.synthesize_pcm = _fake_tts_factory({"calls": []}, delay=0.01)
    try:
        stage = _DubTtsStage(eng, job, "English")
        stage.start()
        # ⇒ 先合成一句，再让引擎进入「已取消」。
        stage.submit(0, "One.", 0.0, 1.0)
        time.sleep(0.05)
        eng._cancel.set()
        stage.submit(1, "Two.", 1.0, 2.0)
        stage.close()
        raised = None
        try:
            stage.join()
        except Exception as exc:  # noqa: BLE001
            raised = exc
        check("取消后 join 抛异常（作业会失败，不会静默出半截产物）",
              raised is not None and "取消" in str(raised),
              "raised=%r" % (raised,))
    finally:
        bridge.synthesize_pcm = real
        eng._cancel.clear()


# --------------------------------------------------------------------------- #
# F. 排空期的进度是**真实进度**（2026-12-01 用户报「一直 50%」）          #
# --------------------------------------------------------------------------- #
def part_f() -> None:
    section("F. 排空期的进度随合成**实时推进**")
    import app.core.audio.tts_bridge as bridge
    from wdnapps_audio_chat.cards.qwen3_asr.dub import (
        DubEngine, DubJob, _DubTtsStage,
    )

    eng = _no_wait(DubEngine())
    job = DubJob(id="p-f", kind="audio", source_path="/tmp/x.wav",
                 source_name="x.wav", target_lang="en")

    record = {"calls": []}
    real = bridge.synthesize_pcm
    bridge.synthesize_pcm = _fake_tts_factory(record, delay=0.02)
    try:
        stage = _DubTtsStage(eng, job, "English",
                             progress_cb=eng._on_tts_progress)
        stage.start()
        for i in range(5):
            stage.submit(i, "Sentence %d" % i, float(i), float(i + 1))
        # ⇒ 生产者结束 ⇒ 分母定下来了 ⇒ 之后才有进度回调。
        stage.mark_producer_done(producer_sec=1.0)
        stage.close()
        stage.join()
    finally:
        bridge.synthesize_pcm = real

    check("阶段名带句数（用户看得见「还剩几句」）",
          "句" in (job.phase or "") and "/5" in (job.phase or ""),
          "phase=%r" % job.phase)
    check("进度落在合成段区间（0.5 → 0.84）",
          0.5 <= float(job.progress) <= 0.85,
          "progress=%.3f phase=%r" % (job.progress, job.phase))
    check("5 句都合成完了 ⇒ 进度推到了终点",
          float(job.progress) >= 0.84,
          "progress=%.3f" % job.progress)
    check("进度**不是死数字**（比起点 0.5 前进了）",
          float(job.progress) > 0.5,
          "progress=%.3f" % job.progress)


class _FakeSess:
    """假的「绑定会话」—— 只有个 ``idx`` 用来分辨是哪一份。"""

    def __init__(self, idx: int) -> None:
        self.idx = idx


def part_g() -> None:
    section("G. O1：会话池有 2 份 ⇒ **两个消费者并行合成**")
    import app.core.audio.tts_bridge as bridge
    from wdnapps_audio_chat.cards.qwen3_asr.dub import (
        DubEngine, DubJob, _DubTtsStage,
    )

    real_synth = bridge.synthesize_pcm
    real_pool = bridge.tts_sessions

    def _run(pool_size: int):
        """跑一遍「N 份会话」的合成 ⇒ 返回 (墙钟, 用到的会话集合, 记录)。"""
        # ⚠️ **每句 0.2 s、8 句** ⇒ 串行要 1.6 s、双路约 1.0 s ⇒ 余量
        #    ~0.6 s ⇒ 板子负载抖动（实测 ±0.1 s）**不会**让这条断言翻脸。
        n_sent = 8
        delay = 0.20
        record = {"calls": []}
        bridge.synthesize_pcm = _fake_tts_factory(record, delay=delay)
        # ⇒ 假装本机有 ``pool_size`` 份 TTS（npu1 上的第 1 份 + 第 2 份…）。
        bridge.tts_sessions = lambda: [_FakeSess(i) for i in range(pool_size)]
        try:
            eng = _no_wait(DubEngine())
            job = DubJob(id="p-g", kind="audio", source_path="/tmp/x.wav",
                         source_name="x.wav", target_lang="en")
            stage = _DubTtsStage(eng, job, "English")
            stage.start()
            for i in range(n_sent):
                stage.submit(i, "Sentence %d" % i, float(i), float(i + 1))
            stage.mark_producer_done(producer_sec=0.0)
            t0 = time.time()
            stage.close()
            stage.join()
            wall = time.time() - t0
        finally:
            bridge.synthesize_pcm = real_synth
            bridge.tts_sessions = real_pool
        used = sorted({c["session"] for c in record["calls"]})
        return wall, used, record, job, n_sent

    # ① **一份**（= 旧行为，单路串行）
    wall1, used1, rec1, job1, n_sent = _run(1)
    # ② **两份**（= O1：两个消费者各占一份）
    wall2, used2, rec2, job2, _ = _run(2)

    check("%d 句都合成过了" % n_sent, len(rec2["calls"]) == n_sent,
          "实际 %d 句" % len(rec2["calls"]))
    check("**两份会话都被用上了**（真并行，不是串行拿同一份）",
          used2 == [0, 1], "用到的会话 = %r" % (used2,))
    check("只有 1 份时**只用那一份**（单路仍是串行的）",
          used1 == [0], "用到的会话 = %r" % (used1,))
    check("耗时统计记了「几个消费者 / 池子多大」",
          job2.timings.get("tts_consumers") == 2
          and job2.timings.get("tts_pool_size") == 2,
          "timings=%s" % {k: v for k, v in job2.timings.items()
                          if k.startswith("tts_")})
    # ⚠️⚠️ **墙钟必须**与「同一次运行里的 1 份」比** —— 硬编码阈值在
    #    **负载不定的板子**上会抖（实测 0.30 s ~ 0.50 s）⇒ 只判「比单路快」
    #    ⇒ 既稳又真的在测并行。
    check("**两份比一份快**（同一台机器、同一批活）",
          wall2 < wall1 * 0.95,
          "1 份 %.3f s vs 2 份 %.3f s" % (wall1, wall2))
    # ⇒ 逐句耗时里应能看到「这句是哪个消费者干的」。
    per = job2.timings.get("tts_per_sentence") or []
    check("逐句耗时记了「消费者编号」",
          bool(per) and all("consumer" in r for r in per),
          "%d 条记录" % len(per))


def main() -> int:
    print("=" * 72)
    print("配音导出「翻译 → 合成」流水线 回归（2026-12-01）")
    print("=" * 72)
    part_a()
    part_b()
    part_c()
    part_d()
    part_e()
    part_f()
    part_g()
    print("\n" + "=" * 72)
    if _FAILS:
        print("FAILED: %d 条断言没过" % len(_FAILS))
        for f in _FAILS:
            print("  - %s" % f)
        return 1
    print("OK：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
