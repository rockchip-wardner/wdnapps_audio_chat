#!/usr/bin/env python3
"""把板端配音资产打成离线资产包（tar + 清单）。

资产不进 git：代码仓只留代码与 ``presets/dubbing/_sample.json`` 模板；预置脚本、
原片、封面与预合成成品都放在板端资产目录，用本脚本打成包投递（后续可换成在线更新）。

产出 ``<out>/audiobook-dubbing-assets-<version>.tar``::

    manifest.json                     清单：版本 / 片段 / 每个文件的相对路径、大小、sha256
    presets/<clip_id>.json            预置脚本（台词、说话人、时间轴）
    presets/_hidden.json              下线片段名单（有才收）
    <clip_id>/video.mp4               原片
    <clip_id>/poster.jpg              封面（有才收）
    <clip_id>/cache/<sig>.mp4|.json   当前脚本签名对应的预合成成品（有才收）

清单里只有路径、大小与哈希，不含台词与来源信息。打包只读，不改资产目录。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import tarfile
import time
from pathlib import Path

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_HOST_ROOT_DEFAULT = "/home/rockchip/.wardner/wdnwebui"
KIND = "wardner-audiobook-dubbing-assets"
_CHUNK = 1 << 20


def _bootstrap(host_root: str) -> None:
    for p in (str(_PLUGIN_ROOT / "src"), host_root):
        if p not in sys.path:
            sys.path.insert(0, p)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="把板端配音资产打成离线资产包")
    ap.add_argument("--host-root", default=_HOST_ROOT_DEFAULT)
    ap.add_argument("--root", default="", help="资产根目录（默认配音模块的资产根）")
    ap.add_argument("--out", default="", help="输出目录（默认 <资产根>/../bundles）")
    ap.add_argument("--version", default="", help="清单版本号（默认 YYYYMMDD-HHMM）")
    ap.add_argument("--allow-incomplete", action="store_true",
                    help="缺原片或缺预合成成品时仍然打包（默认缺了就报错）")
    args = ap.parse_args(argv)

    _bootstrap(args.host_root)
    from wdnapps_audio_chat.cards.audiobook import dubbing as dub

    root = Path(args.root).expanduser() if args.root else dub._dubbing_root()
    presets = root / "presets"
    if not presets.is_dir():
        print("预置脚本目录不存在：%s" % presets, file=sys.stderr)
        return 2

    files: list = []   # (绝对路径, 相对路径, 大小, sha256)
    clips: list = []
    problems: list = []

    def add(path: Path) -> None:
        files.append((path, path.relative_to(root).as_posix(),
                      path.stat().st_size, _sha256(path)))

    hidden = presets / "_hidden.json"
    if hidden.is_file():
        add(hidden)

    for pp in sorted(presets.glob("*.json")):
        if pp.name.startswith("_"):
            continue
        try:
            data = json.loads(pp.read_text(encoding="utf-8"))
            cid = str(data.get("clip_id") or "")
            if cid != pp.stem:
                raise ValueError("clip_id(%r) 与文件名不一致" % cid)
            sig = dub.script_signature(dub._script_from_preset(data))
        except Exception as exc:  # noqa: BLE001
            problems.append("preset %s 非法：%s" % (pp.name, exc))
            continue
        add(pp)

        vname = str((data.get("video") or {}).get("file") or "video.mp4").strip()
        video = root / cid / vname
        has_video = video.is_file()
        if has_video:
            add(video)
        else:
            problems.append("片段 %s 缺原片：%s" % (cid, video))

        poster = None
        for name in ("poster.jpg", "poster.png"):
            cand = root / cid / name
            if cand.is_file():
                poster = cand
                add(cand)
                break

        cdir = root / cid / "cache"
        cache_mp4 = cdir / (sig + ".mp4")
        cache_json = cdir / (sig + ".json")
        has_predub = cache_mp4.is_file() and cache_json.is_file()
        if has_predub:
            add(cache_mp4)
            add(cache_json)
        else:
            problems.append("片段 %s 缺当前签名(%s)的预合成成品" % (cid, sig))
        if cdir.is_dir():
            extra = sorted(p.name for p in cdir.iterdir()
                           if p.is_file() and not p.name.startswith(sig + "."))
            if extra:
                print("[WARN] 片段 %s 有未打包的旧缓存：%s" % (cid, ", ".join(extra)))

        clips.append({
            "clip_id": cid,
            "title": str(data.get("title") or ""),
            "duration_sec": float((data.get("video") or {}).get("duration_sec") or 0.0),
            "signature": sig,
            "has_video": has_video,
            "has_poster": poster is not None,
            "has_predub": has_predub,
        })

    if not clips:
        print("没有任何可打包的片段", file=sys.stderr)
        return 2
    if problems and not args.allow_incomplete:
        for x in problems:
            print("[ERROR] %s" % x, file=sys.stderr)
        print("加 --allow-incomplete 可仍然打包", file=sys.stderr)
        return 1
    for x in problems:
        print("[WARN] %s" % x)

    version = args.version or time.strftime("%Y%m%d-%H%M")
    out_dir = Path(args.out).expanduser() if args.out else root.parent / "bundles"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / ("audiobook-dubbing-assets-%s.tar" % version)

    manifest = {
        "kind": KIND,
        "version": version,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": str(root),
        "clips": clips,
        "files": [{"path": rel, "size": size, "sha256": sha}
                  for (_p, rel, size, sha) in files],
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    tmp = out_path.with_name(out_path.name + ".tmp")
    with tarfile.open(tmp, "w") as tar:
        ti = tarfile.TarInfo("manifest.json")
        ti.size = len(manifest_bytes)
        ti.mtime = int(time.time())
        ti.mode = 0o644
        tar.addfile(ti, io.BytesIO(manifest_bytes))
        for (path, rel, _size, _sha) in files:
            ti = tar.gettarinfo(str(path), arcname=rel)
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            ti.mode = 0o644
            with path.open("rb") as fh:
                tar.addfile(ti, fh)
    tmp.replace(out_path)

    total = sum(size for (_p, _rel, size, _sha) in files)
    print("片段 %d 个，文件 %d 个，合计 %.1f MB" % (len(clips), len(files), total / 1048576.0))
    print("清单版本：%s" % version)
    print("资产包：%s（%.1f MB）" % (out_path, out_path.stat().st_size / 1048576.0))
    print("资产包 sha256：%s" % _sha256(out_path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
