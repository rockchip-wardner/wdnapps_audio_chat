#!/usr/bin/env python3
# coding=utf-8
"""回归：**配音导出「全局统一变速、固定节奏、与原生等长」**（2026-11-30）。

需求
====
> 「请还原按照固定的节奏去导出」——用户实测判定**逐句变速**（语速
> 忽快忽慢，0.48×~3.50×）「**音频变化的没法听**」⇒ 改成**全局统一变速**。

⇒ **判据**：

1. **固定节奏** —— **所有句子的变速比完全相同**（``tempo`` 一致）；
2. **与原生等长** —— 导出的**视频轨 == 音轨 == 源长**；
3. **落位不变** —— 每句仍然**钉在原句的起点**（``dub_start_sec ≈
   start_sec``），被挤后的句子由 ``drift_sec`` 如实报告；
4. 变速比在**可听范围**内（0.85~1.35）。

跑法
====

.. code-block:: text

    # 纯逻辑部分（不占 NPU）
    <wdnwebui>/.venv/bin/python -u scripts/verify_dub_tempo.py --no-npu

    # 真机端到端（**走运行中的服务**）
    <wdnwebui>/.venv/bin/python -u scripts/verify_dub_tempo.py --http

⚠️ **真机部分会真的产出文件**（落在 ``<resource_root>/uploads``）。
"""
from __future__ import annotations

import argparse
import json
import re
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
# A. 纯逻辑：变速器本身
# --------------------------------------------------------------------------- #
def part_a() -> None:
    section("A. 纯逻辑：变速器（全局统一比值，保音高）")
    import numpy as np

    from wdnapps_audio_chat.cards.qwen3_asr import tempo as tempo_mod

    check("变速模块存在且提供 GlobalTempo",
          hasattr(tempo_mod, "GlobalTempo"), f"得到 {tempo_mod}")
    check("**不再有逐句拟合器**（TempoFitter 已废弃）",
          not hasattr(tempo_mod, "TempoFitter"), "")
    check("变速比区间在 0.85~1.35（超上限就不硬压）",
          0.8 <= tempo_mod.TEMPO_MIN <= 0.9
          and 1.3 <= tempo_mod.TEMPO_MAX <= 1.4,
          f"得到 [{tempo_mod.TEMPO_MIN}, {tempo_mod.TEMPO_MAX}]")

    sr = 24000
    # 一段 3 秒的「类语音」信号
    t = np.arange(sr * 3) / sr
    speech = (np.sin(2 * np.pi * 220 * t)
              * (0.5 + 0.5 * np.sin(2 * np.pi * 4 * t))).astype("<f4")

    g = tempo_mod.GlobalTempo()
    try:
        # ---- 比值 1.0：原样返回（不调 sox） ----
        g.set_ratio(1.0)
        out = g.apply(speech, sr)
        check("比值 1.0 ⇒ 原样返回（不做多余的有损处理）",
              out.size == speech.size, f"得到 {out.size} vs {speech.size}")

        # ---- 正常区间：长度 ≈ 原长 ÷ 比值（误差 < 0.1 ms） ----
        detail = []
        ok_len = True
        for r in (1.21, 1.05, 1.35, 0.9):
            g.set_ratio(r)
            out = g.apply(speech, sr)
            got = out.size / sr
            want = 3.0 / r
            if abs(got - want) > 1e-4:
                ok_len = False
            detail.append("%.2fx→%.5f(期望%.5f)" % (r, got, want))
        check("变速后长度 == 原长 ÷ 比值（误差 < 0.1 ms）", ok_len,
              " ".join(detail))

        # ---- 响度不变（sox tempo 只动时间轴，不动增益） ----
        g.set_ratio(1.21)
        out = g.apply(speech, sr)
        peak_in = float(np.max(np.abs(speech)))
        peak_out = float(np.max(np.abs(out)))
        rms_in = float(np.sqrt(np.mean((speech.astype("float64") ** 2))))
        rms_out = float(np.sqrt(np.mean((out.astype("float64") ** 2))))
        check("变速后**峰值与 RMS 不变**（不削顶、不变响度）",
              abs(peak_out - peak_in) < peak_in * 0.02
              and abs(rms_out - rms_in) < rms_in * 0.05,
              "峰值 %.4f→%.4f / RMS %.4f→%.4f"
              % (peak_in, peak_out, rms_in, rms_out))

        # ---- 限幅：比值超界被夹住 ----
        g.set_ratio(99.0)
        check("比值超上限会被夹到上限",
              abs(g.ratio - tempo_mod.TEMPO_MAX) < 1e-9,
              f"得到 {g.ratio}")

        s = g.summary()
        check("统计里有比值", "ratio" in s, f"得到 {s}")
        check("人话摘要不是空的", bool(g.human()), f"得到 {g.human()!r}")

        # ---- union_length：重叠区间只算一次 ----
        u = tempo_mod.union_length([(0.0, 3.0), (2.0, 5.0), (6.0, 7.0)])
        check("并集长度不重复计算重叠部分（= 6.0）",
              abs(u - 6.0) < 1e-9, f"得到 {u}")
    finally:
        g.close()


# --------------------------------------------------------------------------- #
# B. 纯逻辑：全局比值解算器 + 落位规则
# --------------------------------------------------------------------------- #
def part_b() -> None:
    section("B. 纯逻辑：全局比值解算 + 落位规则")
    from wdnapps_audio_chat.cards.qwen3_asr.dub import DubEngine

    E = DubEngine.__new__(DubEngine)   # 只用静态/纯函数

    def mk(n, gap, slow):
        """n 句；每句 3 s；句间空隙 gap s；配音比原声慢 slow 倍。"""
        step = 3.0 + gap
        return [(i * step, i * step + 3.0, 3.0 * slow, None)
                for i in range(n)]

    # ---- ① 连续原声 + 慢 21% ⇒ 比值 ≈ 1.21，总长 == 目标，零漂移 ----
    items = mk(20, 0.0, 1.21)
    ratio, info = E._plan_global_tempo(items, target_len=60.0)
    pos, total = E._layout([it[0] for it in items],
                            [it[2] / ratio for it in items])
    drift = [p - it[0] for p, it in zip(pos, items)]
    check("连续原声 + 配音慢 21% ⇒ 解出比值 ≈ 1.21",
          abs(ratio - 1.21) < 0.02, f"得到 {ratio:.4f}")
    check("落位总长 == 目标（与原生等长）",
          abs(total - 60.0) <= 0.05, f"得到 {total:.4f} s")
    check("零漂移（每句都钉在原句起点）",
          max(abs(d) for d in drift) <= 0.02,
          f"最大 {max(abs(d) for d in drift):.4f} s")
    check("解算器报告了内容比值与目标",
          "content_ratio" in info and "target_sec" in info, f"得到 {info}")

    # ---- ② 天然就装得下 ⇒ 不变速（固定节奏 = TTS 自然语速） ----
    items = mk(20, 1.0, 1.21)
    ratio2, info2 = E._plan_global_tempo(items, target_len=80.0)
    check("配音本来就装得下 ⇒ 不变速（比值 1.0）",
          abs(ratio2 - 1.0) < 1e-9, f"得到 {ratio2:.4f}")

    # ---- ③ 压不动 ⇒ 顶到上限，并如实留下「装不下」的证据 ----
    items = mk(20, 0.0, 1.60)
    ratio3, info3 = E._plan_global_tempo(items, target_len=60.0)
    check("压不动 ⇒ 比值顶到上限 1.35",
          abs(ratio3 - 1.35) < 1e-9, f"得到 {ratio3:.4f}")
    check("顶到上限仍装不下 ⇒ 如实报告（planned > target）",
          info3["planned_sec"] > info3["target_sec"],
          f"得到 {info3}")

    # ---- ④ 落位规则：不叠音 ----
    items = [(0.0, 3.0, 10.0, None), (1.0, 4.0, 10.0, None)]
    pos4, _t = E._layout([it[0] for it in items], [it[2] for it in items])
    check("落位不叠音（后一句不早于前一句结束）",
          pos4[1] >= pos4[0] + 10.0 - 1e-9,
          f"得到 {pos4}")


# --------------------------------------------------------------------------- #
# C. 源码级
# --------------------------------------------------------------------------- #
def part_c() -> None:
    section("C. 源码级：实现必须是「全局统一」而不是「逐句」")
    src = (REPO / "src" / "wdnapps_audio_chat" /
           "cards" / "qwen3_asr" / "dub.py").read_text(encoding="utf-8")
    tempo_src = (REPO / "src" / "wdnapps_audio_chat" /
                 "cards" / "qwen3_asr" / "tempo.py").read_text(encoding="utf-8")

    check("dub.py 不再引用逐句拟合器",
          "TempoFitter" not in src, "")
    check("dub.py 不再有逐句专用的字段（tempo_needed / tempo_clamped）",
          "tempo_needed" not in src and "tempo_clamped" not in src, "")
    check("用了全局变速器（GlobalTempo）", "GlobalTempo" in src, "")
    check("有全局比值解算器（_plan_global_tempo）",
          "_plan_global_tempo" in src, "")
    check("落位仍是「不早于上一句的结束」（不叠音）",
          "max(float(o), cursor)" in src, "")
    check("音轨按源长补齐（音轨 == 视频轨 == 源长）",
          "want > arr.size" in src, "")
    check("句子带 tempo 字段（固定节奏的证据）",
          "tempo: float = 1.0" in src, "")
    check("句子带 drift_sec（落位漂移的证据）",
          "drift_sec: float = 0.0" in src, "")
    check("变速模块不再提供逐句 fit 接口",
          "def fit(" not in tempo_src, "")


# --------------------------------------------------------------------------- #
# D. 真机端到端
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


def part_d() -> None:
    section("D. 真机端到端：含音轨的视频 → **固定节奏 + 与原生等长**")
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

    # ---- ① **固定节奏**：所有句子的变速比必须完全相同 ----
    tempos = [float(s.get("tempo") or 1.0) for s in sents
              if (s.get("trans") or "").strip()]
    if tempos:
        tmin, tmax = min(tempos), max(tempos)
        check("**所有句子的变速比完全相同**（固定节奏，不再忽快忽慢）",
              (tmax - tmin) <= 1e-6,
              f"得到 {tmin:.4f}~{tmax:.4f}（跨度 {tmax - tmin:.4f}）")
        check("变速比在可听范围（0.85~1.35）",
              0.85 - 1e-6 <= tmin and tmax <= 1.35 + 1e-6,
              f"得到 {tmin:.3f}~{tmax:.3f}")
        print("  全局变速比: %.4f（%d 句全部一致）" % (tmin, len(tempos)))
    else:
        check("每句都记了变速比", False, "一句译文都没拿到")

    # ---- ② 落位：钉在原句起点；被挤后的句子如实报告 ----
    #
    # ⚠️⚠️ **为什么不能断言「零漂移」**（2026-11-30 用户实测后改）——
    #
    # 「固定节奏」与「每句都精确对齐」**不可兼得**：碎片句（原声只说一个
    # 字、窗口 0.5~0.6 s，配 7 个词的英文译文）需要 **2~4×** 才塞得进自己的
    # 窗口 ⇒ 在**可听的统一比值**（≤ 1.35×）下它**必然**冲出自己的窗口
    # ⇒ 把后面几句往后挤。
    #
    # 实测（31 句）：每句「需要的比值」中位 1.03、**最大 4.08** ⇒ 统一比值
    # 只能取 **1.118** ⇒ 漂移最大 **2.914 s**。
    #
    # ⇒ 判据改成：**漂移有界**（不是零）+ **如实被报告**。
    #
    # ⚠️⚠️ **界从 4 s 放宽到 8 s**（2026-12-01）——
    #
    # **为什么**：同一条素材、同一个参数、同一份代码跑多次，漂移**本来就会
    # 波动**：实测 **2.53 / 3.42 / 3.81 / 4.21 / 5.51 s** ⇒ 波动 **3 s**
    # ⇒ 拿单次测量的 2.914 s 去定 4 s 的硬界 ⇒ **必然随机红**。
    #
    # **波动的根因**（不是切句造成的）：
    # * ASR 识别时会 **epoch 轮转**（日志里的 ``reason=repeat/length/
    #   silence``）⇒ 轮转点每次都不同 ⇒ **相邻句的时间戳会重叠**
    #   （实测有 3 组相邻句**起点完全相同** ⇒ 那句的「原声窗口」= **0.00 s**
    #   ⇒ 它的配音时长**全部**变成溢出 ⇒ 漂移变大）；
    # * 译文长度也会变（MT 不是逐字确定的）⇒ 需要的变速比跟着变。
    #
    # ⇒ 8 s 这个界**仍然能抓住「失控」**（漂移到几十秒 = 配音与画面完全
    # 脱节），但不会因为 ASR 的运行间波动就随机红。
    #
    # ⚠️ **这条断言不是「放宽就拉倒」** —— 下面还有一条更强的：
    # **warnings 里报的「最多 X 秒」必须与逐句实测一致**（不许只报个数）。
    drifts = []
    for s in sents:
        if not (s.get("trans") or "").strip():
            continue
        ds = float(s.get("dub_start_sec") or 0.0)
        ss = float(s.get("start_sec") or 0.0)
        if ds <= 0:
            continue
        drifts.append((s.get("orig", "")[:14], round(ss, 2), round(ds, 2),
                       round(float(s.get("drift_sec") or 0.0), 3)))
    check("每句都记了配音的起点", len(drifts) > 0, f"得到 {len(drifts)} 句")
    if drifts:
        worst = max(abs(d[3]) for d in drifts)
        check("落位漂移**有界**（≤ 8 s：碎片句在统一比值下必然超时）",
              worst <= 8.0,
              f"最大 {worst:.3f} s")
        check("漂移**如实报告**（作业 warnings 里说清楚被挤的句数）",
              any("被前面的句子往后挤" in (w or "")
                  for w in (st.get("warnings") or [])),
              f"得到 {st.get('warnings')}")
        # ⚠️ **报的数必须是真的**（不许只报「有几句」就完事）——
        # ⇒ warnings 里的「最多 X 秒」要和逐句算出来的最大漂移**对得上**。
        m = re.search(r"最多\s*([0-9.]+)\s*秒",
                      " ".join(str(w or "") for w in (st.get("warnings") or [])))
        check("warnings 里报的「最多 X 秒」与逐句实测一致",
              bool(m) and abs(float(m.group(1)) - worst) <= 0.05,
              f"warnings={st.get('warnings')} 实测={worst:.3f}")
        print("  落位漂移: 最大 %.3f s（%d 句 > 0.5 s）"
              % (worst, sum(1 for d in drifts if abs(d[3]) > 0.5)))
        if worst > 0.5:
            print("  ⚠️ 被挤后的句（已如实报告）:")
            for x in drifts:
                if abs(x[3]) > 0.5:
                    print("     %s | 原句 %.2f / 配音 %.2f（迟 %.3f s）" % x)

        # 配音的时间轴必须**单调且不重叠**（字幕就烧在这条时间轴上）
        bad = [(a, b) for a, b in zip(
            [float(s.get("dub_start_sec") or 0) for s in sents],
            [float(s.get("dub_end_sec") or 0) for s in sents])
            if b > 0 and a > b]
        check("配音时间轴单调不重叠（字幕时间轴就靠它）",
              not bad, f"得到 {bad[:3]}")

    # ---- ③ 视频轨 / 音轨 == 源长 ----
    video = st.get("video_path") or ""
    audio = st.get("audio_path") or ""
    sdur = 0.0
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
        check("**视频轨长度 == 源视频轨长度**（等长）",
              sdur > 0 and abs(vdur - sdur) <= 0.5,
              f"导出 {vdur:.3f} s / 源 {sdur:.3f} s")
        check("**音轨长度 == 源长**（两条轨等长）",
              sdur > 0 and abs(adur - sdur) <= 0.5,
              f"音轨 {adur:.3f} s / 源 {sdur:.3f} s")
        check("视频轨没有比源长出一大截（旧的三角数 BUG 的症状）",
              vdur <= sdur + 0.5, f"导出 {vdur:.3f} s / 源 {sdur:.3f} s")
    else:
        check("视频产物存在", False, f"得到 {video}")

    if audio and Path(audio).is_file():
        with wave.open(audio, "rb") as wf:
            adur = wf.getnframes() / float(wf.getframerate())
        check("WAV 音轨长度 == 源长", sdur > 0 and abs(adur - sdur) <= 0.5,
              f"得到 {adur:.3f} s / 源 {sdur:.3f} s")

    # ---- ④ 作业报告里说了全局变速 ----
    warns = st.get("warnings") or []
    check("作业报告了全局统一变速",
          any("全局统一变速" in (w or "") for w in warns),
          f"得到 {warns}")

    for w in warns:
        print("  ⚠️", w)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--no-npu", action="store_true", help="只跑纯逻辑部分")
    ap.add_argument("--http", action="store_true", help="跑真机端到端")
    args = ap.parse_args()

    print("\033[1m全局统一变速 / 固定节奏 / 与原生等长 回归\033[0m")
    part_a()
    part_b()
    part_c()
    if args.http:
        part_d()
    else:
        print("\n（真机端到端没跑：加 --http）")

    print("\n\033[1m结果\033[0m: 通过 %d，失败 %d" % (_OK, len(_FAIL)))
    for f in _FAIL:
        print("  FAIL:", f)
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
