#!/usr/bin/env python3
"""有声书情绪强度优化验证（纯函数单测 + 可选合成级 A/B）。

用法::

    # 只跑纯函数断言（不启动模型）
    .venv/bin/python -B scripts/verify_audiobook_emotion_strength.py

    # 加合成级 A/B（需 higgs-tts running）
    .venv/bin/python -B scripts/verify_audiobook_emotion_strength.py --synth \
        --emotions anger,fear,elation,disgust --modes auto,restrained,natural,exaggerated
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import wave
from pathlib import Path

import numpy as np

_SCRIPTS_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SCRIPTS_DIR.parent
_HOST_ROOT_DEFAULT = "/home/rockchip/.wardner/wdnwebui"


def _bootstrap(host_root: str) -> None:
    for p in (str(_PLUGIN_ROOT / "src"), host_root):
        if p not in sys.path:
            sys.path.insert(0, p)


def _svc(host_root: str):
    _bootstrap(host_root)
    from wdnapps_audio_chat.cards.audiobook import service as svc
    return svc


_FAILED: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        if detail:
            print(f"       {detail}")
        _FAILED.append(label)
    return ok


def pure_checks(svc) -> None:
    print("=== 1. 常量与表 ===")
    check(svc.DEFAULT_PARAMS["expressiveness"] == "auto", "默认 expressiveness = auto")
    check(set(svc.SENTENCE_PROSODIES) == {
        "expressive_high", "expressive_low", "pitch_high", "pitch_low",
        "speed_fast", "speed_slow", "speed_very_fast", "speed_very_slow"}, "SENTENCE_PROSODIES 8 个")
    check(set(svc.INLINE_PROSODIES) == {"pause", "long_pause"}, "INLINE_PROSODIES 2 个")
    check(set(svc.EMOTION_AROUSAL) == set(svc.EMOTIONS), "EMOTION_AROUSAL 覆盖全部 21 个情绪")
    check(svc.EXPRESSIVENESS_PROSODY.get("auto") == "", "auto 档不固定追加 token")

    print("=== 2. prosody_tags 只接受 sentence-level ===")
    check(svc.prosody_tags(["pause"]) == "", "pause 被拒")
    check(svc.prosody_tags(["long_pause"]) == "", "long_pause 被拒")
    check(svc.prosody_tags(["speed_slow", "pause"]) == "<|prosody:speed_slow|>", "混合输入只保留 sentence-level")
    check(svc.prosody_tags(["expressive_low", "speed_slow", "pitch_high"])
          == "<|prosody:expressive_low|><|prosody:speed_slow|>", "上限 2 个")

    print("=== 3. auto 档：high 唤醒自动 expressive_low + 跨句惯性 ===")
    sents = [
        {"speaker": "narrator", "emotion": "anger", "prosody": [], "text": "我很生气。"},
        {"speaker": "narrator", "emotion": "fear", "prosody": ["speed_slow"], "text": "太可怕了。"},
        {"speaker": "narrator", "emotion": "contemplation", "prosody": [], "text": "我想想。"},
    ]
    out = svc.run_text_for_sentences(sents, "auto")
    lines = out.split("\n")
    check(lines[0] == "<|emotion:anger|><|prosody:expressive_low|>我很生气。", "anger -> expressive_low", repr(lines[0]))
    check(lines[1] == "<|emotion:anger|><|prosody:expressive_low|><|prosody:speed_slow|>太可怕了。",
          "相邻 high->high 惯性沿用前句情绪", repr(lines[1]))
    check(lines[2] == "<|emotion:contemplation|>我想想。", "low 唤醒不加 expressive_low", repr(lines[2]))

    print("=== 4. 档位覆盖 ===")
    one = [{"speaker": "narrator", "emotion": "anger", "prosody": [], "text": "x"}]
    check(svc.run_text_for_sentences(one, "natural") == "<|emotion:anger|>x", "natural 旧行为")
    check("<|prosody:expressive_low|>" in svc.run_text_for_sentences(
        [{"speaker": "narrator", "emotion": "contemplation", "prosody": [], "text": "x"}], "restrained"),
        "restrained 强制 expressive_low")
    check("<|prosody:expressive_high|>" in svc.run_text_for_sentences(
        [{"speaker": "narrator", "emotion": "contemplation", "prosody": [], "text": "x"}], "exaggerated"),
        "exaggerated 强制 expressive_high")

    print("=== 5. expressive 不被 prosody 上限挤掉 ===")
    s3 = [{"speaker": "narrator", "emotion": "anger", "prosody": ["expressive_high", "speed_slow"], "text": "x"}]
    check(svc.run_text_for_sentences(s3, "auto")
          == "<|emotion:anger|><|prosody:expressive_low|><|prosody:speed_slow|>x",
          "LLM 选 expressive_high + speed_slow 时档位仍生效")

    print("=== 6. 不同 speaker 不惯性 ===")
    s2 = [{"speaker": "A", "emotion": "anger", "prosody": [], "text": "a"},
          {"speaker": "B", "emotion": "fear", "prosody": [], "text": "b"}]
    o2 = svc.run_text_for_sentences(s2, "auto").split("\n")
    check(o2[1].startswith("<|emotion:fear|>"), "跨说话人不做情绪惯性", repr(o2[1]))

    print("=== 7. _valid_item 过滤 ===")
    _, _, pros, _ = svc._valid_item({"speaker": "narrator", "emotion": "anger",
                                      "prosody": ["pause", "speed_slow", "__bad__"]})
    check(pros == ["speed_slow"], "inline/未知 prosody 被过滤", repr(pros))
    _, _, pros, _ = svc._valid_item({"speaker": "narrator", "emotion": "anger",
                                     "prosody": ["long_pause"]})
    check(pros == [], "long_pause 被过滤", repr(pros))
    _, _, _, st = svc._valid_item({"speaker": "narrator", "emotion": "anger",
                                   "prosody": [], "strength": "weak"})
    check(st == "weak", "strength 保留", repr(st))

    print("=== 8. 不变量 ===")
    ok = True
    for line in out.split("\n"):
        if len(re.findall(r"<\|emotion:[a-z_]+\|>", line)) != 1:
            ok = False
        for tag in re.findall(r"<\|([^|]+)\|>", line):
            if not tag.startswith(("emotion:", "prosody:")):
                ok = False
    check(ok, "每句恰 1 个 emotion token 且无未知标签")
    print(f"   纯函数检查：{len(_FAILED)} 失败")


# ---- 合成级 A/B ----

def _write_wav(path: Path, x: np.ndarray, sr: int) -> None:
    x16 = np.clip(x, -1.0, 1.0)
    x16 = (x16 * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(x16.tobytes())


def _f0_stats(x: np.ndarray, sr: int = 24000, fmin: float = 70.0, fmax: float = 400.0) -> dict:
    frame = int(0.03 * sr)
    hop = int(0.01 * sr)
    if x.size < frame:
        return {}
    f0s = []
    for i in range(0, x.size - frame, hop):
        fr = x[i:i + frame].astype(np.float64)
        if float(np.sqrt((fr ** 2).mean())) < 0.01:
            continue
        fr = fr - fr.mean()
        ac = np.correlate(fr, fr, "full")[frame - 1:]
        denom = float(ac[0])
        if denom <= 1e-12:
            continue
        ac = ac / denom
        lo = max(1, int(sr / fmax))
        hi = min(frame - 1, int(sr / fmin))
        if hi <= lo:
            continue
        k = int(np.argmax(ac[lo:hi])) + lo
        if ac[k] > 0.3:
            f0s.append(sr / k)
    if not f0s:
        return {"voiced": 0}
    arr = np.asarray(f0s)
    return {
        "voiced": int(arr.size),
        "f0_median": round(float(np.median(arr)), 2),
        "f0_std": round(float(arr.std()), 2),
        "f0_p10": round(float(np.percentile(arr, 10)), 2),
        "f0_p90": round(float(np.percentile(arr, 90)), 2),
    }


def _rms_stats(x: np.ndarray, sr: int = 24000) -> dict:
    frame = int(0.02 * sr)
    hop = int(0.01 * sr)
    vals = []
    for i in range(0, x.size - frame, hop):
        fr = x[i:i + frame].astype(np.float64)
        r = float(np.sqrt((fr ** 2).mean()))
        if r > 1e-5:
            vals.append(20.0 * np.log10(r + 1e-12))
    out = {
        "duration_s": round(float(x.size) / sr, 3),
        "peak": round(float(np.abs(x).max()), 4),
    }
    if vals:
        arr = np.asarray(vals)
        out["rms_mean_db"] = round(float(arr.mean()), 2)
        out["rms_p95_p5_db"] = round(float(np.percentile(arr, 95) - np.percentile(arr, 5)), 2)
        out["rms_std_db"] = round(float(arr.std()), 2)
    return out


def _higgs_status_http() -> str:
    """独立进程里不调 svc._higgs_running()（依赖宿主进程内 registry），改走 HTTP。"""
    import ssl
    import urllib.request
    ctx = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen("https://127.0.0.1:8000/api/compute", context=ctx, timeout=15) as r:
            d = json.loads(r.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return f"HTTP 查询失败: {exc}"
    for it in d.get("instances", []):
        if it.get("model_id") == "higgs-tts":
            return f"npu={it.get('npu_index')} {it.get('status')}"
    return "absent"


def _http_json(method: str, url: str, body=None, timeout: float = 60.0):
    import ssl
    import urllib.request
    ctx = ssl._create_unverified_context()
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _http_bytes(url: str, timeout: float = 120.0) -> bytes:
    import ssl
    import urllib.request
    ctx = ssl._create_unverified_context()
    with urllib.request.urlopen(url, context=ctx, timeout=timeout) as r:
        return r.read()


def _wav_bytes_to_pcm(raw: bytes) -> np.ndarray:
    """解析 RIFF/WAVE：支持 PCM16、PCM32、IEEE float32（Higgs 落盘是 float32）。"""
    import struct
    if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise RuntimeError("不是合法 WAV")
    pos = 12
    fmt = None
    data = None
    while pos + 8 <= len(raw):
        cid = raw[pos:pos + 4]
        csz = struct.unpack("<I", raw[pos + 4:pos + 8])[0]
        body = raw[pos + 8:pos + 8 + csz]
        if cid == b"fmt ":
            fmt = body
        elif cid == b"data":
            data = body
        pos += 8 + csz + (csz & 1)
    if fmt is None or data is None:
        raise RuntimeError("WAV 缺少 fmt/data chunk")
    tag, ch, _sr, _br, _ba, bits = struct.unpack("<HHIIHH", fmt[:16])
    if tag == 3 and bits == 32:
        x = np.frombuffer(data[:len(data) // 4 * 4], dtype="<f4").astype(np.float32)
    elif tag == 1 and bits == 16:
        x = np.frombuffer(data[:len(data) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
    elif tag == 1 and bits == 32:
        x = np.frombuffer(data[:len(data) // 4 * 4], dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise RuntimeError(f"unsupported wav tag={tag} bits={bits}")
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return x


def _synth_silent_via_http(text: str, voice: str, timeout_s: float = 180.0) -> np.ndarray:
    """独立进程不能直接驱动 TtsSession（registry 是宿主进程内状态），
    改走宿主 HTTP 单发接口：/api/tts/start -> /api/tts/history -> /api/tts/output。

    ⚠️ 静音保证：play_to="browser" ⇒ TTS service 强制 SDK no_play=True
    （跳过 aplay），且服务端不创建 AplayWriter ⇒ 不碰声卡。
    ⚠️ 不能用 /api/tts/queue/submit：那是同传队列，播放线程会把 PCM 直接
    写进 aplay 播到扬声器（2026-12-22 误触发过一次）。"""
    import time
    import urllib.error
    base = "https://127.0.0.1:8000"
    t0 = time.time()
    deadline = t0 + timeout_s
    body = {"text": text, "ref_speaker": voice, "play_to": "browser",
            "no_play": True, "language": "auto", "volume": 0.5,
            "model_id": "higgs-tts"}
    while True:
        try:
            _http_json("POST", base + "/api/tts/start", body, timeout=30.0)
            break
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")
            except Exception:
                pass
            if exc.code in (500, 503) and ("正在运行" in detail or "正在清理" in detail) \
                    and time.time() < deadline:
                time.sleep(0.5)
                continue
            raise RuntimeError(f"TTS start 失败 HTTP {exc.code}: {detail[:300]}") from exc
    while time.time() < deadline:
        items = _http_json("GET", base + "/api/tts/history").get("items") or []
        for it in reversed(items):
            if (it.get("text") == text and it.get("output_url")
                    and float(it.get("ts") or 0) >= t0 - 1.0):
                raw = _http_bytes(base + it["output_url"])
                return _wav_bytes_to_pcm(raw)
        time.sleep(0.5)
    raise RuntimeError("等待 TTS 单发结果超时（请查 /api/compute 实例状态与服务日志）")


SAMPLES = {
    "anger": "你凭什么这样对我！我今天绝对不会放过你。",
    "fear": "别过来……求你了，不要过来！",
    "elation": "太好了！我们终于成功了！",
    "disgust": "这种东西你也拿得出手？真让人倒胃口。",
}
BASELINE_TEXT = "今天的天气不错，我们下午出去走走吧。"


def synth_ab(svc, args) -> None:
    print("\n=== 合成级 A/B ===")
    status = _higgs_status_http()
    print(f"  实例状态(HTTP): {status}")
    if status and "running" not in status:
        print("[SKIP] higgs-tts 未 running；先到算力页启动 [TTS]Higgs 实例再跑 --synth")
        return
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    voice = args.voice
    results = []

    def run_one(tag: str, text: str) -> dict:
        pcm = _synth_silent_via_http(text, voice, timeout_s=args.wait)
        sr = 24000
        _write_wav(outdir / f"{tag}.wav", pcm, sr)
        m = {"tag": tag, "text_tag": text[:60], "sr": sr}
        m.update(_f0_stats(pcm, sr))
        m.update(_rms_stats(pcm, sr))
        print(f"  {tag:38s} dur={m.get('duration_s'):>6}s  f0_std={m.get('f0_std')}  "
              f"f0_med={m.get('f0_median')}  dyn={m.get('rms_p95_p5_db')}  peak={m.get('peak')}")
        return m

    results.append(run_one("baseline_no_tag", BASELINE_TEXT))
    emotions = [e.strip() for e in args.emotions.split(",") if e.strip()]
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    for emo in emotions:
        for mode in modes:
            sents = [{"speaker": "narrator", "emotion": emo, "prosody": [], "text": SAMPLES.get(emo, "测试一句话。")}]
            text = svc.run_text_for_sentences(sents, mode)
            results.append(run_one(f"{emo}__{mode}", text))

    (outdir / "metrics.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n指标已写入 {outdir / 'metrics.json'}（wav 同目录）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host-root", default=_HOST_ROOT_DEFAULT)
    ap.add_argument("--synth", action="store_true", help="加跑合成级 A/B（需 higgs-tts running）")
    ap.add_argument("--emotions", default="anger,fear,elation,disgust")
    ap.add_argument("--modes", default="auto,restrained,natural,exaggerated")
    ap.add_argument("--voice", default="ab_v01")
    ap.add_argument("--outdir", default="/tmp/emotion_ab")
    ap.add_argument("--wait", type=float, default=900.0)
    args = ap.parse_args()

    svc = _svc(args.host_root)
    pure_checks(svc)
    if args.synth:
        synth_ab(svc, args)
    print("\n结果：", "全部通过" if not _FAILED else f"{len(_FAILED)} 项失败")
    return 1 if _FAILED else 0


if __name__ == "__main__":
    _rc = main()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_rc)
