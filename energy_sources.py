"""能源数据源轻量面向对象封装（抽象基类 / 继承 / 多态）。

在不改动 query_elec.py 与 query_gas.py 底层协议与会话管理的前提下，
提供统一的 EnergyReading 数据对象与 BaseEnergySource 抽象接口，
便于以多态方式管理多类能源采集源、判定告警级别与格式化展示文本。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import query_elec
import query_gas
from config import Settings


@dataclass(frozen=True)
class EnergyReading:
    """统一能源采集读数对象。"""

    source: str
    balance: float
    unit: str
    account_id: str = ""
    meter_reading: str = ""
    raw_payload: dict = field(default_factory=dict, repr=False)

    @property
    def balance_text(self) -> str:
        return f"{self.balance:.2f} {self.unit}".strip()


class BaseEnergySource(ABC):
    """能源数据源抽象基类。"""

    source_code: str = ""
    display_name: str = ""
    default_unit: str = ""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @abstractmethod
    def is_enabled(self) -> bool:
        """当前配置下该数据源是否已启用。"""

    @abstractmethod
    def fetch(self) -> EnergyReading:
        """执行一次在线查询并返回统一的 EnergyReading。"""

    @abstractmethod
    def evaluate_level(self, balance: float) -> str:
        """根据各自阈值规则返回状态级别（ok / low / critical）。"""

    def format_status(self, reading: EnergyReading) -> str:
        """模板方法：结合多态 evaluate_level 输出标准化状态摘要。"""
        level = self.evaluate_level(reading.balance)
        extra = f"（表读数 {reading.meter_reading}）" if reading.meter_reading else ""
        return f"{self.display_name}：{reading.balance_text} [{level}]{extra}"


class ElecEnergySource(BaseEnergySource):
    """宿舍电费数据源（适配建行校园 B2C 网关 YJF004）。"""

    source_code = "elec"
    display_name = "宿舍电费"
    default_unit = "度"

    def __init__(self, settings: Settings, *, cookie_store_path: Path | None = None) -> None:
        super().__init__(settings)
        self.cookie_store_path = cookie_store_path

    def is_enabled(self) -> bool:
        api = self.settings.api
        return bool(api.userid and api.skey and api.room_id)

    def fetch(self) -> EnergyReading:
        res = query_elec.query_balance(
            self.settings.api,
            self.settings.runtime.request_timeout,
            self.settings.runtime.max_retries,
            self.settings.runtime.trust_env,
            self.cookie_store_path,
        )
        return EnergyReading(
            source=self.source_code,
            balance=round(float(res.balance), 2),
            unit=res.unit or self.default_unit,
            account_id=res.room_id,
            raw_payload=res.payload,
        )

    def evaluate_level(self, balance: float) -> str:
        alert = self.settings.alert
        if alert.critical_threshold > 0 and balance < alert.critical_threshold:
            return "critical"
        if balance < alert.warn_threshold:
            return "low"
        return "ok"


class GasEnergySource(BaseEnergySource):
    """宿舍燃气数据源（适配港华 vcc-cbs 接口）。"""

    source_code = "gas"
    display_name = "宿舍燃气"
    default_unit = "元"

    def __init__(
        self,
        settings: Settings,
        *,
        on_token_refreshed: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(settings)
        self.on_token_refreshed = on_token_refreshed

    def is_enabled(self) -> bool:
        return bool(self.settings.gas.enabled)

    def fetch(self) -> EnergyReading:
        gas = self.settings.gas
        res = query_gas.query_gas(
            gas.subsid,
            gas.token,
            self.settings.runtime.request_timeout,
            self.settings.runtime.max_retries,
            self.settings.runtime.trust_env,
            gas.cookie,
            refresh_token=gas.refresh_token,
            clientid=gas.clientid,
            on_token_refreshed=self.on_token_refreshed,
            token_issued_at=gas.token_issued_at,
        )
        return EnergyReading(
            source=self.source_code,
            balance=round(float(res.balance), 2),
            unit=self.default_unit,
            account_id=res.subs_code,
            meter_reading=res.meter_reading,
            raw_payload=res.payload,
        )

    def evaluate_level(self, balance: float) -> str:
        return "low" if balance < self.settings.gas.warn_threshold else "ok"


SOURCE_CLASSES: dict[str, type[BaseEnergySource]] = {
    "elec": ElecEnergySource,
    "gas": GasEnergySource,
}


def create_sources(
    settings: Settings,
    *,
    enabled_only: bool = True,
    cookie_store_path: Path | None = None,
    on_gas_token_refreshed: Callable[[str, str], None] | None = None,
) -> list[BaseEnergySource]:
    """按配置实例化能源数据源列表，供上层以多态接口统一遍历。"""
    candidates: list[BaseEnergySource] = [
        ElecEnergySource(settings, cookie_store_path=cookie_store_path),
        GasEnergySource(settings, on_token_refreshed=on_gas_token_refreshed),
    ]
    return [src for src in candidates if (src.is_enabled() if enabled_only else True)]


def poll_all_sources(
    settings: Settings,
    *,
    cookie_store_path: Path | None = None,
    on_gas_token_refreshed: Callable[[str, str], None] | None = None,
) -> list[tuple[str, EnergyReading | Exception]]:
    """多态轮询全部已启用数据源，单源异常隔离返回。"""
    outcomes: list[tuple[str, EnergyReading | Exception]] = []
    for src in create_sources(
        settings,
        enabled_only=True,
        cookie_store_path=cookie_store_path,
        on_gas_token_refreshed=on_gas_token_refreshed,
    ):
        try:
            outcomes.append((src.source_code, src.fetch()))
        except Exception as exc:  # noqa: BLE001 - 单源异常不阻断其他数据源
            outcomes.append((src.source_code, exc))
    return outcomes
