#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""影视配音场景校验：静态 preset + 纯函数 + 可选 HTTP（含端到端合成）。

用法（板端）::

    # 纯离线：纯函数 + 预置静态校验（素材未到位时 0 份 preset 也通过）
    .venv/bin/python -B scripts/verify_audiobook_dubbing.py

    # 追加 HTTP 只读校验
    .venv/bin/python -B scripts/verify_audiobook_dubbing.py --http

    # 追加 HTTP 写入校验（建任务 / 导出导入 / 单句编辑 / 拦截误用；不合成）
    .venv/bin/python -B scripts/verify_audiobook_dubbing.py --http --http-write --clip clip01

    # 追加真正的端到端合成（会调用 Higgs TTS + MPP 封装；只写文件不播扬声器）
    .venv/bin/python -B scripts/verify_audiobook_dubbing.py --http --http-write --http-synth --clip clip01

    # 端到端合成等待窗口可调：--synth-timeout 1800

绝不调用任何播放接口（不向板端扬声器出声）。
"""
from __future__ import annotations

import argparse
import json
import math
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SCRIPTS_DIR.parent
_HOST_ROOT_DEFAULT = "/home/rockchip/.wardner/wdnwebui"
BASE_DEFAULT = "https://127.0.0.1:8000"

_FAILED: list = []

# 端到端合成等待窗口（秒）。真实片段 60–135 s、20–37 句，板端 higgs-tts 逐句约 35 s，
# 单轮合成常超过 600 s；可用 --synth-timeout 覆盖。
_SYNTH_TIMEOUT = 2400.0


def _bootstrap(host_root: str) -> None:
    for p in (str(_PLUGIN_ROOT / "src"), host_root):
        if p not in sys.path:
            sys.path.insert(0, p)


def check(ok: bool, label: str, detail: str = "") -> bool:
    print("[%s] %s" % ("PASS" if ok else "FAIL", label))
    if not ok:
        if detail:
            print("       %s" % str(detail)[:600])
        _FAILED.append(label)
    return bool(ok)


def info(label: str, detail: str = "") -> None:
    print("[INFO] %s%s" % (label, ("  | " + str(detail)[:480]) if detail else ""))


# --------------------------------------------------------------------------- #
# HTTP helpers（自签证书：不做校验；只查本机 127.0.0.1）
# --------------------------------------------------------------------------- #
def _ssl_ctx():
    return ssl._create_unverified_context()


def _hdr(headers: dict, name: str) -> str:
    for k, v in (headers or {}).items():
        if k.lower() == name.lower():
            return v
    return ""


def http_json(base: str, path: str, method: str = "GET", body=None, timeout: float = 60.0):
    url = base.rstrip("/") + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx(), timeout=timeout) as r:
            raw = r.read()
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:  # noqa: BLE001
                parsed = {"_raw": raw[:400].decode("utf-8", "replace")}
            return r.status, dict(r.headers), parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            parsed = {"detail": raw[:300].decode("utf-8", "replace")}
        return exc.code, dict(exc.headers), parsed
    except Exception as exc:  # noqa: BLE001
        return 0, {}, {"detail": "%s: %s" % (type(exc).__name__, exc)}


def http_raw(base: str, path: str, *, headers=None, timeout: float = 120.0):
    url = base.rstrip("/") + path
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, context=_ssl_ctx(), timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except Exception as exc:  # noqa: BLE001
        return 0, {}, str(exc).encode("utf-8")


def wait_job(base: str, job_id: str, want, timeout: float = 420.0, poll: float = 1.0) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        _st, _h, body = http_json(base, "/api/audiobook/jobs/%s" % job_id)
        job = (body or {}).get("job") or {}
        if job:
            last = job
        if job.get("status") in want:
            return job
        time.sleep(poll)
    return last


# --------------------------------------------------------------------------- #
# 纯函数与校验器
# --------------------------------------------------------------------------- #
def sample_preset(clip_id: str, va: str, vb: str) -> dict:
    return {
        "kind": "dubbing-script",
        "version": 1,
        "clip_id": clip_id,
        "title": "单测片段",
        "source": {
            "work": "测试作品", "year": 2026, "origin": "录屏（内部演示）",
            "platform": "本地", "timecode": "00:00:00–00:00:03",
            "recorded_at": "2026-12-24", "license": "内部演示，不对外分发",
            "voice_consent": "配音音色为自制/授权干声克隆，非原片演员声音",
        },
        "video": {"file": "video.mp4", "duration_sec": 3.0, "fps": 24,
                  "width": 1280, "height": 720},
        "speakers": [
            {"id": "A", "name": "甲", "gender": "男", "age_group": "中年", "voice": va},
            {"id": "B", "name": "乙", "gender": "女", "age_group": "青年", "voice": vb},
        ],
        "sentences": [
            {"i": 0, "speaker": "A", "text": "你好。", "start": 0.2, "end": 1.2,
             "emotion": "contemplation", "strength": "normal", "prosody": []},
            {"i": 1, "speaker": "B", "text": "晚上好。", "start": 1.4, "end": 2.8,
             "emotion": "sadness", "strength": "weak", "prosody": ["speed_slow"]},
        ],
    }


def _expect_value_error(fn, needle: str = ""):
    try:
        fn()
    except ValueError as exc:
        msg = str(exc)
        return (needle in msg) if needle else True, msg
    except Exception as exc:  # noqa: BLE001
        return False, "抛了别的异常 %s: %s" % (type(exc).__name__, exc)
    return False, "未拒绝"


def pure_checks(svc, dub, voices: list) -> None:
    print("=== 1. 纯函数：裁静音 / 落位 / 全局变速规划 / 签名 ===")
    pos, total = dub._layout([0.0, 1.0, 2.0], [1.0, 1.5, 1.0])
    check(pos == [0.0, 1.0, 2.5] and abs(total - 3.5) < 1e-6,
          "不叠音落位：被前句挡住时往后推", "pos=%r total=%r" % (pos, total))
    check(dub._layout([], []) == ([], 0.0), "空序列落位")
    pos1, total1 = dub._layout([3.0], [2.0])
    check(pos1 == [3.0] and abs(total1 - 5.0) < 1e-6, "单句落位在原句起点")
    pos2, total2 = dub._layout([0.0, 0.5, 1.0], [1.0, 0.2, 0.5])
    check(pos2 == [0.0, 1.0, 1.2] and abs(total2 - 1.7) < 1e-6,
          "连续挤压：每句起点 = max(原起点, 上句结束)", "pos=%r" % (pos2,))

    # 自然时长装得下 → 不变速
    items_fit = [(0.0, 1.0, 0.8, None), (1.2, 2.2, 0.8, None)]
    ratio, pinfo = dub._plan_global_tempo(items_fit, 5.0)
    check(ratio == 1.0 and abs(pinfo.get("natural_sec", 0) - 2.0) < 1e-6,
          "自然总长 ≤ 目标 ⇒ ratio=1.0（不变速）", "%r %r" % (ratio, pinfo))

    items_over = [(0.0, 1.0, 1.5, None), (1.1, 2.0, 1.5, None)]
    ratio2, pinfo2 = dub._plan_global_tempo(items_over, 2.0)
    tmax = float(getattr(dub._tempo(), "TEMPO_MAX", 1.35))
    check(abs(ratio2 - tmax) < 1e-6 and pinfo2.get("capped") is True
          and pinfo2.get("planned_sec", 0) > 2.0 + 0.05,
          "内容比超上限 ⇒ 顶到 TEMPO_MAX 并标记 capped", "%r %r" % (ratio2, pinfo2))

    items_bin = [(0.0, 1.0, 1.0, None), (2.0, 3.0, 1.0, None)]
    ratio3, pinfo3 = dub._plan_global_tempo(items_bin, 2.8)
    _, tot3 = dub._layout([0.0, 2.0], [1.0 / ratio3, 1.0 / ratio3])
    check(1.0 < ratio3 < tmax and tot3 <= 2.8 + 1e-3 and tot3 >= 2.8 - 0.05,
          "二分逼近：全局比值夹在 (1, TEMPO_MAX) 且总长贴住目标",
          "ratio=%.4f total=%.4f info=%r" % (ratio3, tot3, pinfo3))

    # 裁首尾静音
    import numpy as np
    rate = int(svc.SAMPLE_RATE)
    tone_n = int(0.5 * rate)
    t = np.arange(tone_n, dtype=np.float32) / float(rate)
    tone = (0.5 * np.sin(2 * math.pi * 440.0 * t)).astype(np.float32)
    pad = np.zeros(int(0.2 * rate), dtype=np.float32)
    arr = np.concatenate([pad, tone, pad])
    out = dub._trim_silence(arr, rate)
    margin = int(rate * 0.025)
    check(abs(len(out) - (tone_n + 2 * margin)) <= int(rate * 0.006) + 4,
          "裁静音：只裁首尾并保留 25ms 余量", "len=%d expect≈%d" % (len(out), tone_n + 2 * margin))
    zero = np.zeros(1000, dtype=np.float32)
    check(len(dub._trim_silence(zero, rate)) == 1000, "全静音不裁坏（原样返回）")

    if len(voices) >= 2:
        va, vb = voices[0], voices[1]
        base = sample_preset("unit_sig", va, vb)
        s1 = dub._script_from_preset(base)
        sig1 = dub.script_signature(s1)
        s2 = dub._script_from_preset(base)
        sig2 = dub.script_signature(s2)
        check(sig1 == sig2 and len(sig1) == 16, "脚本签名确定且为 16 位 hex", sig1)
        s3 = dub._script_from_preset(base)
        s3["chapters"][0]["sentences"][0]["emotion"] = "anger"
        check(dub.script_signature(s3) != sig1, "情绪变化 ⇒ 签名失效")
        s4 = dub._script_from_preset(base)
        s4["chapters"][0]["sentences"][0]["voice"] = vb
        check(dub.script_signature(s4) != sig1, "逐句音色变化 ⇒ 签名失效")
        s5 = dub._script_from_preset(base)
        s5["chapters"][0]["sentences"][0]["start"] = 0.25
        check(dub.script_signature(s5) != sig1, "时间戳变化 ⇒ 签名失效")

    print("=== 2. preset 校验器：非法输入全部拒绝 ===")
    if len(voices) < 2:
        info("音色注册表不足 2 个音色，跳过依赖音色的校验器用例", "n=%d" % len(voices))
        return
    va, vb = voices[0], voices[1]
    base = sample_preset("unit_case", va, vb)
    try:
        dub._validate_preset(base, check_voice=True)
        check(True, "合法样本通过校验")
    except Exception as exc:  # noqa: BLE001
        check(False, "合法样本通过校验", "%s: %s" % (type(exc).__name__, exc))

    def mk():
        return json.loads(json.dumps(base))

    cases = []
    c = mk(); c["kind"] = "audiobook-script"
    cases.append(("kind 非法", lambda c=c: dub._validate_preset(c), "kind"))
    c = mk(); c["version"] = 2
    cases.append(("version 非法", lambda c=c: dub._validate_preset(c), "version"))
    c = mk(); c["clip_id"] = "../evil"
    cases.append(("clip_id 非法", lambda c=c: dub._validate_preset(c), "clip_id"))
    c = mk(); c["title"] = ""
    cases.append(("缺少 title", lambda c=c: dub._validate_preset(c), "title"))
    c = mk(); c.pop("source")
    cases.append(("缺少 source", lambda c=c: dub._validate_preset(c), "source"))
    c = mk(); c["video"]["file"] = "../x.mp4"
    cases.append(("video.file 路径穿越", lambda c=c: dub._validate_preset(c), "video.file"))
    c = mk(); c["speakers"] = [dict(c["speakers"][0], id=x) for x in ("A", "B", "C", "D")]
    cases.append(("说话人超过 3 人", lambda c=c: dub._validate_preset(c), "speakers"))
    c = mk(); c["sentences"][0]["speaker"] = "Z"
    cases.append(("句子 speaker 不在 speakers 里", lambda c=c: dub._validate_preset(c), "speaker"))
    c = mk(); c["sentences"][1]["end"] = 5.0
    cases.append(("时间戳越界", lambda c=c: dub._validate_preset(c), "超出视频时长"))
    c = mk(); c["sentences"][1]["start"] = 1.0
    cases.append(("相邻句重叠", lambda c=c: dub._validate_preset(c), "重叠"))
    c = mk(); c["sentences"][0]["emotion"] = "happy"
    cases.append(("情绪非法", lambda c=c: dub._validate_preset(c), "情绪"))
    c = mk(); c["sentences"][0]["strength"] = "extreme"
    cases.append(("强弱非法", lambda c=c: dub._validate_preset(c), "强弱"))
    c = mk(); c["sentences"][0]["prosody"] = ["speed_fast", "speed_slow", "pitch_high"]
    cases.append(("prosody 超过 2 个", lambda c=c: dub._validate_preset(c), "prosody"))
    c = mk(); c["sentences"][0]["prosody"] = ["not_a_tag"]
    cases.append(("prosody 取值非法", lambda c=c: dub._validate_preset(c), "韵律"))
    c = mk(); c["sentences"][1]["start"] = c["sentences"][0]["end"]
    cases.append(("start == 上一句 end 允许（边界不拒绝）",
                  lambda c=c: (dub._validate_preset(c), None)[1], ""))
    c = mk(); c["sentences"][0]["end"] = 1.2; c["sentences"][0]["start"] = 1.2
    cases.append(("start >= end 拒绝", lambda c=c: dub._validate_preset(c), "时间戳非法"))
    c = mk(); c["speakers"][0]["voice"] = "no_such_voice_zzz"
    cases.append(("角色音色不存在", lambda c=c: dub._validate_preset(c, check_voice=True), "音色"))
    c = mk(); c["sentences"][0]["voice"] = "no_such_voice_zzz"
    cases.append(("逐句音色不存在", lambda c=c: dub._validate_preset(c, check_voice=True), "音色"))

    for label, fn, needle in cases:
        if needle == "":
            try:
                fn()
                check(True, label)
            except Exception as exc:  # noqa: BLE001
                check(False, label, "%s: %s" % (type(exc).__name__, exc))
            continue
        ok, msg = _expect_value_error(fn, needle)
        check(ok, label, msg)

    # 克隆音色额外校验（临时 higgs 目录：不碰真实注册表）
    with tempfile.TemporaryDirectory(prefix="ab-dub-voice-") as td:
        root = Path(td)

        def put(status="ready", ref_seconds=4, ref_text="你好，这是参考音。"):
            (root / "cli_test.wav").write_bytes(b"RIFF" + b"\x00" * 64)
            (root / "cli_test.json").write_text(json.dumps({
                "id": "cli_test", "status": status, "ref_seconds": ref_seconds,
                "ref_text": ref_text, "source": "unit", "label": "单测克隆",
            }, ensure_ascii=False), encoding="utf-8")

        put()
        ok, msg = (True, "ok")
        try:
            dub._check_voice("cli_test", {"cli_test"}, "角色 A", voices_root=root)
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, str(exc)
        check(ok, "克隆音色合法（status=ready/ref_seconds=4/ref_text 非空）", msg)
        put(status="loading")
        ok, msg = _expect_value_error(
            lambda: dub._check_voice("cli_test", {"cli_test"}, "角色 A", voices_root=root), "未就绪")
        check(ok, "克隆音色 status≠ready 拒绝", msg)
        put(ref_seconds=7)
        ok, msg = _expect_value_error(
            lambda: dub._check_voice("cli_test", {"cli_test"}, "角色 A", voices_root=root), "ref_seconds")
        check(ok, "克隆音色 ref_seconds∉{4,10} 拒绝", msg)
        put(ref_text="  ")
        ok, msg = _expect_value_error(
            lambda: dub._check_voice("cli_test", {"cli_test"}, "角色 A", voices_root=root), "ref_text")
        check(ok, "克隆音色缺少 ref_text 拒绝", msg)
        ok, msg = _expect_value_error(
            lambda: dub._check_voice("bad name!", {"bad name!"}, "角色 A", voices_root=root), "非法")
        check(ok, "克隆音色名不匹配正则拒绝", msg)


# --------------------------------------------------------------------------- #
# 静态 preset
# --------------------------------------------------------------------------- #
def _decode_video_audio_to_wav(video: Path, out_wav: Path) -> bool:
    """视频音轨 → 16bit 单声道 16k WAV（只给 pauses 交叉核对用；失败返回 False）。"""
    try:
        import av
        import numpy as np
    except Exception:  # noqa: BLE001
        return False
    try:
        rate = 16000
        chunks = []
        with av.open(str(video), timeout=(5.0, 15.0)) as c:
            ast = next((s for s in c.streams if s.type == "audio"), None)
            if ast is None:
                return False
            try:
                resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
            except TypeError:
                resampler = av.AudioResampler(format="s16", layout="mono", sample_rate=rate)
            for frame in c.decode(ast):
                try:
                    frame.pts = None
                except Exception:  # noqa: BLE001
                    pass
                outs = resampler.resample(frame)
                if outs is None:
                    continue
                if not isinstance(outs, (list, tuple)):
                    outs = [outs]
                for of in outs:
                    arr = of.to_ndarray()
                    arr = np.asarray(arr).reshape(-1)
                    if arr.size:
                        chunks.append(arr.astype("<i2"))
            try:
                tail = resampler.resample(None)
            except Exception:  # noqa: BLE001
                tail = None
            if tail:
                if not isinstance(tail, (list, tuple)):
                    tail = [tail]
                for of in tail:
                    arr = np.asarray(of.to_ndarray()).reshape(-1)
                    if arr.size:
                        chunks.append(arr.astype("<i2"))
        if not chunks:
            return False
        data = np.concatenate(chunks).astype("<i2")
        with wave.open(str(out_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(data.tobytes())
        return True
    except Exception:  # noqa: BLE001
        return False


def _pause_suspects(dub, video: Path, sentences: list) -> tuple:
    """用静音检测 + 句级时间戳交叉核对「同一时刻只有一人说话」的疑点（只提示不判失败）。"""
    if not video.is_file():
        return False, [], "原片不存在"
    with tempfile.TemporaryDirectory(prefix="ab-dub-pause-") as td:
        wav = Path(td) / "audio.wav"
        if not _decode_video_audio_to_wav(video, wav):
            return False, [], "音轨解码失败/无音轨"
        try:
            pauses = dub._load_qwen_module("pauses")
        except Exception as exc:  # noqa: BLE001
            return False, [], "pauses 模块不可用: %s" % exc
        spans = pauses.detect_pauses_from_wav(wav)
        if not spans:
            return True, sentences[:], "未检出静音段（可能全程连续说话，需人工听）"
        suspects = []
        for i, s in enumerate(sentences):
            st = float(s.get("start") or 0.0)
            en = float(s.get("end") or 0.0)
            # 句首/句尾 0.25s 内都没有停顿 ⇒ 该句可能与相邻句粘连/重叠
            head_ok = pauses.has_pause_at(st, spans, tol=0.25)
            tail_ok = pauses.has_pause_at(en, spans, tol=0.25)
            if not head_ok and not tail_ok:
                suspects.append({"i": s.get("i", i), "start": st, "end": en,
                                 "why": "句首/句尾附近均未检出停顿"})
        return True, suspects, "停顿 %d 段，可疑句 %d 句" % (len(spans), len(suspects))


def static_checks(svc, dub, preset_dir: Path, fixtures: list, check_pauses: bool,
                  allow_short: bool = False) -> None:
    print("=== 3. 静态 preset 校验 ===")
    files = []
    if preset_dir.is_dir():
        files = sorted(p for p in preset_dir.glob("*.json") if not p.name.startswith("_"))
    if not files:
        info("尚未放置正式 preset（0 份；请先导入资产包 scripts/import_dubbing_assets.py）")
    else:
        ok_all = True
        for p in files:
            detail = ""
            ok = True
            try:
                data = svc._read_json(p)
                if not isinstance(data, dict):
                    raise ValueError("无法解析 JSON")
                dub._validate_preset(data)
                if str(data.get("clip_id")) != p.stem:
                    raise ValueError("clip_id(%r) 与文件名(%s) 不一致" % (data.get("clip_id"), p.stem))
                dur = float(data["video"]["duration_sec"])
                if not (60.0 <= dur <= 135.0) and not allow_short:
                    raise ValueError("片段时长 %.2f s 不在 60–135 s（测试短片段请加 --allow-short-clips）" % dur)
                vpath = dub._asset_video_path(data)
                if not vpath.is_file():
                    raise ValueError("原片资产不存在：%s" % vpath)
                if check_pauses:
                    pok, suspects, pnote = _pause_suspects(dub, vpath, data["sentences"])
                    if pok:
                        info("  %s 停顿交叉核对：%s" % (p.stem, pnote))
                        if suspects and len(suspects) < len(data["sentences"]):
                            info("  %s 可疑句（供人工复核）：%s" % (
                                p.stem, json.dumps(suspects, ensure_ascii=False)[:240]))
                        elif suspects:
                            info("  %s 全部句子边界未见停顿（需人工听）：%d 句" % (
                                p.stem, len(suspects)))
                    else:
                        info("  %s 停顿核对跳过：%s" % (p.stem, pnote))
            except Exception as exc:  # noqa: BLE001
                ok = False
                detail = "%s: %s" % (type(exc).__name__, exc)
            if not ok:
                ok_all = False
            check(ok, "preset %s 静态校验" % p.name, detail)
        if allow_short:
            check(ok_all, "preset 全部通过静态校验（--allow-short-clips）", "当前 %d 份" % len(files))
            info("已允许短片段测试素材；正式验收请去掉 --allow-short-clips 并补齐 10 份")
        else:
            visible = len(dub.list_clips())
            check(ok_all and visible == 10, "正式 preset 全部通过且片单可见 10 段",
                  "当前 %d 份（片单可见 %d）" % (len(files), visible))

    for fx in fixtures or []:
        fx = Path(fx)
        detail = ""
        ok = True
        data = None
        try:
            data = svc._read_json(fx)
            if not isinstance(data, dict):
                raise ValueError("无法解析 JSON")
            dub._validate_preset(data)
            dur = float(data["video"]["duration_sec"])
            if not (0.5 <= dur <= 3600.0):
                raise ValueError("video.duration_sec 不合理：%.3f" % dur)
            vi = dub._clip_public(data)
            if not vi.get("has_video"):
                info("fixture %s：原片资产未放置（%s）" % (fx.stem, dub._asset_video_path(data)))
            elif check_pauses:
                pok, suspects, pnote = _pause_suspects(dub, dub._asset_video_path(data), data["sentences"])
                info("fixture %s 停顿核对：%s%s" % (
                    fx.stem, pnote,
                    (" 可疑句=" + json.dumps(suspects, ensure_ascii=False)[:200]) if suspects else ""))
            if not (60.0 <= dur <= 135.0):
                info("fixture %s 时长 %.2f s（非正式 60–135 s 素材，允许用于链路测试）" % (fx.stem, dur))
        except Exception as exc:  # noqa: BLE001
            ok = False
            detail = "%s: %s" % (type(exc).__name__, exc)
        check(ok, "fixture %s 校验通过" % fx.name, detail)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def http_read_checks(svc, base: str) -> list:
    print("=== 4. HTTP 只读校验 ===")
    st, _h, body = http_json(base, "/api/audiobook/dubbing/clips")
    check(st == 200 and body.get("ok") is True and isinstance(body.get("clips"), list),
          "GET /dubbing/clips 返回片单", "HTTP %s %s" % (st, str(body)[:200]))
    clips = body.get("clips") if isinstance(body, dict) else []
    clips = clips if isinstance(clips, list) else []
    info("片单数量 = %d" % len(clips), ", ".join(
        "%s(%s)" % (c.get("clip_id"), c.get("title")) for c in clips[:6]))
    if clips:
        need = ("clip_id", "title", "duration_sec", "speaker_count", "sentence_count",
                "has_video", "copyright_note", "cached")
        missing = [k for k in need if k not in clips[0]]
        check(not missing, "片单条目字段齐全", "missing=%s %s" % (
            missing, json.dumps(clips[0], ensure_ascii=False)[:240]))

    st, _h, body = http_json(base, "/api/audiobook/dubbing/clips/nonexistent_clip_zzz")
    check(st == 404, "不存在的片段返回 404", "HTTP %s %s" % (st, str(body)[:160]))

    st, _h, body = http_json(base, "/api/audiobook/emotions")
    n_emo = len(((body or {}).get("emotions") or []))
    check(st == 200 and n_emo == len(svc.EMOTIONS), "/emotions 返回全部情绪", "n=%d" % n_emo)

    st, _h, body = http_json(base, "/api/audiobook/voices")
    voices = ((body or {}).get("voices") or []) if isinstance(body, dict) else []
    check(st == 200 and len(voices) >= 1, "/voices 可读", "n=%d" % len(voices))
    clone_ids = [v.get("id") for v in voices if v.get("kind") == "clone"]
    if clone_ids:
        check(all(v.get("group") == svc.CLONE_VOICE_GROUP for v in voices if v.get("kind") == "clone"),
              "克隆音色在「我的克隆音色」分组可见", ",".join(clone_ids[:6]))
    else:
        info("当前注册表没有 kind=clone 的自制干声克隆音色（50 音色包回落可用）")
    valid_ids = {v.get("id") for v in voices}

    for c in clips:
        cid = c.get("clip_id")
        st, _h, detail = http_json(base, "/api/audiobook/dubbing/clips/%s" % cid)
        check(st == 200 and (detail.get("clip") or {}).get("clip_id") == cid,
              "片段详情可读：%s" % cid, "HTTP %s" % st)
        clip = (detail.get("clip") or {}) if isinstance(detail, dict) else {}
        bad_v = []
        for sp in clip.get("speakers") or []:
            if sp.get("voice") not in valid_ids:
                bad_v.append(sp.get("voice"))
        for s in clip.get("sentences") or []:
            if s.get("voice") and s.get("voice") not in valid_ids:
                bad_v.append(s.get("voice"))
        check(not bad_v, "片段 %s 引用音色都在 /voices 列表" % cid, ",".join(map(str, bad_v)))
        if c.get("has_video"):
            st, hdrs, raw = http_raw(base, "/api/audiobook/dubbing/clips/%s/video" % cid,
                                     headers={"Range": "bytes=0-1023"})
            cr = _hdr(hdrs, "Content-Range")
            check(st == 206 and cr.startswith("bytes 0-1023/") and len(raw) == 1024,
                  "原片视频支持 Range（%s）" % cid, "HTTP %s CR=%r len=%d" % (st, cr, len(raw)))
        else:
            info("片段 %s 未放置原片（跳过 Range 校验）" % cid)
    return clips


def _pick_clip(clips: list, want: str) -> dict:
    if want:
        for c in clips:
            if c.get("clip_id") == want:
                return c
        return {}
    for c in clips:
        if c.get("has_video"):
            return c
    return clips[0] if clips else {}


def http_write_checks(svc, dub, base: str, clip: dict, do_synth: bool) -> None:
    print("=== 5. HTTP 写入校验（任务 / 导出导入 / 单句编辑 / 误用拦截） ===")
    cid = clip.get("clip_id")
    if not cid:
        info("片单为空：跳过 HTTP 写入校验")
        return
    if not clip.get("has_video"):
        info("片段 %s 未放置原片，跳过写入校验" % cid)
        return
    owner = "verify-dubbing"
    st, _h, body = http_json(base, "/api/audiobook/dubbing/jobs", "POST",
                             {"clip_id": cid, "owner": owner})
    job = (body or {}).get("job") or {}
    job_id = job.get("id") or ""
    check(st == 200 and body.get("ok") and job_id, "POST /dubbing/jobs 创建任务",
          "HTTP %s %s" % (st, str(body)[:240]))
    if not job_id:
        return
    check(job.get("scenario") == "dubbing" and job.get("status") == "script_ready",
          "任务场景=dubbing 且直接 script_ready", "%s/%s" % (job.get("scenario"), job.get("status")))
    try:
        st, _h, sb = http_json(base, "/api/audiobook/jobs/%s/script" % job_id)
        script = (sb or {}).get("script") or {}
        sents = ((script.get("chapters") or [{}])[0] or {}).get("sentences") or []
        check(st == 200 and script.get("kind") == "dubbing-script"
              and len(sents) == clip.get("sentence_count")
              and all(s.get("start") is not None and s.get("end") is not None and s.get("voice") for s in sents),
              "script 含时间戳与逐句音色（且带 effective 标签）",
              "n=%d" % len(sents))
        check(all(s.get("effective") for s in sents), "get_script 为每句注入 effective 标签",
              json.dumps(sents[0] if sents else {}, ensure_ascii=False)[:240])

        st, _h, eb = http_json(base, "/api/audiobook/jobs/%s/dubbing/export" % job_id)
        exp = (eb or {}).get("export") or {}
        check(st == 200 and eb.get("ok") and exp.get("kind") == "dubbing-script"
              and exp.get("version") == 1 and exp.get("clip_id") == cid
              and len(exp.get("sentences") or []) == len(sents)
              and all("effective" not in s for s in exp.get("sentences") or []),
              "导出 dubbing-script（不含 effective）",
              "HTTP %s n=%d" % (st, len(exp.get("sentences") or [])))

        # 导入：改第一句情绪/强弱 + 角色音色
        mod = json.loads(json.dumps(exp))
        old_emo = mod["sentences"][0].get("emotion")
        new_emo = "anger" if old_emo != "anger" else "fear"
        mod["sentences"][0]["emotion"] = new_emo
        mod["sentences"][0]["strength"] = "strong"
        voices = sorted(svc._valid_voice_ids())
        new_spk_voice = None
        for sp in mod["speakers"]:
            if voices:
                alt = next((v for v in voices if v != sp.get("voice")), None)
                if alt:
                    new_spk_voice = alt
                    sp["voice"] = alt
                    break
        st, _h, ib = http_json(base, "/api/audiobook/jobs/%s/dubbing/import" % job_id, "POST",
                               {"export": mod, "owner": owner})
        check(st == 200 and ib.get("ok") and (ib.get("applied") or {}).get("sentences") == len(sents),
              "导入 dubbing-script 成功", "HTTP %s %s" % (st, str(ib)[:240]))
        st, _h, sb2 = http_json(base, "/api/audiobook/jobs/%s/script" % job_id)
        s2 = ((sb2.get("script") or {}).get("chapters") or [{}])[0].get("sentences") or []
        sp2 = ((sb2.get("script") or {}).get("dubbing") or {}).get("speakers") or []
        check(len(s2) >= 1 and s2[0].get("emotion") == new_emo and s2[0].get("strength") == "strong",
              "导入后情绪/强弱落库", json.dumps(s2[0] if s2 else {}, ensure_ascii=False)[:200])
        if new_spk_voice:
            check(any(sp.get("voice") == new_spk_voice for sp in sp2),
                  "导入后角色音色落库", "want=%s got=%s" % (
                      new_spk_voice, [sp.get("voice") for sp in sp2]))

        # 非法导入 1：文本不一致 → 整份拒绝且不改脚本
        bad = json.loads(json.dumps(exp))
        bad["sentences"][0]["text"] = "与当前任务完全不同的句子"
        bad["sentences"][0]["emotion"] = "amusement"
        st, _h, bb = http_json(base, "/api/audiobook/jobs/%s/dubbing/import" % job_id, "POST",
                               {"export": bad, "owner": owner})
        _st2, _h, sb3 = http_json(base, "/api/audiobook/jobs/%s/script" % job_id)
        s3 = ((sb3.get("script") or {}).get("chapters") or [{}])[0].get("sentences") or []
        check(st == 400 and "文本不一致" in str((bb or {}).get("detail") or ""),
              "文本不一致的导入被 400 拒绝", "HTTP %s %s" % (st, str(bb)[:200]))
        check(s3 and s3[0].get("emotion") == new_emo and s3[0].get("text") == s2[0].get("text"),
              "被拒绝的导入不改动现有脚本", json.dumps(s3[0] if s3 else {}, ensure_ascii=False)[:160])

        # 非法导入 2：时间戳重叠 → 400
        bad2 = json.loads(json.dumps(exp))
        if len(bad2["sentences"]) >= 2:
            bad2["sentences"][1]["start"] = round(float(bad2["sentences"][0]["end"]) - 0.1, 3)
            st, _h, bb2 = http_json(base, "/api/audiobook/jobs/%s/dubbing/import" % job_id, "POST",
                                    {"export": bad2, "owner": owner})
            check(st == 400 and "重叠" in str((bb2 or {}).get("detail") or ""),
                  "时间戳重叠的导入被 400 拒绝", "HTTP %s %s" % (st, str(bb2)[:200]))

        # 单句编辑接口
        st, _h, ub = http_json(base, "/api/audiobook/jobs/%s/dubbing/sentences" % job_id, "POST",
                               {"index": 0, "emotion": "surprise", "strength": "weak",
                                "prosody": ["speed_fast"], "owner": owner})
        check(st == 200 and ub.get("ok") and ub.get("changed") is True,
              "单句编辑接口改情绪/强弱/韵律", "HTTP %s %s" % (st, str(ub)[:200]))
        st, _h, ub2 = http_json(base, "/api/audiobook/jobs/%s/dubbing/sentences" % job_id, "POST",
                                {"index": 0, "emotion": "not_an_emotion", "owner": owner})
        check(st == 400, "单句编辑非法情绪被 400 拒绝", "HTTP %s %s" % (st, str(ub2)[:160]))
        st, _h, ub3 = http_json(base, "/api/audiobook/jobs/%s/dubbing/sentences" % job_id, "POST",
                                {"index": 0, "voice": "no_such_voice_zzz", "owner": owner})
        check(st == 400, "单句编辑非法音色被 400 拒绝", "HTTP %s %s" % (st, str(ub3)[:160]))

        # 误用拦截：有声书接口对配音任务返回 409
        st, _h, gb = http_json(base, "/api/audiobook/jobs/%s/script" % job_id, "POST", {})
        check(st == 409, "配音任务误用 /jobs/{id}/script 返回 409", "HTTP %s %s" % (st, str(gb)[:160]))
        st, _h, gb2 = http_json(base, "/api/audiobook/jobs/%s/synthesize" % job_id, "POST",
                                {"owner": owner})
        check(st == 409, "配音任务误用 /jobs/{id}/synthesize 返回 409", "HTTP %s %s" % (st, str(gb2)[:160]))

        # 未合成时成品视频 404
        st, _h, _vb = http_raw(base, "/api/audiobook/jobs/%s/dubbing/video" % job_id)
        check(st == 404, "未合成时成品视频返回 404", "HTTP %s" % st)

    finally:
        st, _h, _b = http_json(base, "/api/audiobook/jobs/%s" % job_id, "DELETE")
        check(st == 200, "清理验证任务", "HTTP %s" % st)

    if do_synth:
        _synth_on_clean_job(svc, dub, base, cid, owner)


def _synth_on_clean_job(svc, dub, base: str, cid: str, owner: str) -> None:
    """用未被写入校验改过的干净任务跑端到端，保证缓存键与预置一致。"""
    st, _h, body = http_json(base, "/api/audiobook/dubbing/jobs", "POST",
                             {"clip_id": cid, "owner": owner})
    job = (body or {}).get("job") or {}
    jid = job.get("id") or ""
    check(st == 200 and body.get("ok") and jid, "新建干净任务用于端到端合成",
          "HTTP %s %s" % (st, str(body)[:200]))
    if not jid:
        return
    try:
        st, _h, eb = http_json(base, "/api/audiobook/jobs/%s/dubbing/export" % jid)
        exp = (eb or {}).get("export") or {}
        check(st == 200 and eb.get("ok") and exp.get("sentences"),
              "干净任务导出基准 payload", "HTTP %s" % st)
        _synth_flow(dub, base, jid, owner, exp)
    finally:
        st, _h, _b = http_json(base, "/api/audiobook/jobs/%s" % jid, "DELETE")
        check(st == 200, "清理端到端合成任务", "HTTP %s" % st)
    # 确认预置缓存已落盘（供后续 UI 冒烟走命中路径）
    st, _h, lb = http_json(base, "/api/audiobook/dubbing/clips")
    item = next((c for c in (lb or {}).get("clips") or [] if c.get("clip_id") == cid), {})
    check(bool(item.get("cached")), "合成后片单标记 cached=true", str(item.get("cached")))


def _synth_flow(dub, base: str, job_id: str, owner: str, mod_payload: dict) -> None:
    print("=== 6. HTTP 端到端合成（真实 TTS + 拼装 + MPP 封装） ===")
    t0 = time.time()
    st, _h, r1 = http_json(base, "/api/audiobook/jobs/%s/dubbing/synthesize" % job_id, "POST",
                           {"owner": owner, "force": True}, timeout=60.0)
    check(st == 200 and r1.get("ok") and r1.get("cached") is False,
          "force=true 启动合成（跳过缓存）", "HTTP %s %s" % (st, str(r1)[:200]))

    st2, _h, r2 = http_json(base, "/api/audiobook/jobs/%s/dubbing/synthesize" % job_id, "POST",
                            {"owner": owner, "force": False}, timeout=30.0)
    check(st2 == 409, "并发第二个合成请求返回 409", "HTTP %s %s" % (st2, str(r2)[:200]))

    stp, _h, rp = http_json(base, "/api/audiobook/jobs/%s/dubbing/stop" % job_id, "POST",
                            {"owner": owner}, timeout=30.0)
    check(stp == 200 and rp.get("ok"), "停止合成返回 200", "HTTP %s %s" % (stp, str(rp)[:200]))
    j_stop = wait_job(base, job_id, ("stopped",), timeout=60.0)
    check(j_stop.get("status") == "stopped", "停止后任务状态为 stopped", j_stop.get("status"))

    st3, _h, r3 = http_json(base, "/api/audiobook/jobs/%s/dubbing/synthesize" % job_id, "POST",
                            {"owner": owner, "force": False}, timeout=60.0)
    check(st3 == 200 and r3.get("ok") and r3.get("cached") is False,
          "停止后按 force=false 续跑（断点续跑，非缓存）", "HTTP %s %s" % (st3, str(r3)[:200]))

    j_done = wait_job(base, job_id, ("done", "failed", "stopped"), timeout=_SYNTH_TIMEOUT)
    check(j_done.get("status") == "done", "合成完成 status=done",
          "status=%s error=%s" % (j_done.get("status"), str(j_done.get("error"))[:240]))
    if j_done.get("status") != "done":
        return
    info("端到端耗时 %.1f s" % (time.time() - t0), "progress=%s" % json.dumps(
        {k: j_done.get("progress", {}).get(k) for k in ("total_runs", "done_runs", "failed_runs")}))

    files = j_done.get("files") or []
    check(len(files) == 1 and files[0].get("kind") == "video"
          and files[0].get("name") == "final.mp4",
          "任务 files 含成品视频", json.dumps(files, ensure_ascii=False)[:200])

    st, _h, rb = http_json(base, "/api/audiobook/jobs/%s/report" % job_id)
    report = (rb or {}).get("report") or {}
    placements = report.get("placements") or []
    tempo = report.get("tempo") or {}
    ratio = float(tempo.get("ratio") or 0.0)
    tmin = float(getattr(dub._tempo(), "TEMPO_MIN", 0.85))
    tmax = float(getattr(dub._tempo(), "TEMPO_MAX", 1.35))
    check(st == 200 and report.get("scenario") == "dubbing" and len(placements) >= 1,
          "report 含逐句 placements", "HTTP %s n=%d" % (st, len(placements)))
    check(len(report.get("failed_runs") or []) == 0, "无失败句", json.dumps(
        report.get("failed_runs") or [], ensure_ascii=False)[:200])
    check(tmin - 1e-6 <= ratio <= tmax + 1e-6, "全局变速比在允许区间",
          "ratio=%s [%s, %s]" % (ratio, tmin, tmax))
    check(all("dub_start_sec" in p and "drift_sec" in p for p in placements),
          "每句含 dub_start_sec / drift_sec",
          json.dumps(placements[:1], ensure_ascii=False)[:240])
    check("内部演示" in str(report.get("copyright_note") or ""),
          "report 带内部演示版权标注", report.get("copyright_note"))
    vmeta = report.get("video") or {}
    check(int(vmeta.get("frames") or 0) > 0, "封装写出视频帧",
          "frames=%s duration=%s fps=%s" % (
              vmeta.get("frames"), vmeta.get("duration_sec"), vmeta.get("fps")))
    src_dur = float(report.get("source_duration_sec") or 0.0)
    check(abs(float(vmeta.get("duration_sec") or 0.0) - src_dur) <= 1.5,
          "成品时长与原片一致", "out=%s src=%s" % (vmeta.get("duration_sec"), src_dur))
    check(float(report.get("track_duration_sec") or 0.0) >= src_dur - 0.05,
          "配音音轨已补零到源时长", "track=%s src=%s" % (
              report.get("track_duration_sec"), src_dur))

    st, hdrs, raw = http_raw(base, "/api/audiobook/jobs/%s/dubbing/video" % job_id,
                             headers={"Range": "bytes=0-1023"})
    cr = _hdr(hdrs, "Content-Range")
    check(st == 206 and cr.startswith("bytes 0-1023/") and len(raw) == 1024,
          "成品视频支持 Range（206 + Content-Range）", "HTTP %s CR=%r len=%d" % (st, cr, len(raw)))
    st, hdrs, raw = http_raw(base, "/api/audiobook/jobs/%s/dubbing/video" % job_id,
                             headers={"Range": "bytes=0-0"})
    check(st == 206 and len(raw) == 1, "成品视频单字节 Range", "HTTP %s len=%d" % (st, len(raw)))
    st, hdrs, raw = http_raw(base, "/api/audiobook/jobs/%s/dubbing/video" % job_id)
    vct = _hdr(hdrs, "Content-Type")
    check(st == 200 and len(raw) > 2000 and vct.startswith("video/mp4"),
          "成品视频整文件可读且 Content-Type=video/mp4",
          "HTTP %s ct=%r bytes=%d" % (st, vct, len(raw)))

    # 缓存命中
    st, _h, rc = http_json(base, "/api/audiobook/jobs/%s/dubbing/synthesize" % job_id, "POST",
                           {"owner": owner, "force": False}, timeout=60.0)
    check(st == 200 and rc.get("ok") and rc.get("cached") is True,
          "未改动再次合成命中缓存（秒返回）", "HTTP %s %s" % (st, str(rc)[:200]))
    st, _h, rb2 = http_json(base, "/api/audiobook/jobs/%s/report" % job_id)
    check(((rb2 or {}).get("report") or {}).get("cached") is True, "缓存命中后 report.cached=true")
    st, _h, jc = http_json(base, "/api/audiobook/jobs/%s" % job_id)
    check(((jc or {}).get("job") or {}).get("status") == "done", "缓存命中后任务直接 done")

    # force=true 强制重合成
    st, _h, rf = http_json(base, "/api/audiobook/jobs/%s/dubbing/synthesize" % job_id, "POST",
                           {"owner": owner, "force": True}, timeout=60.0)
    check(st == 200 and rf.get("ok") and rf.get("cached") is False,
          "force=true 跳过缓存重新合成", "HTTP %s %s" % (st, str(rf)[:200]))
    jf = wait_job(base, job_id, ("done", "failed", "stopped"), timeout=_SYNTH_TIMEOUT)
    check(jf.get("status") == "done", "强制重合成完成", "status=%s err=%s" % (
        jf.get("status"), str(jf.get("error"))[:200]))
    st, _h, rb3 = http_json(base, "/api/audiobook/jobs/%s/report" % job_id)
    rep3 = (rb3 or {}).get("report") or {}
    check(rep3.get("cached") is False and rep3.get("force") is True,
          "强制重合成 report.cached=false / force=true",
          "cached=%s force=%s" % (rep3.get("cached"), rep3.get("force")))

    # 脚本改动后缓存自动失效（导入改情绪 → 再合成应不命中缓存）
    mod = json.loads(json.dumps(mod_payload))
    cur_emo = ((http_json(base, "/api/audiobook/jobs/%s/script" % job_id)[2] or {})
               .get("script") or {}).get("chapters", [{}])[0].get("sentences", [{}])[0].get("emotion")
    alt = "anger" if cur_emo != "anger" else "sadness"
    mod["sentences"][0]["emotion"] = alt
    st, _h, ib = http_json(base, "/api/audiobook/jobs/%s/dubbing/import" % job_id, "POST",
                           {"export": mod, "owner": owner})
    check(st == 200 and ib.get("ok"), "合成后导入改情绪", "HTTP %s %s" % (st, str(ib)[:160]))
    st, _h, rn = http_json(base, "/api/audiobook/jobs/%s/dubbing/synthesize" % job_id, "POST",
                           {"owner": owner, "force": False}, timeout=60.0)
    check(st == 200 and rn.get("ok") and rn.get("cached") is False,
          "脚本改动后缓存自动失效（不命中）", "HTTP %s %s" % (st, str(rn)[:200]))
    http_json(base, "/api/audiobook/jobs/%s/dubbing/stop" % job_id, "POST", {"owner": owner})
    wait_job(base, job_id, ("stopped", "failed", "done"), timeout=60.0)
    time.sleep(1.0)  # 让 worker 线程收尾（释放全局配音槽）


def main(argv=None) -> int:
    global _SYNTH_TIMEOUT
    ap = argparse.ArgumentParser(description="影视配音场景校验")
    ap.add_argument("--host-root", default=_HOST_ROOT_DEFAULT)
    ap.add_argument("--presets", default="", help="preset 目录（默认资产目录下的 presets/）")
    ap.add_argument("--fixture", action="append", default=[], help="额外校验的 preset 文件（可多次）")
    ap.add_argument("--check-pauses", action="store_true", help="有原片资产时做静音/停顿交叉核对")
    ap.add_argument("--allow-short-clips", action="store_true",
                    help="允许时长不在 60–135 s 的测试片段（端到端链路测试用；正式验收不要加）")
    ap.add_argument("--base", default=BASE_DEFAULT, help="板端服务基地址")
    ap.add_argument("--http", action="store_true", help="HTTP 只读校验")
    ap.add_argument("--http-write", action="store_true", help="HTTP 写入校验（建任务/导入导出/编辑）")
    ap.add_argument("--http-synth", action="store_true", help="端到端合成（需 --http-write；真跑 TTS）")
    ap.add_argument("--clip", default="", help="HTTP 写入/合成使用的 clip_id（默认片单第一个）")
    ap.add_argument("--synth-timeout", type=float, default=_SYNTH_TIMEOUT,
                    help="端到端合成等待窗口（秒），默认 %.0f" % _SYNTH_TIMEOUT)
    args = ap.parse_args(argv)
    _SYNTH_TIMEOUT = float(args.synth_timeout)

    _bootstrap(args.host_root)
    from wdnapps_audio_chat.cards.audiobook import dubbing as dub
    from wdnapps_audio_chat.cards.audiobook import service as svc

    voices = sorted(v for v in svc._valid_voice_ids())
    info("可用音色数量 = %d" % len(voices), ", ".join(voices[:6]))
    pure_checks(svc, dub, voices)

    preset_dir = Path(args.presets) if args.presets else dub.presets_dir()
    static_checks(svc, dub, preset_dir, args.fixture, args.check_pauses,
                  allow_short=bool(args.allow_short_clips))

    if args.http or args.http_write or args.http_synth:
        clips = http_read_checks(svc, args.base)
        if args.http_write or args.http_synth:
            clip = _pick_clip(clips, args.clip)
            if not clip:
                # 片单为空：跳过，不改仓库。
                info("片单为空，跳过写入/合成校验（请先放 preset 与原片）")
            else:
                http_write_checks(svc, dub, args.base, clip, do_synth=bool(args.http_synth))

    failed = _FAILED
    print("\n=== %s：%d 项失败 ===" % ("FAIL" if failed else "PASS", len(failed)))
    if failed:
        for x in failed:
            print("  - %s" % x)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
