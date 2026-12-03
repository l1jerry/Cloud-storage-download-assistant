# -*- coding: utf-8 -*-
"""
网盘适配基类

新增一个网盘，只需要继承 Provider 并实现 4 个方法：
    qr_start()                  -> 生成登录二维码（返回 token + 二维码里要编码的字符串）
    qr_poll(token)              -> 查询扫码状态，成功后写入 self.cookies
    parse_share(url, pwd)       -> 返回 {title, items:[{id,name,size,isdir}]}
    resolve(url, pwd, ids)      -> 返回 [{name, size, url, headers}]（直链 + 拉取它需要的请求头）

提示文案都放在类属性里，UI 直接从 /api/providers 读，不再写死在页面上。
"""

import json
import urllib.error
import urllib.parse
import urllib.request

import engine

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class ProviderError(Exception):
    def __init__(self, message, code=None):
        Exception.__init__(self, message)
        self.message = message
        self.code = code


class Provider(object):
    key = ""
    name = ""
    # 二维码区域展示的提示文字（每个网盘独立，方便以后加新盘）
    qr_tip = ""
    qr_scanned_tip = ""
    qr_success_tip = ""
    # 123 云盘这类支持免登录直链的，设成 False
    need_login_for_share = True

    def __init__(self):
        self.cookies = {}
        self.profile = {}
        self.load()

    # ---------------- 凭据 ----------------
    def load(self):
        data = engine.load_creds(self.key) or {}
        self.cookies = data.get("cookies") or {}
        self.profile = data.get("profile") or {}

    def save(self):
        engine.save_creds(self.key, {"cookies": self.cookies, "profile": self.profile})

    def logout(self):
        self.cookies = {}
        self.profile = {}
        engine.clear_creds(self.key)

    @property
    def logged_in(self):
        return bool(self.cookies)

    def cookie_header(self):
        return "; ".join("%s=%s" % (k, v) for k, v in self.cookies.items())

    def take_set_cookie(self, headers):
        """从响应头里吸收 Set-Cookie（http.client 的 getheaders 可能有多条）。"""
        got = []
        for k, v in headers:
            if k.lower() != "set-cookie":
                continue
            first = v.split(";", 1)[0]
            if "=" not in first:
                continue
            name, val = first.split("=", 1)
            name = name.strip()
            val = val.strip()
            if not name:
                continue
            if val in ("", "deleted", "null"):
                self.cookies.pop(name, None)
            else:
                self.cookies[name] = val
            got.append(name)
        return got

    # ---------------- HTTP ----------------
    def request(self, method, url, params=None, body=None, form=None, headers=None,
                timeout=30):
        if params:
            sep = "&" if ("?" in url) else "?"
            url = url + sep + urllib.parse.urlencode(params, safe="[],:")
        h = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
        if self.cookies:
            h["Cookie"] = self.cookie_header()
        if form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
            h["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            h["Content-Type"] = "application/json;charset=UTF-8"
        else:
            data = None
        if headers:
            h.update(headers)
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                self.take_set_cookie(r.getheaders())
                return r.status, dict(r.getheaders()), raw
        except urllib.error.HTTPError as e:
            raw = e.read()
            self.take_set_cookie(e.headers.items() if e.headers else [])
            return e.code, dict(e.headers.items() if e.headers else []), raw

    def get_json(self, url, params=None, headers=None, timeout=30, method="GET",
                 body=None, form=None):
        st, hd, raw = self.request(method, url, params=params, body=body, form=form,
                                   headers=headers, timeout=timeout)
        text = raw.decode("utf-8", "replace")
        try:
            return json.loads(text)
        except Exception:
            raise ProviderError("接口返回的不是 JSON（HTTP %s）：%s" % (st, text[:120]))

    # ---------------- 子类实现 ----------------
    def qr_start(self):
        raise ProviderError("这个网盘还没接扫码登录")

    def qr_poll(self, token):
        raise ProviderError("这个网盘还没接扫码登录")

    def parse_share(self, url, pwd):
        raise ProviderError("这个网盘还没接分享解析")

    def resolve(self, url, pwd, ids):
        raise ProviderError("这个网盘还没接下载")

    # ---------------- 公共 ----------------
    def describe(self):
        return {
            "key": self.key,
            "name": self.name,
            "qr_tip": self.qr_tip,
            "qr_scanned_tip": self.qr_scanned_tip,
            "qr_success_tip": self.qr_success_tip,
            "need_login_for_share": self.need_login_for_share,
            "share_hint": getattr(self, "share_hint", ""),
            "logged_in": self.logged_in,
            "nickname": self.profile.get("nickname", ""),
            "avatar": self.profile.get("avatar", ""),
        }


def build_headers(provider, url):
    """给下载器用的请求头：带上网盘要求的 UA / Cookie / Referer。"""
    h = {"User-Agent": UA, "Accept": "*/*"}
    if provider.cookies:
        h["Cookie"] = provider.cookie_header()
    h["Referer"] = url
    return h