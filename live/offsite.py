"""把日切快照同步到**第二份物理位置**（异地副本）。

为什么单独一层
--------------
`live/backup.py` 的 zip 是账本唯一副本的**历史版本**，但它和账本同在
`data/` 下、同一块盘：盘挂了、目录被误删、或备份线程自己写坏，两份一起没。
本模块只做一件事：把已经验证过的 zip 复制到配置指定的另一个位置。

设计取舍（和 backup.py 一脉相承）
------------------------------
- **只搬 zip，不碰 `config/`**：`.env` 里是 LLM API key，扩散密钥比丢账本更糟。
- **先校验再复制**：源 zip 先 `testzip()`，坏包不扩散到异地（否则"有备份"
  的假象比没有备份更危险）。目标侧用 sha256 比对，不用 mtime——同步盘、
  手工拷贝、解压都会改 mtime。
- **原子写**：目标侧同样 tmp + `os.replace`，同步到一半断电不会留下假 zip。
- **目标侧也轮转**：保留最近 RETENTION_DAYS 份，否则异地目录会无限涨。
  只删本模块自己生成的 `YYYY-MM-DD.zip`，不碰目标目录里的任何别的东西。
- **失败只记日志，绝不抛**：备份链路上的任何异常都不能挡住面板启动或做单。

调度：不自己起线程。`backup.start_daily()` 已有 30 分钟循环，挂在它后面，
面板开着就跨天同步；面板没开时由外部调度（automation / 计划任务）调 `--now`。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import zipfile
from pathlib import Path

from live import appdirs, backup

RETENTION_DAYS = 14
_ZIP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.zip$")
CONFIG_NAME = "offsite.json"
LOG_NAME = "offsite.jsonl"


def config_path() -> Path:
    return appdirs.config_dir() / CONFIG_NAME


def load_config() -> dict:
    """配置不存在 / 坏了都当「没启用」，不抛。"""
    try:
        d = json.loads(config_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def set_dest(dest: str | Path) -> dict:
    """写目标路径并启用。只存一个字符串，不存任何账本内容。"""
    p = Path(dest).expanduser()
    cfg = config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    body = {"dest": str(p), "enabled": True}
    tmp = cfg.with_name(cfg.name + ".tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, cfg)
    return body


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _log(result: dict, logs: Path | None = None) -> None:
    try:
        root = logs or appdirs.logs_dir()
        root.mkdir(parents=True, exist_ok=True)
        with (root / LOG_NAME).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(result, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    with src.open("rb") as fi, tmp.open("wb") as fo:
        for chunk in iter(lambda: fi.read(1024 * 1024), b""):
            fo.write(chunk)
    os.replace(tmp, dst)


def _prune(d: Path, keep: int = RETENTION_DAYS) -> list[str]:
    if not d.is_dir():
        return []
    zips = sorted((p for p in d.iterdir() if p.is_file() and _ZIP_RE.match(p.name)),
                  key=lambda p: p.name, reverse=True)
    removed = []
    for p in zips[max(0, keep):]:
        try:
            p.unlink()
            removed.append(p.name)
        except OSError:
            pass
    return removed


def sync(dest: str | Path | None = None, *, src: Path | None = None,
         logs: Path | None = None, config: dict | None = None) -> dict:
    """把源 backups 下所有日期 zip 同步到 dest。返回汇总，不抛异常。

    dest 显式传入优先；否则读 config/offsite.json 且要求 enabled=true。
    测试可传 src/logs/config 隔离，不碰真实账本。
    """
    cfg = config if config is not None else load_config()
    if dest is None:
        if not cfg.get("enabled"):
            return {"ok": True, "skipped": "not_configured"}
        dest = cfg.get("dest")
    if not dest:
        return {"ok": False, "error": "no dest"}

    root = Path(dest).expanduser()
    source = src or backup.backups_dir()
    out: dict = {"ok": True, "dest": str(root), "copied": [], "skipped": [],
                 "failed": [], "pruned": []}
    if not source.is_dir():
        out.update(ok=False, error=f"备份目录不存在: {source}")
        _log(out, logs)
        return out

    for sub in sorted(p for p in source.iterdir() if p.is_dir()):
        for z in sorted(sub.glob("*.zip")):
            if not _ZIP_RE.match(z.name):
                continue
            rec = {"ts": int(time.time()), "login": sub.name, "day": z.stem,
                   "bytes": z.stat().st_size}
            try:
                with zipfile.ZipFile(z) as zf:
                    if zf.testzip() is not None:
                        raise zipfile.BadZipFile("CRC 校验失败")
                digest = _sha256(z)
                target = root / sub.name / z.name
                if target.is_file() and _sha256(target) == digest:
                    rec.update(action="skipped", sha256=digest)
                    out["skipped"].append(f"{sub.name}/{z.name}")
                else:
                    _atomic_copy(z, target)
                    rec.update(action="copied", sha256=digest)
                    out["copied"].append(f"{sub.name}/{z.name}")
            except (OSError, zipfile.BadZipFile) as exc:
                rec.update(action="failed", error=f"{type(exc).__name__}: {exc}")
                out["failed"].append(f"{sub.name}/{z.name}")
                out["ok"] = False
            _log(rec, logs)
        out["pruned"].extend(f"{sub.name}/{n}" for n in _prune(root / sub.name))
    return out


def sync_if_configured() -> dict:
    """给 start_daily() 循环用的入口：没配置就静默跳过，任何异常都吞掉。"""
    try:
        return sync()
    except Exception as exc:  # noqa: BLE001
        _log({"ok": False, "error": f"{type(exc).__name__}: {exc}", "where": "loop"})
        return {"ok": False, "error": str(exc)}


def status() -> dict:
    cfg = load_config()
    dest = cfg.get("dest") if cfg.get("enabled") else None
    out = {"enabled": bool(dest), "dest": dest, "logins": {}}
    if not dest:
        return out
    root = Path(dest)
    for sub in sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
        zips = sorted(sub.glob("*.zip"))
        out["logins"][sub.name] = {"count": len(zips),
                                   "latest": zips[-1].stem if zips else None,
                                   "bytes": sum(q.stat().st_size for q in zips)}
    return out


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="账本快照异地副本")
    ap.add_argument("--now", action="store_true", help="立即同步一次")
    ap.add_argument("--status", action="store_true", help="查看异地副本状态")
    ap.add_argument("--set-dest", metavar="PATH", help="设置目标目录并启用")
    ap.add_argument("--dest", metavar="PATH", help="本次同步临时指定目标（不写配置）")
    args = ap.parse_args()

    if args.set_dest:
        print(json.dumps(set_dest(args.set_dest), ensure_ascii=False, indent=2))
    elif args.now:
        print(json.dumps(sync(args.dest), ensure_ascii=False, indent=2, default=str))
    else:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
