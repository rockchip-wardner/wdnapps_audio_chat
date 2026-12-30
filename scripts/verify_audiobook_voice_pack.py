#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""有声书：50 音色库专项校验（manifest / 注册表 / 参考音频 / 试听 / 默认回落行为）。

2026-12-23：原 58 个中删除 09–16「经典音色·精品变体」（与经典音色听感接近），剩 50 个。

用法::

    .venv/bin/python -B scripts/verify_audiobook_voice_pack.py
    .venv/bin/python -B scripts/verify_audiobook_voice_pack.py --http

默认只做本机文件与纯函数校验；--http 追加试听接口与 /voices 接口校验。
不启动模型、不合成、不出声。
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

_SCRIPTS_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SCRIPTS_DIR.parent
_HOST_ROOT_DEFAULT = "/home/rockchip/.wardner/wdnwebui"

OLD_IDS = ("ab_mature_m", "ab_sweet_f", "ab_cheer_m", "ab_bright_m", "ab_gentle_f")
REMOVED_IDS = tuple("ab_v%02d" % i for i in range(9, 17))
EXPECT_IDS = ["ab_v%02d" % i for i in range(1, 59) if not (9 <= i <= 16)]
POOL_OFF_IDS = ("ab_v20", "ab_v36", "ab_v49")
PACK_DIR = Path("/userdata/assets/audiobook/voice_pack")
REG_DIR = Path("/userdata/assets/tts_voices/higgs")
PREVIEW_DIR = Path("/userdata/assets/tts_voices/higgs_previews")

_FAILED: list[str] = []


def _bootstrap(host_root: str) -> None:
    for p in (str(_PLUGIN_ROOT / "src"), host_root):
        if p not in sys.path:
            sys.path.insert(0, p)


def _svc(host_root: str):
    _bootstrap(host_root)
    from wdnapps_audio_chat.cards.audiobook import service as svc
    return svc


def check(ok: bool, label: str, detail: str = "") -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if not ok:
        if detail:
            print(f"       {detail}")
        _FAILED.append(label)
    return ok


def _wav_info(path: Path):
    with wave.open(str(path), "rb") as w:
        return {"sr": w.getframerate(), "ch": w.getnchannels(),
                "width": w.getsampwidth(), "frames": w.getnframes(),
                "dur": round(w.getnframes() / float(w.getframerate()), 3)}


def _http_get(url: str, timeout: float = 30.0):
    ctx = ssl._create_unverified_context()
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, context=ctx, timeout=timeout) as r:
        return r.status, r.headers.get("Content-Type", ""), r.read()


def file_checks(svc, host_root: str) -> None:
    print("=== 1. manifest / 列表 ===")
    t0 = time.time()
    voices = svc.list_voices()
    dt = time.time() - t0
    print(f"       list_voices() 耗时 {dt:.3f}s，共 {len(voices)} 个")
    ids = [v["id"] for v in voices]
    pack_ids = [v["id"] for v in voices if v.get("kind") == "pack"]
    expect = EXPECT_IDS
    check(len(pack_ids) == 50, "pack 音色 50 个", f"实际 {len(pack_ids)}")
    check(sorted(pack_ids) == expect, "pack 音色编号 = ab_v01..08 + ab_v17..58 齐全")
    check(not any(i in ids for i in REMOVED_IDS), "已删 8 个精品变体(09–16)不在列表",
          str([i for i in ids if i in REMOVED_IDS]))
    check(not any(i in ids for i in OLD_IDS), "旧 5 音色已不在列表", str([i for i in ids if i in OLD_IDS]))
    check(all(v.get("preview") for v in voices if v.get("kind") == "pack"), "每个 pack 音色都有 preview URL")

    man = json.loads((PACK_DIR / "voices.json").read_text(encoding="utf-8"))
    entries = man.get("voices") or []
    check(len(entries) == 50, "voices.json 条目 50", str(len(entries)))
    by_id = {e["id"]: e for e in entries}
    check(set(by_id) == set(expect), "voices.json ID 集合正确")

    print("=== 2. manifest 字段 ===")
    bad_pool = [e["id"] for e in entries if (e.get("pool", True) is False) != (e["id"] in POOL_OFF_IDS)]
    check(not bad_pool, "pool=false 只对 20/36/49", str(bad_pool))
    check(all(e.get("ref_seconds") in (4, 10) for e in entries), "ref_seconds ∈ {4,10}")
    rs = {e["id"]: e["ref_seconds"] for e in entries}
    print(f"       ref_seconds 分布: {sorted(set(rs.values()))}")
    if 10 in set(rs.values()):
        bad_rt = [e["id"] for e in entries if e["ref_seconds"] == 10 and len(str(e.get("ref_text") or "").strip()) < 20]
        check(not bad_rt, "10 秒参考都带完整 ref_text（>=20字）", str(bad_rt[:5]))
    if 4 in set(rs.values()):
        bad_rt4 = [e["id"] for e in entries if e["ref_seconds"] == 4 and e.get("ref_text")]
        check(not bad_rt4, "4 秒参考不带 ref_text（避免文不对音）", str(bad_rt4[:5]))
    check(all(e.get("origin") == "pack" for e in entries), "manifest origin=pack")

    print("=== 3. 参考音频文件 ===")
    bad_fmt, bad_len = [], []
    for e in entries:
        p = PACK_DIR / e["file"]
        if not p.is_file():
            bad_fmt.append(e["id"])
            continue
        info = _wav_info(p)
        if info["sr"] != 24000 or info["ch"] != 1 or info["width"] != 2:
            bad_fmt.append((e["id"], info))
        if e["ref_seconds"] == 10 and info["frames"] != 240000:
            bad_len.append((e["id"], info["frames"]))
        if e["ref_seconds"] == 4 and info["frames"] <= 96000:
            bad_len.append((e["id"], info["frames"]))
    check(not bad_fmt, "50 个参考 WAV 均为 24kHz/mono/16-bit", str(bad_fmt[:3]))
    check(not bad_len, "参考 WAV 长度与 ref_seconds 一致", str(bad_len[:3]))

    print("=== 4. 注册表 ===")
    reg_bad, meta_bad = [], []
    for e in entries:
        wav = REG_DIR / (e["id"] + ".wav")
        js = REG_DIR / (e["id"] + ".json")
        if not wav.is_file() or not js.is_file():
            reg_bad.append(e["id"])
            continue
        meta = json.loads(js.read_text(encoding="utf-8"))
        for k in ("label", "group", "gender", "age", "accent", "tags", "ref_seconds"):
            if meta.get(k) != e.get(k):
                meta_bad.append((e["id"], k, meta.get(k), e.get(k)))
        # 注册表 source 是 _pack_source_str() 压成的字符串（manifest 里是 dict）
        if meta.get("source") != svc._pack_source_str(e):
            meta_bad.append((e["id"], "source", meta.get("source"), svc._pack_source_str(e)))
        if meta.get("origin") != "pack":
            meta_bad.append((e["id"], "origin", meta.get("origin")))
        if e.get("ref_text") and meta.get("ref_text") != e.get("ref_text"):
            meta_bad.append((e["id"], "ref_text"))
        if wav.read_bytes() != (PACK_DIR / e["file"]).read_bytes():
            meta_bad.append((e["id"], "wav_mismatch"))
    check(not reg_bad, "注册表 50 组 wav+json 齐全", str(reg_bad[:5]))
    check(not meta_bad, "注册表 JSON 与 manifest 一致", str(meta_bad[:5]))

    print("=== 5. 试听 ===")
    prev_bad = []
    for e in entries:
        p = PREVIEW_DIR / (e["id"] + ".wav")
        if not p.is_file():
            prev_bad.append(e["id"])
            continue
        info = _wav_info(p)
        if info["sr"] != 24000 or info["ch"] != 1 or info["width"] != 2 or not (5.5 <= info["dur"] <= 9.0):
            prev_bad.append((e["id"], info))
    check(not prev_bad, "50 个试听 WAV 齐全且格式/时长正常", str(prev_bad[:3]))
    pm = PREVIEW_DIR / "preview_meta.json"
    try:
        meta = json.loads(pm.read_text(encoding="utf-8"))
        have = meta.get("voices") or {}
        check(len(have) == 50 and all(i in have for i in expect), "preview_meta 50 条",
              f"实际 {len(have)}")
        check(not any(i in have for i in OLD_IDS), "preview_meta 无旧音色条目")
        check(not any(i in have for i in REMOVED_IDS), "preview_meta 无已删 09–16 条目",
              str([i for i in REMOVED_IDS if i in have]))
    except Exception as exc:  # noqa: BLE001
        check(False, "preview_meta.json 可读", str(exc))

    print("=== 6. 旧音色 / 已删音色残留 ===")
    left, left_removed = [], []
    for root in (PACK_DIR, REG_DIR, PREVIEW_DIR):
        for p in root.iterdir():
            if p.name.startswith(OLD_IDS) or any(o in p.name for o in OLD_IDS):
                left.append(str(p))
            if any(p.name.startswith(r + ".") for r in REMOVED_IDS):
                left_removed.append(str(p))
    check(not left, "/userdata/assets 下无旧音色文件残留", str(left[:5]))
    check(not left_removed, "/userdata/assets 下无已删 09–16 文件残留", str(left_removed[:5]))

    print("=== 7. 轮转池 / 默认回落行为 ===")
    valid = svc._valid_voice_ids()
    pool = svc._extra_voice_pool(valid)
    check(all(i not in pool for i in POOL_OFF_IDS), "轮转池不含 20/36/49", str([i for i in pool if i in POOL_OFF_IDS]))
    check(any(i in pool for i in expect), "轮转池非空", str(len(pool)))
    p = svc._normalize_params({})
    check(p["narrator_voice"] in valid and p["host_a_voice"] in valid and p["host_b_voice"] in valid,
          "默认参数音色都有效", str({k: p[k] for k in ("narrator_voice", "host_a_voice", "host_b_voice")}))
    check(p["host_a_voice"] != p["host_b_voice"], "播客 A/B 默认音色不同",
          f"{p['host_a_voice']} vs {p['host_b_voice']}")
    vm = svc._default_voice_map(["narrator", "A", "B"], {"narrator_voice": "ab_mature_m",
                                                        "host_a_voice": "ab_mature_m",
                                                        "host_b_voice": "ab_sweet_f"},
                                "podcast")
    check(vm["narrator"]["voice"] in valid, "无效旁白回落到有效音色", vm["narrator"]["voice"])
    check(vm["A"]["voice"] != vm["B"]["voice"], "无效 A/B 回落后仍不同",
          f"{vm['A']['voice']} vs {vm['B']['voice']}")

    print("=== 8. TTS 卡音色目录 ===")
    try:
        from wdnapps_audio_chat.cards.tts import service as tsvc
        cat = tsvc.higgs_voice_catalog()
        cids = {v["id"] for v in (cat.get("voices") or [])}
        check(all(i in cids for i in expect) and not any(i in cids for i in REMOVED_IDS),
              "TTS 卡可见 50 个新音色且不含已删 09–16", str(len(cids)))
        check(not any(i in cids for i in OLD_IDS), "TTS 卡不含旧音色")
        dv = tsvc.higgs_default_voice()
        check(dv in valid, "TTS 卡默认音色有效", dv)
    except Exception as exc:  # noqa: BLE001
        check(False, "TTS 卡音色目录校验", str(exc))


def http_checks(svc, host_root: str, base: str) -> None:
    print("=== 9. HTTP 接口 ===")
    ctx = ssl._create_unverified_context()
    expect = EXPECT_IDS

    def get_json(url):
        with urllib.request.urlopen(url, context=ctx, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))

    try:
        j = get_json(base + "/api/audiobook/voices")
        ids = [v["id"] for v in (j.get("voices") or [])]
        check(len([i for i in ids if i.startswith("ab_v") and i[4:].isdigit()]) == 50,
              "HTTP /api/audiobook/voices 有 50 个新音色", str(len(ids)))
        check(not any(i in ids for i in OLD_IDS), "HTTP 列表不含旧音色")
        check(not any(i in ids for i in REMOVED_IDS), "HTTP 列表不含已删 09–16",
              str([i for i in REMOVED_IDS if i in ids]))
    except Exception as exc:  # noqa: BLE001
        check(False, "HTTP /api/audiobook/voices", str(exc))
        return
    bad = []
    for vid in expect:
        try:
            st, ctype, raw = _http_get(base + f"/api/audiobook/voices/{vid}/preview")
            if st != 200 or "audio" not in ctype or len(raw) < 2000:
                bad.append((vid, st, ctype, len(raw)))
        except Exception as exc:  # noqa: BLE001
            bad.append((vid, str(exc)[:80]))
    check(not bad, "50 个试听接口均 200", str(bad[:3]))
    gone_bad = []
    for vid in REMOVED_IDS:
        try:
            _http_get(base + f"/api/audiobook/voices/{vid}/preview")
            gone_bad.append((vid, 200))
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                gone_bad.append((vid, exc.code))
        except Exception as exc:  # noqa: BLE001
            gone_bad.append((vid, str(exc)[:60]))
    check(not gone_bad, "已删 09–16 试听接口返回 404", str(gone_bad[:3]))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host-root", default=_HOST_ROOT_DEFAULT)
    ap.add_argument("--http", action="store_true", help="追加 HTTP 接口校验")
    ap.add_argument("--base", default="https://127.0.0.1:8000")
    args = ap.parse_args()
    svc = _svc(args.host_root)
    file_checks(svc, args.host_root)
    if args.http:
        http_checks(svc, args.host_root, args.base)
    print("\n结果：", "全部通过" if not _FAILED else f"{len(_FAILED)} 项失败")
    return 1 if _FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
