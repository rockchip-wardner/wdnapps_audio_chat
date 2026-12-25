#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""影视配音：把录屏原片放进板端资产目录，并生成骨架 preset。

用法（板端）::

    .venv/bin/python -B scripts/prepare_dubbing_clip.py \\
        --clip-id clip01 --video /tmp/clip01.mp4 --title "《示例》天台对峙" \\
        --work "示例作品" --year 1994 --platform "内部录屏" \\
        --timecode "00:12:31–00:14:02" --recorded-at 2026-12-25

做的事：

1. 读容器头确认时长/帧率/宽高（板端无 ffmpeg，用 PyAV 只读容器头）；
2. 把原片复制到 ``<assets>/<clip_id>/video.mp4``（默认
   ``/userdata/assets/audiobook/dubbing``，属主 root ⇒ 需 ``sudo -n`` 或先建好目录）；
3. 可选复制封面到 ``<assets>/<clip_id>/poster.jpg``；
4. 在 ``presets/dubbing/<clip_id>.json`` 生成**骨架**（speakers/sentences 待人工补齐）。

⚠️ 素材红线：只放未加技术措施的片源，仅限内部演示、成品不外传；每段 1–2 分钟；
原片/封面只进板端资产目录，不进 git。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

_PRESET_DIR_DEFAULT = (Path(__file__).resolve().parent.parent / "src" / "wdnapps_audio_chat"
                       / "cards" / "audiobook" / "presets" / "dubbing")
_ASSETS_DIR_DEFAULT = Path(os.environ.get("AB_DUBBING_ASSETS")
                           or "/userdata/assets/audiobook/dubbing")
CLIP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _probe(path: Path) -> dict:
    try:
        import av
    except Exception as exc:  # noqa: BLE001
        raise SystemExit("需要 PyAV 才能读视频元信息（请用板端 venv 的 python）：%s" % exc)
    try:
        with av.open(str(path), timeout=(5.0, 15.0)) as c:
            vs = next((s for s in c.streams if s.type == "video"), None)
            if vs is None:
                raise SystemExit("源文件里没有视频轨：%s" % path)
            has_audio = any(s.type == "audio" for s in c.streams)
            dur = 0.0
            try:
                if vs.duration and vs.time_base:
                    dur = float(vs.duration * vs.time_base)
            except Exception:  # noqa: BLE001
                dur = 0.0
            if dur <= 0:
                try:
                    dur = float(c.duration or 0) / 1_000_000.0
                except Exception:  # noqa: BLE001
                    dur = 0.0
            fps = 0.0
            try:
                fps = float(vs.average_rate or 0)
            except Exception:  # noqa: BLE001
                fps = 0.0
            if fps < 1 or fps > 120:
                try:
                    fps = float(vs.guessed_rate or 0)
                except Exception:  # noqa: BLE001
                    fps = 0.0
            return {
                "duration_sec": round(dur, 3),
                "fps": int(round(fps)) if 1 <= fps <= 120 else 25,
                "width": int(vs.width or 0),
                "height": int(vs.height or 0),
                "has_audio": bool(has_audio),
            }
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SystemExit("读取视频失败：%s（%s）" % (path, exc))


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dst)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="准备影视配音片段：原片入资产目录 + 生成骨架 preset")
    ap.add_argument("--clip-id", required=True, help="片段 id（字母数字_-，1–64 位）")
    ap.add_argument("--video", required=True, help="录屏原片路径（mp4/mov/mkv）")
    ap.add_argument("--title", default="", help="片段标题")
    ap.add_argument("--work", default="", help="作品名")
    ap.add_argument("--year", type=int, default=0, help="作品年份")
    ap.add_argument("--platform", default="", help="片源平台/介质")
    ap.add_argument("--timecode", default="", help="原片时间码（如 00:12:31–00:14:02）")
    ap.add_argument("--recorded-at", default="", help="录制日期（默认今天）")
    ap.add_argument("--license", default="内部演示，不对外分发", help="授权/使用范围说明")
    ap.add_argument("--voice-consent", default="配音音色为自制/授权干声克隆，非原片演员声音",
                    help="配音音色来源与授权说明")
    ap.add_argument("--poster", default="", help="可选：封面图路径（jpg/png）")
    ap.add_argument("--preset-dir", default=str(_PRESET_DIR_DEFAULT), help="preset 输出目录")
    ap.add_argument("--assets-dir", default=str(_ASSETS_DIR_DEFAULT), help="板端原片资产根目录")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的原片/封面/preset")
    args = ap.parse_args(argv)

    clip_id = args.clip_id.strip()
    if not CLIP_ID_RE.match(clip_id):
        print("clip_id 非法：%r（必须匹配 ^[A-Za-z0-9_-]{1,64}$）" % args.clip_id, file=sys.stderr)
        return 2
    src = Path(args.video).expanduser()
    if not src.is_file():
        print("原片不存在：%s" % src, file=sys.stderr)
        return 2
    if src.suffix.lower() not in (".mp4", ".mov", ".mkv"):
        print("只支持 .mp4 / .mov / .mkv：%s" % src, file=sys.stderr)
        return 2
    meta = _probe(src)
    if not (60.0 <= meta["duration_sec"] <= 120.0):
        print("⚠️  提示：片段时长 %.2f s 不在 60–120 s 建议范围内（正式演示素材请截 1–2 分钟）"
              % meta["duration_sec"])

    assets_dir = Path(args.assets_dir).expanduser()
    clip_dir = assets_dir / clip_id
    dst_video = clip_dir / "video.mp4"
    preset_dir = Path(args.preset_dir).expanduser()
    preset_path = preset_dir / (clip_id + ".json")

    if preset_path.is_file() and not args.force:
        print("preset 已存在：%s（加 --force 覆盖）" % preset_path, file=sys.stderr)
        return 2
    if dst_video.is_file() and not args.force and src.resolve() != dst_video.resolve():
        print("原片已存在：%s（加 --force 覆盖）" % dst_video, file=sys.stderr)
        return 2

    try:
        if src.resolve() != dst_video.resolve():
            _atomic_copy(src, dst_video)
        if args.poster:
            psrc = Path(args.poster).expanduser()
            if not psrc.is_file():
                print("封面不存在：%s" % psrc, file=sys.stderr)
                return 2
            ext = psrc.suffix.lower()
            pname = "poster.png" if ext == ".png" else "poster.jpg"
            _atomic_copy(psrc, clip_dir / pname)
        preset_dir.mkdir(parents=True, exist_ok=True)
        title = args.title.strip() or ("片段 " + clip_id)
        preset = {
            "kind": "dubbing-script",
            "version": 1,
            "clip_id": clip_id,
            "title": title,
            "source": {
                "work": args.work.strip() or "待填写",
                "year": int(args.year or 0),
                "origin": "录屏（内部演示）",
                "platform": args.platform.strip() or "待填写",
                "timecode": args.timecode.strip() or "待填写",
                "recorded_at": args.recorded_at.strip() or time.strftime("%Y-%m-%d"),
                "license": args.license.strip(),
                "voice_consent": args.voice_consent.strip(),
            },
            "video": {
                "file": "video.mp4",
                "duration_sec": meta["duration_sec"],
                "fps": meta["fps"],
                "width": meta["width"],
                "height": meta["height"],
            },
            "speakers": [
                {"id": "A", "name": "角色A", "gender": "", "age_group": "", "voice": ""}
            ],
            "sentences": [],
            "_todo": ("补齐 speakers[].voice（自制/授权干声克隆音色，如 dub_male_01）与 "
                      "sentences（i/speaker/text/start/end/emotion/strength/prosody），"
                      "再用 scripts/verify_audiobook_dubbing.py 校验"),
        }
        tmp = preset_path.with_name(preset_path.name + ".tmp")
        tmp.write_text(json.dumps(preset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, preset_path)
    except PermissionError as exc:
        print("写入失败（权限不足）：%s" % exc, file=sys.stderr)
        print("板端 /userdata/assets 属主 root，可先：", file=sys.stderr)
        print("  sudo -n mkdir -p %s && sudo -n chown -R rockchip:rockchip %s" % (
            clip_dir, assets_dir), file=sys.stderr)
        return 3

    print("原片已放置：%s（%.2f s · %dx%d · %s fps · 音轨=%s）" % (
        dst_video, meta["duration_sec"], meta["width"], meta["height"],
        meta["fps"], "有" if meta["has_audio"] else "无"))
    print("骨架 preset：%s" % preset_path)
    if not meta["has_audio"]:
        print("⚠️  原片没有音轨：对比播放时左耳听不到原声，但配音进度不受影响")
    print("下一步：补齐 speakers[].voice 与 sentences 后运行 "
          "`.venv/bin/python -B scripts/verify_audiobook_dubbing.py --fixture %s`" % preset_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
