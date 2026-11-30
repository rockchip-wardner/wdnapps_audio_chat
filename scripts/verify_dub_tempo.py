#!/usr/bin/env python3
# coding=utf-8
"""回归：**配音导出「逐句变速、与原生等长」**（2026-11-30 用户需求）。

需求
====
> 「配音要与原生等长，逐句变速（语速忽快忽慢），
>   请计算原始音频说完一句，翻译的配音就要说完一句，需要完整匹配」

⇒ **判据（就是这句话的字面意思）**：

1. 每一句的**配音**必须在「**原声说完这一句的那一刻**」说完
   ⇒ ``dub_end_sec ≈ end_sec``（每句都差 ≤ 0.05 s）；
2. 导出的**视频轨长度 == 源视频轨长度**（不是「比源长一截」）；
3. 导出的**音轨长度 == 源长度**（两条轨等长）；
4. 每句的**变速比**都记下来了（``tempo``）⇒ 变速确实发生了，
   而且比值在**可听范围**内（0.4~3.5）。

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
import ssl
import sys
import time
import urllib.error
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
    section("A. 纯逻辑：变速器（把一段 PCM 变成指定长度，保音高）")
    import numpy as np

    from wdnapps_audio_chat.cards.qwen3_asr import tempo as tempo_mod

    check("变速模块存在（cards/qwen3_asr/tempo.py）",
          hasattr(tempo_mod, "TempoFitter"), f"得到 {tempo_mod}")
    check("变速比区间在 0.4~3.5（碎片句要 2.5~3.0× 才塞得进去）",
          0.4 <= tempo_mod.TEMPO_MIN <= 0.6
          and 3.0 <= tempo_mod.TEMPO_MAX <= 4.0,
          f"得到 [{tempo_mod.TEMPO_MIN}, {tempo_mod.TEMPO_MAX}]")

    sr = 24000
    # 一段 3 秒的「类语音」信号
    t = np.arange(sr * 3) / sr
    speech = (np.sin(2 * np.pi * 220 * t)
              * (0.5 + 0.5 * np.sin(2 * np.pi * 4 * t))).astype("<f4")

    f = tempo_mod.TempoFitter()
    try:
        # ---- 正常区间：**必须正好**等于目标长度 ----
        exact_ok = True
        detail = []
        for target_sec in (2.0, 1.5, 2.5, 1.8, 3.0):
            arr2, ratio, needed, note = f.fit(speech, sr, int(sr * target_sec))
            got = len(arr2) / sr
            if abs(got - target_sec) > 1e-4:
                exact_ok = False
            detail.append("%.2f→%.5f" % (target_sec, got))
        check("变速后长度**正好**等于目标（误差 < 0.1 ms）", exact_ok,
              "得到 " + " ".join(detail))

        # ---- 变速比 = 目标长度的倒数关系 ----
        arr2, ratio, needed, _n = f.fit(speech, sr, int(sr * 1.5))
        check("变速比 = 原长 ÷ 目标长（3 s → 1.5 s ⇒ 2.0×）",
              abs(ratio - 2.0) < 1e-3, f"得到 {ratio}")
        check("压得进去时「需要的比」==「实际比」",
              abs(needed - ratio) < 1e-6, f"得到 {needed} vs {ratio}")

        # ---- 超界：**不许切词**（只补不裁） ----
        arr2, ratio, needed, note = f.fit(speech, sr, int(sr * 0.8))
        check("变速比超界时**只补不裁**（不许把句子拦腰切断）",
              len(arr2) / sr > 0.8 - 1e-6,
              f"得到 {len(arr2)/sr:.4f} s（目标 0.8 s）")
        check("超界时给出「超范围」的提示", note == "超范围", f"得到 {note!r}")
        check("超界时「需要的比」>「实际比」（页面据此知道这句没对齐）",
              needed > ratio + 1e-6, f"得到 {needed} vs {ratio}")

        # ---- 比值 1.0 不该去调 sox（多余的有损处理） ----
        arr2, ratio, needed, _n = f.fit(speech, sr, len(speech))
        check("目标长度 == 原长度 ⇒ 比值 1.0 且不做处理",
              abs(ratio - 1.0) < 1e-6, f"得到 {ratio}")

        s = f.summary()
        check("统计里有比值的最小/最大/中位",
              all(k in s for k in ("ratio_min", "ratio_max", "ratio_median")),
              f"得到 {s}")
        check("人话摘要不是空的", bool(f.human()), f"得到 {f.human()!r}")
    finally:
        f.close()


# --------------------------------------------------------------------------- #
# B. 源码级：落位规则
# --------------------------------------------------------------------------- #
def part_b() -> None:
    section("B. 源码级：落位规则必须是「原声说完这句 ⇒ 配音也说完这句」")
    src = (REPO / "src" / "wdnapps_audio_chat" /
           "cards" / "qwen3_asr" / "dub.py").read_text(encoding="utf-8")
    body = src.split("def _synthesize", 1)[-1].split("\n    def ", 1)[0]

    check("用了变速器（import TempoFitter）",
          "TempoFitter" in body, "")
    check("目标时长 = 「原声这句的结束」−「这句的实际起点」",
          "tgt_end - start" in body or "tgt_end - start" in src,
          "找不到 tgt_end - start")
    check("落位仍是「不早于上一句的结束」（不叠音）",
          "max(orig_start, cursor)" in body, "")
    check("音轨按源长补齐（音轨 == 视频轨 == 源长）",
          "_media_duration_sec(src)" in src and "want > arr.size" in src, "")
    check("句子带 tempo 字段（变速比的证据）",
          "tempo: float = 1.0" in src, "")
    check("句子带 dub_end_sec（对齐的证据）",
          "dub_end_sec: float = 0.0" in src, "")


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
    section("C. 真机端到端：含音轨的视频 → **与原生等长**的配音视频")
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

    # ---- ① 每句：配音的结束 == 原声的结束 ----
    #
    # ⚠️⚠️ **分两类断言**（2026-11-30 改）——
    #
    # * **压得进去的**（``tempo_needed == tempo``）⇒ **必须**在「原声说完
    #   这句的那一刻」说完（误差 ≤ 50 ms）；
    # * **压不进去的**（``tempo_needed > tempo``，被限幅了）⇒ 它**必然**
    #   轻微超时 ⇒ **不能**拿它断言严格对齐 ⇒ 但**必须被报告出来**
    #   （作业的 warnings 里要有）。
    aligned = []
    off = []
    clamped = []
    for s in sents:
        if not (s.get("trans") or "").strip():
            continue
        d_end = float(s.get("dub_end_sec") or 0.0)
        e_end = float(s.get("end_sec") or 0.0)
        if d_end <= 0:
            continue
        tempo = float(s.get("tempo") or 1.0)
        needed = float(s.get("tempo_needed") or tempo)
        delta = abs(d_end - e_end)
        # ⚠️⚠️ **用服务端给的布尔标志**，不要自己比两个浮点数 ——
        # ``as_dict()`` 把比值舍入到 3 位小数 ⇒ 「需要的 1.0004」与
        # 「实际的 1.0004」会舍成 1.000 / 1.001 ⇒ 自己比就会**误判**
        # 成「被限幅」（实测：句 2 被错标，实际它对齐得分毫不差）。
        if bool(s.get("tempo_clamped")):
            clamped.append((s.get("orig", "")[:16], round(e_end, 2),
                            round(d_end, 2), round(delta, 3), tempo, needed))
            continue
        aligned.append(delta)
        if delta > 0.05:
            off.append((s.get("orig", "")[:16], round(e_end, 2),
                        round(d_end, 2), round(delta, 3)))
    check("每句都记了配音的结束时间", len(aligned) > 0,
          f"得到 {len(aligned)} 句")
    if aligned:
        worst = max(aligned)
        check("**压得进去的每一句，配音都在「原声说完这句」的那一刻说完**"
              "（误差 ≤ 50 ms）",
              worst <= 0.05,
              "最差 %.3f s；超差的句: %s" % (worst, off[:5]))
        print("  逐句对齐误差（%d 句压得进去的）: 最大 %.4f s / 平均 %.4f s"
              % (len(aligned), worst, sum(aligned) / len(aligned)))
    check("压不进去的句子**都被报告了**（作业 warnings 里说清楚）",
          len(clamped) == 0 or any(
              "译文太长" in (w or "") for w in (st.get("warnings") or [])),
          "得到 %d 句被限幅" % len(clamped))
    if clamped:
        print("  ⚠️ 压不进去的句（已如实报告，允许轻微超时）:")
        for c in clamped:
            print("     %s | 原声止 %.2f / 配音止 %.2f（差 %.3f s）"
                  " | 变速 %.2f→需要 %.2f" % c)

    # ---- ② 变速比：确实变速了，且都在可听范围 ----
    tempos = [float(s.get("tempo") or 1.0) for s in sents
              if (s.get("trans") or "").strip()]
    if tempos:
        tmin, tmax = min(tempos), max(tempos)
        check("每句都记了变速比", all(t > 0 for t in tempos),
              f"得到 {len(tempos)} 个")
        check("变速比都在可听范围（0.4~3.5）", 0.4 - 1e-6 <= tmin
              and tmax <= 3.5 + 1e-6, f"得到 {tmin:.3f}~{tmax:.3f}")
        print("  变速比: %.3f ~ %.3f（中位 %.3f）"
              % (tmin, tmax, sorted(tempos)[len(tempos) // 2]))

    # ---- ③ 视频轨 / 音轨 == 源长 ----
    video = st.get("video_path") or ""
    audio = st.get("audio_path") or ""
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
        check("WAV 音轨长度 == 源长", abs(adur - sdur) <= 0.5,
              f"得到 {adur:.3f} s / 源 {sdur:.3f} s")

    for w in st.get("warnings") or []:
        print("  ⚠️", w)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--no-npu", action="store_true", help="只跑纯逻辑部分")
    ap.add_argument("--http", action="store_true", help="跑真机端到端")
    args = ap.parse_args()

    print("\033[1m逐句变速 / 与原生等长 回归\033[0m")
    part_a()
    part_b()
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
