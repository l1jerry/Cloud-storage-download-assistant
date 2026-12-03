# -*- coding: utf-8 -*-
"""
百度网盘适配

百度网盘跟另外三家不一样：
  * 登录二维码不是「一段文字」，而是一张图片（passport 给的 imgurl），
    所以 qr_start() 返回 kind="image"，前端当 <img> 显示；
    这里直接把它转成 data URI，避免浏览器去 passport 拉图被防盗链搞成裂图。
  * 分享链接必须先「转存」到自己网盘，才能拿到 PCS 直链（filemetas）。
  * 拉直链时要带 Cookie，且 UA 必须是 pan.baidu.com 这种非浏览器 UA。

底层会话逻辑复用 baidu-speed 里已经调通的那份（providers/baidu_session.py），
这里只做一层「多网盘统一接口」的包装。
"""

import base64

from .base import Provider, ProviderError
from . import baidu_session as bs


class BaiduProvider(Provider):
    key = "baidu"
    name = "百度网盘"
    share_hint = "https://pan.baidu.com/s/xxxx?pwd=abcd"
    home = "https://pan.baidu.com/disk/home"

    # 三条提示文案，UI 直接展示，别的网盘不会串用
    qr_tip = "请打开手机【百度网盘APP】，点右上角「扫一扫」登录百度网盘账号"
    qr_scanned_tip = "已扫码，请在手机上点「确认登录」"
    qr_success_tip = "登录成功"

    need_login_for_share = True

    def __init__(self):
        Provider.__init__(self)          # 只负责读通用的 creds 缓存
        self.s = bs.Session()            # 真正的百度会话（自己管 cookie 文件）
        self.last_error = ""
        # 把上次登录的 cookie 罐子灌回去（连 domain 一起存，STOKEN 在
        # .pan 和 .passport 上是两份不同的值，丢了 domain 就会串成 31362）
        rows = (self.profile or {}).get("jar") or []
        if rows:
            self._load_jar(rows)

    # ---------------- cookie 罐子持久化 ----------------
    def _dump_jar(self):
        out = []
        try:
            for c in self.s.jar:
                out.append([c.name, c.value, c.domain, c.path])
        except Exception:
            pass
        return out

    def _load_jar(self, rows):
        for row in rows or []:
            try:
                name, value, domain, path = row
                self.s._set_cookie(name, value, domain, path)
            except Exception:
                continue
        try:
            self.s._bduss_to_baidu()     # BDUSS 补一份 .baidu.com
        except Exception:
            pass
        self.s.logged_in = bool(self.s.cookie_value("BDUSS"))

    def _ensure(self):
        """确保登录态和 bdstoken 都在；拿不到就抛明确的错。"""
        if not self.logged_in:
            raise ProviderError("请先扫码登录百度网盘")
        if not getattr(self.s, "bdstoken", ""):
            try:
                self.s.refresh_token()
            except Exception as e:
                raise ProviderError("百度没接受这次登录（拿不到 bdstoken）：%s" % e)
        if not getattr(self.s, "bdstoken", ""):
            raise ProviderError("百度没接受这次登录（拿不到 bdstoken），请退出后重新扫码")

    # ---------------- 登录 ----------------
    @property
    def logged_in(self):
        return bool(getattr(self.s, "logged_in", False))

    @property
    def nickname(self):
        return ""

    def qr_start(self):
        d = self.s.qr_start()
        img, ctype = self.s.qr_image(d["sign"])
        if not img or img[:8] != b"\x89PNG\r\n\x1a\n":
            raise ProviderError("百度返回的二维码不是图片（可能被风控）")
        payload = "data:%s;base64,%s" % (
            ctype or "image/png", base64.b64encode(img).decode("ascii"))
        return {"ok": True, "token": d["sign"], "payload": payload, "kind": "image",
                "expires_in": 180, "tip": self.qr_tip}

    def qr_poll(self, token):
        try:
            r = self.s.qr_poll(token)
        except Exception as e:                      # 长轮询超时是常态，当「还没扫」
            return {"ok": True, "status": "waiting", "error": str(e)[:80]}
        if r.get("status") == "scanned":
            self.s.qr_login(r["v"])                 # 拿到 v 就换 BDUSS
            self.profile["jar"] = self._dump_jar()  # 连 domain 一起存，重启还能用
            self.save()
            return {"ok": True, "status": "done", "nickname": ""}
        return {"ok": True, "status": "waiting", "error": r.get("error", "")}

    def logout(self):
        try:
            self.s.reset()                          # 同时删掉 session 文件
        except Exception:
            pass
        Provider.logout(self)

    # ---------------- 解析 ----------------
    def _open(self, url, pwd):
        """open_share 返回的是 dict，不是元组——这里统一取成 (short, uk, shareid)。"""
        d = self.s.open_share(url, pwd or "")
        if not isinstance(d, dict):
            raise ProviderError("百度分享解析返回了意外结果")
        short = d.get("_short") or ""
        shareid = str(d.get("shareid") or "")
        uk = str(d.get("share_uk") or "").strip()
        if not uk or uk == "0":
            uk = str(d.get("uk") or "").strip()
        if not short or not shareid:
            raise ProviderError("没解析出分享信息（链接可能失效，或者需要提取码）")
        return short, uk, shareid

    def parse_share(self, url, pwd):
        self._ensure()
        short, uk, shareid = self._open(url, pwd)
        files = self.s.collect_share_files(short, uk, shareid)
        items = [{"id": str(f.get("fs_id")), "name": f.get("name") or "未命名",
                  "size": int(f.get("size") or 0),
                  "isdir": bool(f.get("isdir"))} for f in files]
        if not items:
            raise ProviderError("这个分享里没有拿到文件（可能链接失效或需要提取码）")
        return {"ok": True, "title": "shareid=%s" % shareid, "items": items}

    # ---------------- 下载 ----------------
    def resolve(self, url, pwd, ids):
        self._ensure()
        short, uk, shareid = self._open(url, pwd)
        files = self.s.collect_share_files(short, uk, shareid)
        files = [f for f in files if not f.get("isdir")]
        if ids:
            want = set(str(x) for x in ids)
            files = [f for f in files if str(f.get("fs_id")) in want]
        if not files:
            raise ProviderError("没有选中的文件")

        # 先转存到自己网盘（百度不允许直接对分享路径发下载）
        dest = "/来自分享/%s" % shareid
        self.s.ensure_dir(dest)
        paths = self.s.transfer(short, uk, shareid, [f["fs_id"] for f in files], dest)
        if not paths:
            raise ProviderError("转存成功但没拿到目标路径")
        metas = self.s.dlinks(paths)

        headers = self.s.download_headers()
        out = []
        for m in metas:
            if not m.get("dlink"):
                continue
            out.append({"url": m["dlink"], "headers": headers,
                        "name": m.get("name") or "download.bin",
                        "size": int(m.get("size") or 0)})
        if not out:
            raise ProviderError("百度没给下载直链（可能触发了风控，稍等一会儿重试）")
        return out