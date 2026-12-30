"""备份与恢复：数据库 + 每个项目的 git 仓库，打成一个文件。

用法（在仓库根目录）：
    python -m bit_agent.cloud.backup create                    # 立即备份一次
    python -m bit_agent.cloud.backup list                      # 看有哪些备份
    python -m bit_agent.cloud.backup verify <备份文件>          # 检查备份是否完好
    python -m bit_agent.cloud.backup restore <备份文件> [--database-url ...] [--workspace-root ...]

- 不依赖 pg_dump：PostgreSQL 和 SQLite 用同一种格式，可以从一种恢复到另一种，也可以换一台机器、换一个目录；
- 先取数据库的一致快照，再打包仓库：仓库只会比数据库新，不会出现“记录说合并了、代码里却没有”；
- 恢复只往空的地方放：目标数据库里已经有账号、仓库目录里已经有项目就拒绝，绝不覆盖；
- 恢复后不会自己跑起来：正在运行的任务标成中断、等人发话，没发出去的旧邮件和群提醒不再补发，登录要重新登；
- 备份里有密码哈希、仓库令牌和全部代码，等同于整套系统：文件权限只给属主，不要放到公开的地方。
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import tarfile
import tempfile
import threading
import time
from typing import IO, Any

from bit_agent.cloud.db import MIGRATIONS, CloudStore
from bit_agent.cloud.paths import resolve_cloud_path
from bit_agent.cloud.worktree import SAFE_ID_RE, GitWorktreeManager, _run_git, force_rmtree

log = logging.getLogger(__name__)

FORMAT = 1
NAME_RE = re.compile(r"^bitagent-\d{8}-\d{6}-[0-9a-f]{4}\.tar\.gz$")
GIT_SLOW_S = 1800.0  # 大仓库打包、还原要久一些
# 换了地方就没有意义，或者不该跟着恢复的：登录会话、限流计时、登录中间状态；升级版本号记在清单里
SKIP_TABLES = {"auth_sessions", "auth_failures", "rate_limits", "sso_login_states", "schema_migrations"}
_LOCK = threading.Lock()


class BackupError(RuntimeError):
    """备份或恢复没有完成；内容可以直接给人看。"""


@dataclass(frozen=True)
class BackupConfig:
    dir: Path | None  # None 表示关闭自动备份
    keep: int = 14
    hour: int = 3

    @classmethod
    def from_env(cls, workspace_root: Path) -> "BackupConfig":
        raw = os.getenv("BITAGENT_BACKUP_DIR", "").strip()

        def number(name: str, default: int, lo: int, hi: int) -> int:
            try:
                return min(hi, max(lo, int(os.getenv(name, "").strip() or default)))
            except ValueError:
                return default

        return cls(
            dir=None if raw.lower() in {"off", "none", "false"} else resolve_cloud_path(raw) if raw else workspace_root / "backups",
            keep=number("BITAGENT_BACKUP_KEEP", 14, 1, 1000),
            hour=number("BITAGENT_BACKUP_HOUR", 3, 0, 23),
        )


# ===== 查看 =====


def list_backups(directory: Path) -> list[dict[str, Any]]:
    """最新的在前。只认自己生成的文件名。"""
    if not directory.is_dir():
        return []
    items = []
    for fp in directory.iterdir():
        if NAME_RE.match(fp.name) and fp.is_file():
            st = fp.stat()
            items.append({"name": fp.name, "size": st.st_size, "created_at": datetime.fromtimestamp(st.st_mtime, UTC).isoformat()})
    return sorted(items, key=lambda x: x["created_at"], reverse=True)


def is_due(cfg: BackupConfig, now: datetime | None = None) -> bool:
    """今天（或昨天）该备份的那个钟点之后，还没有备份过。"""
    if cfg.dir is None:
        return False
    now = (now or datetime.now()).astimezone()
    slot = now.replace(hour=cfg.hour, minute=0, second=0, microsecond=0)
    if now < slot:
        slot -= timedelta(days=1)
    items = list_backups(cfg.dir)
    return not items or datetime.fromisoformat(items[0]["created_at"]) < slot


def same_disk(a: Path, b: Path) -> bool:
    """备份和数据在同一块盘上：盘坏了两份一起没。"""
    try:
        return a.stat().st_dev == b.stat().st_dev
    except OSError:
        return False


# ===== 备份 =====


def _snapshot_tables(store: CloudStore, out: Path) -> dict[str, dict[str, Any]]:
    """在同一个只读事务里导出所有表：第一行是列名，后面每行一条记录。"""
    out.mkdir(parents=True)
    info: dict[str, dict[str, Any]] = {}
    with store.session() as db:
        if store.is_postgres:
            db.raw.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            names = [r["t"] for r in db.fetchall("SELECT tablename AS t FROM pg_tables WHERE schemaname = current_schema()")]
        else:
            db.raw.execute("BEGIN")
            names = [r["t"] for r in db.fetchall("SELECT name AS t FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        for table in sorted(set(names) - SKIP_TABLES):
            if not re.fullmatch(r"[a-z_][a-z0-9_]*", table):
                continue
            rows, columns = 0, []
            if store.is_postgres:
                cur = db.raw.cursor(name=f"backup_{table}")  # 服务器端游标：大表不会一次读进内存
                cur.itersize = 500
            else:
                cur = db.raw.cursor()
            with (out / f"{table}.jsonl").open("w", encoding="ascii", newline="\n") as fh:
                cur.execute(f"SELECT * FROM {table}")
                for row in cur:
                    rec = dict(row)
                    if not columns:
                        columns = list(rec)
                        fh.write(json.dumps(columns) + "\n")
                    fh.write(json.dumps([rec[c] for c in columns]) + "\n")
                    rows += 1
            cur.close()
            info[table] = {"rows": rows}
    return info


def _bundle_repo(wts: GitWorktreeManager, project: dict[str, Any], out: Path) -> dict[str, Any]:
    pid = project["project_id"]
    repo = wts.base_repo_path(pid)
    if not (repo / ".git").is_dir():
        raise BackupError("仓库目录不存在")
    fp = out / f"{pid}.bundle"
    _run_git(repo, ["bundle", "create", str(fp), "--branches", "--tags"], timeout=GIT_SLOW_S)
    _run_git(repo, ["bundle", "verify", str(fp)], timeout=GIT_SLOW_S)
    heads = dict(
        reversed(line.split(" ", 1)) for line in _run_git(repo, ["bundle", "list-heads", str(fp)]).stdout.splitlines() if " " in line
    )
    shallow = repo / ".git" / "shallow"
    # 正在同步主干、还没提交的任务：记下在合哪个提交，恢复时照样合一次
    merging = {}
    wt_meta = repo / ".git" / "worktrees"
    for d in wt_meta.iterdir() if wt_meta.is_dir() else ():
        head = d / "MERGE_HEAD"
        if head.is_file() and re.fullmatch(r"[0-9a-f]{40,64}", sha := head.read_text(encoding="utf-8", errors="replace").strip()):
            merging[d.name] = sha
    return {
        "default_branch": project.get("default_branch") or "main",
        "heads": heads,
        "merging": merging,
        "shallow": shallow.read_text(encoding="ascii").split() if shallow.is_file() else [],
    }


def _sha256(fh: IO[bytes]) -> str:
    h = hashlib.sha256()
    while chunk := fh.read(1 << 20):
        h.update(chunk)
    return h.hexdigest()


def create(store: CloudStore, wts: GitWorktreeManager, directory: Path, *, keep: int = 14) -> dict[str, Any]:
    """备份一次并当场校验，返回 {name, size, seconds, problems}。同一进程里同时只跑一个。"""
    if not _LOCK.acquire(blocking=False):
        raise BackupError("正在备份，请等这一次完成")
    began = time.monotonic()
    work: Path | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(directory, 0o700)
        work = Path(tempfile.mkdtemp(prefix=".partial-", dir=directory))
        tables = _snapshot_tables(store, work / "db")
        (work / "repos").mkdir()
        repos: dict[str, Any] = {}
        problems: list[str] = []
        for p in store.list_all_projects():
            pid = p["project_id"]
            try:
                repos[pid] = _bundle_repo(wts, store.get_project(pid) or p, work / "repos")
            except Exception as exc:  # noqa: BLE001 - 一个仓库坏了，别的项目和数据库照样要备份
                log.exception("备份项目仓库出错：%s", pid)
                (work / "repos" / f"{pid}.bundle").unlink(missing_ok=True)
                problems.append(f"项目 {pid} 的仓库没有备份成功：{str(exc)[-200:]}")
        files = {}
        for fp in sorted(p for p in work.rglob("*") if p.is_file()):
            with fp.open("rb") as fh:
                files[fp.relative_to(work).as_posix()] = _sha256(fh)
        manifest = {
            "format": FORMAT, "created_at": datetime.now(UTC).isoformat(), "schema_version": store.schema_version(),
            "engine": "postgresql" if store.is_postgres else "sqlite", "tables": tables, "repos": repos,
            "files": files, "problems": problems,
        }
        (work / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        name = f"bitagent-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}.tar.gz"
        packed = work / "packed.tar.gz"
        fd = os.open(packed, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as raw:
            with tarfile.open(fileobj=raw, mode="w:gz", compresslevel=6) as tar:
                tar.add(work / "manifest.json", "manifest.json")  # 放最前面，看清单不用解压全部
                for rel in files:
                    tar.add(work / rel, rel)
            raw.flush()
            os.fsync(raw.fileno())
        verify(packed)
        final = directory / name
        os.replace(packed, final)  # 校验过了才用正式的名字：半截文件不会被当成备份
        if not problems:  # 这次不完整，就先别删旧的
            for old in list_backups(directory)[keep:]:
                (directory / old["name"]).unlink(missing_ok=True)
        _drop_leftovers(directory)
        return {"name": name, "size": final.stat().st_size, "seconds": round(time.monotonic() - began, 1), "problems": problems}
    except BackupError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise BackupError(f"备份没有完成：{str(exc)[-300:] or type(exc).__name__}") from exc
    finally:
        if work is not None:
            try:
                force_rmtree(work)
            except OSError:
                log.warning("备份的临时目录没删掉：%s", work)
        _LOCK.release()


def _drop_leftovers(directory: Path) -> None:
    """上次备份到一半被强杀留下的临时目录。"""
    for d in directory.glob(".partial-*"):
        try:
            if d.is_dir() and time.time() - d.stat().st_mtime > 86_400:
                force_rmtree(d)
        except OSError:
            continue


def running() -> bool:
    return _LOCK.locked()


# ===== 校验 =====


def _open(path: Path) -> tarfile.TarFile:
    if not path.is_file():
        raise BackupError(f"找不到备份文件：{path}")
    try:
        return tarfile.open(path, "r:gz")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise BackupError(f"这不是一个完好的备份文件：{exc}") from exc


def verify(path: Path) -> dict[str, Any]:
    """逐个文件核对校验和，返回清单；有任何不对就抛 BackupError。（每张表的行数在恢复时核对）"""
    try:
        with _open(path) as tar:
            first = tar.next()
            if first is None or first.name != "manifest.json":
                raise BackupError("这不是 BitAgent 的备份文件")
            manifest = json.loads(tar.extractfile(first).read())  # type: ignore[union-attr]
            if int(manifest.get("format") or 0) != FORMAT:
                raise BackupError(f"备份格式是第 {manifest.get('format')} 版，这个程序只认第 {FORMAT} 版")
            left = dict(manifest["files"])
            while (m := tar.next()) is not None:
                want = left.pop(m.name, None)
                fh = tar.extractfile(m)
                if want is None or fh is None:
                    raise BackupError(f"备份里多了不该有的内容：{m.name}")
                if _sha256(fh) != want:
                    raise BackupError(f"备份已损坏：{m.name} 的内容和清单对不上")
            if left:
                raise BackupError(f"备份不完整，缺少：{'、'.join(sorted(left)[:5])}")
            return manifest
    except (tarfile.TarError, OSError, EOFError, ValueError, KeyError) as exc:
        raise BackupError(f"备份已损坏，读不出来：{exc}") from exc


# ===== 恢复 =====


@dataclass
class RestoreReport:
    tables: dict[str, int] = field(default_factory=dict)
    projects: list[str] = field(default_factory=list)
    interrupted: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _records(fh: IO[bytes]) -> Iterator[list[Any]]:
    for line in fh:
        yield json.loads(line)


def _insert_table(store: CloudStore, db: Any, table: str, fh: IO[bytes], path_fix: dict[str, Any]) -> int:
    rows = _records(fh)
    columns = next(rows, None)
    if columns is None:
        return 0
    if store.is_postgres:
        known = {r["c"] for r in db.fetchall(
            "SELECT column_name AS c FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = ?", (table,))}
    else:
        known = {r["name"] for r in db.fetchall(f"PRAGMA table_info({table})")}
    if not known or not set(columns) <= known:
        raise BackupError(f"备份里的 {table} 和当前程序的表结构对不上：{sorted(set(columns) - known)[:5] or '没有这张表'}")
    sql = db._sql(f"INSERT INTO {table}({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})")
    fixes = [(columns.index(c), fn) for c, fn in path_fix.items() if c in columns]
    n, batch = 0, []

    def flush() -> None:
        if batch:
            db.raw.cursor().executemany(sql, batch)
            batch.clear()

    for row in rows:
        rec = dict(zip(columns, row, strict=True)) if fixes else {}
        for i, fn in fixes:
            row[i] = fn(rec)
        if store.is_postgres:  # PostgreSQL 的文本里不能有空字符，SQLite 可以
            row = [v.replace("\x00", "") if isinstance(v, str) else v for v in row]
        batch.append(tuple(row))
        n += 1
        if len(batch) >= 500:
            flush()
    flush()
    return n


def _restore_repo(wts: GitWorktreeManager, pid: str, info: dict[str, Any], bundle: Path, origin: str) -> None:
    repo, branch = wts.base_repo_path(pid), str(info["default_branch"])
    repo.mkdir(parents=True)
    _run_git(repo, ["init", "-q", "-b", branch])
    for k, v in (("core.autocrlf", "false"), ("user.name", "BitAgent Cloud Bot"), ("user.email", "bot@bitagent.local")):
        _run_git(repo, ["config", k, v])
    if info.get("shallow"):  # 当初只拉了最近一段历史的仓库：先告诉 git 历史从哪里断开
        (repo / ".git" / "shallow").write_text("".join(f"{s}\n" for s in info["shallow"]), encoding="ascii", newline="")
    _run_git(repo, ["fetch", "-q", "--update-head-ok", str(bundle), "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"], timeout=GIT_SLOW_S)
    _run_git(repo, ["reset", "-q", "--hard", branch], timeout=GIT_SLOW_S)
    if origin:
        _run_git(repo, ["remote", "add", "origin", origin])
    for ref, sha in info["heads"].items():
        if ref != "HEAD" and _run_git(repo, ["rev-parse", "--verify", "-q", ref], check=False).stdout.strip() != sha:
            raise BackupError(f"项目 {pid} 的 {ref} 恢复后和备份时不一样")


def restore(path: Path, store: CloudStore, wts: GitWorktreeManager) -> RestoreReport:
    """恢复到一个空的数据库和空的仓库目录。中途失败会把已经放进去的清掉，可以改好后重来。"""
    manifest = verify(path)
    newest = MIGRATIONS[-1][0]
    old = int(manifest["schema_version"])
    if old > newest:
        raise BackupError(f"备份来自更新的版本（数据库第 {old} 版，当前程序只到第 {newest} 版），请先升级程序")
    if store.has_any_user() or store.list_all_projects():
        raise BackupError("目标数据库里已经有数据。恢复只能放进空的数据库，请新建一个再试，避免覆盖")
    for pid in manifest["repos"]:
        if not SAFE_ID_RE.match(pid):
            raise BackupError(f"备份里的项目编号不合法：{pid}")
        if wts.base_repo_path(pid).exists():
            raise BackupError(f"目标目录里已经有项目 {pid} 的仓库，请换一个空目录：{wts.repos_dir}")

    report, made = RestoreReport(notes=list(manifest.get("problems") or [])), []
    fixes = {
        "projects": {"repo_path": lambda r: str(wts.repos_dir / r["project_id"])},
        "agent_tasks": {"worktree_path": lambda r: str(wts.worktrees_dir / r["project_id"] / r["task_id"]) if r["worktree_path"] else ""},
    }
    with tempfile.TemporaryDirectory(prefix="ba_restore_", ignore_cleanup_errors=True) as tmp:
        try:
            with _open(path) as tar:
                members = {m.name: m for m in tar.getmembers()}

                def member(name: str) -> IO[bytes]:
                    return tar.extractfile(members[name])  # type: ignore[return-value]

                origins = {}
                for i, row in enumerate(_records(member("db/projects.jsonl"))):
                    if i == 0:
                        cols = row
                    else:
                        rec = dict(zip(cols, row, strict=True))
                        origins[rec["project_id"]] = str(rec.get("source_repo") or "")
                for pid, info in manifest["repos"].items():
                    bundle = Path(tmp) / f"{pid}.bundle"
                    with bundle.open("wb") as out:
                        shutil.copyfileobj(member(f"repos/{pid}.bundle"), out)
                    made.append(wts.base_repo_path(pid))
                    _restore_repo(wts, pid, info, bundle, origins.get(pid, ""))
                    bundle.unlink()
                    report.projects.append(pid)
                with store.session() as db:  # 全部表在一个事务里：要么全进去，要么一条都没有
                    db.lock("restore")
                    for table in sorted(manifest["tables"]):
                        report.tables[table] = _insert_table(store, db, table, member(f"db/{table}.jsonl"), fixes.get(table, {}))
                        if report.tables[table] != manifest["tables"][table]["rows"]:
                            raise BackupError(f"{table} 应有 {manifest['tables'][table]['rows']} 行，只读到 {report.tables[table]} 行")
                    # 备份来自旧版本：新字段需要按老数据补值，把之后的升级步骤再走一遍（每一步都可以重复执行）
                    for version, _name, step in MIGRATIONS:
                        if version > old:
                            step(store, db)
                    db.execute("UPDATE email_outbox SET status = 'failed', last_error = '恢复备份时没有补发' WHERE status IN ('pending', 'sending')")
                    db.execute("UPDATE webhook_outbox SET status = 'skipped' WHERE status IN ('pending', 'sending')")
                    db.execute("UPDATE requirements SET planning = 0 WHERE planning <> 0")
        except Exception as exc:
            for repo in made:
                try:
                    force_rmtree(repo)
                except OSError:
                    log.warning("恢复失败后没能清掉：%s", repo)
            if isinstance(exc, BackupError):
                raise
            raise BackupError(f"恢复没有完成，已放进去的内容都清掉了：{str(exc)[-300:] or type(exc).__name__}") from exc
    _rebuild_worktrees(store, wts, manifest, report)
    return report


def _rebuild_worktrees(store: CloudStore, wts: GitWorktreeManager, manifest: dict[str, Any], report: RestoreReport) -> None:
    """没做完的任务：重建各自的工作区；正在运行的改成中断，等人发话再继续（演练时不会自己花钱）。"""
    from bit_agent.cloud.orchestrator import VERIFY_ERROR_PREFIX

    for t in store.list_tasks(None, light=True):
        tid, pid, info = t["task_id"], t["project_id"], manifest["repos"].get(t["project_id"])
        if t["status"] in store.ACTIVE_RUN_STATUSES:
            why = (
                f"{VERIFY_ERROR_PREFIX}备份时正在验收，恢复后需要重跑" if t["status"] in {"RESUMING", "VERIFYING"}
                else "执行中断：备份时正在运行。给任务发一条消息，Agent 会在同一分支上接着做。"
            )
            store.transition_task(tid, "FAILED", actor_id="restore", updates={"error_message": why}, event_payload={"interrupted": True, "restored": True})
            report.interrupted.append(tid)
        done = t["status"] == "CANCELLED" or (t.get("merge_result") or {}).get("merged")
        if done or not t["worktree_path"] or not info or f"refs/heads/agent/{tid}" not in info["heads"]:
            continue
        try:
            wt = Path(t["worktree_path"])
            wt.parent.mkdir(parents=True, exist_ok=True)
            _run_git(wts.base_repo_path(pid), ["worktree", "add", "-q", str(wt), f"agent/{tid}"], timeout=GIT_SLOW_S)
            if sha := info["merging"].get(tid):
                wts.merge_target_into_worktree(wt, sha)
        except Exception as exc:  # noqa: BLE001 - 一个任务的工作区没建好，不影响其他的
            log.exception("重建任务工作区出错：%s", tid)
            report.notes.append(f"任务 {tid} 的工作区没有重建成功，需要关闭后重新派：{str(exc)[-200:]}")


# ===== 命令行 =====


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m bit_agent.cloud.backup", description="备份与恢复 BitAgent 的全部数据")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, text in (("create", "立即备份一次"), ("list", "列出已有的备份"), ("verify", "检查一个备份文件是否完好"),
                       ("restore", "恢复到空的数据库和空的仓库目录")):
        p = sub.add_parser(name, help=text)
        if name in {"verify", "restore"}:
            p.add_argument("file")
        if name in {"create", "restore"}:
            p.add_argument("--database-url", default="", help="不填就用 .env 里的 BITAGENT_DATABASE_URL")
        if name != "verify":
            p.add_argument("--workspace-root", default="", help="不填就用 .env 里的 BITAGENT_WORKSPACES_ROOT")
        if name in {"create", "list"}:
            p.add_argument("--dir", default="", help="备份放哪里；不填就用 .env 里的 BITAGENT_BACKUP_DIR")
    args = ap.parse_args(argv)
    store: CloudStore | None = None
    try:
        if args.cmd == "verify":
            m = verify(Path(args.file))
            print(f"完好。{m['created_at']}，{sum(t['rows'] for t in m['tables'].values())} 条记录，{len(m['repos'])} 个项目仓库")
            for x in m["problems"]:
                print(f"注意：{x}")
            return 0
        wts = GitWorktreeManager(workspace_root=args.workspace_root or None)
        if args.cmd in {"create", "list"}:
            cfg = BackupConfig.from_env(wts.root)
            directory = resolve_cloud_path(args.dir) if args.dir else cfg.dir or wts.root / "backups"
        if args.cmd == "list":
            for b in list_backups(directory):
                print(f"{b['created_at']}  {b['size'] / 1e6:8.1f} MB  {directory / b['name']}")
            return 0
        store = CloudStore(database_url=args.database_url or None)
        if args.cmd == "create":
            r = create(store, wts, directory, keep=cfg.keep)
            print(f"备份好了：{directory / r['name']}（{r['size'] / 1e6:.1f} MB，{r['seconds']} 秒）")
            for x in r["problems"]:
                print(f"注意：{x}", file=sys.stderr)
            return 1 if r["problems"] else 0
        rep = restore(Path(args.file), store, wts)
        print(f"恢复好了：{sum(rep.tables.values())} 条记录，{len(rep.projects)} 个项目仓库，仓库放在 {wts.repos_dir}")
        if rep.interrupted:
            print(f"有 {len(rep.interrupted)} 个任务备份时正在运行，已标成中断；要继续的话在任务里发一条消息")
        for x in rep.notes:
            print(f"注意：{x}", file=sys.stderr)
        return 0
    except BackupError as exc:
        print(f"没有成功：{exc}", file=sys.stderr)
        return 2
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
