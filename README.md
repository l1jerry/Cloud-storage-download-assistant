# Cloud-storage-download-assistant

> 多网盘下载工具：**扫码登录 → 粘分享链接 → 直接落到本地磁盘**。
> 纯 Python 标准库 + 单页前端，零第三方依赖，不经过任何中转服务器。

![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/Platform-Windows-0078D4)
![Deps](https://img.shields.io/badge/dependencies-0-success)
![License](https://img.shields.io/badge/License-MIT-green)

支持 **百度网盘 / 阿里云盘 / UC 网盘 / 123 云盘** 四个盘，共用一套下载引擎和界面。

> 第一次用？先看 **[使用说明.md](使用说明.md)**：安装、四个盘怎么扫码、怎么暂停续传，
> 以及一张「报错信息 → 原因 → 怎么办」的对照表。

---

## 支持情况

| 网盘 | 扫码登录 | 分享解析 | 直接下载 | 说明 |
|---|:---:|:---:|:---:|---|
| 百度网盘 | ✅ | ✅ | ✅ | 转存到 `/来自分享/<shareid>` 再取直链；速度受账号限速 |
| 阿里云盘 | ✅ | ✅ | ✅ | `access_token` + `x-share-token`；公开分享不登录也能解析 |
| UC 网盘 | ✅ | ✅ | ✅ | 与夸克同源，登录走阿里 CAS（`client_id=381`） |
| 123 云盘 | ✅ | ✅ | ✅ | 公开分享免登录直链；也支持扫码登录 |

> 四个盘的二维码内容、轮询方式、凭证形态**各不相同**（见下文「登录差异」），
> 这是本项目最花时间的地方，也是它跟「套壳」工具的区别。

## 特性

- **四个盘独立登录**：点「登录」→ 选网盘 → 才生成二维码，各盘互不干扰
- **二维码按盘适配**：有的要后端出图，有的只给一条 URL 由前端画
- **过期自动换码**：180~300 秒 TTL，扫码 / 已确认 / 登录成功 三态实时显示
- **提取码自动填充**：链接里带 `?pwd=xxxx` 自动识别
- **多文件批量下载**：解析后可单选 / 全选
- **完整任务控制**：文件名、大小、速度、进度条、百分比，**暂停 / 继续 / 取消**（续传不重下）
- **落地本机**：默认 `%USERPROFILE%\Downloads\网盘下载`，可自定义保存目录
- **接住浏览器下载**：网盘提示「文件太大 / 需要会员」时，在浏览器点一次下载，工具会把那条真链接抢过来自己多线程下
- **凭据加密缓存**：HMAC-SHA256 计数器流 + Encrypt-then-MAC，下次打开不用重扫
- **只监听 127.0.0.1**，不对外开放端口

## 快速开始

### 环境要求

- Windows 10 / 11
- Python 3.9+（安装时勾选 **Add Python to PATH**）

### 启动

```bat
双击 start.bat
```

脚本会自己找 Python、启动本地服务、等服务就绪后打开浏览器（<http://127.0.0.1:8770/>）。
关掉窗口即停止服务。

手动启动：

```bat
python app.py
python app.py --port 8780 --no-browser
```

### 用法

1. 点 **「登录」** → 选网盘 tab → 用对应 App 扫码
2. 粘分享链接（带提取码更好）→ 点 **解析**
3. 勾选文件 → 点 **下载**
4. 任务区看进度，可暂停 / 继续 / 取消；完成后点「打开位置」

## 登录差异（技术笔记）

四个盘的登录**没有一处是通用的**：

| | 百度 | 阿里云盘 | UC | 123 |
|---|---|---|---|---|
| 二维码内容 | 后端拿 PNG 转 base64 | 接口给一条 URL，前端画 | 阿里 CAS 的 token | 官方 `uniID` |
| 轮询接口 | `passport.baidu.com` 长轮询 | `qrcode/query.do` | `getServiceTicketByQrcodeToken` | `qr-code/result` |
| 凭证形态 | Cookie（BDUSS / STOKEN） | `access_token` / `refresh_token` | Cookie（`__kp` 等） | `sso-token` |
| 请求怎么带 | `Cookie:` | `Authorization: Bearer` | `Cookie:` | `Authorization: Bearer` |

细节踩坑（都已写进代码注释）：

- 百度登录后 `STOKEN` 会在 `.pan.baidu.com` 和 `.passport.baidu.com` 各有一份且**值不同**，
  拼 Cookie 头时必须按域名优先级去重，否则直链签名不匹配 → `31362 sign error`
- 阿里云盘的登录结果藏在扫码确认返回的 `bizExt`（base64 JSON）里的 `pds_login_result`
- 夸克/UC 的二维码 URL 里 `uc_param_str=` 必须为空串存在，缺了手机确认页打不开

## 目录结构

```
Cloud-storage-download-assistant/
├─ start.bat            一键启动（纯 ASCII，避免中文 bat 被 cmd 解析错位）
├─ open_page.ps1        等服务就绪后再开浏览器
├─ app.py               本地 HTTP 服务（127.0.0.1:8770，真单实例）
├─ engine.py            下载引擎 + 配置 + 凭据加密
├─ browser.py           读浏览器下载记录（「接住」用）
├─ providers/
│  ├─ base.py           网盘基类：新增网盘只要实现 4 个方法
│  ├─ baidu.py          百度网盘
│  ├─ baidu_session.py  百度会话（Cookie 罐、分享解析、转存、取直链）
│  ├─ aliyun.py         阿里云盘
│  ├─ uc.py             UC 网盘
│  ├─ quark.py          夸克（UC 继承它；界面已不展示）
│  └─ p123.py           123 云盘
├─ web/
│  ├─ index.html        单页界面
│  └─ qrcode.js         qrcode-generator 1.4.4（本地，不联网）
├─ test_engine.py       引擎自测
├─ 使用说明.md          面向使用者的完整手册
└─ downloads/           默认目录不可写时的兜底
```

## 工作原理

**下载引擎**（`engine.py`）

- 先用 `HEAD` 探测大小与 `Accept-Ranges`，不支持分段就自动退回单线程
- 支持分段时按 `threads` 切片，每片独立 `Range` 请求，写入 `.part` 的对应偏移
- 暂停 = 停掉 worker 保留 `.part`；继续 = 从已完成字节处接着下
- 取消 = 停 worker 并删临时文件

**凭据加密**

- `data/.key` 生成 32 字节密钥，HMAC-SHA256 计数器流做密钥流，Encrypt-then-MAC
- 密文存 `data/creds.enc`；「退出登录」直接删对应条目

**单实例**

- 只尝试绑定目标端口；绑定失败即视为已有实例，直接开页面并退出
- 不再「端口被占就换一个」，那是之前「页面假死、两个实例抢端口」的根源

## 新增一个网盘

1. `providers/` 新建 `xxx.py`，继承 `base.Provider`，填类属性：

   ```python
   key = "xxx"                    # 唯一 id
   name = "某某网盘"               # 界面显示名
   qr_tip = "请打开手机【某某APP】扫码登录"
   qr_scanned_tip = "已扫码，请在手机上点「确认登录」"
   qr_success_tip = "登录成功"
   need_login_for_share = True    # 公开分享不需要登录的设 False
   share_hint = "https://xxx.com/s/xxxx"   # 输入框占位提示
   ```

2. 实现 4 个方法：

   ```python
   def qr_start(self):        # -> {ok, token, payload, expires_in, tip}
   def qr_poll(self, token):  # -> {ok, status: waiting|scanned|done|expired|error}
   def parse_share(self, url, pwd):      # -> {title, items:[{id,name,size,isdir}]}
   def resolve(self, url, pwd, ids):     # -> [{name, size, url, headers}]
   ```

3. 在 `providers/__init__.py` 的 `_CLASSES` 里加一行。

**页面不用改**——网盘列表、提示文案、二维码都从 `/api/providers` 推过去。

## 自测

```bat
python test_engine.py
```

本地起一个 24MB 的限速 Range 服务器，覆盖 14 项：探测、8 线程下载 SHA256、
暂停、暂停后不增长、继续后 SHA256 一致、取消清临时文件、凭据加解密往返。

## 常见问题

**双击 start.bat 闪一下就没了**
窗口里如果有 `Python was not found`，装 Python 3.9+ 并勾 Add to PATH。

**刷新后页面空白 / 点不动**
看目录下 `stacks.log`（每 45 秒 dump 一次线程栈），把最后一段贴到 Issue。

**速度只有一百多 KB/s**
网盘按**账号**限速，不是工具的问题。多线程只在「按连接限速」时有效；
可以把线程数改成 1 对比，速度一样就是被限的是账号。

**提示文件太大 / 需要会员**
用「接住浏览器刚下载的文件」：先在浏览器点一次下载，再回来按这个按钮。

**扫码后报「登录已过期」**
阿里云盘会用 `refresh_token` 自动续；百度/UC 需要重新扫。

## 安全说明

- 服务只绑定 `127.0.0.1`，外网访问不到
- 登录凭证加密存在本地 `data/creds.enc`，**不会上传任何地方**（`.gitignore` 已排除）
- 仓库里不含任何真实 Cookie / Token；clone 下来是干净的

## 免责声明

本项目仅供**个人学习与技术研究**使用。请遵守各网盘的服务条款，
不要用于批量搬运、商业分发或任何侵犯版权的内容。
下载的文件版权归原作者所有，账号风险由使用者自行承担。

## License

[MIT](LICENSE)