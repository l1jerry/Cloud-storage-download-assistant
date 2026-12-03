# -*- coding: utf-8 -*-
"""网盘注册表：加一个新网盘，只要在这里多写一行。"""

import engine
from .base import Provider, ProviderError, UA

from .baidu import BaiduProvider
from .aliyun import AliyunProvider
from .uc import UcProvider
from .p123 import P123Provider

_CLASSES = (BaiduProvider, AliyunProvider, UcProvider, P123Provider)
_REGISTRY = {}
for _cls in _CLASSES:
    try:
        _REGISTRY[_cls.key] = _cls()
    except Exception as _e:  # 某个盘初始化失败不影响其它盘
        pass


def get(key):
    return _REGISTRY.get((key or "").strip())


def all_providers():
    return [_REGISTRY[c.key] for c in _CLASSES if c.key in _REGISTRY]


def listing():
    cfg = engine.load_config()
    cur = cfg.get("provider")
    items = [p.describe() for p in all_providers()]
    keys = [p.key for p in all_providers()]
    if cur not in keys:
        cur = keys[0] if keys else ""
    return {"ok": True, "providers": items, "current": cur}