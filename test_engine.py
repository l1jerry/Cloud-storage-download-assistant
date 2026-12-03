# -*- coding: utf-8 -*-
"""引擎自测：本地起一个支持 Range 的服务器，验证 下载 / 暂停 / 继续 / 取消 / 断点。"""

import hashlib
import http.server
import os
import re
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import engine  # noqa: E402

SIZE = 24 * 1024 * 1024
DATA = os.urandom(SIZE)
SHA = hashlib.sha256(DATA).hexdigest()


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(SIZE))
        self.send_header("Content-Disposition", 'attachment; filename="big.bin"')
        self.end_headers()

    def do_GET(self):
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d+)-(\d*)", rng)
            s = int(m.group(1))
            e = int(m.group(2)) if m.group(2) else SIZE - 1
            e = min(e, SIZE - 1)
            body = DATA[s:e + 1]
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (s, e, SIZE))
        else:
            body = DATA
            self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            pos = 0
            while pos < len(body):
                self.wfile.write(body[pos:pos + 65536])
                pos += 65536
                time.sleep(0.05)   # 限速，方便观察暂停/继续
        except Exception:
            pass


def free_port(start):
    p = start
    while p < start + 50:
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            s.close()
            return p
        except OSError:
            s.close()
            p += 1
    raise RuntimeError("no port")


def main():
    fails = []
    passed = [0]

    def check(name, ok, detail=""):
        print(("PASS  " if ok else "FAIL  ") + name + ("   " + detail if detail else ""))
        if ok:
            passed[0] += 1
        else:
            fails.append(name)

    port = free_port(8790)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/big.bin" % port

    # 1) 探测
    info = engine.probe(url)
    check("probe 拿到大小", info.get("total") == SIZE, str(info.get("total")))
    check("probe 支持分段", info.get("accept_ranges") is True)

    # 2) 完整下载
    t = engine.MANAGER.create(url, {}, "big.bin", SIZE, True, 8, engine.download_dir())
    for _ in range(200):
        if t.status in ("done", "error"):
            break
        time.sleep(0.1)
    check("8 线程下载完成", t.status == "done", t.status + " " + t.error)
    if t.status == "done":
        got = hashlib.sha256(open(t.path, "rb").read()).hexdigest()
        check("SHA256 一致", got == SHA)
        os.remove(t.path)

    # 3) 暂停 / 继续
    t2 = engine.MANAGER.create(url, {}, "pause.bin", SIZE, True, 4, engine.download_dir())
    time.sleep(0.6)
    ok = t2.pause()
    time.sleep(0.8)
    check("暂停生效", ok and t2.status == "paused", t2.status)
    paused_done = t2.done
    check("暂停时下了一部分", 0 < paused_done < SIZE, "%d / %d" % (paused_done, SIZE))
    time.sleep(1.0)
    check("暂停后不再增长", t2.done == paused_done, "%d -> %d" % (paused_done, t2.done))
    ok = t2.resume()
    engine.MANAGER._spawn(t2)
    for _ in range(300):
        if t2.status in ("done", "error"):
            break
        time.sleep(0.1)
    check("继续后完成", t2.status == "done", t2.status + " " + t2.error)
    if t2.status == "done":
        got = hashlib.sha256(open(t2.path, "rb").read()).hexdigest()
        check("暂停续传后 SHA256 一致", got == SHA)
        os.remove(t2.path)

    # 4) 取消
    t3 = engine.MANAGER.create(url, {}, "cancel.bin", SIZE, True, 4, engine.download_dir())
    time.sleep(0.3)
    t3.cancel()
    time.sleep(0.6)
    check("取消后状态", t3.status == "canceled", t3.status)
    check("取消后临时文件已删", not os.path.exists(t3.tmp))

    srv.shutdown()

    # 5) 加密凭据往返
    engine.save_creds("__test__", {"cookies": {"a": "1", "b": "2"}, "profile": {"nickname": "测试"}})
    got = engine.load_creds("__test__")
    check("凭据加解密往返", got.get("cookies", {}).get("a") == "1" and got.get("profile", {}).get("nickname") == "测试")
    raw = open(os.path.join(engine.DATA_DIR, "creds.enc"), "rb").read()
    check("凭据不是明文", b"\xe6\xb5\x8b\xe8\xaf\x95" not in raw and b"nickname" not in raw)
    engine.clear_creds("__test__")
    check("清除凭据", not engine.load_creds("__test__"))

    if fails:
        print("\n失败 %d 项：%s" % (len(fails), ", ".join(fails)))
        return 1
    print("\n全部通过（%d 项）" % passed[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())