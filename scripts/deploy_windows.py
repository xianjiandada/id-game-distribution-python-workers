"""本机生产发布。默认仅预检，用户确认后用 --apply 指定已确认的完整提交号。"""
import argparse
import io
import sqlite3
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LIVE = Path("D:/Mar2Game/worker-production/windows")
PYTHON = LIVE / "venv/Scripts/python.exe"


def git(*args):
    return subprocess.check_output(["git", *args], cwd=REPO)


def files(root):
    paths = [root / "requirements.txt"]
    paths.extend(p for p in (root / "app").rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    return {p.relative_to(root): p.read_bytes().replace(b"\r\n", b"\n") if p.suffix in (".py", ".txt")
            else p.read_bytes() for p in paths}


def health(attempts=1):
    for i in range(attempts):
        if i:
            time.sleep(1)
        check = subprocess.run([PYTHON, "-I", "-B", LIVE.parent / "Check-Worker.py"], capture_output=True)
        if check.returncode == 0:
            print(check.stdout.decode(errors="replace"))
            return
    raise RuntimeError(check.stdout.decode(errors="replace") or "本机巡检执行失败")


def idle():
    url = (LIVE / "data/worker.db").as_uri() + "?mode=ro"
    db = sqlite3.connect(url, uri=True, timeout=3)
    try:
        busy = db.execute("SELECT EXISTS(SELECT 1 FROM worker_job WHERE finishedAt IS NULL)"
                          " OR EXISTS(SELECT 1 FROM worker_callback)").fetchone()[0]
        if busy:
            raise RuntimeError("有未结束任务或待回调结果，请等待队列空闲后重试")
    finally:
        db.close()


def service(action):
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                    f"{action}-Service -Name Mar2GameWorker -ErrorAction Stop"], check=True)


def switch(stage, backup):
    idle()
    service("Stop")
    try:
        idle()  # 排除第一次查询后、服务停止前新接收的任务。
        for name in ("app", "requirements.txt"):
            (LIVE / name).rename(backup / name)
            (stage / name).rename(LIVE / name)
        service("Start")
        health(12)
    except BaseException:
        service("Stop")
        for name in ("app", "requirements.txt"):
            if (backup / name).exists():
                if (LIVE / name).exists():
                    (LIVE / name).rename(stage / name)
                (backup / name).rename(LIVE / name)
        service("Start")
        health(12)
        raise


def deploy_windows(approved_commit=None):
    if git("status", "--porcelain", "--untracked-files=all", "--", "app", "requirements.txt"):
        raise RuntimeError("app 或 requirements.txt 存在未提交变更，停止发布")
    rev = git("rev-parse", "HEAD").decode().strip()
    apply = approved_commit is not None
    if apply and approved_commit != rev:
        raise RuntimeError("提交号缺失或与 HEAD 不一致，请重新预检并向用户确认本次发布版本")
    marker = LIVE / "release-commit.txt"
    print("生产版本", marker.read_text(encoding="ascii").strip() if marker.exists() else "未记录")
    archive = git("archive", "--format=zip", rev, "--", "app", "requirements.txt")
    with tempfile.TemporaryDirectory(dir=LIVE if apply else None, prefix="stage-") as tmp:
        stage = Path(tmp)
        # Python 3.13 的临时目录默认只允许管理员、所有者及 SYSTEM 访问。
        # 在解压前给 LocalService 只读执行权限，确保目录改名后仍能启动服务。
        if apply:
            subprocess.run(["icacls.exe", tmp, "/grant", "*S-1-5-19:(OI)(CI)RX"],
                           check=True, stdout=subprocess.DEVNULL)
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            z.extractall(stage)
        if not (stage / "app/__main__.py").is_file():
            raise RuntimeError("发布包缺少 Worker 启动入口")
        old, new = files(LIVE), files(stage)
        changes = sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p))
        print(f"HEAD {rev}，差异 {len(changes)} 个文件", *changes, sep="\n")
        health()
        if not apply:
            print("仅预检，未发布。存在运行差异时请先向用户确认该版本。")
            return
        if changes:
            if Path("requirements.txt") in changes:
                subprocess.run([PYTHON, "-m", "pip", "install", "--dry-run", "--no-index",
                                "-r", stage / "requirements.txt"], check=True)
            subprocess.run([PYTHON, "-m", "pip", "check"], check=True)
            for source in (stage / "app").rglob("*.py"):
                compile(source.read_bytes(), str(source), "exec")
            backup = Path(tempfile.mkdtemp(dir=LIVE, prefix="rollback-"))
            print("原代码备份目录", backup)
            switch(stage, backup)
        else:
            print("运行目录与 HEAD 一致，跳过重启")
        if files(LIVE) != new:
            raise RuntimeError("发布后文件校验失败")
        marker.write_text(rev + "\n", encoding="ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", metavar="APPROVED_COMMIT", help="用户确认发布的完整 Git 提交号")
    deploy_windows(parser.parse_args().apply)
