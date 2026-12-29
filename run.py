"""Standalone, loopback-only launcher. No process side effects on import."""
from __future__ import annotations

import argparse
import importlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def dependencies():
    try:
        for module in ("fastapi", "uvicorn", "httpx", "defusedxml", "openpyxl"):
            importlib.import_module(module)
        return
    except ImportError:
        pass
    python = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if Path(sys.executable).resolve() == python.resolve():
        raise ValueError("依赖不完整，请运行 python -m pip install -r requirements.txt。")
    if not python.exists():
        print("正在创建本工具的独立 Python 环境…", flush=True)
        subprocess.run([sys.executable, "-m", "venv", str(ROOT / ".venv")], check=True)
    subprocess.run([str(python), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")], check=True)
    raise SystemExit(subprocess.call([str(python), str(ROOT / "run.py"), *sys.argv[1:]]))


def acquire_lock(directory):
    """Return the held lock file, or None if another instance holds it.

    Lock before reading: on Windows a byte locked by another handle cannot be
    read, which previously surfaced as a crash instead of "already running".
    """
    directory.mkdir(parents=True, exist_ok=True)
    handle = (directory / ".instance.lock").open("a+b")
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.seek(0)
    if not handle.read(1):
        handle.write(b"1")
        handle.flush()
    return handle


def request_json(url, data=None, token=""):
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "X-TE-Token": token})
    # Launcher control requests are loopback-only, never sent to a system proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=3) as response:
        return json.load(response)


def announce_when_ready(url, expected, open_browser=True):
    for _ in range(40):
        try:
            info = request_json(url + "/api/health")
            ready = bool(expected) and isinstance(info, dict) and info.get("instance") == expected
        except (urllib.error.URLError, OSError, ValueError):
            ready = False
        if ready:
            print(f"Translation Errors 服务已就绪：{url}", flush=True)
            if not open_browser:
                print("已指定 --no-browser，不自动打开网页；请在浏览器中访问上述地址。", flush=True)
                return
            try:
                opened = webbrowser.open(url)
            except Exception:
                opened = False
            if opened:
                print("已请求默认浏览器打开工作台；若未弹出网页，请手动访问上述地址。", flush=True)
            else:
                print(f"未能自动打开浏览器，请手动访问：{url}\n请保持此启动窗口打开。", flush=True)
            return
        time.sleep(.3)
    print(f"未能确认服务就绪，请检查启动窗口中的错误；也可手动尝试：{url}", flush=True)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    if sys.version_info < (3, 11):
        raise ValueError("需要 Python 3.11 或更新版本。")
    parser = argparse.ArgumentParser(description="Translation Errors · 互联网翻译错误案例库")
    parser.add_argument("--port", type=int, default=8892)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--stop", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        raise ValueError("端口应为 1–65535。")
    directory = Path(os.environ.get("TRANSLATION_ERRORS_DATA", ROOT / "data")).resolve()
    id_file = directory / ".instance-id"
    expected = id_file.read_text(encoding="utf-8").strip() if id_file.exists() else ""
    url = f"http://127.0.0.1:{args.port}"
    if args.stop:
        try:
            info = request_json(url + "/api/health")
        except (urllib.error.URLError, OSError):
            print("未检测到运行中的实例，无需停止。")
            return
        if info.get("app") != "Translation Errors" or info.get("instance") != expected:
            raise ValueError("此端口不是当前数据目录的 Translation Errors。")
        try:
            token = request_json(url + "/api/bootstrap")["token"]
            request_json(url + "/api/shutdown", b"{}", token)
        except (urllib.error.URLError, OSError):
            print("未检测到运行中的实例，无需停止。")
            return
        print("已请求停止。已保存的数据保留。")
        return
    dependencies()
    lock = acquire_lock(directory)
    if lock is None:
        print("此数据目录已有实例运行，正在检查已有工作台…", flush=True)
        announce_when_ready(url, expected, open_browser=not args.no_browser)
        return
    try:
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", args.port))
            except OSError as exc:
                raise ValueError(f"端口 {args.port} 已被占用，可通过 --port 指定其他端口。") from exc
        from collector.app import create_app
        import uvicorn
        app = create_app(directory)
        expected = app.state.store.instance_id()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, access_log=False, log_level="warning"))
        app.state.shutdown = lambda: setattr(server, "should_exit", True)
        print(f"Translation Errors 正在启动：{url}\n请保持此窗口打开；关闭窗口或按 Ctrl+C 会停止服务。定时采集只在程序运行期间执行。", flush=True)
        threading.Thread(target=lambda: announce_when_ready(url, expected, open_browser=not args.no_browser), daemon=True).start()
        server.run()
    finally:
        lock.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print("启动失败：" + str(exc), file=sys.stderr)
        sys.exit(1)
