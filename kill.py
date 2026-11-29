"""BeMan login notification module and JSON-driven log wiping CLI.

main() is the notification entry point used by BeMan. The `clean` subcommand
reads log-targets.json, overwrites listed logs, truncates active logs to zero
and removes rotated archives. Entries may be files, directories or glob
patterns. Importing this module has no side effects.
"""

import argparse
import glob
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import syslog
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

POST_URL = os.environ.get("BEMAN_ALERT_URL", "")  # Optional HTTPS endpoint.

CHUNK_SIZE = 1 << 20
JOURNAL_SIZE = "1"
ARCHIVE_SUFFIXES = (".gz", ".xz", ".bz2", ".zst", ".lz4", ".zip", ".old", ".bak")
LIVE_NAMES = frozenset({
    "syslog", "messages", "secure", "auth", "cron", "kern", "mail",
    "maillog", "daemon", "user", "debug", "boot", "localmessages",
})
SKIP_ROOTS = frozenset({"/", "/proc", "/sys", "/dev"})


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main(username, source_ip, *, user_allowed, ip_allowed):
    """Send an alert only for a login that fails either whitelist check."""
    if user_allowed and ip_allowed:
        return False
    if not POST_URL:
        return False
    target = urlsplit(POST_URL)
    if target.scheme != "https" or not target.hostname or target.username or target.password or target.fragment:
        raise ValueError("POST_URL must be a valid HTTPS endpoint")
    payload = {
        "event": "unexpected_ssh_login",
        "hostname": socket.gethostname(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "username": str(username),
        "source_ip": str(ipaddress.ip_address(source_ip)),
        "user_allowed": bool(user_allowed),
        "ip_allowed": bool(ip_allowed),
    }
    request = Request(
        POST_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with build_opener(_NoRedirect()).open(request, timeout=5) as response:
            return 200 <= response.status < 300
    except (URLError, TimeoutError, OSError):
        return False


def _targets_file():
    source = globals().get("__file__")
    if not source:
        raise RuntimeError("无法定位 log-targets.json")
    return Path(source).resolve().with_name("log-targets.json")


def _size_text(size):
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def _strip_archive(name):
    """Return (base name, whether an archive or rotation suffix was removed)."""
    stem = name
    archived = False
    while True:
        lower = stem.lower()
        for suffix in ARCHIVE_SUFFIXES:
            if lower.endswith(suffix):
                stem = stem[:-len(suffix)]
                archived = True
                break
        else:
            match = re.search(r"[.\-]\d+$", stem)
            if not match:
                return stem, archived
            stem = stem[:match.start()]
            archived = True


def _is_log_name(name):
    stem, _ = _strip_archive(name)
    return stem.lower().endswith(".log") or stem.lower() in LIVE_NAMES


def _wipe(path):
    # Overwrite in bounded random chunks, flush, then truncate to zero so the
    # file and its inode stay usable for writers that already hold it open.
    with open(path, "r+b", buffering=0) as handle:
        remaining = os.fstat(handle.fileno()).st_size
        while remaining > 0:
            block = os.urandom(min(CHUNK_SIZE, remaining))
            handle.write(block)
            remaining -= len(block)
        os.fsync(handle.fileno())
        handle.truncate(0)
        os.fsync(handle.fileno())


def _log_files(root):
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        dirs[:] = [name for name in dirs if not (base / name).is_symlink()]
        for name in files:
            if not _is_log_name(name):
                continue
            item = base / name
            try:
                if item.is_symlink() or not item.is_file():
                    continue
            except OSError:
                continue
            yield item


def _expand(entry):
    if any(ch in entry for ch in "*?["):
        return [Path(match) for match in glob.glob(entry)]
    return [Path(entry)]


def wipe_targets(entries, *, apply=False, purge=False, truncate_only=False, emit=print):
    """Wipe every file named by the JSON list; returns a summary dict."""
    summary = {"cleared": 0, "removed": 0, "bytes": 0, "failed": []}
    seen = set()
    for raw in entries:
        entry = raw.strip() if isinstance(raw, str) else ""
        if not entry:
            summary["failed"].append("清单包含空值或非字符串路径")
            continue
        entry = str(Path(entry).expanduser())
        if not Path(entry).is_absolute():
            summary["failed"].append(f"{entry}: 必须是绝对路径")
            continue
        matches = _expand(entry)
        if not matches:
            summary["failed"].append(f"{entry}: 没有匹配的文件")
            continue
        for item in matches:
            if item.is_symlink():
                summary["failed"].append(f"{item}: 拒绝符号链接")
                continue
            if not item.exists():
                summary["failed"].append(f"{item}: 不存在")
                continue
            item = item.resolve()
            if item.as_posix() in SKIP_ROOTS:
                summary["failed"].append(f"{entry}: 拒绝处理系统目录")
                continue
            files = [item] if item.is_file() else list(_log_files(item))
            for path in files:
                key = str(path)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    size = path.stat().st_size
                except OSError as exc:
                    summary["failed"].append(f"{path}: {exc}")
                    continue
                _, archived = _strip_archive(path.name)
                remove = (archived or purge) and not truncate_only
                verb = "删除" if remove else "清空"
                emit(f"{'[执行]' if apply else '[预览]'} {verb} {path} ({_size_text(size)})")
                if apply:
                    try:
                        _wipe(path)
                        if remove:
                            path.unlink()
                    except OSError as exc:
                        summary["failed"].append(f"{path}: {exc}")
                        continue
                summary["removed" if remove else "cleared"] += 1
                summary["bytes"] += size
    return summary


def journal_usage():
    process = subprocess.run(["journalctl", "--disk-usage"], capture_output=True, text=True)
    return (process.stdout or process.stderr).strip()


def _vacuum_journal(size, apply, emit):
    command = ["journalctl", "--rotate", "--vacuum-size=" + size]
    if not apply:
        emit("[预览] " + " ".join(command))
        return True
    if shutil.which("journalctl") is None:
        raise OSError("journalctl: 未找到命令")
    process = subprocess.run(command, capture_output=True, text=True)
    if process.stdout.strip():
        emit(process.stdout.strip())
    if process.returncode:
        raise OSError(" ".join(command) + ": "
                      + (process.stderr.strip() or str(process.returncode)))
    return True


def _audit(summary, journal):
    try:
        syslog.openlog("beman", syslog.LOG_PID, syslog.LOG_AUTHPRIV)
        syslog.syslog(
            syslog.LOG_NOTICE,
            f"operation=log-clean result={'failed' if summary['failed'] else 'success'} "
            f"cleared={summary['cleared']} removed={summary['removed']} "
            f"bytes={summary['bytes']} journal={int(journal)}",
        )
    except (OSError, ValueError, AttributeError):
        pass


def load_targets(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("清单必须是 JSON 字符串数组")
    for entry in data:
        if not isinstance(entry, str):
            raise ValueError("清单只能包含字符串路径")
    return data


def cli(argv=None):
    parser = argparse.ArgumentParser(
        prog="kill.py",
        description="BeMan 登录告警模块；clean 子命令按 JSON 清单覆盖并清空日志。",
    )
    subparsers = parser.add_subparsers(dest="command")
    clean = subparsers.add_parser(
        "clean",
        help="按清单覆盖日志并释放磁盘空间",
        description="活动日志覆盖后截断，轮转/压缩日志覆盖后删除；清空的同时释放磁盘空间。",
    )
    clean.add_argument("--dry-run", action="store_true", help="只列出将清空的文件，不修改内容")
    clean.add_argument("--purge", action="store_true",
                       help="活动日志也删除（先截断再 unlink）；写入进程需 reload 或重启以重建文件")
    clean.add_argument("--targets", metavar="FILE",
                       help="清单文件路径，默认执行文件同目录的 log-targets.json")
    clean.add_argument("--journal-size", metavar="SIZE",
                       help="同时把 systemd journal 限制在该容量内，例如 100M；1 表示清空全部归档 journal")
    args = parser.parse_args(argv)

    if args.command != "clean":
        parser.print_help()
        return 2
    if args.journal_size == "0":
        print("--journal-size 0 在 journalctl 中表示不限制；清空全部归档请用 1", file=sys.stderr)
        return 2
    if args.journal_size and re.fullmatch(r"[1-9]\d*[KMGT]?", args.journal_size) is None:
        print("--journal-size 格式无效，例如 1、100M、1G", file=sys.stderr)
        return 2
    path = Path(args.targets).expanduser() if args.targets else _targets_file()
    if not path.is_file():
        if args.dry_run:
            print(f"清单不存在：{path}", file=sys.stderr)
            return 1
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[\n]\n", encoding="utf-8")
            os.chmod(path, 0o600)
        except OSError as exc:
            print(f"无法创建清单 {path}: {exc}", file=sys.stderr)
            return 1
        print(f"已创建清单 {path}，请填入需要清理的绝对路径后重试")
        return 0
    try:
        entries = load_targets(path)
    except (OSError, ValueError) as exc:
        print(f"读取清单失败：{exc}", file=sys.stderr)
        return 2
    if not entries and not args.journal_size:
        print(f"清单为空：{path}")
        return 0

    summary = wipe_targets(entries, apply=not args.dry_run, purge=args.purge)
    journal = False
    if args.journal_size:
        try:
            journal = _vacuum_journal(args.journal_size, not args.dry_run, print)
        except OSError as exc:
            summary["failed"].append(str(exc))
    state = "预览" if args.dry_run else "完成"
    if args.purge:
        print(f"[{state}] 删除 {summary['removed']} 个日志，"
              f"合计 {_size_text(summary['bytes'])}")
    else:
        print(f"[{state}] 清空 {summary['cleared']} 个，删除 {summary['removed']} 个，"
              f"合计 {_size_text(summary['bytes'])}")
    for failure in summary["failed"]:
        print("ERROR " + failure, file=sys.stderr)
    if not args.dry_run:
        if args.purge:
            print("提示：活动日志已删除；仍在写日志的服务需 reload 或重启以重建文件")
        _audit(summary, journal)
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    sys.exit(cli())
