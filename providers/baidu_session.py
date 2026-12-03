#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
百度网盘协议封装（纯标准库）
============================
能力：
  1. 扫码登录（passport 二维码 -> unicast 轮询 -> qrbdusslogin 换 Cookie）
  2. 打开分享链接（含提取码校验），递归列出文件
  3. 转存到自己的网盘（/来自分享/<shareid>），拿到转存后的真实路径
  4. 调 filemetas 取 PCS 直链
  5. 单线程 vs 多线程测速，判断是「按连接」还是「按账号」限速

边界：全部使用你自己的账号、走百度自己网页用的接口。
      不破解、不伪造客户端、不绕过会员限速——速度仍由你的账号等级决定。
"""

import http.cookiejar
import json
import os
import random
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
PASSPORT = "https://passport.baidu.com"
PAN = "https://pan.baidu.com"

SHARE_DIR = "/来自分享"


class BaiduError(Exception):
    def __init__(self, msg, code=""):
        super().__init__(msg)
        self.code = code


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def new_gid():
    return "%032x" % random.getrandbits(128)


def parse_json_loose(text):
    """兼容 JSON 与 JSONP：callback({...}) 也能吃。"""
    text = (text or "").strip()
    if not text:
        return {}
    if text[0] not in "{[":
        m = re.match(r"^[\w$.]+\s*\((.*)\)\s*;?\s*$", text, re.S)
        if m:
            text = m.group(1).strip()
    try:
        return json.loads(text)
    except Exception:
        return {}


def extract_braced(text, start):
    """从 start 处的 '{' 开始，按括号配对截出完整对象（兼容单/双引号字符串）。"""
    if start < 0 or start >= len(text) or text[start] != "{":
        return ""
    depth = 0
    quote = ""
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if quote:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return ""


def _read_js_string(text, i):
    quote = text[i]
    i += 1
    buf = []
    esc_map = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            buf.append(esc_map.get(text[i + 1], text[i + 1]))
            i += 2
            continue
        if c == quote:
            return "".join(buf), i + 1
        buf.append(c)
        i += 1
    return "".join(buf), i


def js_to_json(text):
    """把 JS 对象字面量（单引号字符串、裸键、尾逗号）转成可 json.loads 的文本。"""
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "\"'":
            s, i = _read_js_string(text, i)
            out.append(json.dumps(s))
            continue
        out.append(ch)
        i += 1
    s = "".join(out)
    s = re.sub(r"([{,]\s*)([A-Za-z_$][A-Za-z0-9_$]*)\s*:", r'\1"\2":', s)
    s = re.sub(r",\s*([}\]])", r"\1", s)
    return s


def parse_yundata(html):
    """从分享页 HTML 里抠出 yunData 对象（shareid / uk / file_list …）。

    新版百度写的是 window.yunData={skinName:'white', shareid:"..."} —— 单引号 + 裸键，
    不是合法 JSON，所以要过一遍 js_to_json。
    """
    html = html or ""
    for marker in ("window.yunData", "yunData.setData(", "yunData =", "yunData=", '"yunData":'):
        idx = html.find(marker)
        if idx < 0:
            continue
        start = html.find("{", idx)
        if start < 0:
            continue
        obj = extract_braced(html, start)
        if not obj:
            continue
        data = parse_json_loose(obj)
        if not data:
            data = parse_json_loose(js_to_json(obj))
        if data:
            return data
    return {}


def _template_value(result, key):
    """gettemplatevariable 的 result 有时是 [{...}]，有时直接是 {...}。"""
    if isinstance(result, dict):
        return result.get(key, "") or ""
    if isinstance(result, list) and result:
        first = result[0]
        if isinstance(first, dict):
            return first.get(key, "") or ""
    return ""


def _truthy(v):
    """百度的 isdir 有三种形态：1、0、"1"、"0"、"true"。别用 if v: 判断。"""
    return str(v).strip().lower() in ("1", "true", "yes")


# --------------------------------------------------------------------------
# 会话
# --------------------------------------------------------------------------
class Session(object):
    def __init__(self, passport=PASSPORT, pan=PAN):
        self.passport = passport.rstrip("/")
        self.pan = pan.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )
        self.gid = new_gid()
        self.bdstoken = ""
        self.logged_in = False
        self.login_time = 0.0
        self.last_error = ""
        self.last_diag = {}
        self.cookie_file = os.environ.get("BAIDU_SESSION_FILE") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "session.json")
        self._load_cookies()

    # ---------------- Cookie 落盘（重启不用重新扫码） ----------------
    def _load_cookies(self):
        try:
            with open(self.cookie_file, "r", encoding="utf-8") as f:
                items = json.load(f)
        except Exception:
            return
        for it in items or []:
            try:
                self._set_cookie(it["name"], it["value"],
                                 it.get("domain") or ".baidu.com", it.get("path") or "/")
            except Exception:
                pass
        self.logged_in = bool(self.cookie_value("BDUSS"))
        self._clear_cookie("PANWEB")

    def save_cookies(self):
        try:
            items = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                     for c in self.jar]
            with open(self.cookie_file, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False)
        except Exception:
            pass
    def _open(self, url, data=None, headers=None, timeout=25):
        h = {
            "User-Agent": UA,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if headers:
            h.update(headers)
        body = None
        if data is not None:
            if isinstance(data, dict):
                body = urllib.parse.urlencode(data).encode("utf-8")
            elif isinstance(data, str):
                body = data.encode("utf-8")
            else:
                body = data
            h.setdefault("Content-Type",
                         "application/x-www-form-urlencoded; charset=UTF-8")
        req = urllib.request.Request(url, data=body, headers=h)
        return self.opener.open(req, timeout=timeout)

    def get_text(self, url, headers=None, timeout=25):
        with self._open(url, headers=headers, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")

    def get_json(self, url, headers=None, timeout=25):
        return parse_json_loose(self.get_text(url, headers, timeout))

    def post_json(self, url, data, headers=None, timeout=25):
        with self._open(url, data=data, headers=headers, timeout=timeout) as r:
            return parse_json_loose(r.read().decode("utf-8", "replace"))

    def cookie_header(self):
        """按名字去重再发。

        踩过的坑：登录后 STOKEN 会在 .passport.baidu.com 和 .pan.baidu.com
        各有一份、值还不一样。两份都塞进 Cookie 头时，PCS 取到的是 passport
        那份，跟直链里的 sign 对不上，就报 31362 sign error。
        规则：同名的，.pan.baidu.com 优先，其次 .baidu.com，最后 passport。
        """
        best = {}
        order = []
        for c in self.jar:
            dom = (c.domain or "").lower()
            if "pan.baidu.com" in dom:
                score = 3
            elif "passport" in dom:
                score = 1
            elif dom.endswith("baidu.com"):
                score = 2
            else:
                score = 0
            if c.name not in best:
                order.append(c.name)
                best[c.name] = (score, c.value)
            elif score >= best[c.name][0]:
                best[c.name] = (score, c.value)
        return "; ".join("%s=%s" % (n, best[n][1]) for n in order)

    def cookie_value(self, name):
        for c in self.jar:
            if c.name == name:
                return c.value
        return ""

    def _set_cookie(self, name, value, domain=".baidu.com", path="/"):
        c = http.cookiejar.Cookie(
            version=0, name=name, value=value, port=None, port_specified=False,
            domain=domain, domain_specified=True,
            domain_initial_dot=domain.startswith("."), path=path,
            path_specified=True, secure=False, expires=None, discard=True,
            comment=None, comment_url=None, rest={}, rfc2109=False)
        try:
            self.jar.set_cookie(c)
        except Exception:
            pass

    def _clear_cookie(self, name):
        for c in list(self.jar):
            if c.name == name:
                try:
                    self.jar.clear(c.domain, c.path, c.name)
                except Exception:
                    pass

    def _bduss_to_baidu(self):
        """百度有时把 BDUSS 只发给 passport 域，pan 那边就看不到，这里补一份全局域。"""
        v = self.cookie_value("BDUSS")
        if not v:
            return False
        for c in self.jar:
            dom = (c.domain or "").lower()
            if c.name == "BDUSS" and "baidu.com" in dom and "passport" not in dom:
                return True
        self._set_cookie("BDUSS", v, ".baidu.com")
        return True

    def _warm_pan(self):
        """登录后先访问一次网盘首页，让百度把 STOKEN / PANPSC 等 cookie 发下来。

        注意：不要自己伪造 PANWEB —— 伪造的 PANWEB=1 会让 PCS 走客户端分支，
        直链签名校验过不了（31362）。真需要的 cookie 让百度自己发。
        """
        for path in ("/api/loginStatus?clienttype=0&app_id=250528&web=1", "/disk/home"):
            try:
                self.get_text(self.pan + path, headers={"Referer": self.pan + "/"})
            except Exception:
                pass

    def reset(self):
        self.jar.clear()
        self.bdstoken = ""
        self.logged_in = False
        self.login_time = 0.0
        self.last_error = ""
        self.last_diag = {}
        self.gid = new_gid()
        try:
            os.remove(self.cookie_file)
        except Exception:
            pass

    # ---------------- 登录 ----------------
    def qr_start(self):
        url = "%s/v2/api/getqrcode?lp=pc&qrloginfrom=pc&gid=%s" % (self.passport, self.gid)
        d = self.get_json(url, headers={"Referer": self.pan + "/"})
        if d.get("errno") != 0:
            raise BaiduError("获取二维码失败（errno=%s）" % d.get("errno"), "qr")
        sign = d.get("sign") or ""
        img = d.get("imgurl") or ""
        if img and not img.startswith("http"):
            img = "https://" + img
        return {"sign": sign, "imgurl": img}

    def qr_image(self, sign):
        url = "%s/v2/api/qrcode?sign=%s&lp=pc&qrloginfrom=pc" % (
            self.passport, urllib.parse.quote(sign))
        with self._open(url, headers={"Referer": self.pan + "/"}, timeout=20) as r:
            return r.read(), (r.headers.get("Content-Type") or "image/png")

    def qr_poll(self, sign, timeout=3.0):
        """unicast 是长轮询：没有结果时它会挂住，超时就当作「还没扫」。"""
        url = "%s/channel/unicast?channel_id=%s&tpl=netdisk&gid=%s" % (
            self.passport, urllib.parse.quote(sign), self.gid)
        try:
            d = self.get_json(url, headers={"Referer": self.pan + "/"}, timeout=timeout)
        except Exception as e:
            # 长轮询超时是常态；其它错误（比如沙箱禁 HTTPS）记下来给前端看
            text = str(e)
            if not any(k in text.lower() for k in ("timed out", "timeout", "read operation")):
                self.last_error = text
            return {"status": "waiting", "error": self.last_error}
        self.last_error = ""
        if d.get("errno") not in (0, None):
            return {"status": "waiting"}
        cv = d.get("channel_v")
        if not cv:
            return {"status": "waiting"}
        try:
            cvj = json.loads(cv)
        except Exception:
            return {"status": "waiting"}
        v = cvj.get("v")
        if v:
            return {"status": "scanned", "v": v}
        return {"status": "waiting"}

    def qr_login(self, v):
        ts = int(time.time() * 1000)
        url = ("%s/v3/login/main/qrbdusslogin?v=%d&bduss=%s&u=%s&qrloginfrom=pc"
               "&gid=%s&tpl=netdisk&apiver=v3&tt=%d" % (
                   self.passport, ts, urllib.parse.quote(v),
                   urllib.parse.quote(self.pan + "/", safe=""), self.gid, ts))
        d = self.get_json(url, headers={"Referer": self.passport + "/"}, timeout=25)
        if d and d.get("errno") not in (0, None):
            raise BaiduError("登录失败（errno=%s）" % d.get("errno"), "login")
        if not self.cookie_value("BDUSS"):
            raise BaiduError("扫码成功但没拿到 BDUSS，百度可能改了接口", "login")
        self._bduss_to_baidu()
        self._warm_pan()
        self.save_cookies()
        ok = False
        try:
            ok = self.refresh_token()
        except Exception as e:
            self.last_error = "读 bdstoken 出错：%s" % e
        self.logged_in = True
        self.login_time = time.time()
        if not ok:
            self.last_error = ("已登录，但读不到 bdstoken（%s）。如果解析分享失败，"
                               "先在浏览器打开 pan.baidu.com 过一次验证再回来。" % (self.last_error or "未知"))
        return True

    def refresh_token(self):
        fields = urllib.parse.quote('["bdstoken","token","uk","isdocuser","servertime"]')
        url = "%s/api/gettemplatevariable?clienttype=0&app_id=250528&web=1&fields=%s" % (
            self.pan, fields)
        hdr = {"Referer": self.pan + "/disk/home"}
        last = {}
        for i in range(3):
            try:
                d = self.get_json(url, headers=hdr)
            except Exception as e:
                self.last_error = str(e)
                d = {}
            if d.get("errno") == 0 and d.get("result"):
                self.bdstoken = _template_value(d["result"], "bdstoken")
                return True
            last = d
            # 备用通道：loginStatus 有时能拿到 bdstoken
            try:
                s = self.get_json("%s/api/loginStatus?clienttype=0&app_id=250528&web=1"
                                  % self.pan, headers=hdr)
                if s.get("errno") == 0:
                    self.bdstoken = (s.get("data") or {}).get("bdstoken") or self.bdstoken
                    return True
            except Exception:
                pass
            if i < 2:
                time.sleep(1.0 + i)
        self.last_error = "errno=%s" % (last.get("errno") if last else "无响应")
        return False

    # ---------------- 分享 ----------------
    @staticmethod
    def parse_share_url(raw):
        raw = (raw or "").strip()
        m = (re.search(r"pan\.baidu\.com/s/([A-Za-z0-9_\-]+)", raw)
             or re.search(r"/s/([A-Za-z0-9_\-]+)", raw))
        if not m:
            raise BaiduError("没认出分享链接，请粘贴 https://pan.baidu.com/s/xxxx 这种", "url")
        short = m.group(1)
        pwd = ""
        q = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
        if q.get("pwd"):
            pwd = q["pwd"][0]
        if not pwd:
            m2 = re.search(r"(?:提取码|密码|pwd)\s*[:：=]?\s*([A-Za-z0-9]{4})", raw, re.I)
            if m2:
                pwd = m2.group(1)
        return short, pwd

    def _share_diag(self, html, url):
        title = ""
        m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
        if m:
            title = re.sub(r"\s+", " ", m.group(1)).strip()[:60]
        marks = [k for k in ("请输入提取码", "提取码错误", "链接不存在", "分享已取消",
                             "链接已失效", "分享的文件已经被取消", "验证码", "yunData",
                             "shareid") if k in html]
        yun = ""
        i = html.find("yunData")
        if i >= 0:
            yun = re.sub(r"\s+", " ", html[i:i + 200])
        return {"url": url, "len": len(html), "title": title, "marks": marks, "yun": yun}

    def _fetch_share_page(self, short, pwd=""):
        url = "%s/s/%s" % (self.pan, short)
        if pwd:
            url += "?pwd=" + urllib.parse.quote(pwd)
        try:
            html = self.get_text(url, headers={"Referer": self.pan + "/"})
        except urllib.error.HTTPError as e:
            hint = ""
            if e.code == 404 and len(short) != 23:
                hint = ("。这个短链只有 %d 位，百度正常是 23 位，八成复制时漏了字符"
                        % len(short))
            raise BaiduError("分享链接打不开：百度返回 %s。链接可能已失效或被取消，"
                             "或者没复制全%s" % (e.code, hint), "share")
        self.last_diag = self._share_diag(html, url)
        return html

    def share_info(self, short):
        """百度自己的分享信息接口：比抓 HTML 稳，直接给 shareid/uk。"""
        url = ("%s/api/shorturlinfo?shorturl=%s&web=1&app_id=250528"
               "&channel=chunlei&clienttype=0") % (self.pan, urllib.parse.quote(short))
        return self.get_json(url, headers={"Referer": "%s/s/%s" % (self.pan, short)})

    def open_share(self, raw_url, pwd=""):
        short, pwd_in_url = self.parse_share_url(raw_url)
        pwd = (pwd or pwd_in_url or "").strip()

        # 1) 有提取码就先验码换 BDCLND。
        #    不能因为「已有 BDCLND」就跳过——那可能是上一条分享留下的，换链接会串。
        if pwd:
            self._clear_cookie("BDCLND")
            try:
                self.verify_pwd(short, pwd)
            except BaiduError as e:
                self.last_diag["verify"] = str(e)

        # 2) 走接口拿 shareid/uk
        info = {}
        try:
            info = self.share_info(short)
        except Exception as e:
            self.last_diag["info_error"] = str(e)

        if info.get("shareid"):
            ukv = str(info.get("uk") or "")
            return {"shareid": str(info["shareid"]), "uk": ukv, "share_uk": ukv,
                    "bdstoken": self.bdstoken, "_short": short, "_pwd": pwd,
                    "_src": "api"}

        # 3) 退化：抓页面解析 yunData
        try:
            html = self._fetch_share_page(short, pwd)
            data = parse_yundata(html)
        except BaiduError as e:
            self.last_diag["page"] = str(e)
            data = {}
        if data.get("shareid"):
            data["_short"] = short
            data["_pwd"] = pwd
            return data

        # 4) 都失败：按接口 errno 给明确结论
        errno = info.get("errno")
        msg = str(info.get("show_msg") or "")
        if errno == 140 or "链接出错" in msg:
            raise BaiduError("这个分享在百度那边已经不存在了（errno=140「链接出错了」）。"
                             "不是工具的问题：链接被取消/删除，或者复制时字符被改动。", "share")
        if str(errno) == "-9":
            raise BaiduError("分享的文件不存在（errno=-9），可能已被删除。", "share")
        if str(errno) in ("-6", "2", "12"):
            raise BaiduError("百度没接受这次登录（errno=%s），先在浏览器打开 pan.baidu.com 验证一次"
                             % errno, "login")
        if not pwd:
            raise BaiduError("这个分享可能需要提取码（errno=%s %s）" % (errno, msg), "need_pwd")
        raise BaiduError("打开分享失败（errno=%s %s）" % (errno, msg), "share")

    def verify_pwd(self, short, pwd):
        ts = int(time.time() * 1000)
        # 百度 verify 接口要的是去掉前导 1 的 surl，先试这个，再试原样
        cands = []
        if short.startswith("1") and len(short) > 2:
            cands.append(short[1:])
        cands.append(short)
        errs = []
        for surl in cands:
            url = ("%s/share/verify?surl=%s&t=%d&channel=chunlei&web=1"
                   "&app_id=250528&clienttype=0&bdstoken=%s") % (
                       self.pan, urllib.parse.quote(surl), ts, self.bdstoken)
            try:
                d = self.post_json(url, {"pwd": pwd},
                                   headers={"Referer": "%s/s/%s" % (self.pan, short)})
            except Exception as e:
                errs.append(str(e))
                continue
            if d.get("errno") == 0:
                return d.get("randsk", "")
            errs.append("errno=%s" % d.get("errno"))
        raise BaiduError("提取码验证失败（%s）——码错了，或者这条分享已经没了"
                         % "；".join(errs), "pwd")

    def list_share_dir(self, short, uk, shareid, dirpath):
        ts = int(time.time() * 1000)
        url = ("%s/share/list?uk=%s&shareid=%s&order=other&desc=1&showempty=0&web=1"
               "&page=1&num=100&dir=%s&t=%d&channel=chunlei&app_id=250528"
               "&bdstoken=%s&clienttype=0") % (
                   self.pan, uk, shareid, urllib.parse.quote(dirpath, safe=""),
                   ts, self.bdstoken)
        d = self.get_json(url + ("&root=1" if dirpath in ("/", "") else ""),
                          headers={"Referer": "%s/s/%s" % (self.pan, short)})
        if d.get("errno") != 0:
            msg = "列目录失败（errno=%s）" % d.get("errno")
            if str(d.get("errno")) in ("-6", "2", "12"):
                msg += "：百度没接受这次登录，先在浏览器打开 pan.baidu.com 验证一次"
            raise BaiduError(msg, "list")
        return d.get("list") or []

    def collect_share_files(self, short, uk, shareid, limit=200):
        """把分享里的文件拍平（递归目录，深度上限 5，数量上限 limit）。"""
        out = []

        def walk(dirpath, depth):
            if depth > 5 or len(out) >= limit:
                return
            for it in self.list_share_dir(short, uk, shareid, dirpath):
                if len(out) >= limit:
                    return
                if _truthy(it.get("isdir")):
                    walk(it.get("path") or dirpath, depth + 1)
                else:
                    out.append({
                        "fs_id": it.get("fs_id"),
                        "name": it.get("server_filename") or "unnamed",
                        "size": int(it.get("size") or 0),
                        "path": it.get("path") or "",
                    })

        walk("/", 0)
        return out

    # ---------------- 转存 / 直链 ----------------
    def ensure_dir(self, path):
        """逐级创建目录，已存在（errno=-8）也算成功。"""
        parts = [p for p in path.split("/") if p]
        cur = ""
        for p in parts:
            cur += "/" + p
            url = ("%s/api/create?a=commit&channel=chunlei&web=1&app_id=250528"
                   "&clienttype=0&bdstoken=%s") % (self.pan, self.bdstoken)
            body = "path=%s&isdir=1&block_list=[]" % urllib.parse.quote(cur, safe="")
            try:
                d = self.post_json(url, body.encode("utf-8"))
            except Exception:
                continue
            if d.get("errno") not in (0, -8, None):
                # 已经存在 / 父目录冲突，继续往上建
                continue
        return True

    def get_vcode(self):
        """百度风控要验证码时，取一张图和对应的 vcode_str。"""
        r = self.get_json("%s/api/getvcode?prod=pan&t=%d" % (self.pan, int(time.time() * 1000)),
                          headers={"Referer": self.pan + "/disk/home"})
        return (r.get("vcode") or ""), (r.get("img") or "")

    def vcode_image(self, vcode_str):
        url = "%s/genimage?%s" % (self.pan, urllib.parse.quote(vcode_str or "", safe=""))
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": self.pan + "/"})
        with self.opener.open(req, timeout=20) as r:
            return r.read(), (r.headers.get("Content-Type") or "image/png")

    def share_dlinks(self, short, uk, shareid, fs_ids, vcode="", vcode_str=""):
        """分享文件的直链：/api/sharedownload —— 浏览器分享页用的就是它，不需要转存。"""
        info = self.get_json("%s/share/tplconfig?surl=%s&fields=sign,timestamp&view_mode=1"
                             % (self.pan, short))
        data = info.get("data") or {}
        sign, ts = data.get("sign"), data.get("timestamp")
        if not sign:
            raise BaiduError("取签名失败（errno=%s）" % info.get("errno"), info.get("errno"))
        q = [("sign", sign), ("timestamp", str(ts)), ("encrypt", "0"),
             ("product", "share"), ("type", "dlink"), ("uk", uk),
             ("primaryid", shareid),
             ("fid_list", "[%s]" % ",".join(str(x) for x in fs_ids)),
             ("channel", "chunlei"), ("web", "1"), ("app_id", "250528"),
             ("clienttype", "0")]
        if self.bdstoken:
            q.append(("bdstoken", self.bdstoken))
        if vcode:
            q.append(("vcode", vcode))
        if vcode_str:
            q.append(("vcode_str", vcode_str))
        url = "%s/api/sharedownload?%s" % (self.pan, urllib.parse.urlencode(q, safe="[]"))
        r = self.get_json(url, headers={
            "Referer": "%s/s/%s" % (self.pan, short),
            "Origin": self.pan,
            "X-Requested-With": "XMLHttpRequest"})
        if r.get("errno") == 0:
            return r.get("list") or []
        raise BaiduError("分享直链失败：%s" % (r.get("show_msg") or r.get("errno")), r.get("errno"))

    def transfer(self, short, uk, shareid, fs_ids, dest):
        ts = int(time.time() * 1000)
        sekey = urllib.parse.unquote(self.cookie_value("BDCLND"))
        url = ("%s/share/transfer?shareid=%s&from=%s&sekey=%s&ondup=newcopy&async=1"
               "&channel=chunlei&web=1&app_id=250528&clienttype=0&bdstoken=%s&t=%d") % (
                   self.pan, shareid, uk, urllib.parse.quote(sekey, safe=""),
                   self.bdstoken, ts)
        body = "fsidlist=%s&path=%s" % (
            urllib.parse.quote(json.dumps(fs_ids), safe=""),
            urllib.parse.quote(dest, safe=""))
        d = self.post_json(url, body.encode("utf-8"),
                           headers={"Referer": "%s/s/%s" % (self.pan, short)})
        if d.get("errno") != 0:
            msg = d.get("show_msg") or d.get("error_msg") or ""
            raise BaiduError("转存失败（errno=%s）%s" % (d.get("errno"), msg), "transfer")
        lst = (d.get("extra") or {}).get("list") or []
        return [x.get("to") for x in lst if x.get("to")]

    def dlinks(self, paths):
        """批量取 PCS 直链。"""
        if not paths:
            return []
        url = ("%s/api/filemetas?target=%s&dlink=1&web=5&clienttype=0"
               "&app_id=250528&bdstoken=%s") % (
                   self.pan, urllib.parse.quote(json.dumps(paths), safe=""), self.bdstoken)
        d = self.get_json(url)
        if d.get("errno") != 0:
            raise BaiduError("取直链失败（errno=%s）" % d.get("errno"), "dlink")
        out = []
        for x in (d.get("info") or []):
            out.append({
                "path": x.get("path") or "",
                "name": x.get("server_filename") or "download.bin",
                "size": int(x.get("size") or 0),
                "dlink": x.get("dlink") or "",
            })
        return out

    def list_dir(self, path="/"):
        """列出自己网盘的目录（分享解析不通时的兜底路径）。"""
        url = ("%s/api/list?dir=%s&order=time&desc=1&showempty=0&web=1&page=1&num=1000"
               "&channel=chunlei&app_id=250528&clienttype=0&bdstoken=%s") % (
                   self.pan, urllib.parse.quote(path), self.bdstoken)
        d = self.get_json(url, headers={"Referer": self.pan + "/disk/home"})
        errno = d.get("errno")
        if errno not in (0, None):
            if errno == -9:
                msg = "目录不存在：%s" % path
            elif errno in (-6, 2, 12):
                msg = "百度没接受这次登录，先在浏览器打开 pan.baidu.com 验证一次"
            elif errno == -7:
                msg = "需要登录"
            else:
                msg = "读取目录失败（errno=%s）" % errno
            raise BaiduError(msg, errno)
        out = []
        for x in (d.get("list") or []):
            out.append({
                "fs_id": x.get("fs_id"),
                "name": x.get("server_filename") or "",
                "path": x.get("path") or "",
                "isdir": 1 if _truthy(x.get("isdir")) else 0,
                "size": int(x.get("size") or 0),
            })
        out.sort(key=lambda r: (0 if r["isdir"] else 1, r["name"].lower()))
        return out

    def download_headers(self):
        return {"cookie": self.cookie_header(), "ua": UA, "referer": self.pan + "/"}


# --------------------------------------------------------------------------
# 测速：同一文件，1 线程 vs N 线程，看是不是「按连接」限速
# --------------------------------------------------------------------------
def _probe_size(url, headers):
    h = dict(headers or {})
    h["Range"] = "bytes=0-0"
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=20) as r:
        cr = r.headers.get("Content-Range") or ""
        m = re.search(r"/(\d+)", cr)
        if m:
            return int(m.group(1))
        try:
            return int(r.headers.get("Content-Length") or 0)
        except Exception:
            return 0


def bench(url, headers, seconds=5.0, threads=8, max_bytes=48 * 1024 * 1024):
    total = _probe_size(url, headers)
    if total <= 0:
        raise BaiduError("测速失败：拿不到文件大小", "bench")
    span = min(total, max_bytes)

    def pump(start, end, stop_at, counter):
        h = dict(headers or {})
        h["Range"] = "bytes=%d-%d" % (start, min(end, total - 1))
        n = 0
        try:
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=20) as r:
                while time.time() < stop_at:
                    b = r.read(64 * 1024)
                    if not b:
                        break
                    n += len(b)
        except Exception:
            pass
        counter.append(n)

    # 1 线程
    c1 = []
    t0 = time.time()
    pump(0, span - 1, t0 + seconds, c1)
    d1 = max(0.25, time.time() - t0)
    s1 = sum(c1) / d1

    # N 线程
    per = max(1, span // threads)
    counters = []
    ths = []
    t0 = time.time()
    stop = t0 + seconds
    for i in range(threads):
        s = i * per
        e = s + per - 1
        if s >= span:
            break
        c = []
        counters.append(c)
        th = threading.Thread(target=pump, args=(s, e, stop, c))
        th.daemon = True
        th.start()
        ths.append(th)
    for th in ths:
        th.join(timeout=seconds + 15)
    dN = max(0.25, time.time() - t0)
    sN = sum(sum(c) for c in counters) / dN

    ratio = (sN / s1) if s1 > 1 else 0.0
    if ratio >= 1.6:
        verdict = "多线程有效（约 %.1f 倍）——你的账号是按连接限速" % ratio
        kind = "per_conn"
    elif ratio >= 1.25:
        verdict = "多线程有一点用（约 %.1f 倍），但上限不高" % ratio
        kind = "mixed"
    else:
        verdict = "多线程基本无效（%.1f 倍）——典型的账号级限速" % ratio
        kind = "per_account"

    return {
        "ok": True,
        "total": total,
        "single": s1,
        "multi": sN,
        "threads": threads,
        "ratio": ratio,
        "kind": kind,
        "verdict": verdict,
    }