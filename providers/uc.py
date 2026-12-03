# -*- coding: utf-8 -*-
"""
UC 网盘适配

UC 和夸克是同一套云盘中台，业务接口形状基本一致，所以继承 QuarkProvider；
但**登录不是同一套**：UC 走阿里公共 CAS（api.open.uc.cn），client_id 是 381（夸克 532），
二维码内容也是另一个地址。下面把这些差异逐个覆盖掉。
"""

import time

from .base import ProviderError
from .quark import QuarkProvider


class UcProvider(QuarkProvider):
    # ---- 业务接口（注意：不是 drive.uc.cn，那是网页壳）----
    BASE = "https://pc-api.uc.cn/1/clouddrive"
    SHARE = "https://pc-api.uc.cn/1/clouddrive"
    PAN = "https://drive.uc.cn"
    # ---- 登录走阿里公共 CAS ----
    UOP = "https://api.open.uc.cn"
    CLIENT_ID = "381"
    COMMON = {"pr": "UCBrowser", "fr": "pc",
              "uc_param_str": "dsdnfrpfbivesscpgimibtbmnijblauputogpintnwktprchmt"}
    QR_PAYLOAD = ("https://su.uc.cn/1_n0ZCv"
                  "?uc_param_str=dsdnfrpfbivesscpgimibtbmnijblauputogpintnwktprchmt"
                  "&token={token}&client_id=381"
                  "&uc_biz_str=S%3Acustom%7CC%3Atitlebar_fix")

    key = "uc"
    name = "UC网盘"
    share_hint = "https://drive.uc.cn/s/xxxx?pwd=abcd"
    home = "https://drive.uc.cn"
    qr_tip = "请打开手机【UC浏览器APP】扫码登录UC网盘账号，也可选择微信扫码方式"
    qr_scanned_tip = "已扫码，请在手机上点「确认登录」"
    qr_success_tip = "登录成功"
    need_login_for_share = True

    # ---------------- 登录（和夸克不同，用 form 提交）----------------
    def qr_start(self):
        rid = str(int(time.time() * 1000))
        d = self.get_json(self.UOP + "/cas/ajax/getTokenForQrcodeLogin",
                          method="POST",
                          form={"client_id": self.CLIENT_ID, "v": "1.2", "request_id": rid})
        if d.get("status") != 2000000:
            raise ProviderError(d.get("message") or "拿不到二维码 token")
        token = ((d.get("data") or {}).get("members") or {}).get("token")
        if not token:
            raise ProviderError("二维码 token 为空")
        return {"ok": True, "token": token,
                "payload": self.QR_PAYLOAD.format(token=token),
                "expires_in": 180, "tip": self.qr_scanned_tip}

    def qr_poll(self, token):
        if not token:
            return {"ok": True, "status": "expired"}
        rid = str(int(time.time() * 1000))
        d = self.get_json(self.UOP + "/cas/ajax/getServiceTicketByQrcodeToken",
                          method="POST",
                          form={"client_id": self.CLIENT_ID, "v": "1.2",
                                "request_id": rid, "token": token})
        st = d.get("status")
        if st == 2000000:
            ticket = ((d.get("data") or {}).get("members") or {}).get("service_ticket")
            if not ticket:
                return {"ok": True, "status": "waiting"}
            self._login_with_ticket(ticket)
            return {"ok": True, "status": "done",
                    "nickname": self.profile.get("nickname", "")}
        if st == 50004001:
            return {"ok": True, "status": "waiting"}
        if st == 50004002:
            return {"ok": True, "status": "expired"}
        return {"ok": True, "status": "expired",
                "error": d.get("message") or ("status=%s" % st)}

    def _login_with_ticket(self, ticket):
        """用 service_ticket 换 Cookie：必须 GET，成功后会有 __uid/__kps/__kp/__pus/__puus。"""
        self.request("GET", self.PAN + "/account/info",
                     params={"st": ticket},
                     headers={"Referer": self.PAN + "/",
                              "X-Requested-With": "XMLHttpRequest"})
        if not self.cookies.get("__kp"):
            raise ProviderError("扫码成功了，但没换到登录 Cookie")
        self.profile = {"nickname": self.account_info().get("nickname", "")}
        self.save()

    def account_info(self):
        try:
            d = self.get_json(self.BASE + "/member",
                              params=dict(self.COMMON, **{"fetch_subscribe": "true", "_ch": "home"}))
            data = d.get("data") or {}
            return {"nickname": data.get("nickname") or data.get("nick_name")
                    or data.get("member_name") or ""}
        except Exception:
            return {}