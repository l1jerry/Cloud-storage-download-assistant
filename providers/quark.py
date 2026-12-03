# -*- coding: utf-8 -*-
"""
夸克网盘适配

接口是 PC 网页版自己在用的那一套（drive-pc.quark.cn），要点：
- 分享要先 token 换 stoken，再列目录；直链只能从「自己网盘里的文件」拿，
  所以下载流程是：转存到自己的一个目录 → 列目录拿 fid → file/download 拿直链
"""

import json
import os
import re
import time
import uuid

import engine
from .base import Provider, ProviderError, UA


ERR = {
    41010: "文件涉及违规内容，夸克不让下",
    41012: "分享已被取消",
    41008: "这个分享需要提取码",
    41007: "提取码错误",
    41009: "提取码错误",
    24000: "提取码错误",
    24001: "分享已失效",
    20002: "登录状态已失效，请重新扫码",
    31001: "文件不存在",
}


def _err(d):
    code = d.get("code")
    if code in ERR:
        return ProviderError(ERR[code], code)
    msg = d.get("message") or d.get("msg") or ("接口返回 code=%s" % code)
    return ProviderError(msg, code)


class QuarkProvider(Provider):
    # ---- 换一个网盘，只要改下面这几个常量 ----
    BASE = "https://drive-pc.quark.cn/1/clouddrive"
    SHARE = "https://drive.quark.cn/1/clouddrive"
    PAN = "https://pan.quark.cn"
    UOP = "https://uop.quark.cn"
    CLIENT_ID = "532"
    COMMON = {"pr": "ucpro", "fr": "pc", "uc_param_str": "dnntnwvepffrbijbprsvdsdichei"}
    QR_PAYLOAD = ("https://su.quark.cn/4_eMHBJ?token={token}&client_id=532&ssb=weblogin"
                  "&uc_param_str=&uc_biz_str=S%3Acustom%7COPT%3ASAREA%400%7COPT%3AIMMERSIVE%401"
                  "%7COPT%3ABACK_BTN_STYLE%400")

    key = "quark"
    name = "夸克网盘"
    share_hint = "https://pan.quark.cn/s/xxxx?pwd=abcd"
    home = "https://pan.quark.cn"
    qr_tip = "请打开手机【夸克APP】，使用APP内相机扫码登录夸克网盘账号"
    qr_scanned_tip = "已扫码，请在手机上点「确认登录」"
    qr_success_tip = "登录成功"
    need_login_for_share = True

    # ---------------- 登录 ----------------
    def qr_start(self):
        rid = str(uuid.uuid4())
        d = self.get_json(self.UOP + "/cas/ajax/getTokenForQrcodeLogin",
                          params={"client_id": self.CLIENT_ID, "v": "1.2", "request_id": rid})
        if d.get("status") != 2000000:
            raise ProviderError(d.get("message") or "拿不到二维码 token")
        token = ((d.get("data") or {}).get("members") or {}).get("token")
        if not token:
            raise ProviderError("二维码 token 为空")
        self._qr_rid = rid
        return {"ok": True, "token": token, "payload": self.QR_PAYLOAD.format(token=token),
                "expires_in": 240,
                "tip": self.qr_scanned_tip}

    def qr_poll(self, token):
        if not token:
            return {"ok": True, "status": "expired"}
        rid = getattr(self, "_qr_rid", str(uuid.uuid4()))
        try:
            d = self.get_json(self.UOP + "/cas/ajax/getServiceTicketByQrcodeToken",
                              params={"client_id": self.CLIENT_ID, "v": "1.2",
                                      "token": token, "request_id": rid}, timeout=12)
        except ProviderError as e:
            return {"ok": True, "status": "waiting", "error": e.message}
        st = d.get("status")
        if st == 2000000:
            members = ((d.get("data") or {}).get("members") or {})
            ticket = members.get("service_ticket")
            if not ticket:
                return {"ok": True, "status": "waiting"}
            self._login_with_ticket(ticket)
            return {"ok": True, "status": "done", "nickname": self.profile.get("nickname", "")}
        # 50004001 = 等待扫码；50004005 = 已扫码待确认；其它多为过期
        if st in (50004001, 0, None):
            return {"ok": True, "status": "waiting"}
        if st == 50004005:
            return {"ok": True, "status": "scanned"}
        if st in (50004002, 50004003, 50004004):
            return {"ok": True, "status": "expired"}
        return {"ok": True, "status": "waiting", "error": d.get("message") or ("status=%s" % st)}

    def _login_with_ticket(self, ticket):
        """service_ticket 换 Cookie：夸克会给 __uid/__kps/__pus/__puus 等。"""
        # 先用 ticket 打一次账号接口，让服务端下发 Cookie
        self.get_json(self.PAN + "/account/info",
                      params={"st": ticket, "lw": "scan", "fr": "pc"},
                      headers={"Referer": self.PAN + "/"})
        if not self.cookies:
            # 有的实现在 query 里带 ticket 换 cookie
            self.request("GET", self.PAN + "/account/info",
                         params={"st": ticket, "lw": "scan", "fr": "pc"})
        if not self.logged_in:
            raise ProviderError("扫码成功了，但没换到登录 Cookie")
        info = self.account_info()
        self.profile = {"nickname": (info or {}).get("nickname", ""),
                        "avatar": (info or {}).get("avatar", "")}
        self.save()

    def account_info(self):
        try:
            d = self.get_json(self.PAN + "/account/info", params={"fr": "pc", "platform": "pc"},
                              headers={"Referer": self.PAN + "/"})
            return d.get("data") or {}
        except Exception:
            return {}

    # ---------------- 分享 ----------------
    @staticmethod
    def parse_link(url):
        m = re.search(r"/(?:s|share)/([0-9A-Za-z_-]{6,})", url or "")
        if not m:
            raise ProviderError("这不是夸克分享链接")
        pwd_id = m.group(1)
        code = ""
        m2 = re.search(r"[?&#](?:pwd|passcode|password)=([0-9A-Za-z]{3,8})", url or "")
        if m2:
            code = m2.group(1)
        m3 = re.search(r"提取码[:：\s]*([0-9A-Za-z]{3,8})", url or "")
        if not code and m3:
            code = m3.group(1)
        return pwd_id, code

    def share_token(self, pwd_id, passcode=""):
        d = self.get_json(self.SHARE + "/share/sharepage/token",
                          params=dict(self.COMMON, **{"_t": str(int(time.time() * 1000))}),
                          method="POST",
                          body={"pwd_id": pwd_id, "passcode": passcode or ""})
        if d.get("code") != 0:
            raise _err(d)
        data = d.get("data") or {}
        return data.get("stoken"), data.get("title")

    def _list(self, pwd_id, stoken, pdir_fid="0"):
        d = self.get_json(self.SHARE + "/share/sharepage/detail",
                          params=dict(self.COMMON, **{
                              "pwd_id": pwd_id, "stoken": stoken, "pdir_fid": pdir_fid,
                              "force": "0", "_page": "1", "_size": "200",
                              "_sort": "file_type:asc,updated_at:desc",
                              "_t": str(int(time.time() * 1000))}))
        if d.get("code") != 0:
            raise _err(d)
        return (d.get("data") or {}).get("list") or []

    def parse_share(self, url, pwd):
        pwd_id, code = self.parse_link(url)
        if not self.logged_in:
            raise ProviderError("请先扫码登录%s" % self.name)
        stoken, title = self.share_token(pwd_id, code)
        items = self._collect(pwd_id, stoken)
        out = [{"id": str(i.get("fid")), "name": i.get("file_name") or i.get("name"),
                "size": i.get("size") or 0, "isdir": bool(i.get("dir"))} for i in items]
        return {"ok": True, "title": title or "", "items": out}

    def _collect(self, pwd_id, stoken, pdir_fid="0", depth=0):
        out = []
        for it in self._list(pwd_id, stoken, pdir_fid):
            if it.get("dir"):
                if depth < 5:
                    out.extend(self._collect(pwd_id, stoken, it.get("fid"), depth + 1))
            else:
                out.append(it)
        return out

    # ---------------- 下载 ----------------
    def _mkdir(self, name, parent="0"):
        d = self.get_json(self.BASE + "/file",
                          params=dict(self.COMMON, **{"_t": str(int(time.time() * 1000))}),
                          method="POST",
                          body={"pdir_fid": parent, "file_name": name,
                                "dir_path": "", "dir_init_lock": False})
        if d.get("code") != 0:
            raise _err(d)
        return (d.get("data") or {}).get("fid")

    def _save(self, pwd_id, stoken, fids, to_fid):
        d = self.get_json(self.SHARE + "/share/sharepage/save",
                          params=dict(self.COMMON, **{"_t": str(int(time.time() * 1000))}),
                          method="POST",
                          body={"fid_list": fids, "to_pdir_fid": to_fid,
                                "pwd_id": pwd_id, "stoken": stoken,
                                "pdir_fid": "0", "scene": "link"})
        if d.get("code") != 0:
            raise _err(d)
        task_id = (d.get("data") or {}).get("task_id")
        if task_id:
            self._wait_task(task_id)

    def _wait_task(self, task_id, timeout=90):
        t0 = time.time()
        while time.time() - t0 < timeout:
            d = self.get_json(self.BASE + "/task",
                              params=dict(self.COMMON, **{"task_id": task_id,
                                                     "_t": str(int(time.time() * 1000))}))
            st = ((d.get("data") or {}).get("status"))
            if st == 2:
                return True
            if st == 3:
                raise ProviderError("转存失败（任务返回失败）")
            time.sleep(0.8)
        raise ProviderError("转存超时")

    def _own_files(self, pdir_fid="0"):
        d = self.get_json(self.BASE + "/file/sort",
                          params=dict(self.COMMON, **{
                              "pdir_fid": pdir_fid, "_page": "1", "_size": "200",
                              "_fetch_total": "1", "_sort": "file_type:asc,file_name:asc",
                              "_t": str(int(time.time() * 1000))}))
        if d.get("code") != 0:
            raise _err(d)
        return (d.get("data") or {}).get("list") or []

    def resolve(self, url, pwd, ids):
        if not self.logged_in:
            raise ProviderError("请先扫码登录%s" % self.name)
        pwd_id, code = self.parse_link(url)
        stoken, _ = self.share_token(pwd_id, code)
        items = self._collect(pwd_id, stoken)
        if ids:
            want = set(ids)
            items = [i for i in items if str(i.get("fid")) in want]
        if not items:
            raise ProviderError("没有选中的文件")
        # 每次转存到一个全新目录：夸克对同名文件会报「同名冲突 / file is doloading」，
        # 复用旧目录就会一直失败。
        dest = self._mkdir("多网盘下载_%s_%s" % (pwd_id, time.strftime("%m%d%H%M%S")))

        last = None
        for _ in range(2):
            try:
                self._save(pwd_id, stoken, [i["fid"] for i in items], dest)
                last = None
                break
            except ProviderError as e:
                last = e
                time.sleep(1.5)
        if last:
            raise last

        # 转存任务返回 ≠ 文件立刻可见，这里等它落库
        listing, fids, names = {}, [], {}
        for _ in range(20):
            listing = {x.get("file_name"): x for x in self._own_files(dest)}
            fids = [listing[i.get("file_name")]["fid"] for i in items
                    if i.get("file_name") in listing]
            if len(fids) == len(items):
                break
            time.sleep(0.5)
        if not fids:
            raise ProviderError("转存成功但找不到文件")
        for f in fids:
            names[f] = listing[[k for k, v in listing.items() if v["fid"] == f][0]].get("file_name")

        d = self.get_json(self.BASE + "/file/download",
                          params=dict(self.COMMON, **{"_t": str(int(time.time() * 1000))}),
                          method="POST", body={"fids": fids})
        if d.get("code") != 0:
            msg = str(d.get("message") or d.get("msg") or "")
            if "size limit" in msg.lower():
                raise ProviderError(
                    "夸克对免费账号卡了单文件下载上限（实测 24MB 能下、88MB 被拒）。"
                    "浏览器里能下，是因为分享页走的是另一条通道。"
                    "办法：在浏览器里点一次「下载」，回到本页点「接住浏览器下载」，"
                    "工具会用那条链接自己续传。")
            raise _err(d)
        headers = {"User-Agent": UA, "Referer": self.PAN + "/", "Cookie": self.cookie_header()}
        out = []
        for m in (d.get("data") or []):
            u = m.get("download_url")
            if u:
                out.append({"name": names.get(m.get("fid"), m.get("file_name") or "download"),
                            "size": m.get("size") or 0, "url": u, "headers": headers})
        if not out:
            raise ProviderError("没拿到下载直链")
        return out