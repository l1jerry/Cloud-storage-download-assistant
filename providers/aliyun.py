# -*- coding: utf-8 -*-
"""
阿里云盘适配

和百度/夸克最大的不同：
  * 登录不是「网页 Cookie」，而是扫码后拿 access_token / refresh_token（JWT），
    请求时放在 Authorization: Bearer 里；
  * 二维码内容就是一条 URL（codeContent），前端拿 qrcode.js 画即可，不用后端出图；
  * 分享是匿名的：先换 share_token，再把 share_token 放进 x-share-token 头。

接口（都实测过连通性）：
    POST https://passport.aliyundrive.com/newlogin/qrcode/generate.do   生成二维码
    POST https://passport.aliyundrive.com/newlogin/qrcode/query.do      轮询扫码状态
    POST https://auth.aliyundrive.com/v2/account/token                  刷新 access_token
    POST https://api.aliyundrive.com/v2/share_link/get_share_token      分享 -> share_token
    POST https://api.aliyundrive.com/adrive/v2/file/list_by_share       列分享里的文件
    POST https://api.aliyundrive.com/adrive/v2/file/get_download_url    取直链
"""

import base64
import json
import time
import urllib.parse
import urllib.request

from .base import Provider, ProviderError, UA


class AliyunProvider(Provider):
    key = "aliyun"
    name = "阿里云盘"
    home = "https://www.aliyundrive.com/drive"
    share_hint = "https://www.aliyundrive.com/s/xxxxxx"
    # 二维码区域的三段文案（每个网盘独立）
    qr_tip = "请打开手机【阿里云盘APP】，点右上角「扫一扫」登录"
    qr_scanned_tip = "已扫码，请在手机上点「确认登录」"
    qr_success_tip = "登录成功"
    # 阿里云盘的公开分享不登录也能解析，所以这里设 False
    need_login_for_share = False

    API = "https://api.aliyundrive.com"
    AUTH = "https://auth.aliyundrive.com"
    PASS = "https://passport.aliyundrive.com"
    # 网页版扫码登录用的公共参数
    QR_QS = {
        "appName": "aliyun_drive", "fromSite": "52", "appEntrance": "web",
        "isMobile": "false", "lang": "zh_CN", "returnUrl": "", "bizParams": "",
        "navlanguage": "zh-CN", "navPlatform": "pc",
    }

    # ---------------- 登录：二维码 ----------------
    def qr_start(self):
        url = self.PASS + "/newlogin/qrcode/generate.do?" + urllib.parse.urlencode(self.QR_QS)
        try:
            st, _hd, raw = self.request("POST", url, timeout=20)
            d = json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            raise ProviderError("连不上阿里云盘登录服务：%s" % e)
        data = ((d.get("content") or {}).get("data")) or {}
        ck, t, cc = data.get("ck"), data.get("t"), data.get("codeContent")
        if not (ck and t and cc):
            raise ProviderError("没拿到二维码（接口返回：%s）" % str(d)[:80])
        # 轮询要用 ck + t + codeContent 三件套，这里打包成一个 token 传回去
        token = json.dumps({"ck": ck, "t": t, "cc": cc})
        return {"ok": True, "token": token, "payload": cc,
                "expires_in": 300, "tip": self.qr_scanned_tip}

    def qr_poll(self, token):
        try:
            box = json.loads(token)
            ck, t, cc = box["ck"], box["t"], box["cc"]
        except Exception:
            return {"ok": True, "status": "expired"}
        url = self.PASS + "/newlogin/qrcode/query.do?" + urllib.parse.urlencode(self.QR_QS)
        try:
            st, _hd, raw = self.request("POST", url, timeout=12,
                                        form={"t": t, "ck": ck, "codeContent": cc})
            d = json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            return {"ok": True, "status": "waiting", "error": str(e)[:80]}
        data = ((d.get("content") or {}).get("data")) or {}
        status = (data.get("qrCodeStatus") or "").upper()
        if status == "SCANED":
            return {"ok": True, "status": "scanned"}
        if status == "EXPIRED":
            return {"ok": True, "status": "expired"}
        if status != "CONFIRMED":
            return {"ok": True, "status": "waiting"}
        # 已确认：bizExt 是 base64 的 JSON，里面装着 pds_login_result
        result = self._parse_bizext(data.get("bizExt") or "")
        if not result:
            return {"ok": True, "status": "error",
                    "error": "登录成功但没解析出令牌（接口可能改版）"}
        self.cookies = {"access_token": result.get("access_token", ""),
                        "refresh_token": result.get("refresh_token", "")}
        self.profile = {"nickname": result.get("nick_name") or result.get("user_name") or "",
                        "user_id": result.get("user_id", ""),
                        "default_drive_id": result.get("default_drive_id", "")}
        self.save()
        return {"ok": True, "status": "done", "nickname": self.profile.get("nickname", "")}

    @staticmethod
    def _parse_bizext(b64):
        if not b64:
            return None
        try:
            raw = base64.b64decode(b64 + "=" * (-len(b64) % 4))
            d = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return None
        return d.get("pds_login_result") or None

    # ---------------- 令牌 ----------------
    def _access(self):
        return self.cookies.get("access_token", "")

    def _refresh(self):
        rt = self.cookies.get("refresh_token")
        if not rt:
            raise ProviderError("登录已过期，请重新扫码")
        try:
            st, _hd, raw = self.request(
                "POST", self.AUTH + "/v2/account/token", timeout=20,
                body={"grant_type": "refresh_token", "refresh_token": rt})
            d = json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            raise ProviderError("刷新登录状态失败：%s" % e)
        at = d.get("access_token")
        if not at:
            raise ProviderError("登录已过期，请重新扫码")
        self.cookies["access_token"] = at
        if d.get("refresh_token"):
            self.cookies["refresh_token"] = d["refresh_token"]
        self.save()
        return at

    def _api(self, path, body, share_token=None, retry=True):
        """调 api.aliyundrive.com；access_token 失效时自动刷新重试一次。"""
        headers = {"Referer": "https://www.aliyundrive.com/"}
        at = self._access()
        if at:
            headers["Authorization"] = "Bearer " + at
        if share_token:
            headers["x-share-token"] = share_token
        st, _hd, raw = self.request("POST", self.API + path, body=body, headers=headers, timeout=30)
        try:
            d = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            raise ProviderError("接口返回异常（HTTP %s）" % st)
        code = str(d.get("code") or "")
        if code == "AccessTokenInvalid" and retry and self.cookies.get("refresh_token"):
            self._refresh()
            return self._api(path, body, share_token, retry=False)
        if code:
            raise ProviderError(self._errmsg(code, d.get("message") or ""), code)
        return d

    @staticmethod
    def _errmsg(code, msg):
        table = {
            "NotFound.ShareLink": "分享链接不存在或已被取消",
            "ShareLinkTokenInvalid": "提取码不对，或者分享已失效",
            "AccessTokenInvalid": "登录已过期，请重新扫码",
            "ForbiddenFileInTheSameName": "网盘里有同名文件",
            "TooManyRequests": "请求太频繁，等几秒再试",
        }
        for k, v in table.items():
            if code.startswith(k):
                return v
        return "阿里云盘返回错误：%s %s" % (code, msg)

    # ---------------- 分享 ----------------
    @staticmethod
    def parse_link(url):
        """https://www.aliyundrive.com/s/<share_id>  →  share_id"""
        u = (url or "").strip().split("#")[0].split("?")[0].rstrip("/")
        parts = [p for p in u.split("/") if p]
        if "s" in parts:
            i = parts.index("s")
            if i + 1 < len(parts):
                return parts[i + 1]
        if parts:
            return parts[-1]
        raise ProviderError("链接里没找到分享 ID")

    def share_token(self, share_id, pwd):
        d = self._api("/v2/share_link/get_share_token",
                      {"share_id": share_id, "share_pwd": pwd or ""})
        tk = d.get("share_token")
        if not tk:
            raise ProviderError("没换到 share_token")
        return tk

    def _list(self, share_id, share_token, parent="root"):
        d = self._api("/adrive/v2/file/list_by_share",
                      {"share_id": share_id, "parent_file_id": parent,
                       "limit": 100, "order_by": "name", "order_direction": "ASC"},
                      share_token=share_token)
        return d.get("items") or []

    def _collect(self, share_id, share_token, parent="root", depth=0):
        out = []
        for it in self._list(share_id, share_token, parent):
            if it.get("type") == "folder":
                if depth < 5:
                    out.extend(self._collect(share_id, share_token, it.get("file_id"), depth + 1))
            else:
                out.append(it)
        return out

    def parse_share(self, url, pwd):
        share_id = self.parse_link(url)
        stoken = self.share_token(share_id, pwd)
        items = self._collect(share_id, stoken)
        out = [{"id": str(i.get("file_id")), "name": i.get("name"),
                "size": i.get("size") or 0, "isdir": False} for i in items]
        return {"ok": True, "title": "", "items": out}

    # ---------------- 下载 ----------------
    def resolve(self, url, pwd, ids):
        share_id = self.parse_link(url)
        stoken = self.share_token(share_id, pwd)
        items = self._collect(share_id, stoken)
        want = set(str(x) for x in (ids or []))
        if want:
            items = [i for i in items if str(i.get("file_id")) in want]
        if not items:
            raise ProviderError("没有选中的文件")
        out = []
        for it in items:
            d = self._api("/adrive/v2/file/get_download_url",
                          {"share_id": share_id, "file_id": it.get("file_id"),
                           "expire_sec": 900},
                          share_token=stoken)
            link = d.get("url")
            if not link:
                raise ProviderError("%s：没拿到直链" % it.get("name"))
            out.append({"name": it.get("name"), "size": it.get("size") or 0,
                        "url": link,
                        "headers": {"User-Agent": UA,
                                    "Referer": "https://www.aliyundrive.com/"}})
        return out