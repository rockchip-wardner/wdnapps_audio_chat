#!/usr/bin/env python3
"""把离线资产包导入板端资产目录（校验 sha256、幂等、可 dry-run）。

    python scripts/import_dubbing_assets.py --bundle audiobook-dubbing-assets-<ver>.tar

逐文件处理：目标已存在且大小 + sha256 一致 → 跳过；否则解压到资产根内的 staging，
校验 sha256 后原子替换（``os.replace``）。清单之外的文件不动；资产目录里已有的其它
文件（例如重新合成产生的新缓存）也不动、不删。

预合成缓存（``<clip>/cache/<签名>.{mp4,json}``）不按清单里的文件名落盘，而是按
**当前签名**落盘：缓存键含原片 ``mtime_ns``（``dubbing.script_signature``），而 tar 只存
浮点秒、导入又是重新落盘，照清单名落盘的话片单会显示「未预合成」。清单里的文件都过
sha256，脚本与原片内容没变，换文件名等价于换缓存键；同一份包重复导入仍然幂等。
算不出签名时退回清单路径并告警，不影响导入本身。

写 ``/userdata/assets/...`` 需要 root（服务以 root 运行；手动导入请用 ``sudo -n``）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

KIND = "wardner-audiobook-dubbing-assets"
_CHUNK = 1 << 20
_ASSETS_DEFAULT = os.environ.get("AB_DUBBING_ASSETS") or "/userdata/assets/audiobook/dubbing"
#: 清单里的 clip_id / 缓存签名 / 缓存路径：拼路径前先过一遍，别让上传的清单把文件写到根外。
_CLIP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SIG_RE = re.compile(r"^[0-9a-f]{8,64}$")
_CACHE_PATH_RE = re.compile(r"^([A-Za-z0-9_-]{1,64})/cache/([0-9a-f]{8,64})\.(mp4|json)$")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_rel(rel: str) -> str:
    p = PurePosixPath(rel)
    if not rel or p.is_absolute() or ".." in p.parts or "\\" in rel:
        raise ValueError("清单路径非法：%r" % rel)
    return p.as_posix()


def _current_cache_sigs(root: Path, manifest: dict) -> dict:
    """按当前状态重算每个片段的缓存签名：``{clip_id: 签名}``。

    必须在原片落盘之后调用（签名依赖原片的大小与 mtime）。算不出来就少一个映射，
    那个片段的缓存退回清单路径（片单会显示「未预合成」）。
    """
    out: dict = {}
    clips = [c for c in (manifest.get("clips") or []) if isinstance(c, dict)]
    if not clips:
        return out
    try:
        # 卡片代码按 AB_DUBBING_ASSETS 找资产根；指到本次导入的根，免得它去猜宿主路径。
        os.environ["AB_DUBBING_ASSETS"] = str(root)
        from wdnapps_audio_chat.cards.audiobook import dubbing as svc_dub
        from wdnapps_audio_chat.cards.audiobook import service as svc
    except Exception as exc:  # noqa: BLE001
        print("[WARN] 无法重算缓存签名，预合成成品可能显示为「未预合成」：%s" % exc,
              file=sys.stderr)
        return out
    for c in clips:
        cid = str(c.get("clip_id") or "").strip()
        if not _CLIP_ID_RE.match(cid):
            continue
        try:
            preset = svc._read_json(root / "presets" / (cid + ".json"))
            if str((preset or {}).get("clip_id") or "") != cid:
                raise ValueError("preset clip_id 与清单不一致")
            # check_voice=False：音色注册表要宿主 app 才读得到，这里只校验结构。
            svc_dub._validate_preset(preset, check_voice=False)
            sig = svc_dub.script_signature(svc_dub._script_from_preset(preset))
        except Exception as exc:  # noqa: BLE001
            print("[WARN] %s 缓存签名重算失败：%s" % (cid, exc), file=sys.stderr)
            continue
        if _SIG_RE.match(sig or ""):
            out[cid] = sig
    return out


def _cache_target(rel: str, sig_map: dict) -> str:
    """预合成缓存的实际落点（相对资产根）：按当前签名取名，其余路径原样。"""
    m = _CACHE_PATH_RE.match(rel)
    if not m:
        return rel
    sig_now = sig_map.get(m.group(1))
    if not sig_now:
        return rel
    return "%s/cache/%s.%s" % (m.group(1), sig_now, m.group(3))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="导入配音离线资产包")
    ap.add_argument("--bundle", required=True, help="资产包 tar 路径")
    ap.add_argument("--root", default=_ASSETS_DEFAULT,
                    help="资产根目录（默认 %s）" % _ASSETS_DEFAULT)
    ap.add_argument("--dry-run", action="store_true", help="只报告会改什么，不写盘")
    ap.add_argument("--chown", default="", help="落地后把文件属主改成 user[:group]（需要 root）")
    args = ap.parse_args(argv)

    bundle = Path(args.bundle).expanduser()
    if not bundle.is_file():
        print("资产包不存在：%s" % bundle, file=sys.stderr)
        return 2
    root = Path(args.root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    root_real = root.resolve()

    added = updated = unchanged = failed = 0
    rekeyed_clips: set = set()
    sig_map: dict = {}
    with tarfile.open(bundle, "r") as tar:
        try:
            manifest = json.loads(tar.extractfile("manifest.json").read().decode("utf-8"))
        except KeyError:
            print("资产包里没有 manifest.json", file=sys.stderr)
            return 2
        if manifest.get("kind") != KIND:
            print("清单 kind 不对：%r" % manifest.get("kind"), file=sys.stderr)
            return 2
        entries = manifest.get("files") or []
        if not entries:
            print("清单里没有文件", file=sys.stderr)
            return 2
        print("资产包版本 %s：片段 %d 个，文件 %d 个 → %s"
              % (manifest.get("version"), len(manifest.get("clips") or []), len(entries), root))
        if args.dry_run:
            print("（dry-run：只报告，不写盘；预合成缓存按清单路径报告，实际导入会按当前签名落盘）")

        members = {m.name: m for m in tar.getmembers() if m.isfile()}
        listed = {str(e.get("path") or "") for e in entries}
        extra = sorted(n for n in members if n not in listed and n != "manifest.json")
        if extra:
            print("[WARN] 资产包里 %d 个清单外文件被忽略：%s" % (len(extra), ", ".join(extra[:5])))

        staging_ctx = None if args.dry_run else tempfile.TemporaryDirectory(
            prefix=".import-staging-", dir=str(root))
        staging = Path(staging_ctx.name) if staging_ctx else None
        try:
            plain, cache = [], []
            for ent in entries:
                rel_raw = str(ent.get("path") or "")
                (cache if _CACHE_PATH_RE.match(rel_raw) else plain).append(ent)
            for group, is_cache in ((plain, False), (cache, True)):
                if is_cache and not args.dry_run:
                    # 先把原片 / preset 落盘，再重算签名：签名依赖原片的大小与 mtime。
                    sig_map = _current_cache_sigs(root, manifest)
                for ent in group:
                    rel_raw = str(ent.get("path") or "")
                    try:
                        rel = _safe_rel(rel_raw)
                        size = int(ent.get("size"))
                        sha = str(ent.get("sha256") or "")
                        rel_tar = _cache_target(rel, sig_map) if is_cache else rel
                        if rel_tar != rel:
                            rekeyed_clips.add(_CACHE_PATH_RE.match(rel).group(1))
                        target = root / rel_tar
                        resolved = target.resolve()
                        if resolved != root_real and root_real not in resolved.parents:
                            raise ValueError("目标越界：%s" % rel_tar)
                        member = members.get(rel)
                        if member is None:
                            raise ValueError("资产包里缺这个文件")
                        if target.is_file() and target.stat().st_size == size and _sha256(target) == sha:
                            unchanged += 1
                            continue
                        action = "更新" if target.exists() else "新增"
                        if args.dry_run:
                            print("  [%s] %s" % (action, rel_tar))
                            added += 1
                            continue
                        stage = staging / rel_tar
                        stage.parent.mkdir(parents=True, exist_ok=True)
                        with tar.extractfile(member) as src, stage.open("wb") as dst:
                            shutil.copyfileobj(src, dst, _CHUNK)
                        if stage.stat().st_size != size or _sha256(stage) != sha:
                            raise ValueError("校验失败（大小或 sha256 与清单不符）")
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(stage, target)
                        os.chmod(target, 0o644)
                        if args.chown:
                            user, _, group = args.chown.partition(":")
                            shutil.chown(target, user=user, group=group or None)
                        print("  [%s] %s" % (action, rel_tar))
                        if action == "新增":
                            added += 1
                        else:
                            updated += 1
                    except Exception as exc:  # noqa: BLE001
                        failed += 1
                        print("  [失败] %s：%s" % (rel_raw, exc), file=sys.stderr)
        finally:
            if staging_ctx is not None:
                staging_ctx.cleanup()

    print("新增 %d / 更新 %d / 未变 %d / 失败 %d" % (added, updated, unchanged, failed))
    if args.dry_run:
        return 1 if failed else 0

    bad = []
    for ent in entries:
        try:
            rel = _safe_rel(str(ent.get("path") or ""))
            target = root / _cache_target(rel, sig_map)
            if not target.is_file() or target.stat().st_size != int(ent.get("size")) \
                    or _sha256(target) != str(ent.get("sha256") or ""):
                bad.append(rel)
        except Exception:  # noqa: BLE001
            bad.append(str(ent.get("path")))
    if bad:
        print("落地后复核不一致：%s" % ", ".join(bad[:10]), file=sys.stderr)
        return 1
    print("落地后复核：清单 %d 个文件全部一致" % len(entries))
    print("预合成缓存按当前签名落盘 %d 个" % len(rekeyed_clips))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
