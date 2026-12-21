#!/usr/bin/env python3
# coding=utf-8
"""生成音色试听样例（离线产物）。

Qwen3 默认参考音色 → ``cards/tts/static/previews/<voice_id>.wav``；
Higgs 注册表音色 → ``<tts_voices>/higgs_previews/<voice_id>.wav``。
"""
from __future__ import annotations

import argparse
import json
import shutil
import ssl
import struct
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PREVIEW_DIR = REPO / "src" / "wdnapps_audio_chat" / "cards" / "tts" / "static" / "previews"

PREVIEW_TEXT_TEMPLATE = "欢迎试听音色，这是%s的效果。"

#: 合成语言。样例统一中文 —— 语种不同音色表现也不同，中文最通用。
SAMPLE_LANGUAGE = "chinese"

QWEN3_MODEL_ID = "qwen3-tts"
HIGGS_MODEL_ID = "higgs-tts"

QWEN3_VOICE_LABELS = {
    "news_female": "知性女声",
    "baby_girl": "萌娃奶音",
    "lovely_girl": "甜美萝莉音",
    "cool_lady": "高冷御姐音",
    "male_announcer": "男播音员音",
    "uncle_bass": "磁性大叔音",
}

#: 单音色合成超时；Higgs 首次加载 20–25 s
SYNTH_TIMEOUT = 240

#: 板端自签 HTTPS
_SSL_CTX = ssl._create_unverified_context()


def _http(base: str, path: str, payload: dict | None = None) -> dict:
    url = base + path
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=30, context=_SSL_CTX) as resp:
        return json.loads(resp.read().decode())


def _qwen3_voices(base: str) -> list[tuple[str, str]]:
    """Qwen3 默认参考音色（kind == "ref"）→ [(id, 中文显示名)]。"""
    data = _http(base, "/api/tts/voices")
    voices = [v["id"] for v in data.get("voices", []) if v.get("kind") == "ref"]
    if not voices:
        raise RuntimeError("后端没给出默认参考音色（kind=ref），SDK 内嵌表是空的？")
    return [(vid, QWEN3_VOICE_LABELS.get(vid, vid)) for vid in voices]


def _higgs_voices(base: str, include_user: bool = False) -> list[tuple[str, str]]:
    """Higgs 注册表音色 → [(id, 显示名)]；默认只要音色包音色（origin=pack）。"""
    data = _http(base, "/api/tts/higgs/voices")
    out: list[tuple[str, str]] = []
    for v in data.get("voices", []):
        vid = str(v.get("id") or "").strip()
        if not vid or str(v.get("status") or "ready") != "ready":
            continue
        origin = str(v.get("origin") or "user")
        if origin != "pack" and not include_user:
            continue
        label = str(v.get("label") or vid).strip() or vid
        out.append((vid, label))
    if not out:
        raise RuntimeError("Higgs 音色注册表为空（没有 origin=pack 的音色）")
    return out


def _synth(base: str, model_id: str, voice: str, text: str,
           out_path: Path) -> None:
    """合成一段并写到 out_path（等真的落盘）。"""
    payload = {
        "text": text,
        "language": SAMPLE_LANGUAGE,
        "ref_speaker": voice,
        "model_id": model_id,
        "play_to": "browser",     # 不往板载喇叭出声 —— 批量生成不该吵
        "output": str(out_path),
    }
    _http(base, "/api/tts/start", payload)

    deadline = time.time() + SYNTH_TIMEOUT
    while time.time() < deadline:
        snap = _http(base, "/api/tts/")
        state = snap.get("state")
        if state == "done":
            if snap.get("output") != str(out_path):
                raise RuntimeError(f"{voice}: 落盘路径不是预期的 {out_path}")
            return
        if state == "error":
            raise RuntimeError(f"{voice}: 合成失败 {snap.get('error')}")
        time.sleep(1.0)
    raise RuntimeError(f"{voice}: 合成超时（{SYNTH_TIMEOUT}s）")


def _to_pcm16(src: Path, dst: Path) -> tuple[float, int, int]:
    """float32/PCM16 WAV → 单声道 16bit PCM WAV。返回 (时长秒, 采样率, 声道数)。"""
    d = src.read_bytes()
    if d[:4] != b"RIFF" or d[8:12] != b"WAVE":
        raise RuntimeError(f"{src}: 不是 WAV")
    pos, fmt, rate, ch, bits = 12, None, None, None, None
    data = b""
    while pos + 8 <= len(d):
        cid = d[pos:pos + 4]
        size = struct.unpack("<I", d[pos + 4:pos + 8])[0]
        body = d[pos + 8:pos + 8 + size]
        if cid == b"fmt ":
            # fmt tag / 声道数 / 采样率 / 字节率 / 块对齐 / 位深
            fmt, ch, rate, _, _, bits = struct.unpack("<HHIIHH", body[:16])
        elif cid == b"data":
            data = body
            break
        pos += 8 + size + (size & 1)
    if fmt is None or not data:
        raise RuntimeError(f"{src}: WAV 头/数据块不完整")
    if not rate or not ch:
        raise RuntimeError(f"{src}: WAV 头缺采样率/声道数")

    if fmt == 3 and bits == 32:                       # IEEE float
        samples = struct.unpack("<%df" % (len(data) // 4), data)
        pcm = b"".join(struct.pack("<h", max(-32768, min(32767, int(s * 32767))))
                       for s in samples)
        bits, align = 16, ch * 2
    elif fmt == 1 and bits == 16:                     # 已经是 PCM16
        pcm, align = data, ch * 2
    else:
        raise RuntimeError(f"{src}: 不支持的 WAV 格式 fmt={fmt} bits={bits}")

    block = align
    byte_rate = rate * block
    out = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE"
    out += b"fmt " + struct.pack("<IHHIIHH", 16, 1, ch, rate, byte_rate, block, bits)
    out += b"data" + struct.pack("<I", len(pcm)) + pcm
    dst.write_bytes(out)
    return len(pcm) / float(byte_rate), rate, ch


def _write_meta(out_dir: Path, kind: str, model_id: str,
                done: dict[str, dict]) -> None:
    """合并写入 preview_meta.json（只覆盖本次生成的音色条目）。"""
    meta_path = out_dir / "preview_meta.json"
    meta: dict = {}
    try:
        if meta_path.is_file():
            old = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(old, dict):
                meta = old
    except (OSError, ValueError):
        meta = {}
    voices = meta.get("voices")
    if not isinstance(voices, dict):
        voices = {}
    if kind == "qwen3":
        meta["sentence_template"] = PREVIEW_TEXT_TEMPLATE
        meta["sample_rate"] = 24000
    else:
        meta["higgs_sentence_template"] = PREVIEW_TEXT_TEMPLATE
    for vid, info in done.items():
        voices[vid] = info
    meta["voices"] = voices
    meta["updated"] = time.time()
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                         encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default="http://127.0.0.1:8000",
                    help="板子服务地址")
    ap.add_argument("--kind", choices=("qwen3", "higgs"), default="qwen3",
                    help="音色类别：qwen3=默认参考音色，higgs=注册表音色包音色")
    ap.add_argument("--out", default="",
                    help="样例输出目录；qwen3 默认卡片 static/previews，"
                         "higgs 必填（如 /userdata/assets/tts_voices/higgs_previews）")
    ap.add_argument("--model-id", default="",
                    help="显式模型 id；默认 qwen3-tts / higgs-tts")
    ap.add_argument("--only", default="",
                    help="只生成指定音色（逗号分隔）")
    ap.add_argument("--include-user", action="store_true",
                    help="higgs 时也包含用户克隆音色（默认只做 origin=pack）")
    args = ap.parse_args()

    base = args.base.rstrip("/")
    kind = args.kind
    model_id = args.model_id or (QWEN3_MODEL_ID if kind == "qwen3" else HIGGS_MODEL_ID)
    if args.out:
        out_dir = Path(args.out)
    elif kind == "qwen3":
        out_dir = PREVIEW_DIR
    else:
        print("--kind higgs 必须用 --out 指定输出目录"
              "（如 /userdata/assets/tts_voices/higgs_previews）", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        if kind == "qwen3":
            voices = _qwen3_voices(base)
        else:
            voices = _higgs_voices(base, include_user=args.include_user)
    except (urllib.error.URLError, RuntimeError) as exc:
        print(f"拿不到音色清单: {exc}", file=sys.stderr)
        print("（板子服务没起来，或对应模型没启动？）", file=sys.stderr)
        return 1

    only = [x.strip() for x in args.only.split(",") if x.strip()]
    if only:
        voices = [(vid, lb) for vid, lb in voices if vid in only]

    print(f"[{kind}] 音色 {len(voices)} 个（model_id={model_id}）: "
          f"{', '.join(v for v, _ in voices)}")
    tmp_dir = out_dir / ".tmp"
    tmp_dir.mkdir(exist_ok=True)
    done: dict[str, dict] = {}
    ok_n = 0
    try:
        for voice, label in voices:
            text = PREVIEW_TEXT_TEMPLATE % label
            tmp = tmp_dir / (voice + ".wav")
            dst = out_dir / (voice + ".wav")
            print(f"[{voice}] {label} 合成中…（{text}）", flush=True)
            _synth(base, model_id, voice, text, tmp)
            dur, rate, ch = _to_pcm16(tmp, dst)
            size = dst.stat().st_size
            done[voice] = {
                "file": dst.name,
                "label": label,
                "text": text,
                "model_id": model_id,
                "duration_sec": round(dur, 2),
                "sample_rate": rate,
                "channels": ch,
                "bytes": size,
                "updated": time.time(),
            }
            ok_n += 1
            print(f"[{voice}] ok  {dur:.1f}s  {rate}Hz/{ch}ch  {size // 1024} KB",
                  flush=True)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        if done:
            _write_meta(out_dir, kind, model_id, done)
    print(f"\n✅ {ok_n}/{len(voices)} 个样例写入 {out_dir}")
    return 0 if ok_n == len(voices) else 1


if __name__ == "__main__":
    raise SystemExit(main())
