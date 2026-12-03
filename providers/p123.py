# -*- coding: utf-8 -*-
"""
123 云盘适配

和夸克/UC 不是一家，接口完全独立，但好消息是：
  123 的公开分享支持「免登录直链」——不用登录、不用转存，
  直接 share/get 列表 → v2/share/download/info 换直链 → 多线程下。

接口（PC 网页版自己在用）：
  GET  https://www.123pan.cn/b/api/share/get?ShareKey=&SharePwd=&ParentFileId=&...
  POST https://www.123pan.cn/b/api/v2/share/download/info
  GET  https://www.123pan.cn/b/api/user/qr-code/generate
  GET  https://www.123pan.cn/b/api/user/qr-code/result?uniID=
"""

import json
import re
import time

from .base import Provider, ProviderError, UA

BASE = "https://www.123pan.cn/b/api"
HOME = "https://www.123pan.cn"


class P123Provider(Provider):
    key = "p123"
    name = "123云盘"
    share_hint = "https://www.123pan.com/s/xxxx"
    home = HOME
    qr_tip = ("请打开手机【123云盘APP】扫码登录；123云盘部分分享链接支持免登录直链下载，"
              "检测到免登链接时跳过登录步骤，直接拉取直链下载")
    qr_scanned_tip = "已扫码，请在手机上确认"
    qr_success_tip = "登录成功"
    # 123 的公开分享大多可以直接下，所以不强制登录
    need_login_for_share = False

    # ---------------- 请求 ----------------
    def _headers(self, referer=""):
        h = {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "platform": "web",
            "App-Version": "3",
            "Origin": HOME,
            "Referer": referer or (HOME + "/"),
        }
        if self.cookies.get("token"):
            h["Authorization"] = "Bearer " + self.cookies["token"]
        return h

    def _get(self, path, params=None, referer=""):
        st, hd, raw = self.request("GET", BASE + path, params=params,
                                   headers=self._headers(referer))
        text = raw.decode("utf-8", "replace")
        try:
            return json.loads(text)
        except Exception:
            raise ProviderError("123 返回的不是 JSON（HTTP %s）" % st)

    def _post(self, path, body, referer=""):
        st, hd, raw = self.request("POST", BASE + path, body=body,
                                   headers=self._headers(referer))
        text = raw.decode("utf-8", "replace")
        try:
            return json.loads(text)
        except Exception:
            raise ProviderError("123 返回的不是 JSON（HTTP %s）" % st)

    # ---------------- 链接 ----------------
    @staticmethod
    def parse_link(url):
        m = re.search(r"/(?:s|share)/([0-9A-Za-z_-]{6,})", url or "")
        if not m:
            raise ProviderError("这不是 123 云盘的分享链接")
        key = m.group(1)
        pwd = ""
        m2 = re.search(r"[?&#](?:pwd|password|sharePwd)=([0-9A-Za-z]{3,8})", url or "")
        if m2:
            pwd = m2.group(1)
        m3 = re.search(r"提取码[:：\s]*([0-9A-Za-z]{3,8})", url or "")
        if not pwd and m3:
            pwd = m3.group(1)
        return key, pwd

    # ---------------- 分享 ----------------
    def _list(self, key, pwd, parent, referer):
        q = {
            "ShareKey": key,
            "SharePwd": pwd or "",
            "ParentFileId": str(parent or 0),
            "Limit": "100",
            "OrderBy": "file_name",
            "OrderDirection": "asc",
            "Next": "0",
            "Page": "1",
        }
        d = self._get("/share/get", q, referer)
        code = d.get("code")
        if code != 0:
            msg = d.get("message") or ("错误码 %s" % code)
            if "提取码" in msg or "密码" in msg:
                raise ProviderError("提取码不对或没填：" + msg, code)
            if "分享" in msg and ("不存在" in msg or "失效" in msg):
                raise ProviderError("分享已失效：%s" % msg, code)
            raise ProviderError(msg, code)
        data = d.get("data") or {}
        if data.get("Expired"):
            raise ProviderError("这个分享已过期")
        return data

    def _walk(self, key, pwd, parent, referer, depth=0):
        data = self._list(key, pwd, parent, referer)
        out = []
        for it in data.get("InfoList") or []:
            item = {
                "id": str(it.get("FileId")),
                "name": it.get("FileName") or "",
                "size": it.get("Size") or 0,
                "isdir": int(it.get("Type") or 0) == 1,
                "_raw": it,
            }
            if item["isdir"]:
                if depth < 4:
                    sub = self._walk(key, pwd, it.get("FileId"), referer, depth + 1)
                    out.extend(sub)
                continue
            out.append(item)
        return out

    def parse_share(self, url, pwd):
        key, code = self.parse_link(url)
        pwd = pwd or code
        referer = "%s/s/%s" % (HOME, key)
        files = self._walk(key, pwd, 0, referer)
        return {
            "ok": True,
            "title": ("分享 " + key),
            "items": [{"id": f["id"], "name": f["name"], "size": f["size"],
                       "isdir": f["isdir"]} for f in files],
            "need_login": self.need_login_for_share and not self.logged_in,
        }

    def resolve(self, url, pwd, ids):
        key, code = self.parse_link(url)
        pwd = pwd or code
        referer = "%s/s/%s" % (HOME, key)
        files = self._walk(key, pwd, 0, referer)
        if ids:
            want = set(str(x) for x in ids)
            files = [f for f in files if f["id"] in want]
        if not files:
            raise ProviderError("没有选中的可下载文件")
        out = []
        for f in files:
            raw = f["_raw"]
            body = {
                "ShareKey": key,
                "SharePwd": pwd or "",
                "FileID": raw.get("FileId"),
                "S3keyFlag": raw.get("S3KeyFlag") or "",
                "Size": raw.get("Size") or 0,
                "Etag": raw.get("Etag") or "",
            }
            d = self._post("/v2/share/download/info", body, referer)
            if d.get("code") != 0:
                msg = d.get("message") or ("错误码 %s" % d.get("code"))
                raise ProviderError("%s：%s" % (f["name"], msg), d.get("code"))
            data = d.get("data") or {}
            path = data.get("downloadPath")
            lines = data.get("dispatchList") or []
            if not path or not lines:
                raise ProviderError("%s：没拿到下载地址" % f["name"])
            base = lines[0].get("prefix") or ""
            out.append({
                "name": f["name"],
                "size": f["size"],
                "url": base + path,
                "headers": {"User-Agent": UA, "Referer": HOME + "/"},
            })
        return out

    # ---------------- 登录 ----------------
    def qr_start(self):
        d = self._get("/user/qr-code/generate")
        if d.get("code") != 0:
            raise ProviderError(d.get("message") or "拿不到二维码")
        data = d.get("data") or {}
        uni = data.get("uniID")
        page = data.get("url") or ""
        if not uni or not page:
            raise ProviderError("二维码数据不完整")
        self._qr_page = page
        payload = "%s?env=production&uniID=%s&source=123pan&type=login" % (page, uni)
        return {"ok": True, "token": uni, "payload": payload,
                "expires_in": 180, "tip": self.qr_scanned_tip}

    def qr_poll(self, token):
        if not token:
            return {"ok": True, "status": "expired"}
        d = self._get("/user/qr-code/result", {"uniID": token})
        if d.get("code") != 0:
            return {"ok": True, "status": "expired", "error": d.get("message")}
        data = d.get("data") or {}
        st = data.get("loginStatus")
        if st == 0:
            return {"ok": True, "status": "waiting"}
        if st == 1:
            return {"ok": True, "status": "scanned"}
        if st == 4:
            return {"ok": True, "status": "expired"}
        if st == 3:
            return {"ok": True, "status": "error", "error": "手机上取消了登录"}
        if st == 2:
            tk = data.get("token") or data.get("loginToken") or ""
            if not tk:
                return {"ok": True, "status": "error",
                        "error": "登录成功了，但没拿到 token（123 可能改了返回）"}
            self.cookies["token"] = tk
            self.profile = {"nickname": self._nickname()}
            self.save()
            return {"ok": True, "status": "done", "nickname": self.profile.get("nickname", "")}
        return {"ok": True, "status": "waiting"}

    def _nickname(self):
        try:
            d = self._get("/user/info")
            data = d.get("data") or {}
            return data.get("Nickname") or data.get("Passport") or ""
        except Exception:
            return ""