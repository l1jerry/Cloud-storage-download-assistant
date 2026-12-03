# -*- coding: utf-8 -*-
"""
从浏览器的下载记录里，把「刚点过下载」的那条直链取回来。

为什么要这东西：夸克/百度对免费账号的单文件下载大小、以及对非浏览器会话的签名
都有限制，但**你在浏览器里点下载的那一刻**，浏览器拿到的是别人签好、且不受那些
限制的链接。我们不去破解签名，只把那条已经生成好的链接读出来，然后自己多线程下。
"""

import glob
import os
import shutil
import sqlite3
import tempfile
import time

# 这些域名出现在下载记录里，才算「网盘直链」
HOSTS = ("baidupcs.com", "quark.cn", "uc.cn", "123pan", "cjjd19.com",
         "baidupcs", "pcs.baidu.com", "pan.baidu.com")


def _histories():
    """Chrome / Edge 的 History 数据库（每个用户配置一份）。"""
    local = os.environ.get("LOCALAPPDATA") or ""
    out = []
    for pat in (r"Microsoft\Edge\User Data\*\History",
                r"Google\Chrome\User Data\*\History"):
        out.extend(glob.glob(os.path.join(local, pat)))
    return out


def _is_pan(url):
    u = (url or "").lower()
    return any(h in u for h in HOSTS)


def scan(minutes=180, limit=30):
    """列出最近的下载记录（新的在前）。读的是副本，不影响正在用的浏览器。"""
    since = time.time() - max(1, minutes) * 60
    rows = []
    for path in _histories():
        tmp = os.path.join(tempfile.gettempdir(), "panspeed_hist_%d.db" % os.getpid())
        try:
            shutil.copy2(path, tmp)
            con = sqlite3.connect(tmp)
            cur = con.cursor()
            cur.execute(
                "SELECT d.id, d.target_path, d.start_time, c.url "
                "FROM downloads d JOIN downloads_url_chains c ON c.id = d.id "
                "WHERE c.chain_index = ("
                "  SELECT MAX(chain_index) FROM downloads_url_chains WHERE id = d.id) "
                "ORDER BY d.start_time DESC LIMIT ?", (limit,))
            for _did, target, st, url in cur.fetchall():
                ts = (st / 1e6 - 11644473600) if st else 0
                if ts < since or not url:
                    continue
                rows.append({"name": os.path.basename(target or "") or "download",
                             "url": url, "ts": ts, "is_pan": _is_pan(url)})
            con.close()
        except Exception:
            pass
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    rows.sort(key=lambda r: r["ts"], reverse=True)
    return rows


def latest(minutes=120):
    """最近一条网盘直链。"""
    for r in scan(minutes):
        if r["is_pan"]:
            return r
    return None