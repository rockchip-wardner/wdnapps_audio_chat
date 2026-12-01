#!/usr/bin/env python3
# coding=utf-8
"""回归：**配音导出不许拿「原文」冒充「译文」**（2026-11-30）。

用户报
======

「含音轨的视频」⇒ 配音导出成英文 ⇒ 结果面板里**「英语 English」那一行
显示的还是中文**（用户原话：「原始是中文，正常要导出英文，但是导出还是
有中文」）。

根因
====

翻译**失败**时，后端广播给前端的 ``text`` 是**原文**（这样界面能显示
「原文（未翻译）」）⇒ 导出那条路只判「译文非空」⇒ **原文被当成译文**
⇒ ① 画面上「英文」那行显示中文；② ``_synthesize`` 里
``text = (s.trans or s.orig)`` ⇒ **英文音色把中文念出来**。

真机实测（《圆桌派》EP01 导出成英文，1424 句）：**62 句（4.3%）**这样，
另有 **13 句**是「只有标点」的碎片。

本脚本验的东西
==============

A. 判定函数 ``_is_real_translation`` 的**判据矩阵**；
B. ``_collect_sentences`` 的**行为**：失败句 ⇒ 译文清空、碎片丢掉、
   作业上挂出「有几句没翻出来」；
C. ``_synthesize`` 的**行为**：没译文的句子**不合成**（不拿原文去念），
   且 ``placements`` 与 ``sentences`` **一一对应**（错位会让字幕整体串台）；
D. **源码级护栏**：老的 ``s.trans or s.orig`` 写法不许回来；前端必须
   把「没翻出来」标出来。

跑法
====

.. code-block:: text

    <wdnwebui>/.venv/bin/python -u scripts/verify_dub_untranslated.py

⚠️ **纯逻辑**（不占 NPU、不连服务、不落任何文件）⇒ 可以随时跑。
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
#: 宿主仓库根（``wdnwebui``）—— ``app.core.*`` 在那儿。
_HOST = REPO.parent.parent.parent

for p in (str(_HOST), str(REPO / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

_OK = 0
_FAIL: list = []


def check(name: str, cond: bool, extra: str = "") -> None:
    global _OK
    if cond:
        _OK += 1
        print("  \033[32mPASS\033[0m  {}".format(name))
    else:
        _FAIL.append(name)
        print("  \033[31mFAIL\033[0m  {}  {}".format(name, extra))


def section(title: str) -> None:
    print("\n" + "=" * 66)
    print(title)
    print("=" * 66)


def part_a() -> None:
    section("A. 判定矩阵：什么算「真的翻出来了」")
    from wdnapps_audio_chat.cards.qwen3_asr.dub import _is_real_translation

    zh = "你是一周一饭，你到念念他的来处。"
    en = "You're really a once-a-week of meals."

    check("翻译失败（failed）⇒ **不算**译文",
          not _is_real_translation(zh, zh, "failed", "zh-CN", "en"))
    check("模型没启用（unavailable）⇒ **不算**译文",
          not _is_real_translation(zh, zh, "unavailable", "zh-CN", "en"))
    check("成功（done）且译文≠原文 ⇒ 算译文",
          _is_real_translation(zh, en, "done", "zh-CN", "en"))
    check("成功（done）但译文==原文（跨语种）⇒ **不算**译文",
          not _is_real_translation(zh, zh, "done", "zh-CN", "en"))
    check("同语种导出（源==目标）⇒ 透传**算数**",
          _is_real_translation(en, en, "done", "en", "en"))
    check("同语种 + skipped ⇒ 算数",
          _is_real_translation(en, en, "skipped", "en", "en"))
    # ⚠️ ASR 偶尔把中文判成 English（实测《圆桌派》46/1015 轮）⇒
    #    源语是 en、目标是 en，但原文是中文 ⇒ **不是**同语种 ⇒ 别放过。
    check("ASR 把中文判成 English（源=en、目标=en、原文是中文）⇒ **不算**译文",
          not _is_real_translation(zh, zh, "done", "en", "en"))
    check("认不出源语 ⇒ 只按 status 判（不误杀正常译文）",
          _is_real_translation(zh, en, "done", "", ""))


def part_b() -> None:
    section("B. 行为：没翻出来的句子 ⇒ 译文清空、碎片丢掉、作业报数")
    from wdnapps_audio_chat.cards.qwen3_asr.dub import (
        DubEngine,
        DubJob,
        DubSentence,
    )

    eng = DubEngine()
    job = DubJob(id="t-1", kind="audio", source_path="/tmp/x.wav",
                 source_name="x.wav", target_lang="en", source_lang="Chinese")
    collected = {
        0: DubSentence(orig="你好，世界。", trans="Hello, world.",
                       start_sec=0.0, end_sec=2.0, status="done"),
        # ⚠️ 翻译失败 ⇒ 后端把**原文**塞在 trans 里
        1: DubSentence(orig="呃，他这个有个副总裁呢。",
                       trans="呃，他这个有个副总裁呢。",
                       start_sec=2.0, end_sec=4.0, status="failed"),
        # ⚠️ 只有标点的碎片
        2: DubSentence(orig="。", trans="。",
                       start_sec=4.0, end_sec=4.5, status="skipped"),
    }
    out = eng._collect_sentences(job, collected)
    check("只有 2 句进导出（标点碎片被丢掉）", len(out) == 2,
          "实际 = {}".format(len(out)))
    by_orig = {s.orig: s for s in out}
    check("翻出来的那句译文保留",
          by_orig.get("你好，世界。") is not None
          and by_orig["你好，世界。"].trans == "Hello, world.")
    failed = by_orig.get("呃，他这个有个副总裁呢。")
    check("没翻出来的那句**译文被清空**（不许拿原文冒充）",
          failed is not None and failed.trans == "",
          "实际 = {!r}".format(failed.trans if failed else None))
    check("没翻出来的那句**原文保留**（内容不丢）",
          failed is not None and failed.orig == "呃，他这个有个副总裁呢。")
    check("作业上挂出「有几句没翻出来」",
          any("没翻出来" in w for w in job.warnings),
          "实际 = {!r}".format(job.warnings))
    check("标点碎片**没进**导出",
          not any(s.orig.strip() in ("。", "”") for s in out))


def part_c() -> None:
    section("C. 行为：没译文的句子**不合成**（不拿原文去念）+ 字幕不错位")
    import numpy as np

    from wdnapps_audio_chat.cards.qwen3_asr.dub import (
        DubEngine,
        DubJob,
        DubSentence,
    )

    # ⚠️ **把宿主的 TTS 桥接层换掉** —— 本脚本不占 NPU。
    import app.core.audio.tts_bridge as bridge

    spoken: list = []

    def _fake_synth(text="", language="auto", speaker="", ref_speaker="",
                    volume=0.5, first_window_frames=0, busy_wait_sec=90.0,
                    stats=None):
        spoken.append(text)
        # 0.4 s 的静音当"音频"
        if stats is not None:
            # ⚠️ **要跟宿主 ``synthesize_pcm`` 的 ``stats`` 口径一致**
            # （2026-12-01 加的逐句计时）：``retries`` / ``waited_sec`` /
            # ``infer_sec`` ⇒ 假实现也得填，否则调用方的汇总会拿到 0。
            stats["retries"] = 0
            stats["waited_sec"] = 0.0
            stats["infer_sec"] = 0.4
        return (np.zeros(int(24000 * 0.4), dtype="<f4").tobytes(), 24000)

    real = bridge.synthesize_pcm
    bridge.synthesize_pcm = _fake_synth
    try:
        eng = DubEngine()
        job = DubJob(id="t-2", kind="video", source_path="/tmp/x.mp4",
                     source_name="x.mp4", target_lang="en", source_lang="Chinese")
        sents = [
            DubSentence(orig="你好，世界。", trans="Hello, world.",
                        start_sec=0.0, end_sec=2.0, status="done"),
            # 没翻出来 ⇒ 译文清空
            DubSentence(orig="呃，他这个有个副总裁呢。", trans="",
                        start_sec=2.0, end_sec=4.0, status="failed"),
            DubSentence(orig="下一句。", trans="Next sentence.",
                        start_sec=4.0, end_sec=6.0, status="done"),
        ]
        pcm, sr, placements = eng._synthesize(
            job, sents, align=True, origin_sec=0.0)
    finally:
        bridge.synthesize_pcm = real

    check("TTS **只**念了两句有译文的",
          spoken == ["Hello, world.", "Next sentence."],
          "实际 = {!r}".format(spoken))
    check("没译文的句子**没有**拿原文去念",
          not any("副总裁" in t for t in spoken))
    check("placements 与 sentences **一一对应**（字幕不错位）",
          len(placements) == len(sents),
          "实际 = {} vs {}".format(len(placements), len(sents)))
    if len(placements) == len(sents):
        check("没译文那句的落位是**原句起点**",
              abs(placements[1][0] - 2.0) < 1e-6,
              "实际 = {!r}".format(placements[1]))
        check("没译文那句的译文时长是 0（不占音轨）",
              abs(placements[1][1] - placements[1][2]) < 1e-9,
              "实际 = {!r}".format(placements[1]))


def part_d() -> None:
    section("D. 源码级护栏（老写法不许回来）")
    dub_src = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "qwen3_asr"
               / "dub.py").read_text(encoding="utf-8")
    # ⚠️ **代码里**不许再出现 `s.trans or s.orig`（注释里说明历史可以）。
    code_lines = [ln.split("#")[0] for ln in dub_src.splitlines()]
    check("代码里没有「拿原文冒充译文」的老写法",
          not any("s.trans or s.orig" in ln for ln in code_lines))
    check("判定函数在（导出侧有统一口径）",
          "def _is_real_translation(" in dub_src)
    check("导出侧把失败句标成「没翻出来」",
          "没翻出来" in dub_src)

    js = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "qwen3_asr" /
          "static" / "app.js").read_text(encoding="utf-8")
    check("前端把「没翻出来」标出来",
          "（未翻译）" in js)
    check("前端数了「有几句没翻出来」",
          "没翻出来" in js)


def main() -> int:
    print("=" * 66)
    print("回归：配音导出不许拿「原文」冒充「译文」")
    print("=" * 66)
    part_a()
    part_b()
    part_c()
    part_d()
    print("\n" + "=" * 66)
    if _FAIL:
        print("\033[31m{} 条失败\033[0m / 共 {} 条".format(len(_FAIL), _OK + len(_FAIL)))
        for name in _FAIL:
            print("  - {}".format(name))
        return 1
    print("\033[32m全部通过\033[0m  {} 条断言".format(_OK))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
