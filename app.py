# -*- coding: utf-8 -*-
"""
多网盘下载工具 —— 本地服务

只监听 127.0.0.1，所有下载都直接落到本机磁盘，不经任何中转服务器。

路由一览
  GET  /                         页面
  GET  /web/<file>               静态文件
  GET  /api/providers            网盘列表 + 当前选择 + 登录状态
  POST /api/provider             切换当前网盘
  GET  /api/config               下载目录
  POST /api/config               修改下载目录
  GET  /api/files                已下载文件列表
  POST /api/open                 打开文件夹 / 在资源管理器里选中
  POST /api/login/qr             生成二维码（返回二维码里要编码的内容）
  GET  /api/login/poll           查询扫码状态
  POST /api/logout               退出登录（清除该网盘凭据）
  POST /api/parse                解析分享链接
  POST /api/download             创建下载任务
  GET  /api/tasks                任务列表
  POST /api/task                 暂停 / 继续 / 取消
"""

import argparse
import json
import os
import socket
import sys
import threading
import traceback
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import browser
import engine
import providers

ROOT = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(ROOT, "web")

_MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


def log(msg):
    try:
        with open(os.path.join(ROOT, "access.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (engine.time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # 浏览器 keep-alive 会把连接一直挂着，每个连接占一个线程；
    # 闲置 20 秒就断开，避免线程被占满后新请求排队超时。
    timeout = 20
    server_version = "PanSpeed/1.0"

    # ---------------- 基础 ----------------
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        try:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        except Exception as e:
            body = json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False).encode("utf-8")
        self._send(code, body)

    def _read_json(self):
        # 注意：handler 实例在 keep-alive 连接上会复用，每次请求必须重置缓存
        self._body_cache = None
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            self._body_cache = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            self._body_cache = {}
        return self._body_cache

    # ---------------- GET ----------------
    def _grab(self, body):
        """把浏览器刚下载的那条直链接过来，用本工具多线程续传。"""
        try:
            minutes = int(body.get("minutes") or 120)
        except (TypeError, ValueError):
            minutes = 120
        item = browser.latest(minutes)
        if not item:
            return self._json({"ok": False, "error":
                               "最近 %d 分钟没找到网盘下载记录。先在浏览器里点一次下载，"
                               "等它出现在下载列表里，再回来点这个按钮。" % minutes})
        try:
            info = engine.probe(item["url"], {})
        except Exception as e:
            return self._json({"ok": False, "error": "直链取不到大小：%s" % e})
        try:
            t = engine.MANAGER.create(item["url"], {},
                                      (item["name"] or "download").replace("+", " "),
                                      info.get("total") or 0,
                                      bool(info.get("accept_ranges")), 8)
        except Exception as e:
            return self._json({"ok": False, "error": "建任务失败：%s" % e})
        return self._json({"ok": True, "name": item["name"], "task": t.snapshot()})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        q1 = lambda k, d="": (query.get(k) or [d])[0]

        try:
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path.startswith("/web/"):
                return self._static(path[5:])

            if path == "/api/providers":
                return self._json(providers.listing())

            if path == "/api/config":
                return self._json({"ok": True, "download_dir": engine.download_dir()})

            if path == "/api/files":
                return self._json({"ok": True, "files": engine.list_files(),
                                   "dir": engine.download_dir()})

            if path == "/api/tasks":
                return self._json({"ok": True,
                                   "tasks": [t.snapshot() for t in engine.MANAGER.list()]})

            if path == "/api/grab/list":
                try:
                    n = int(q1("minutes", "120") or 120)
                except ValueError:
                    n = 120
                return self._json({"ok": True, "items": browser.scan(n)})

            if path == "/api/login/poll":
                p = providers.get(q1("provider"))
                token = q1("token")
                if not p:
                    return self._json({"ok": False, "status": "error", "error": "未知网盘"})
                r = p.qr_poll(token)
                if r.get("status") == "done":
                    p.save()
                r["provider"] = p.key
                return self._json(r)

            if path == "/api/health":
                return self._json({"ok": True, "dir": engine.download_dir()})

            return self._json({"ok": False, "error": "没有这个接口：%s" % path}, 404)
        except providers.ProviderError as e:
            return self._json({"ok": False, "error": e.message, "code": e.code})
        except Exception as e:
            log("GET %s 出错：%s" % (path, traceback.format_exc(limit=3)))
            return self._json({"ok": False, "error": str(e)}, 500)

    def _static(self, name):
        name = name.replace("\\", "/").lstrip("/")
        full = os.path.normpath(os.path.join(WEB, name))
        if not full.startswith(WEB) or not os.path.isfile(full):
            return self._json({"ok": False, "error": "文件不存在"}, 404)
        ctype = _MIME.get(os.path.splitext(full)[1].lower(), "application/octet-stream")
        with open(full, "rb") as f:
            body = f.read()
        self._send(200, body, ctype)

    # ---------------- POST ----------------
    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        body = self._read_json()
        try:
            if path == "/api/provider":
                key = (body.get("key") or "").strip()
                p = providers.get(key)
                if not p:
                    return self._json({"ok": False, "error": "未知网盘"})
                engine.save_config({"provider": key})
                return self._json({"ok": True, "current": key})

            if path == "/api/config":
                try:
                    d = engine.set_download_dir(body.get("download_dir"))
                except Exception as e:
                    return self._json({"ok": False, "error": str(e)})
                return self._json({"ok": True, "download_dir": d})

            if path == "/api/open":
                target = body.get("path") or engine.download_dir()
                try:
                    engine.open_path(target, select=bool(body.get("select")))
                except Exception as e:
                    return self._json({"ok": False, "error": str(e)})
                return self._json({"ok": True})

            if path == "/api/grab":
                return self._grab(body)

            if path == "/api/login/qr":
                p = providers.get(body.get("provider"))
                if not p:
                    return self._json({"ok": False, "error": "未知网盘"})
                r = p.qr_start()
                r["provider"] = p.key
                return self._json(r)

            if path == "/api/logout":
                p = providers.get(body.get("provider"))
                if not p:
                    return self._json({"ok": False, "error": "未知网盘"})
                p.logout()
                return self._json({"ok": True, "provider": p.key})

            if path == "/api/parse":
                p = providers.get(body.get("provider"))
                if not p:
                    return self._json({"ok": False, "error": "未知网盘"})
                r = p.parse_share((body.get("url") or "").strip(), (body.get("pwd") or "").strip())
                r["provider"] = p.key
                return self._json(r)

            if path == "/api/download":
                p = providers.get(body.get("provider"))
                if not p:
                    return self._json({"ok": False, "error": "未知网盘"})
                ids = [str(x) for x in (body.get("ids") or [])]
                metas = p.resolve((body.get("url") or "").strip(),
                                  (body.get("pwd") or "").strip(), ids)
                threads = int(body.get("threads") or 4)
                tasks = []
                ok_meta = []
                for m in metas:
                    url = m.get("url")
                    if not url:
                        continue
                    hd = m.get("headers") or {}
                    info = engine.probe(url, hd)
                    if not info.get("ok"):
                        info = {"total": m.get("size") or 0,
                                "accept_ranges": True,
                                "filename": m.get("name")}
                    t = engine.MANAGER.create(
                        url, hd, m.get("name") or info.get("filename"),
                        info.get("total") or m.get("size") or 0,
                        info.get("accept_ranges", False), threads)
                    tasks.append(t.snapshot())
                    ok_meta.append(m.get("name"))
                if not tasks:
                    return self._json({"ok": False, "error": "没有拿到可下载的直链"})
                return self._json({"ok": True, "tasks": tasks, "count": len(tasks)})

            if path == "/api/task":
                tid = body.get("id")
                action = body.get("action")
                t = engine.MANAGER.get(tid)
                if not t:
                    return self._json({"ok": False, "error": "任务不存在"})
                if action == "pause":
                    ok = t.pause()
                elif action == "resume":
                    ok = t.resume()
                    if ok:
                        engine.MANAGER._spawn(t)
                elif action == "cancel":
                    t.cancel()
                    ok = True
                else:
                    ok = False
                return self._json({"ok": True, "action": action, "done": ok,
                                   "task": t.snapshot()})

            return self._json({"ok": False, "error": "没有这个接口：%s" % path}, 404)
        except providers.ProviderError as e:
            log("POST %s 失败：%s" % (path, e.message))
            return self._json({"ok": False, "error": e.message, "code": e.code})
        except Exception as e:
            log("POST %s 出错：%s" % (path, traceback.format_exc(limit=4)))
            return self._json({"ok": False, "error": str(e)}, 500)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    # Windows 的 SO_REUSEADDR 允许两个进程同时绑同一个端口，
    # 结果就是「旧进程卡死了、新进程又起来了」，页面连到卡死的那个 → 所有接口都超时。
    # 关掉它，第二次启动会直接报端口占用，我们再走「已经在运行」的分支。
    allow_reuse_address = False

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        ThreadingHTTPServer.handle_error(self, request, client_address)


def already_running(port):
    """探测这个端口上是不是已经有一个活着的小工具在跑。"""
    import json
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8")).get("ok") is True
    except Exception:
        return False


def write_url(url):
    try:
        with open(os.path.join(ROOT, "url.txt"), "w", encoding="utf-8") as f:
            f.write(url)
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    # ① 单实例：端口只能绑一次。
    #    以前是「被占用就换 8771」，结果经常出现两个实例——页面连到卡死的那个，
    #    所有接口都超时。现在绑定失败就认为已有实例，直接开页面退出。
    srv = None
    try:
        srv = Server(("127.0.0.1", args.port), Handler)
    except OSError:
        url = "http://127.0.0.1:%d/" % args.port
        write_url(url)
        print("已经有一个实例在运行：%s" % url)
        print("（这个窗口可以直接关掉；如果页面打不开，把所有黑窗口关掉再重新双击 start.bat）")
        if not args.no_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        return

    url = "http://127.0.0.1:%d/" % args.port
    write_url(url)
    print("多网盘下载工具已启动：%s" % url)
    print("下载目录：%s" % engine.download_dir())
    print("按 Ctrl+C 停止")

    # 假死排查用：每 45 秒把所有线程的调用栈写进 stacks.log
    # （真出问题时能看到卡在哪个函数，而不是干等超时）
    try:
        import faulthandler
        _fh = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "stacks.log"), "w")
        faulthandler.enable(_fh)
        faulthandler.dump_traceback_later(45, repeat=True)
    except Exception:
        pass
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()