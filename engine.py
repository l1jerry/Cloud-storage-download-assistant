# -*- coding: utf-8 -*-
"""
下载引擎（与网盘无关的通用部分）

包含三块：
1. 配置：下载目录、上次选择的网盘
2. 加密凭据：cookie / token 落盘时用 HMAC-CTR 流加密，防"明文躺着"
3. 下载器：HTTP Range 多线程分片，支持 暂停 / 继续 / 取消，支持断点续传

设计要点（方便以后加网盘）：
- 网盘只需要提供「直链 + 请求头 + 文件名 + 大小」，剩下的都交给这里
- 分片固定切好放在 chunks 里，进度记在 chunk.done 上，
  暂停时线程退出但 chunk.done 保留，继续时从断点续传
"""

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
os.makedirs(DATA_DIR, exist_ok=True)


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
# 必须是 RLock：save_config() 会先拿锁、再调 load_config()，
# 普通 Lock 在这里就是自死锁——整个服务会卡在 /api/provider 上再也回不来。
_cfg_lock = threading.RLock()
_cfg = {}


def _default_download_dir():
    """默认保存到本机「下载\网盘下载」，不可写就退回程序目录。"""
    home = os.path.expanduser("~")
    cand = os.path.join(home, "Downloads", "网盘下载")
    try:
        os.makedirs(cand, exist_ok=True)
        probe = os.path.join(cand, ".probe_write")
        with open(probe, "w") as f:
            f.write("1")
        os.remove(probe)
        return cand
    except Exception:
        fallback = os.path.join(ROOT, "downloads")
        os.makedirs(fallback, exist_ok=True)
        return fallback


def load_config():
    global _cfg
    with _cfg_lock:
        if _cfg:
            return _cfg
        cfg = {"download_dir": _default_download_dir(), "provider": "baidu"}
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if saved.get("download_dir"):
                cfg["download_dir"] = saved["download_dir"]
            if saved.get("provider"):
                cfg["provider"] = saved["provider"]
        except Exception:
            pass
        try:
            os.makedirs(cfg["download_dir"], exist_ok=True)
        except Exception:
            cfg["download_dir"] = _default_download_dir()
        _cfg = cfg
        return _cfg


def save_config(patch):
    global _cfg
    with _cfg_lock:
        cfg = dict(load_config())
        cfg.update(patch or {})
        _cfg = cfg
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
        return cfg


def download_dir():
    d = load_config()["download_dir"]
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = _default_download_dir()
    return d


def set_download_dir(path):
    path = os.path.abspath(os.path.expanduser((path or "").strip()))
    if not path:
        raise ValueError("路径为空")
    os.makedirs(path, exist_ok=True)
    probe = os.path.join(path, ".probe_write")
    try:
        with open(probe, "w") as f:
            f.write("1")
        os.remove(probe)
    except Exception as e:
        raise ValueError("这个目录写不进去：%s" % e)
    save_config({"download_dir": path})
    return path


# --------------------------------------------------------------------------
# 凭据加密（HMAC-SHA256 计数器模式 + Encrypt-then-MAC）
# 只是为了"不要明文躺在硬盘上"，不是抗针对性攻击的方案
# --------------------------------------------------------------------------
KEY_PATH = os.path.join(DATA_DIR, ".key")
CRED_PATH = os.path.join(DATA_DIR, "creds.enc")
_cred_lock = threading.Lock()


def _key():
    try:
        with open(KEY_PATH, "rb") as f:
            k = f.read()
        if len(k) == 32:
            return k
    except Exception:
        pass
    k = os.urandom(32)
    with open(KEY_PATH, "wb") as f:
        f.write(k)
    try:
        os.chmod(KEY_PATH, 0o600)
    except Exception:
        pass
    return k


def _keystream(key, nonce, n):
    out = b""
    i = 0
    while len(out) < n:
        out += hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        i += 1
    return out[:n]


def seal(obj):
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    nonce = os.urandom(16)
    key = _key()
    ct = bytes(a ^ b for a, b in zip(raw, _keystream(key, nonce, len(raw))))
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()
    return base64.b64encode(nonce + ct + tag).decode("ascii")


def unseal(text):
    try:
        blob = base64.b64decode(text)
        nonce, ct, tag = blob[:16], blob[16:-32], blob[-32:]
        key = _key()
        if not hmac.compare_digest(tag, hmac.new(key, nonce + ct, hashlib.sha256).digest()):
            return None
        raw = bytes(a ^ b for a, b in zip(ct, _keystream(key, nonce, len(ct))))
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def _read_creds():
    try:
        with open(CRED_PATH, "r", encoding="utf-8") as f:
            return unseal(f.read().strip()) or {}
    except Exception:
        return {}


def _write_creds(all_creds):
    with open(CRED_PATH, "w", encoding="utf-8") as f:
        f.write(seal(all_creds))


def save_creds(provider, data):
    with _cred_lock:
        allc = _read_creds()
        allc[provider] = data
        _write_creds(allc)


def load_creds(provider):
    with _cred_lock:
        return _read_creds().get(provider) or {}


def clear_creds(provider=None):
    with _cred_lock:
        if provider is None:
            try:
                os.remove(CRED_PATH)
            except Exception:
                pass
            return
        allc = _read_creds()
        allc.pop(provider, None)
        _write_creds(allc)


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def now():
    return time.time()


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.2f %s" % (n, unit))
        n /= 1024.0


_BAD_NAME = re.compile(r'[\\/:*?"<>|\r\n\t]')


def safe_name(name, fallback="download.bin"):
    name = (name or "").strip().replace("\x00", "")
    name = _BAD_NAME.sub("_", name).strip(". ")
    # 去掉 Windows 保留名
    if not name:
        return fallback
    stem = name.split(".")[0].upper()
    if stem in ("CON", "PRN", "AUX", "NUL") or re.match(r"^(COM|LPT)[1-9]$", stem):
        name = "_" + name
    return name[:180]


def unique_path(folder, name):
    path = os.path.join(folder, name)
    if not os.path.exists(path) and not os.path.exists(path + ".part"):
        return path
    stem, ext = os.path.splitext(name)
    for i in range(1, 5000):
        cand = os.path.join(folder, "%s (%d)%s" % (stem, i, ext))
        if not os.path.exists(cand) and not os.path.exists(cand + ".part"):
            return cand
    return os.path.join(folder, "%s-%s%s" % (stem, uuid.uuid4().hex[:6], ext))


def filename_from_headers(headers, url, fallback="download.bin"):
    cd = headers.get("Content-Disposition") or headers.get("content-disposition") or ""
    m = re.search(r"filename\*\s*=\s*(?:UTF-8'')?([^;]+)", cd, re.I)
    if not m:
        m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
    if m:
        raw = m.group(1).strip().strip('"')
        try:
            raw = urllib.parse.unquote_plus(raw)
        except Exception:
            pass
        if raw:
            return safe_name(os.path.basename(raw), fallback)
    path = urllib.parse.urlparse(url).path
    base = os.path.basename(urllib.parse.unquote(path)) or fallback
    return safe_name(base, fallback)


# --------------------------------------------------------------------------
# 任务
# --------------------------------------------------------------------------
CHUNK_MIN = 1 << 20          # 最小分片 1MB
CHUNK_MAX = 16 << 20         # 最大分片 16MB
READ_SIZE = 64 << 10         # 每次读 64KB，便于快速响应暂停


class Task(object):
    def __init__(self, url, headers, name, total, accept_ranges, threads, folder):
        self.id = uuid.uuid4().hex[:12]
        self.url = url
        self.headers = dict(headers or {})
        self.name = safe_name(name or "download.bin")
        self.total = int(total or 0)
        self.accept_ranges = bool(accept_ranges)
        self.threads = max(1, min(int(threads or 4), 16))
        self.folder = folder
        self.path = unique_path(folder, self.name)
        self.tmp = self.path + ".part"
        self.done = 0
        self.status = "pending"      # pending/running/paused/done/error/canceled
        self.error = ""
        self.created = now()
        self.finished = 0
        self.speed = 0.0
        self._last_done = 0
        self._last_ts = now()
        self._pause = threading.Event()
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self.chunks = []
        self._init_chunks()

    # -- 分片表 --------------------------------------------------------
    def _init_chunks(self):
        if not self.total or not self.accept_ranges:
            self.chunks = [{"start": 0, "end": max(self.total - 1, 0), "done": 0}]
            return
        size = max(CHUNK_MIN, min(CHUNK_MAX, self.total // max(1, self.threads * 4) or CHUNK_MIN))
        self.chunks = []
        pos = 0
        while pos < self.total:
            end = min(pos + size, self.total) - 1
            self.chunks.append({"start": pos, "end": end, "done": 0})
            pos = end + 1

    # -- 进度 ----------------------------------------------------------
    def add(self, n):
        with self._lock:
            self.done += n

    def tick(self):
        t = now()
        with self._lock:
            dt = t - self._last_ts
            if dt >= 0.8:
                self.speed = (self.done - self._last_done) / dt
                self._last_done = self.done
                self._last_ts = t

    def snapshot(self):
        with self._lock:
            pct = (self.done * 100.0 / self.total) if self.total else 0.0
            return {
                "id": self.id,
                "name": self.name,
                "path": self.path,
                "total": self.total,
                "done": self.done,
                "percent": round(min(pct, 100.0), 2),
                "speed": round(self.speed, 1),
                "status": self.status,
                "error": self.error,
                "threads": self.threads,
            }

    # -- 控制 ----------------------------------------------------------
    def pause(self):
        if self.status == "running":
            self._pause.set()
            self.status = "paused"
            return True
        return False

    def resume(self):
        if self.status == "paused":
            self._pause.clear()
            self.status = "running"
            return True
        return False

    def cancel(self):
        self._cancel.set()
        self._pause.clear()
        self.status = "canceled"
        try:
            if os.path.exists(self.tmp):
                os.remove(self.tmp)
        except Exception:
            pass

    def is_canceled(self):
        return self._cancel.is_set()

    def is_paused(self):
        return self._pause.is_set()

    def wait_if_paused(self):
        while self._pause.is_set() and not self._cancel.is_set():
            time.sleep(0.15)


class Manager(object):
    """所有下载任务的容器 + 调度。"""

    def __init__(self):
        self.tasks = {}
        self.order = []
        self._lock = threading.Lock()

    def create(self, url, headers, name, total, accept_ranges, threads=4, folder=None):
        t = Task(url, headers, name, total, accept_ranges, threads, folder or download_dir())
        with self._lock:
            self.tasks[t.id] = t
            self.order.append(t.id)
        self._spawn(t)
        return t

    def get(self, tid):
        with self._lock:
            return self.tasks.get(tid)

    def list(self):
        with self._lock:
            ids = list(self.order)
        out = []
        for tid in ids:
            t = self.tasks.get(tid)
            if t is None:
                continue
            # 完成 15 秒后从列表里移除（文件保留）
            if t.status == "done" and t.finished and now() - t.finished > 15:
                continue
            if t.status == "canceled" and now() - t.finished > 5:
                continue
            out.append(t)
        return out

    def _spawn(self, t):
        threading.Thread(target=self._run, args=(t,), daemon=True).start()

    def _run(self, t):
        try:
            t.status = "running"
            # 预分配文件
            if not os.path.exists(t.tmp):
                with open(t.tmp, "wb") as f:
                    if t.total:
                        f.truncate(t.total)
            if not t.accept_ranges or not t.total:
                self._run_single(t)
            else:
                self._run_ranged(t)

            if t.is_canceled():
                return
            if t.is_paused():
                return
            got = os.path.getsize(t.tmp)
            if t.total and got != t.total:
                raise IOError("下载不完整：%d / %d" % (got, t.total))
            if os.path.exists(t.path):
                os.remove(t.path)
            os.rename(t.tmp, t.path)
            t.done = t.total or got
            t.status = "done"
            t.speed = 0.0
            t.finished = now()
        except Exception as e:
            if t.is_canceled() or t.is_paused():
                return
            t.status = "error"
            t.error = str(e)
            t.finished = now()
        finally:
            # 取消后把半截文件清掉（等线程都退出了再删，否则 Windows 删不掉）
            if t.is_canceled():
                try:
                    if os.path.exists(t.tmp):
                        os.remove(t.tmp)
                except Exception:
                    pass

    # -- 单连接 --------------------------------------------------------
    def _run_single(self, t):
        pos = 0
        fails = 0
        with open(t.tmp, "r+b") as f:
            while not t.is_canceled():
                if t.is_paused():
                    return
                headers = dict(t.headers)
                if pos > 0 and t.accept_ranges:
                    headers["Range"] = "bytes=%d-" % pos
                try:
                    req = urllib.request.Request(t.url, headers=headers)
                    with urllib.request.urlopen(req, timeout=30) as r:
                        if pos == 0 and not t.total:
                            cl = r.headers.get("Content-Length")
                            if cl:
                                t.total = int(cl)
                                f.truncate(t.total)
                        while not t.is_canceled():
                            if t.is_paused():
                                return
                            buf = r.read(READ_SIZE)
                            if not buf:
                                break
                            f.seek(pos)
                            f.write(buf)
                            f.flush()
                            pos += len(buf)
                            t.add(len(buf))
                            t.tick()
                    return
                except Exception:
                    fails += 1
                    if fails >= 4 or t.is_canceled():
                        raise
                    if not t.accept_ranges:
                        pos = 0
                        f.seek(0)
                        t.done = 0
                    time.sleep(min(3.0, 0.6 * fails))

    # -- 多连接 --------------------------------------------------------
    def _fetch_chunk(self, t, c, start, end):
        headers = dict(t.headers)
        headers["Range"] = "bytes=%d-%d" % (start, end)
        req = urllib.request.Request(t.url, headers=headers)
        with urllib.request.urlopen(req, timeout=40) as r:
            if r.status not in (200, 206):
                raise IOError("HTTP %s" % r.status)
            with open(t.tmp, "r+b") as f:
                pos = start
                while pos <= end and not t.is_canceled():
                    if t.is_paused():
                        return
                    buf = r.read(min(READ_SIZE, end - pos + 1))
                    if not buf:
                        break
                    f.seek(pos)
                    f.write(buf)
                    pos += len(buf)
                    c["done"] += len(buf)
                    t.add(len(buf))
                    t.tick()

    def _run_ranged(self, t):
        idx = {"i": 0}
        lock = threading.Lock()
        errs = []

        def next_chunk():
            with lock:
                while idx["i"] < len(t.chunks):
                    c = t.chunks[idx["i"]]
                    idx["i"] += 1
                    if c["start"] + c["done"] <= c["end"]:
                        return c
            return None

        def worker():
            while not t.is_canceled() and not t.is_paused():
                c = next_chunk()
                if c is None:
                    return
                for attempt in range(5):
                    if t.is_canceled() or t.is_paused():
                        return
                    start = c["start"] + c["done"]
                    if start > c["end"]:
                        break
                    try:
                        self._fetch_chunk(t, c, start, c["end"])
                        break
                    except Exception as e:
                        errs.append(str(e))
                        if attempt == 4:
                            return
                        time.sleep(0.6 * (attempt + 1))

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(t.threads)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        if t.is_canceled() or t.is_paused():
            return
        left = [c for c in t.chunks if c["start"] + c["done"] <= c["end"]]
        if left:
            raise IOError(errs[-1] if errs else "还有 %d 个分片没下完" % len(left))


MANAGER = Manager()


# --------------------------------------------------------------------------
# 探测（拿大小 / 是否支持分段 / 文件名）
# --------------------------------------------------------------------------
def probe(url, headers=None):
    headers = dict(headers or {})
    h = dict(headers)
    h.setdefault("User-Agent", "Mozilla/5.0")
    try:
        req = urllib.request.Request(url, headers=h, method="HEAD")
        with urllib.request.urlopen(req, timeout=20) as r:
            total = int(r.headers.get("Content-Length") or 0)
            ranges = (r.headers.get("Accept-Ranges") or "").lower() == "bytes"
            name = filename_from_headers(r.headers, url)
            if total or ranges:
                return {"ok": True, "total": total, "accept_ranges": ranges, "filename": name}
    except Exception:
        pass
    try:
        h2 = dict(headers)
        h2["Range"] = "bytes=0-0"
        req = urllib.request.Request(url, headers=h2)
        with urllib.request.urlopen(req, timeout=20) as r:
            cr = r.headers.get("Content-Range") or ""
            total = 0
            m = re.search(r"/(\d+)$", cr)
            if m:
                total = int(m.group(1))
            elif r.headers.get("Content-Length"):
                total = int(r.headers.get("Content-Length"))
            ranges = bool(cr) or (r.headers.get("Accept-Ranges") or "").lower() == "bytes"
            return {"ok": True, "total": total, "accept_ranges": ranges,
                    "filename": filename_from_headers(r.headers, url)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# --------------------------------------------------------------------------
# 已下载文件
# --------------------------------------------------------------------------
def list_files():
    d = download_dir()
    out = []
    try:
        for name in os.listdir(d):
            if name.endswith(".part"):
                continue
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                continue
            st = os.stat(p)
            out.append({"name": name, "path": p, "size": st.st_size, "mtime": st.st_mtime})
    except Exception:
        pass
    out.sort(key=lambda x: -x["mtime"])
    return out


def open_path(path=None, select=False):
    """打开文件夹；select=True 时在资源管理器里选中该文件。"""
    import subprocess
    p = path or download_dir()
    if not os.path.exists(p):
        raise FileNotFoundError("路径不存在：%s" % p)
    if select and os.path.isfile(p):
        subprocess.Popen('explorer.exe /select,"%s"' % p, shell=False)
    else:
        subprocess.Popen(["explorer.exe", p if os.path.isdir(p) else os.path.dirname(p)])