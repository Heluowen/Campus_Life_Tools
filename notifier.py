"""消息推送模块：企业微信群机器人 / PushPlus / Server酱 / Bark。

采用抽象基类 BaseNotifier + 模板方法 send() 实现多渠道统一调度与多态校验，
同时保留模块级 _send_* / _SENDERS / send_notification 兼容既有调用与测试。
推送失败统一抛 NotifyError；PUSH_CHANNEL=none 时跳过推送并返回 False。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Mapping

import httpx

from config import PushSettings

_CHANNEL_TIMEOUT = 10.0


class NotifyError(Exception):
    """推送失败。"""


def _post_json(url: str, payload: dict) -> dict:
    try:
        with httpx.Client(timeout=_CHANNEL_TIMEOUT) as client:
            resp = client.post(url, json=payload)
    except httpx.HTTPError as exc:
        raise NotifyError(f"推送请求失败：{exc}") from exc
    if resp.status_code >= 400:
        raise NotifyError(f"推送返回 HTTP {resp.status_code}：{resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class BaseNotifier(ABC):
    """推送渠道抽象基类（封装公共 HTTP 提交流程，子类多态实现报文构造与响应校验）。"""

    channel_name: str = ""
    display_name: str = ""

    @abstractmethod
    def is_configured(self, push: PushSettings) -> bool:
        """检查当前配置是否包含该渠道所需凭据。"""

    @abstractmethod
    def build_payload(self, push: PushSettings, title: str, content: str) -> tuple[str, dict]:
        """构造 (目标 URL, JSON 请求体)。"""

    @abstractmethod
    def validate_response(self, data: dict) -> None:
        """校验第三方推送网关返回的 JSON，失败时抛出 NotifyError。"""

    def send(self, push: PushSettings, title: str, content: str) -> bool:
        """模板方法：构造报文 → POST JSON → 校验响应。"""
        url, payload = self.build_payload(push, title, content)
        data = _post_json(url, payload)
        self.validate_response(data)
        return True


class WeComNotifier(BaseNotifier):
    """企业微信群机器人推送实现。"""

    channel_name = "wecom"
    display_name = "企业微信"

    def is_configured(self, push: PushSettings) -> bool:
        return bool(push.wecom_webhook)

    def build_payload(self, push: PushSettings, title: str, content: str) -> tuple[str, dict]:
        return push.wecom_webhook, {"msgtype": "text", "text": {"content": f"{title}\n{content}"}}

    def validate_response(self, data: dict) -> None:
        if data.get("errcode", 0) != 0:
            raise NotifyError(f"企业微信返回错误：{data.get('errmsg', '未知错误')}")


class PushPlusNotifier(BaseNotifier):
    """PushPlus 推送实现。"""

    channel_name = "pushplus"
    display_name = "PushPlus"

    def is_configured(self, push: PushSettings) -> bool:
        return bool(push.pushplus_token)

    def build_payload(self, push: PushSettings, title: str, content: str) -> tuple[str, dict]:
        return (
            "https://www.pushplus.plus/send",
            {"token": push.pushplus_token, "title": title, "content": content, "template": "txt"},
        )

    def validate_response(self, data: dict) -> None:
        if data.get("code") not in (200, "200"):
            raise NotifyError(f"PushPlus 返回错误：{data.get('msg', data)}")


class ServerChanNotifier(BaseNotifier):
    """Server酱推送实现。"""

    channel_name = "serverchan"
    display_name = "Server酱"

    def is_configured(self, push: PushSettings) -> bool:
        return bool(push.serverchan_key)

    def build_payload(self, push: PushSettings, title: str, content: str) -> tuple[str, dict]:
        return f"https://sctapi.ftqq.com/{push.serverchan_key}.send", {"title": title, "desp": content}

    def validate_response(self, data: dict) -> None:
        if data and data.get("code", 0) != 0:
            raise NotifyError(f"Server酱返回错误：{data.get('message', data)}")


class BarkNotifier(BaseNotifier):
    """Bark (iOS) 推送实现。"""

    channel_name = "bark"
    display_name = "Bark"

    def is_configured(self, push: PushSettings) -> bool:
        return bool(push.bark_url)

    def build_payload(self, push: PushSettings, title: str, content: str) -> tuple[str, dict]:
        return push.bark_url.rstrip("/"), {"title": title, "body": content, "group": "电费监控"}

    def validate_response(self, data: dict) -> None:
        if data and data.get("code") != 200:
            raise NotifyError(f"Bark 返回错误：{data}")


NOTIFIER_CLASSES: dict[str, type[BaseNotifier]] = {
    cls.channel_name: cls
    for cls in (WeComNotifier, PushPlusNotifier, ServerChanNotifier, BarkNotifier)
}


def create_notifier(channel: str) -> BaseNotifier:
    """工厂函数：按渠道名实例化对应的 BaseNotifier 子类。"""
    key = (channel or "").strip().lower()
    cls = NOTIFIER_CLASSES.get(key)
    if cls is None:
        raise ValueError(f"未支持的推送渠道：{channel!r}")
    return cls()


class NotificationDispatcher:
    """多渠道推送分发器：统一以 BaseNotifier 接口多态调用已启用的推送渠道。"""

    def __init__(self, notifiers: Mapping[str, BaseNotifier] | None = None) -> None:
        self._notifiers: dict[str, BaseNotifier] = (
            dict(notifiers) if notifiers is not None else {k: cls() for k, cls in NOTIFIER_CLASSES.items()}
        )

    def active_notifiers(self, push: PushSettings) -> list[BaseNotifier]:
        if push.is_none:
            return []
        result: list[BaseNotifier] = []
        for ch in push.channels:
            if ch != "none" and ch in self._notifiers:
                result.append(self._notifiers[ch])
        return result

    def dispatch(self, push: PushSettings, title: str, content: str) -> bool:
        if push.is_none:
            print("[INFO] PUSH_CHANNEL=none，跳过推送")
            return False

        any_ok = False
        errors: list[str] = []
        for ch in push.channels:
            if ch == "none":
                continue
            notifier_obj = self._notifiers.get(ch)
            if notifier_obj is None:
                errors.append(f"未支持的推送渠道：{ch}")
                continue
            try:
                if notifier_obj.send(push, title, content):
                    any_ok = True
            except NotifyError as exc:
                errors.append(f"[{ch}] {exc}")

        if not any_ok and errors:
            raise NotifyError("；".join(errors))
        if errors:
            print(f"[WARN] 部分推送渠道失败：{'；'.join(errors)}")
        return any_ok


def _send_wecom(push: PushSettings, title: str, content: str) -> bool:
    return WeComNotifier().send(push, title, content)


def _send_pushplus(push: PushSettings, title: str, content: str) -> bool:
    return PushPlusNotifier().send(push, title, content)


def _send_serverchan(push: PushSettings, title: str, content: str) -> bool:
    return ServerChanNotifier().send(push, title, content)


def _send_bark(push: PushSettings, title: str, content: str) -> bool:
    return BarkNotifier().send(push, title, content)


_SENDERS = {
    "wecom": _send_wecom,
    "pushplus": _send_pushplus,
    "serverchan": _send_serverchan,
    "bark": _send_bark,
}


def send_notification(push: PushSettings, title: str, content: str) -> bool:
    """按配置渠道发送通知（支持逗号分隔多渠道顺序发送）；全部失败时抛 NotifyError。"""
    if push.is_none:
        print("[INFO] PUSH_CHANNEL=none，跳过推送")
        return False

    any_ok = False
    errors: list[str] = []
    for ch in push.channels:
        if ch == "none":
            continue
        sender = _SENDERS.get(ch)
        if sender is None:
            errors.append(f"未支持的推送渠道：{ch}")
            continue
        try:
            if sender(push, title, content):
                any_ok = True
        except NotifyError as exc:
            errors.append(f"[{ch}] {exc}")

    if not any_ok and errors:
        raise NotifyError("；".join(errors))
    if errors:
        print(f"[WARN] 部分推送渠道失败：{'；'.join(errors)}")
    return any_ok
