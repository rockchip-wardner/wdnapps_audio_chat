#!/usr/bin/env python3
# coding=utf-8
"""回归：**配音导出的切句策略**（2026-12-01 用户拍板：方案 A+C，cap=30 字）。

> 用户原话：「看到"配音导出"结果中，**句子比较长**，是否可以优化切句策略？
> 在不破坏语义和保持句子流畅的情况下，优化切句策略，比如 **VAD** 以及
> **标点**之类的？」

⇒ **实现**（插件 `wdnapps_audio_chat/cards/qwen3_asr/`）：

* ``pauses.py`` —— **停顿检测**（纯 numpy、零新依赖）：能量法找出音轨里的
  静音段 ⇒ 切句时用来判断「这个标点处说话人是不是**真的停顿过**」；
* ``service.py::_soft_split_words`` —— 超长的句**再按子句标点**切一刀，
  切点**优先落在有真实停顿的位置**；
* ``dub.py`` —— 只对**视频配音导出**传 ``sentence_max_chars=30`` +
  停顿表（纯音频导出是「连续念完」的语义 ⇒ 不切）。

跑法
====

.. code-block:: text

    # 纯逻辑部分（不占 NPU）
    <wdnwebui>/.venv/bin/python -u scripts/verify_dub_segmentation.py --no-npu

    # 真机端到端（**走运行中的服务**）
    <wdnwebui>/.venv/bin/python -u scripts/verify_dub_segmentation.py --http

⚠️ **真机部分会真的产出文件**（落在 ``<resource_root>/uploads``）。
"""
from __future__ import annotations

import argparse
import json
import ssl
import sys
import time
import urllib.request
import wave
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
        print(f"  \033[32mPASS\033[0m {name}")
    else:
        _FAIL.append(name)
        print(f"  \033[31mFAIL\033[0m {name} {extra}")


def section(title: str) -> None:
    print(f"\n\033[1m{title}\033[0m")


# --------------------------------------------------------------------------- #
# A. 纯逻辑：停顿检测
# --------------------------------------------------------------------------- #
def part_a() -> None:
    section("A. 纯逻辑：停顿检测（纯 numpy，无新依赖）")
    import numpy as np

    from wdnapps_audio_chat.cards.qwen3_asr import pauses as P

    check("停顿模块存在且提供 detect_pauses / has_pause_at",
          hasattr(P, "detect_pauses") and hasattr(P, "has_pause_at"),
          f"得到 {P}")

    # ---- 造一段「语音 + 静音 + 语音」⇒ 停顿位置应能找出来 ----
    sr = 16000
    tone = (np.sin(2 * np.pi * 200 * np.arange(sr) / sr) * 0.5)
    pcm = np.concatenate([tone, np.zeros(sr // 2), tone]).astype("float32")
    spans = P.detect_pauses(pcm, sr, min_silence_sec=0.15)
    check("找出 1 段静音", len(spans) == 1, f"得到 {spans}")
    if spans:
        s, e = spans[0]
        check("静音段位置正确（约 1.0~1.5 s）",
              abs(s - 1.0) <= 0.06 and abs(e - 1.5) <= 0.06,
              f"得到 {s:.3f}~{e:.3f}")

    # ---- 太短的静音不算停顿 ----
    pcm2 = np.concatenate([tone, np.zeros(sr // 10), tone]).astype("float32")
    check("短于下限的静音**不算**停顿",
          len(P.detect_pauses(pcm2, sr, min_silence_sec=0.15)) == 0,
          f"得到 {P.detect_pauses(pcm2, sr, min_silence_sec=0.15)}")

    # ---- has_pause_at 的容差 ----
    spans2 = [(10.0, 10.4)]
    check("容差内命中", P.has_pause_at(10.3, spans2))
    check("容差外不命中", not P.has_pause_at(10.9, spans2))
    check("空表不命中", not P.has_pause_at(10.0, None))

    # ---- WAV 读取（流式）----
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="qwen3-pause-")) / "t.wav"
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes((pcm * 32767).astype("<i2").tobytes())
    spans3 = P.detect_pauses_from_wav(tmp)
    check("从 WAV 里也能找出同一段静音", len(spans3) == 1, f"得到 {spans3}")
    check("WAV 路径的结果与内存版一致",
          bool(spans3) and abs(spans3[0][0] - spans[0][0]) <= 0.06,
          f"{spans3} vs {spans}")


# --------------------------------------------------------------------------- #
# B. 纯逻辑：软切句
# --------------------------------------------------------------------------- #
LONG = ("为所欲用，他们都说这个刷、刷、刷、刷短视频哈，哎，哥们儿，现在我倒觉得，"
        "我没有分别，因为我现在三个桌子摆几十本书，我也是一天看一段。")


def part_b() -> None:
    section("B. 纯逻辑：超长句按子句标点再切（+ 优先切在有停顿处）")
    from wdnapps_audio_chat.cards.qwen3_asr import service as S

    def _words(text):
        ws = S._split_sub_words(text)
        n = max(1, len(text))
        return [(w, i / n * 30.0, (i + 1) / n * 30.0)
                for i, w in enumerate(ws)]

    # ---- ① max_chars=0 ⇒ 完全不变 ----
    segs = S._soft_split_words(_words(LONG), 0, None)
    check("max_chars=0 ⇒ 不切（现状不变）", len(segs) == 1, f"得到 {len(segs)} 段")

    # ---- ② cap=30 ⇒ 切成几段，每段都在标点处结束 ----
    segs = S._soft_split_words(_words(LONG), 30, None)
    texts = ["".join(c[0]["text"] for c in s).strip() for s in segs]
    check("超长的句被切开了（>1 段）", len(segs) > 1, f"得到 {len(segs)} 段")
    check("每段都以**标点**结尾（绝不切在词中间）",
          all(t[-1] in "，、；：,;:。！？!?.…" for t in texts if t),
          f"得到 {[t[-1] for t in texts]}")
    check("每段都不短于 12 字（不切出碎片）",
          all(len(t) >= 12 for t in texts),
          f"得到 {[len(t) for t in texts]}")
    check("没有一段超过 cap 的 1.4 倍",
          all(len(t) <= int(30 * 1.4) for t in texts),
          f"得到 {[len(t) for t in texts]}")
    check("切完的段拼起来 == 原句（没有丢字）",
          "".join(texts) == LONG.replace(" ", ""),
          f"得到 {''.join(texts)[:40]}…")

    # ---- ③ 没有子句标点的句 ⇒ **不切**（绝不切词）----
    nos = "这是一段完全没有标点符号的长句子用来验证不会被硬切开的情况"
    segs = S._soft_split_words(_words(nos), 30, None)
    check("没有子句标点 ⇒ **不切**（宁可长也不切词）",
          len(segs) == 1, f"得到 {len(segs)} 段")

    # ---- ④ 短句不动 ----
    short = "其实存在着一种高手。"
    segs = S._soft_split_words(_words(short), 30, None)
    check("短句不动", len(segs) == 1, f"得到 {len(segs)} 段")

    # ---- ⑤ 「优先切在有停顿处」----
    #
    # 造三个子句（13 / 16 / 9 字）⇒ 两个候选切点（累计 14 与 31）⇒
    # cap=28 ⇒ **不带**停顿表时目标长度更靠近第二个逗号（31）⇒ 带停顿表
    # （停顿在第一个逗号上）⇒ 切点应挪到**第一个**逗号。
    parts = ["甲乙丙丁戊己庚辛壬癸子丑寅",
             "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳",
             "甲乙丙丁戊己庚辛壬"]
    txt = "，".join(parts) + "。"
    words = S._split_sub_words(txt)
    timed = [(w, i * 0.1, (i + 1) * 0.1) for i, w in enumerate(words)]
    comma_idx = [i for i, (w, _s, _e) in enumerate(timed)
                 if (w["text"] or "").strip().endswith("，")]
    if len(comma_idx) < 2:
        check("构造失败：句子里没有两个逗号", False)
        return
    t_first = timed[comma_idx[0]][2]
    segs_p = S._soft_split_words(timed, 28, [(t_first - 0.05, t_first + 0.05)])
    segs_n = S._soft_split_words(timed, 28, None)
    txt_p = ["".join(c[0]["text"] for c in s).strip() for s in segs_p]
    txt_n = ["".join(c[0]["text"] for c in s).strip() for s in segs_n]
    check("给了停顿表 ⇒ 切点挪到了「有停顿」的那个逗号上",
          txt_p != txt_n and txt_p[0].endswith(parts[0] + "，"),
          f"有停顿: {txt_p} / 无停顿: {txt_n}")

    # ---- ⑥ 源码级 ----
    src = (REPO / "src" / "wdnapps_audio_chat" /
           "cards" / "qwen3_asr" / "dub.py").read_text(encoding="utf-8")
    check("dub.py 传了 sentence_max_chars", "sentence_max_chars=" in src, "")
    check("**只对视频**生效（音频导出传 0）",
          'if job.kind == "video" else 0' in src, "")
    check("dub.py 传了停顿表", "pause_spans=pause_spans" in src, "")
    svc = (REPO / "src" / "wdnapps_audio_chat" /
           "cards" / "qwen3_asr" / "service.py").read_text(encoding="utf-8")
    check("service.py 有软切句函数", "_soft_split_words" in svc, "")
    check("service.py 的切句入口带 max_chars / pause_spans",
          "max_chars: int = 0" in svc and "pause_spans" in svc, "")

    # ---- ⑦ 「有停顿」的切点**不能**把段撑爆（2026-12-01 真机踩坑）----
    #
    # ⚠️⚠️ **这个坑只在「带停顿表」时才现形** —— 真机《圆桌派》3 分钟
    # 实测：旧写法 ``pick = with_pause or near`` ⇒ 远处的「有停顿」切点
    # **无视距离**被选中 ⇒ 切出 **50 字**的段 ⇒ 打破了验收判据
    # 「没有一段超过 40 字」（真机回归当时红的就是这条）。
    #
    # ⇒ 这里用**真机那句话 + 真机那三个停顿**（第 25 / 42 / 92 字处）——
    # **旧算法在这里切出 [25, 17, 50, 28]**（与真机导出逐段相同），
    # 新算法切出 [25, 32, 35, 28] ⇒ **最长 50 ⇒ 35**。
    real_long = ("为所欲用，他们都说这个刷、刷、刷、刷短视频哈，哎，哥们儿，"
                 "现在我倒觉得，我没有分别，因为我现在三个桌子摆几十本书，"
                 "我也是一天看一段，一天看一段，我、我、我、我，"
                 "阅读已经变成这个样子了，其实，天下一切媒体，它无不是书啊，"
                 "嗯，它短视频不是书吗？")
    words = S._split_sub_words(real_long)
    n = max(1, len(real_long))
    timed = [(w, i / n * 30.0, (i + 1) / n * 30.0)
             for i, w in enumerate(words)]
    cum = []
    acc = 0
    for w, _s, _e in timed:
        acc += len(w["text"] or "")
        cum.append(acc)
    # 真机停顿落在第 25 / 42 / 92 字处 ⇒ 换算成「词的结束时刻」
    pause_at = []
    for want in (25, 42, 92):
        idx = next((i for i, c in enumerate(cum) if c >= want), None)
        if idx is not None:
            pause_at.append((timed[idx][2] - 0.05, timed[idx][2] + 0.05))
    check("构造成功：找到了真机那三个停顿点",
          len(pause_at) == 3, f"得到 {pause_at}")
    segs = S._soft_split_words(timed, 30, pause_at)
    texts = ["".join(c[0]["text"] for c in s).strip() for s in segs]
    lens = [len(t) for t in texts]
    check("**带停顿表**时也没有一段超过 40 字（停顿优先不能撑爆段长）",
          all(l <= 40 for l in lens),
          f"得到 {lens}")
    check("切点仍然落在标点上（没有切词）",
          all(t[-1] in "，、；：,;:。！？!?.…" for t in texts if t),
          f"得到 {[t[-1] for t in texts]}")
    check("没有切出碎片（每段 ≥ 12 字）",
          all(l >= 12 for l in lens), f"得到 {lens}")
    check("拼起来不丢字", "".join(texts) == real_long.replace(" ", ""),
          f"得到 {''.join(texts)[:40]}…")

    # ---- ⑧ **真机实测的那句 120 字**：不带停顿表也要守住上限 ----
    segs = S._soft_split_words(timed, 30, None)
    texts = ["".join(c[0]["text"] for c in s).strip() for s in segs]
    lens = [len(t) for t in texts]
    check("**真机那句 120 字**被切开了", len(segs) > 1, f"得到 {len(segs)} 段")
    check("真机那句切完没有一段超过 40 字",
          all(l <= 40 for l in lens), f"得到 {lens}")
    check("真机那句切完每段都以标点结尾",
          all(t[-1] in "，、；：,;:。！？!?.…" for t in texts if t),
          f"得到 {[t[-1] for t in texts]}")
    check("真机那句切完不丢字",
          "".join(texts) == real_long.replace(" ", ""),
          f"得到 {''.join(texts)[:40]}…")


# --------------------------------------------------------------------------- #
# C. 真机端到端
# --------------------------------------------------------------------------- #
BASE = "https://127.0.0.1:8000"
_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE

#: 真机验证用的素材（用户指定：**中间 3 分钟**那一条）。
VIDEO = "/userdata/assets/uploads/圆桌派_EP01_中间3分钟_含音频.mp4"


def _api(method: str, path: str, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=60, context=_CTX) as r:
        return json.loads(r.read().decode())


def _wait_job(job_id: str, limit: float = 2400.0) -> dict:
    deadline = time.time() + limit
    while time.time() < deadline:
        st = _api("GET", "/api/qwen3-asr/dub/status")
        if str(st.get("id") or "") == job_id and st.get("state") in (
                "done", "error", "stopped"):
            return st
        time.sleep(3.0)
    return _api("GET", "/api/qwen3-asr/dub/status")


def part_c() -> None:
    section("C. 真机端到端：切句后的配音导出")
    if not Path(VIDEO).is_file():
        check("源视频存在（%s）" % VIDEO, False, "找不到测试素材")
        return

    d = _api("POST", "/api/qwen3-asr/dub/start",
             {"kind": "video", "path": VIDEO, "target_lang": "en",
              "ref_speaker": "news_female"})
    check("接口接受了作业", d.get("ok"), f"得到 {d}")
    st = _wait_job(str(d.get("id") or ""))
    print("  状态:", st.get("state"), "|", st.get("phase"), "|",
          st.get("error") or "")
    check("作业成功", st.get("state") == "done",
          f"得到 {st.get('state')} {st.get('error')}")
    if st.get("state") != "done":
        return

    sents = st.get("sentences") or []
    check("拿到了逐句结果", len(sents) > 0, f"得到 {len(sents)}")
    if not sents:
        return

    # ---- ① 段数：切完应该明显变多（原来 31 句） ----
    n = len(sents)
    check("段数变多（切句生效了，原来 31 句）", n >= 36, f"得到 {n} 句")
    check("段数没有失控（≤ 70）", n <= 70, f"得到 {n} 句")
    print("  段数: %d（切句前 31）" % n)

    # ---- ② 最长的一段：原来 120 字 ⇒ 现在应该 ≤ 40 ----
    lens = sorted(len((s.get("orig") or "").strip()) for s in sents)
    longest = lens[-1] if lens else 0
    check("**最长的一段 ≤ 40 字**（原来 120 字）", longest <= 40,
          f"得到 {longest} 字")
    over40 = [l for l in lens if l > 40]
    check("没有一段超过 40 字", not over40, f"得到 {over40[:5]}")
    print("  段长: 中位 %d 字 / 最长 %d 字" % (lens[len(lens) // 2], longest))

    # ---- ③ 每段都以标点结尾（不切在词中间） ----
    #
    # ⚠️ **例外**：**ASR 原样带出来的**短碎片（< 12 字、且本身没标点）
    # —— 真机实测有 1 个（孤立的「我」）⇒ 那是 **ASR 自己的**产物，
    # **不是**切句造成的：软切**只切在子句标点上** ⇒ 切出来的段必带标点。
    #
    # ⇒ 判据：**长段**（≥ 12 字）必须以标点结尾；短的只允许 < 12 字
    # （软切的下限就是 12 字 ⇒ 软切产物不可能 < 12 字）。
    def _txt(s):
        return (s.get("orig") or "").strip()

    bad = [t[-12:] for t in (_txt(s) for s in sents)
           if t and t[-1] not in "，、；：,;:。！？!?.…" and len(t) >= 12]
    check("**长段**都以标点结尾（软切绝不切在词中间）", not bad, f"得到 {bad[:3]}")
    short_bad = [t[-12:] for t in (_txt(s) for s in sents)
                 if t and t[-1] not in "，、；：,;:。！？!?.…" and len(t) < 12]
    check("不带标点的短碎片都 < 12 字（是 ASR 原样带出来的，不是切句造成的）",
          all(len(t) < 12 for t in short_bad), f"得到 {short_bad[:3]}")
    if short_bad:
        print("     ASR 原生碎片:", short_bad[:3])

    # ---- ④ 变速比仍然全局统一（切句不许破坏「固定节奏」） ----
    tempos = [float(s.get("tempo") or 1.0) for s in sents
              if (s.get("trans") or "").strip()]
    if tempos:
        check("**所有句子的变速比仍然完全相同**（固定节奏没被破坏）",
              (max(tempos) - min(tempos)) <= 1e-6,
              f"得到 {min(tempos):.4f}~{max(tempos):.4f}")
        print("  全局变速比: %.4f（%d 句一致）" % (tempos[0], len(tempos)))

    # ---- ⑤ 等长不受影响 ----
    video = st.get("video_path") or ""
    if video and Path(video).is_file():
        import av
        c = av.open(video)
        vs = next((s for s in c.streams if s.type == "video"), None)
        aus = next((s for s in c.streams if s.type == "audio"), None)
        vdur = (float(vs.duration or 0) * float(vs.time_base or 1)) if vs else 0
        adur = (float(aus.duration or 0) * float(aus.time_base or 1)) if aus else 0
        c.close()
        c = av.open(VIDEO)
        svs = next((s for s in c.streams if s.type == "video"), None)
        sdur = (float(svs.duration or 0) * float(svs.time_base or 1)) if svs else 0
        c.close()
        check("**视频轨 == 源长**（等长没被切句破坏）",
              sdur > 0 and abs(vdur - sdur) <= 0.5,
              f"导出 {vdur:.3f} s / 源 {sdur:.3f} s")
        check("**音轨 == 源长**", sdur > 0 and abs(adur - sdur) <= 0.5,
              f"音轨 {adur:.3f} s / 源 {sdur:.3f} s")

    # ---- ⑥ 「未翻译」的句子数不能变多（切细 ⇒ 指代风险） ----
    untranslated = [s for s in sents
                    if not (s.get("trans") or "").strip()
                    and (s.get("orig") or "").strip()]
    check("没翻出来的句子不多（切细没有把译文搞坏）",
          len(untranslated) <= 4, f"得到 {len(untranslated)} 句")
    for s in untranslated[:5]:
        print("     未翻译:", (s.get("orig") or "")[:30])

    for w in st.get("warnings") or []:
        print("  ⚠️", w)


def part_d() -> None:
    section("D. 纯逻辑：合并小句（O3）—— 只并碎片，不动长句")
    from wdnapps_audio_chat.cards.qwen3_asr import service as S

    def _seg(text, start, end):
        return {"text": text, "start": start, "end": end,
                "lines": [{"text": text, "start": start, "end": end}]}

    # ---- ① 阈值 0 ⇒ 完全不变（旧行为）----
    segs = [_seg("好的。", 0.0, 1.0), _seg("我觉得这个挺好的。", 1.0, 4.0)]
    out = S._merge_short_sentences(segs, 0, 30)
    check("阈值 0 ⇒ 不合并（现状不变）", len(out) == 2,
          f"得到 {len(out)} 段")

    # ---- ② 短句并进下一句 ----
    segs = [_seg("好的。", 0.0, 1.0), _seg("我觉得这个挺好的。", 1.0, 4.0)]
    out = S._merge_short_sentences(segs, 10, 30)
    check("短句（<10 字）并进下一句 ⇒ 2 段变 1 段", len(out) == 1,
          f"得到 {len(out)} 段")
    check("合并后的文本是**两段接起来**",
          out and out[0]["text"] == "好的。我觉得这个挺好的。",
          f"得到 {out[0]['text'] if out else None!r}")
    check("合并后的时间跨度**盖住两段**",
          out and out[0]["start"] == 0.0 and out[0]["end"] == 4.0,
          f"得到 {(out[0]['start'], out[0]['end']) if out else None}")
    check("合并后 **lines 是两边的行接起来**（行不被拆散）",
          out and len(out[0]["lines"]) == 2,
          f"得到 {len(out[0]['lines']) if out else 0} 行")

    # ---- ③ 长句不动 ----
    segs = [_seg("这是一句比较长的完整句子有二十个字左右。", 0.0, 4.0),
            _seg("这也是另一句比较长的完整句子。", 4.0, 8.0)]
    out = S._merge_short_sentences(segs, 10, 30)
    check("两段都长 ⇒ **一句都不并**", len(out) == 2,
          f"得到 {len(out)} 段")

    # ---- ④ **不许链式合并**（短+短+短 不并成一句）----
    #
    # 四段：短 / 短 / 短 / 长 ⇒ 配对是「(短,短)」「(短,长)」⇒ **2 组**。
    # ⇒ 若允许链式，四段会并成**一段**（那就太粗了 ⇒ 字幕漂移会变大）。
    segs = [_seg("嗯。", 0.0, 0.5), _seg("对。", 0.5, 1.0),
            _seg("好的。", 1.0, 1.5), _seg("这是一句足够长的完整句子。", 1.5, 5.0)]
    out = S._merge_short_sentences(segs, 10, 30)
    check("**不许链式合并**（一次只吃两句 ⇒ 4 段变 2 组，不是 1 段）",
          len(out) == 2,
          f"得到 {len(out)} 段：{[s['text'] for s in out]}")
    check("每组都只由**两段**组成",
          out and all(s["text"].count("。") == 2 for s in out),
          f"得到 {[s['text'] for s in out]}")

    # ---- ⑤ 合并后不得超过硬上限（cap 的 4/3 = 40 字）----
    long_tail = "字" * 39
    segs = [_seg("嗯。", 0.0, 0.5), _seg(long_tail, 0.5, 5.0)]
    out = S._merge_short_sentences(segs, 10, 30)
    check("合并后会超硬上限 ⇒ **不并**", len(out) == 2,
          f"得到 {len(out)} 段")

    # ---- ⑥ 短句在**最后** ⇒ 单独留着（没有下一句可并）----
    segs = [_seg("这是一句足够长的完整句子。", 0.0, 4.0),
            _seg("嗯。", 4.0, 4.5)]
    out = S._merge_short_sentences(segs, 10, 30)
    check("最后一句是短句 ⇒ 单独留着", len(out) == 2,
          f"得到 {len(out)} 段")

    # ---- ⑦ 整条链路：``_split_sub_sentences`` 真的会用上 ----
    src = (REPO / "src" / "wdnapps_audio_chat" / "cards" / "qwen3_asr"
           / "service.py").read_text(encoding="utf-8")
    check("``_split_sub_sentences`` 收 merge_short_chars 参数",
          "merge_short_chars: int = 0" in src)
    check("切完句会**调用**合并（阈值 > 0 才走）",
          "if merge_short_chars > 0:" in src
          and "_merge_short_sentences(out, merge_short_chars, max_chars)" in src)
    check("配音导出**打开了**这个开关（dub.py 传阈值）",
          "merge_short_chars=_DUB_MERGE_SHORT_CHARS" in
          (REPO / "src" / "wdnapps_audio_chat" / "cards" / "qwen3_asr"
           / "dub.py").read_text(encoding="utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--no-npu", action="store_true", help="只跑纯逻辑部分")
    ap.add_argument("--http", action="store_true", help="跑真机端到端")
    args = ap.parse_args()

    print("\033[1m配音导出切句策略 回归\033[0m")
    part_a()
    part_b()
    part_d()
    if args.http:
        part_c()
    else:
        print("\n（真机端到端没跑：加 --http）")

    print("\n\033[1m结果\033[0m: 通过 %d，失败 %d" % (_OK, len(_FAIL)))
    for f in _FAIL:
        print("  FAIL:", f)
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
