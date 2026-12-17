"""面向对象 CRUD 数据仓储层（基于 SQLite + 抽象基类 / 继承 / 多态）。

统一承载系统 5 个核心功能模块的增、删、改、查、校验与汇总统计：
1. SampleRepository    -> 能耗采集记录（samples）
2. RechargeRepository  -> 充值流水记录（recharges）
3. RoommateRepository  -> 宿舍室友档案（roommates）
4. AlertRuleRepository -> 告警规则管理（alert_rules）
5. AlertLogRepository  -> 告警与事件日志（alert_logs）

所有仓储复用 history_db 的连接工厂、线程锁与表结构迁移逻辑，
仅依赖 Python 标准库，不影响现有采集与归档接口的兼容性。
"""
from __future__ import annotations

import math
import sqlite3
from abc import ABC, abstractmethod
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Generic, TypeVar

import history_db

ENERGY_SOURCES = ("elec", "gas")
ALL_SOURCES = ("elec", "gas", "system")
RULE_METRICS = ("balance", "hourly_usage", "token_ttl", "custom")
RULE_COMPARATORS = ("lt", "lte", "gt", "gte")
RULE_LEVELS = ("info", "low", "critical")
LOG_LEVELS = ("info", "low", "critical", "error")
LOG_CATEGORIES = ("balance", "spike", "auth", "query", "maintenance", "manual")
LOG_STATUSES = ("open", "resolved")
ALLOWED_CHANNELS = frozenset({"wecom", "pushplus", "serverchan", "bark", "none"})


class RepositoryError(Exception):
    """数据仓储层基础异常。"""


class ValidationError(RepositoryError, ValueError):
    """字段校验失败。"""


class RecordNotFoundError(RepositoryError, LookupError):
    """目标记录不存在。"""


class DuplicateRecordError(RepositoryError, ValueError):
    """违反唯一约束导致记录重复。"""


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _clean_text(value: object, field_label: str, *, max_len: int = 200, required: bool = False) -> str:
    text = "" if value is None else str(value).strip()
    if required and not text:
        raise ValidationError(f"{field_label}不能为空")
    if len(text) > max_len:
        raise ValidationError(f"{field_label}长度不能超过 {max_len} 个字符")
    return text


def _clean_choice(value: object, allowed: tuple[str, ...], field_label: str, default: str | None = None) -> str:
    raw = "" if value is None else str(value).strip().lower()
    if not raw and default is not None:
        return default
    if raw not in allowed:
        raise ValidationError(f"{field_label}无效，仅支持：{', '.join(allowed)}")
    return raw


def _clean_float(
    value: object,
    field_label: str,
    *,
    min_val: float | None = None,
    max_val: float | None = None,
    strict_min: bool = False,
) -> float:
    if value is None or str(value).strip() == "":
        raise ValidationError(f"{field_label}不能为空")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field_label}必须是合法数字") from exc
    if not math.isfinite(num):
        raise ValidationError(f"{field_label}必须是有限数值")
    if min_val is not None:
        if strict_min and num <= min_val:
            raise ValidationError(f"{field_label}必须大于 {min_val:g}")
        if not strict_min and num < min_val:
            raise ValidationError(f"{field_label}不能小于 {min_val:g}")
    if max_val is not None and num > max_val:
        raise ValidationError(f"{field_label}不能大于 {max_val:g}")
    return round(num, 2)


def _clean_bool_int(value: object, default: bool = True) -> int:
    if value is None or value == "":
        return 1 if default else 0
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return 1 if value != 0 else 0
    lowered = str(value).strip().lower()
    if lowered in ("1", "true", "yes", "on", "y"):
        return 1
    if lowered in ("0", "false", "no", "off", "n"):
        return 0
    raise ValidationError(f"布尔值字段无法解析：{value!r}")


def _clean_timestamp(value: object, field_label: str, *, allow_default: bool = True) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw:
        if allow_default:
            return _now_iso()
        raise ValidationError(f"{field_label}不能为空")
    normalized = raw.replace(" ", "T")
    if len(normalized) == 16 and normalized[10] == "T":
        normalized += ":00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValidationError(f"{field_label}格式无效，请使用 ISO 时间（如 2026-12-18T12:00:00）") from exc
    return dt.isoformat(timespec="seconds")


def _clean_day(value: object, field_label: str) -> str:
    raw = "" if value is None else str(value).strip()
    if not raw:
        return ""
    if len(raw) != 10:
        raise ValidationError(f"{field_label}格式应为 YYYY-MM-DD")
    try:
        datetime.strptime(raw, "%Y-%m-%d")
    except ValueError as exc:
        raise ValidationError(f"{field_label}不是有效日期：{raw!r}") from exc
    return raw


def _clean_channels(value: object) -> str:
    raw = "" if value is None else str(value).strip().lower()
    if not raw:
        return ""
    parts = list(dict.fromkeys(p.strip() for p in raw.replace("，", ",").split(",") if p.strip()))
    invalid = [p for p in parts if p not in ALLOWED_CHANNELS]
    if invalid:
        raise ValidationError(f"推送渠道包含不支持的项：{', '.join(invalid)}")
    if "none" in parts and len(parts) > 1:
        raise ValidationError("渠道选择 none 时不能同时勾选其他渠道")
    return ",".join(parts)


class BaseRecord(ABC):
    """实体记录抽象基类，约定序列化与展示标签接口。"""

    id: int

    def to_dict(self) -> dict[str, object]:
        return asdict(self)  # type: ignore[arg-type]

    @abstractmethod
    def display_label(self) -> str:
        """返回用于日志或界面提示的简短可读标签。"""


@dataclass
class SampleRecord(BaseRecord):
    id: int
    source: str
    ts: str
    day: str
    balance: float
    unit: str = ""
    meter_reading: str = ""
    note: str = ""

    def display_label(self) -> str:
        src_cn = "电费" if self.source == "elec" else "燃气"
        return f"{src_cn}采样 {self.balance:.2f} {self.unit} @ {self.ts}"


@dataclass
class RechargeRecord(BaseRecord):
    id: int
    source: str
    ts: str
    day: str
    before_bal: float
    after_bal: float
    delta: float
    unit: str = ""
    payer: str = ""
    note: str = ""

    def display_label(self) -> str:
        src_cn = "电费" if self.source == "elec" else "燃气"
        return f"{src_cn}充值 +{self.delta:.2f} {self.unit} @ {self.day}"


@dataclass
class RoommateRecord(BaseRecord):
    id: int
    name: str
    bed_no: str = ""
    contact: str = ""
    weight: float = 1.0
    is_active: bool = True
    note: str = ""
    created_at: str = ""
    updated_at: str = ""

    def display_label(self) -> str:
        bed = f"({self.bed_no})" if self.bed_no else ""
        return f"{self.name}{bed}"


@dataclass
class AlertRuleRecord(BaseRecord):
    id: int
    name: str
    source: str = "elec"
    metric: str = "balance"
    comparator: str = "lt"
    threshold: float = 0.0
    level: str = "low"
    channel: str = ""
    enabled: bool = True
    note: str = ""
    created_at: str = ""
    updated_at: str = ""

    def display_label(self) -> str:
        return f"{self.name} [{self.source} {self.comparator} {self.threshold:g}]"


@dataclass
class AlertLogRecord(BaseRecord):
    id: int
    source: str
    level: str
    category: str
    title: str
    detail: str = ""
    occurred_at: str = ""
    status: str = "open"
    resolved_at: str = ""
    note: str = ""
    created_at: str = ""
    updated_at: str = ""

    def display_label(self) -> str:
        return f"[{self.level.upper()}] {self.title}"


T = TypeVar("T", bound=BaseRecord)


class BaseRepository(ABC, Generic[T]):
    """通用 SQLite CRUD 仓储抽象基类（模板方法 + 多态）。"""

    resource_name: str = ""
    table_name: str = ""
    display_name: str = ""
    default_order_by: str = "id DESC"
    has_timestamps: bool = False

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        return history_db._connect(self.db_path)

    def _fetch_one(self, conn: sqlite3.Connection, record_id: int) -> T:
        row = conn.execute(f"SELECT * FROM {self.table_name} WHERE id = ?", (int(record_id),)).fetchone()
        if row is None:
            raise RecordNotFoundError(f"{self.display_name}中未找到 ID={record_id} 的记录")
        return self._row_to_record(row)

    def _after_write(self, conn: sqlite3.Connection, data: dict[str, object], previous: T | None = None) -> None:
        """子类可选钩子：写入/更新后维护关联状态（如清除删除墓碑）。"""

    def _before_delete(self, conn: sqlite3.Connection, existing: T) -> None:
        """子类可选钩子：删除前执行清理或记录删除墓碑。"""

    def create(self, payload: dict) -> T:
        """校验并新增一条记录。"""
        if not isinstance(payload, dict):
            raise ValidationError("请求数据必须是字典对象")
        data = self.normalize_create(payload)
        if self.has_timestamps:
            now = _now_iso()
            data.setdefault("created_at", now)
            data.setdefault("updated_at", now)
        cols = list(data.keys())
        placeholders = ", ".join("?" for _ in cols)
        sql = f"INSERT INTO {self.table_name} ({', '.join(cols)}) VALUES ({placeholders})"
        with history_db._DB_LOCK:
            with closing(self._connect()) as conn:
                try:
                    cur = conn.execute(sql, [data[c] for c in cols])
                except sqlite3.IntegrityError as exc:
                    raise DuplicateRecordError(f"{self.display_name}已存在冲突记录（请检查时间或名称是否重复）") from exc
                self._after_write(conn, data, previous=None)
                conn.commit()
                return self._fetch_one(conn, int(cur.lastrowid))

    def get(self, record_id: int) -> T:
        """按主键 ID 查询单条记录。"""
        with history_db._DB_LOCK:
            with closing(self._connect()) as conn:
                return self._fetch_one(conn, record_id)

    def list(
        self,
        *,
        keyword: str = "",
        filters: dict | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, object]:
        """按条件筛选并分页查询记录列表，同时返回模块汇总信息。"""
        safe_limit = max(1, min(int(limit), 500))
        safe_offset = max(0, int(offset))
        where_sql, params = self._build_filter_clause((keyword or "").strip(), filters or {})
        clause = f" WHERE {where_sql}" if where_sql else ""
        with history_db._DB_LOCK:
            with closing(self._connect()) as conn:
                total = int(conn.execute(f"SELECT COUNT(*) FROM {self.table_name}{clause}", params).fetchone()[0])
                rows = conn.execute(
                    f"SELECT * FROM {self.table_name}{clause} ORDER BY {self.default_order_by} LIMIT ? OFFSET ?",
                    [*params, safe_limit, safe_offset],
                ).fetchall()
                summary = self.summarize(conn)
        items = [self._row_to_record(r).to_dict() for r in rows]
        return {
            "resource": self.resource_name,
            "display_name": self.display_name,
            "items": items,
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
            "summary": summary,
        }

    def update(self, record_id: int, payload: dict) -> T:
        """校验并更新指定 ID 的记录（支持局部字段更新）。"""
        if not isinstance(payload, dict):
            raise ValidationError("请求数据必须是字典对象")
        with history_db._DB_LOCK:
            with closing(self._connect()) as conn:
                existing = self._fetch_one(conn, record_id)
                updates = self.normalize_update(existing, payload)
                if not updates:
                    raise ValidationError("未提供任何需要修改的字段")
                if self.has_timestamps:
                    updates["updated_at"] = _now_iso()
                cols = list(updates.keys())
                set_sql = ", ".join(f"{c} = ?" for c in cols)
                try:
                    conn.execute(
                        f"UPDATE {self.table_name} SET {set_sql} WHERE id = ?",
                        [*[updates[c] for c in cols], int(record_id)],
                    )
                except sqlite3.IntegrityError as exc:
                    raise DuplicateRecordError(f"{self.display_name}更新失败：存在重复的唯一键") from exc
                self._after_write(conn, updates, previous=existing)
                conn.commit()
                return self._fetch_one(conn, record_id)

    def delete(self, record_id: int) -> dict[str, object]:
        """删除指定 ID 的记录并返回被删除快照。"""
        with history_db._DB_LOCK:
            with closing(self._connect()) as conn:
                existing = self._fetch_one(conn, record_id)
                self._before_delete(conn, existing)
                conn.execute(f"DELETE FROM {self.table_name} WHERE id = ?", (int(record_id),))
                conn.commit()
        return {
            "deleted": True,
            "resource": self.resource_name,
            "id": int(record_id),
            "label": existing.display_label(),
            "item": existing.to_dict(),
        }

    def count(self) -> int:
        with history_db._DB_LOCK:
            with closing(self._connect()) as conn:
                return int(conn.execute(f"SELECT COUNT(*) FROM {self.table_name}").fetchone()[0])

    @abstractmethod
    def _row_to_record(self, row: sqlite3.Row) -> T:
        """将 sqlite3.Row 转换为对应的强类型实体。"""

    @abstractmethod
    def normalize_create(self, payload: dict) -> dict[str, object]:
        """校验并规范化新增字段。"""

    @abstractmethod
    def normalize_update(self, existing: T, payload: dict) -> dict[str, object]:
        """校验并规范化更新字段。"""

    @abstractmethod
    def _build_filter_clause(self, keyword: str, filters: dict) -> tuple[str, list[object]]:
        """构造参数化 WHERE 子句及绑定参数列表。"""

    @abstractmethod
    def summarize(self, conn: sqlite3.Connection) -> dict[str, object]:
        """计算当前模块的聚合统计摘要。"""


def _record_tombstone(conn: sqlite3.Connection, table_name: str, source: str, ts: str) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO deleted_keys (table_name, source, ts, deleted_at)
        VALUES (?, ?, ?, ?)
        """,
        (table_name, source, ts, _now_iso()),
    )


def _clear_tombstone(conn: sqlite3.Connection, table_name: str, source: str, ts: str) -> None:
    conn.execute(
        "DELETE FROM deleted_keys WHERE table_name = ? AND source = ? AND ts = ?",
        (table_name, source, ts),
    )


class SampleRepository(BaseRepository[SampleRecord]):
    """模块 1：能耗采集记录管理（samples）。"""

    resource_name = "samples"
    table_name = "samples"
    display_name = "能耗采集记录"
    default_order_by = "ts DESC, id DESC"

    def _row_to_record(self, row: sqlite3.Row) -> SampleRecord:
        return SampleRecord(
            id=int(row["id"]),
            source=str(row["source"]),
            ts=str(row["ts"]),
            day=str(row["day"]),
            balance=round(float(row["balance"]), 2),
            unit=str(row["unit"] or ""),
            meter_reading=str(row["meter_reading"] or ""),
            note=str(row["note"] or ""),
        )

    def normalize_create(self, payload: dict) -> dict[str, object]:
        source = _clean_choice(payload.get("source"), ENERGY_SOURCES, "能源类型", default="elec")
        ts = _clean_timestamp(payload.get("ts"), "采集时间", allow_default=True)
        balance = _clean_float(payload.get("balance"), "余额/余量", min_val=0.0, max_val=1_000_000.0)
        default_unit = "度" if source == "elec" else "元"
        unit = _clean_text(payload.get("unit"), "单位", max_len=16) or default_unit
        meter_reading = _clean_text(payload.get("meter_reading"), "表读数", max_len=64)
        note = _clean_text(payload.get("note"), "备注", max_len=200)
        return {
            "source": source,
            "ts": ts,
            "day": ts[:10],
            "balance": balance,
            "unit": unit,
            "meter_reading": meter_reading,
            "note": note,
        }

    def normalize_update(self, existing: SampleRecord, payload: dict) -> dict[str, object]:
        updates: dict[str, object] = {}
        new_source = existing.source
        if "source" in payload:
            new_source = _clean_choice(payload.get("source"), ENERGY_SOURCES, "能源类型")
            updates["source"] = new_source
        if "ts" in payload:
            ts = _clean_timestamp(payload.get("ts"), "采集时间", allow_default=False)
            updates["ts"] = ts
            updates["day"] = ts[:10]
        if "balance" in payload:
            updates["balance"] = _clean_float(payload.get("balance"), "余额/余量", min_val=0.0, max_val=1_000_000.0)
        if "unit" in payload:
            default_unit = "度" if new_source == "elec" else "元"
            updates["unit"] = _clean_text(payload.get("unit"), "单位", max_len=16) or default_unit
        if "meter_reading" in payload:
            updates["meter_reading"] = _clean_text(payload.get("meter_reading"), "表读数", max_len=64)
        if "note" in payload:
            updates["note"] = _clean_text(payload.get("note"), "备注", max_len=200)
        return updates

    def _after_write(
        self,
        conn: sqlite3.Connection,
        data: dict[str, object],
        previous: SampleRecord | None = None,
    ) -> None:
        new_source = str(data.get("source", previous.source if previous else ""))
        new_ts = str(data.get("ts", previous.ts if previous else ""))
        if new_source and new_ts:
            _clear_tombstone(conn, self.table_name, new_source, new_ts)
        if previous is not None and (previous.source, previous.ts) != (new_source, new_ts):
            _record_tombstone(conn, self.table_name, previous.source, previous.ts)

    def _before_delete(self, conn: sqlite3.Connection, existing: SampleRecord) -> None:
        _record_tombstone(conn, self.table_name, existing.source, existing.ts)

    def _build_filter_clause(self, keyword: str, filters: dict) -> tuple[str, list[object]]:
        parts: list[str] = []
        params: list[object] = []
        src = str(filters.get("source") or "").strip().lower()
        if src:
            parts.append("source = ?")
            params.append(_clean_choice(src, ENERGY_SOURCES, "能源类型"))
        start_day = _clean_day(filters.get("start_day"), "开始日期")
        if start_day:
            parts.append("day >= ?")
            params.append(start_day)
        end_day = _clean_day(filters.get("end_day"), "结束日期")
        if end_day:
            parts.append("day <= ?")
            params.append(end_day)
        if keyword:
            like = f"%{keyword}%"
            parts.append("(ts LIKE ? OR meter_reading LIKE ? OR note LIKE ? OR unit LIKE ?)")
            params.extend([like, like, like, like])
        return " AND ".join(parts), params

    def summarize(self, conn: sqlite3.Connection) -> dict[str, object]:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN source = 'elec' THEN 1 ELSE 0 END) AS elec_count,
                SUM(CASE WHEN source = 'gas' THEN 1 ELSE 0 END) AS gas_count,
                MAX(day) AS latest_day
            FROM samples
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "elec_count": int(row["elec_count"] or 0),
            "gas_count": int(row["gas_count"] or 0),
            "latest_day": row["latest_day"] or "",
        }


class RechargeRepository(BaseRepository[RechargeRecord]):
    """模块 2：充值流水记录管理（recharges）。"""

    resource_name = "recharges"
    table_name = "recharges"
    display_name = "充值流水记录"
    default_order_by = "ts DESC, id DESC"

    def _row_to_record(self, row: sqlite3.Row) -> RechargeRecord:
        return RechargeRecord(
            id=int(row["id"]),
            source=str(row["source"]),
            ts=str(row["ts"]),
            day=str(row["day"]),
            before_bal=round(float(row["before_bal"]), 2),
            after_bal=round(float(row["after_bal"]), 2),
            delta=round(float(row["delta"]), 2),
            unit=str(row["unit"] or ""),
            payer=str(row["payer"] or ""),
            note=str(row["note"] or ""),
        )

    def normalize_create(self, payload: dict) -> dict[str, object]:
        source = _clean_choice(payload.get("source"), ENERGY_SOURCES, "能源类型", default="elec")
        ts = _clean_timestamp(payload.get("ts"), "充值时间", allow_default=True)
        before_bal = _clean_float(payload.get("before_bal"), "充值前余额", min_val=0.0, max_val=1_000_000.0)
        after_raw = payload.get("after_bal")
        delta_raw = payload.get("delta")
        if after_raw not in (None, ""):
            after_bal = _clean_float(after_raw, "充值后余额", min_val=0.0, max_val=1_000_000.0)
            if delta_raw not in (None, ""):
                delta = _clean_float(delta_raw, "充值额度", min_val=0.0, max_val=1_000_000.0, strict_min=True)
            else:
                delta = _clean_float(after_bal - before_bal, "充值额度", min_val=0.0, max_val=1_000_000.0, strict_min=True)
        elif delta_raw not in (None, ""):
            delta = _clean_float(delta_raw, "充值额度", min_val=0.0, max_val=1_000_000.0, strict_min=True)
            after_bal = round(before_bal + delta, 2)
        else:
            raise ValidationError("请至少填写充值后余额或充值额度")
        default_unit = "度" if source == "elec" else "元"
        unit = _clean_text(payload.get("unit"), "单位", max_len=16) or default_unit
        payer = _clean_text(payload.get("payer"), "付款人", max_len=40)
        note = _clean_text(payload.get("note"), "备注", max_len=200)
        return {
            "source": source,
            "ts": ts,
            "day": ts[:10],
            "before_bal": before_bal,
            "after_bal": after_bal,
            "delta": delta,
            "unit": unit,
            "payer": payer,
            "note": note,
        }

    def normalize_update(self, existing: RechargeRecord, payload: dict) -> dict[str, object]:
        updates: dict[str, object] = {}
        new_source = existing.source
        if "source" in payload:
            new_source = _clean_choice(payload.get("source"), ENERGY_SOURCES, "能源类型")
            updates["source"] = new_source
        if "ts" in payload:
            ts = _clean_timestamp(payload.get("ts"), "充值时间", allow_default=False)
            updates["ts"] = ts
            updates["day"] = ts[:10]
        before_bal = (
            _clean_float(payload.get("before_bal"), "充值前余额", min_val=0.0, max_val=1_000_000.0)
            if "before_bal" in payload
            else existing.before_bal
        )
        after_bal = (
            _clean_float(payload.get("after_bal"), "充值后余额", min_val=0.0, max_val=1_000_000.0)
            if "after_bal" in payload
            else existing.after_bal
        )
        if "before_bal" in payload:
            updates["before_bal"] = before_bal
        if "after_bal" in payload:
            updates["after_bal"] = after_bal
        if "delta" in payload and payload.get("delta") not in (None, ""):
            updates["delta"] = _clean_float(payload.get("delta"), "充值额度", min_val=0.0, max_val=1_000_000.0, strict_min=True)
        elif "before_bal" in payload or "after_bal" in payload:
            updates["delta"] = _clean_float(after_bal - before_bal, "充值额度", min_val=0.0, max_val=1_000_000.0, strict_min=True)
        if "unit" in payload:
            default_unit = "度" if new_source == "elec" else "元"
            updates["unit"] = _clean_text(payload.get("unit"), "单位", max_len=16) or default_unit
        if "payer" in payload:
            updates["payer"] = _clean_text(payload.get("payer"), "付款人", max_len=40)
        if "note" in payload:
            updates["note"] = _clean_text(payload.get("note"), "备注", max_len=200)
        return updates

    def _after_write(
        self,
        conn: sqlite3.Connection,
        data: dict[str, object],
        previous: RechargeRecord | None = None,
    ) -> None:
        new_source = str(data.get("source", previous.source if previous else ""))
        new_ts = str(data.get("ts", previous.ts if previous else ""))
        if new_source and new_ts:
            _clear_tombstone(conn, self.table_name, new_source, new_ts)
        if previous is not None and (previous.source, previous.ts) != (new_source, new_ts):
            _record_tombstone(conn, self.table_name, previous.source, previous.ts)

    def _before_delete(self, conn: sqlite3.Connection, existing: RechargeRecord) -> None:
        _record_tombstone(conn, self.table_name, existing.source, existing.ts)

    def _build_filter_clause(self, keyword: str, filters: dict) -> tuple[str, list[object]]:
        parts: list[str] = []
        params: list[object] = []
        src = str(filters.get("source") or "").strip().lower()
        if src:
            parts.append("source = ?")
            params.append(_clean_choice(src, ENERGY_SOURCES, "能源类型"))
        start_day = _clean_day(filters.get("start_day"), "开始日期")
        if start_day:
            parts.append("day >= ?")
            params.append(start_day)
        end_day = _clean_day(filters.get("end_day"), "结束日期")
        if end_day:
            parts.append("day <= ?")
            params.append(end_day)
        if keyword:
            like = f"%{keyword}%"
            parts.append("(ts LIKE ? OR payer LIKE ? OR note LIKE ?)")
            params.extend([like, like, like])
        return " AND ".join(parts), params

    def summarize(self, conn: sqlite3.Connection) -> dict[str, object]:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN source = 'elec' THEN delta ELSE 0 END), 0) AS elec_total,
                COALESCE(SUM(CASE WHEN source = 'gas' THEN delta ELSE 0 END), 0) AS gas_total
            FROM recharges
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "elec_total": round(float(row["elec_total"] or 0.0), 2),
            "gas_total": round(float(row["gas_total"] or 0.0), 2),
        }


class RoommateRepository(BaseRepository[RoommateRecord]):
    """模块 3：宿舍室友档案管理（roommates）。"""

    resource_name = "roommates"
    table_name = "roommates"
    display_name = "室友档案"
    default_order_by = "is_active DESC, bed_no ASC, id ASC"
    has_timestamps = True

    def _row_to_record(self, row: sqlite3.Row) -> RoommateRecord:
        return RoommateRecord(
            id=int(row["id"]),
            name=str(row["name"]),
            bed_no=str(row["bed_no"] or ""),
            contact=str(row["contact"] or ""),
            weight=round(float(row["weight"]), 2),
            is_active=bool(row["is_active"]),
            note=str(row["note"] or ""),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def normalize_create(self, payload: dict) -> dict[str, object]:
        name = _clean_text(payload.get("name"), "室友姓名", max_len=40, required=True)
        bed_no = _clean_text(payload.get("bed_no"), "床位号", max_len=20)
        contact = _clean_text(payload.get("contact"), "联系方式", max_len=80)
        weight_raw = payload.get("weight", 1.0)
        weight = _clean_float(1.0 if weight_raw in (None, "") else weight_raw, "分摊权重", min_val=0.0, max_val=10.0, strict_min=True)
        is_active = _clean_bool_int(payload.get("is_active"), default=True)
        note = _clean_text(payload.get("note"), "备注", max_len=200)
        return {
            "name": name,
            "bed_no": bed_no,
            "contact": contact,
            "weight": weight,
            "is_active": is_active,
            "note": note,
        }

    def normalize_update(self, existing: RoommateRecord, payload: dict) -> dict[str, object]:
        del existing
        updates: dict[str, object] = {}
        if "name" in payload:
            updates["name"] = _clean_text(payload.get("name"), "室友姓名", max_len=40, required=True)
        if "bed_no" in payload:
            updates["bed_no"] = _clean_text(payload.get("bed_no"), "床位号", max_len=20)
        if "contact" in payload:
            updates["contact"] = _clean_text(payload.get("contact"), "联系方式", max_len=80)
        if "weight" in payload:
            updates["weight"] = _clean_float(payload.get("weight"), "分摊权重", min_val=0.0, max_val=10.0, strict_min=True)
        if "is_active" in payload:
            updates["is_active"] = _clean_bool_int(payload.get("is_active"), default=True)
        if "note" in payload:
            updates["note"] = _clean_text(payload.get("note"), "备注", max_len=200)
        return updates

    def _build_filter_clause(self, keyword: str, filters: dict) -> tuple[str, list[object]]:
        parts: list[str] = []
        params: list[object] = []
        if str(filters.get("is_active") if filters.get("is_active") is not None else "").strip() != "":
            parts.append("is_active = ?")
            params.append(_clean_bool_int(filters.get("is_active")))
        if keyword:
            like = f"%{keyword}%"
            parts.append("(name LIKE ? OR bed_no LIKE ? OR contact LIKE ? OR note LIKE ?)")
            params.extend([like, like, like, like])
        return " AND ".join(parts), params

    def summarize(self, conn: sqlite3.Connection) -> dict[str, object]:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active_count,
                COALESCE(SUM(CASE WHEN is_active = 1 THEN weight ELSE 0 END), 0) AS active_weight
            FROM roommates
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "active_count": int(row["active_count"] or 0),
            "active_weight": round(float(row["active_weight"] or 0.0), 2),
        }


class AlertRuleRepository(BaseRepository[AlertRuleRecord]):
    """模块 4：告警规则管理（alert_rules，不存储任何敏感推送密钥）。"""

    resource_name = "alert_rules"
    table_name = "alert_rules"
    display_name = "告警规则"
    default_order_by = "enabled DESC, source ASC, id DESC"
    has_timestamps = True

    def _row_to_record(self, row: sqlite3.Row) -> AlertRuleRecord:
        return AlertRuleRecord(
            id=int(row["id"]),
            name=str(row["name"]),
            source=str(row["source"]),
            metric=str(row["metric"]),
            comparator=str(row["comparator"]),
            threshold=round(float(row["threshold"]), 2),
            level=str(row["level"]),
            channel=str(row["channel"] or ""),
            enabled=bool(row["enabled"]),
            note=str(row["note"] or ""),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def normalize_create(self, payload: dict) -> dict[str, object]:
        return {
            "name": _clean_text(payload.get("name"), "规则名称", max_len=60, required=True),
            "source": _clean_choice(payload.get("source"), ALL_SOURCES, "监控对象", default="elec"),
            "metric": _clean_choice(payload.get("metric"), RULE_METRICS, "监控指标", default="balance"),
            "comparator": _clean_choice(payload.get("comparator"), RULE_COMPARATORS, "比较符", default="lt"),
            "threshold": _clean_float(payload.get("threshold"), "阈值", min_val=0.0, max_val=1_000_000.0),
            "level": _clean_choice(payload.get("level"), RULE_LEVELS, "告警级别", default="low"),
            "channel": _clean_channels(payload.get("channel")),
            "enabled": _clean_bool_int(payload.get("enabled"), default=True),
            "note": _clean_text(payload.get("note"), "备注", max_len=200),
        }

    def normalize_update(self, existing: AlertRuleRecord, payload: dict) -> dict[str, object]:
        del existing
        updates: dict[str, object] = {}
        if "name" in payload:
            updates["name"] = _clean_text(payload.get("name"), "规则名称", max_len=60, required=True)
        if "source" in payload:
            updates["source"] = _clean_choice(payload.get("source"), ALL_SOURCES, "监控对象")
        if "metric" in payload:
            updates["metric"] = _clean_choice(payload.get("metric"), RULE_METRICS, "监控指标")
        if "comparator" in payload:
            updates["comparator"] = _clean_choice(payload.get("comparator"), RULE_COMPARATORS, "比较符")
        if "threshold" in payload:
            updates["threshold"] = _clean_float(payload.get("threshold"), "阈值", min_val=0.0, max_val=1_000_000.0)
        if "level" in payload:
            updates["level"] = _clean_choice(payload.get("level"), RULE_LEVELS, "告警级别")
        if "channel" in payload:
            updates["channel"] = _clean_channels(payload.get("channel"))
        if "enabled" in payload:
            updates["enabled"] = _clean_bool_int(payload.get("enabled"), default=True)
        if "note" in payload:
            updates["note"] = _clean_text(payload.get("note"), "备注", max_len=200)
        return updates

    def _build_filter_clause(self, keyword: str, filters: dict) -> tuple[str, list[object]]:
        parts: list[str] = []
        params: list[object] = []
        src = str(filters.get("source") or "").strip().lower()
        if src:
            parts.append("source = ?")
            params.append(_clean_choice(src, ALL_SOURCES, "监控对象"))
        level = str(filters.get("level") or "").strip().lower()
        if level:
            parts.append("level = ?")
            params.append(_clean_choice(level, RULE_LEVELS, "告警级别"))
        if str(filters.get("enabled") if filters.get("enabled") is not None else "").strip() != "":
            parts.append("enabled = ?")
            params.append(_clean_bool_int(filters.get("enabled")))
        if keyword:
            like = f"%{keyword}%"
            parts.append("(name LIKE ? OR channel LIKE ? OR note LIKE ?)")
            params.extend([like, like, like])
        return " AND ".join(parts), params

    def summarize(self, conn: sqlite3.Connection) -> dict[str, object]:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) AS enabled_count,
                SUM(CASE WHEN enabled = 1 AND level = 'critical' THEN 1 ELSE 0 END) AS critical_count
            FROM alert_rules
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "enabled_count": int(row["enabled_count"] or 0),
            "critical_count": int(row["critical_count"] or 0),
        }


class AlertLogRepository(BaseRepository[AlertLogRecord]):
    """模块 5：告警与事件日志管理（alert_logs，支持自动记录、人工补录与核销）。"""

    resource_name = "alert_logs"
    table_name = "alert_logs"
    display_name = "告警与事件日志"
    default_order_by = "occurred_at DESC, id DESC"
    has_timestamps = True

    def _row_to_record(self, row: sqlite3.Row) -> AlertLogRecord:
        return AlertLogRecord(
            id=int(row["id"]),
            source=str(row["source"]),
            level=str(row["level"]),
            category=str(row["category"]),
            title=str(row["title"]),
            detail=str(row["detail"] or ""),
            occurred_at=str(row["occurred_at"]),
            status=str(row["status"]),
            resolved_at=str(row["resolved_at"] or ""),
            note=str(row["note"] or ""),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )

    def normalize_create(self, payload: dict) -> dict[str, object]:
        status = _clean_choice(payload.get("status"), LOG_STATUSES, "处理状态", default="open")
        occurred_at = _clean_timestamp(payload.get("occurred_at"), "发生时间", allow_default=True)
        resolved_raw = str(payload.get("resolved_at") or "").strip()
        resolved_at = _clean_timestamp(resolved_raw, "核销时间") if resolved_raw else (_now_iso() if status == "resolved" else "")
        return {
            "source": _clean_choice(payload.get("source"), ALL_SOURCES, "来源", default="elec"),
            "level": _clean_choice(payload.get("level"), LOG_LEVELS, "级别", default="low"),
            "category": _clean_choice(payload.get("category"), LOG_CATEGORIES, "事件类型", default="manual"),
            "title": _clean_text(payload.get("title"), "事件标题", max_len=100, required=True),
            "detail": _clean_text(payload.get("detail"), "事件详情", max_len=1000),
            "occurred_at": occurred_at,
            "status": status,
            "resolved_at": resolved_at,
            "note": _clean_text(payload.get("note"), "处理备注", max_len=200),
        }

    def normalize_update(self, existing: AlertLogRecord, payload: dict) -> dict[str, object]:
        updates: dict[str, object] = {}
        if "source" in payload:
            updates["source"] = _clean_choice(payload.get("source"), ALL_SOURCES, "来源")
        if "level" in payload:
            updates["level"] = _clean_choice(payload.get("level"), LOG_LEVELS, "级别")
        if "category" in payload:
            updates["category"] = _clean_choice(payload.get("category"), LOG_CATEGORIES, "事件类型")
        if "title" in payload:
            updates["title"] = _clean_text(payload.get("title"), "事件标题", max_len=100, required=True)
        if "detail" in payload:
            updates["detail"] = _clean_text(payload.get("detail"), "事件详情", max_len=1000)
        if "occurred_at" in payload:
            updates["occurred_at"] = _clean_timestamp(payload.get("occurred_at"), "发生时间", allow_default=False)
        if "note" in payload:
            updates["note"] = _clean_text(payload.get("note"), "处理备注", max_len=200)
        if "status" in payload:
            new_status = _clean_choice(payload.get("status"), LOG_STATUSES, "处理状态")
            updates["status"] = new_status
            if new_status == "resolved":
                raw_res = str(payload.get("resolved_at") or "").strip()
                updates["resolved_at"] = (
                    _clean_timestamp(raw_res, "核销时间")
                    if raw_res
                    else (existing.resolved_at or _now_iso())
                )
            else:
                updates["resolved_at"] = ""
        elif "resolved_at" in payload:
            raw_res = str(payload.get("resolved_at") or "").strip()
            updates["resolved_at"] = _clean_timestamp(raw_res, "核销时间") if raw_res else ""
        return updates

    def _build_filter_clause(self, keyword: str, filters: dict) -> tuple[str, list[object]]:
        parts: list[str] = []
        params: list[object] = []
        src = str(filters.get("source") or "").strip().lower()
        if src:
            parts.append("source = ?")
            params.append(_clean_choice(src, ALL_SOURCES, "来源"))
        level = str(filters.get("level") or "").strip().lower()
        if level:
            parts.append("level = ?")
            params.append(_clean_choice(level, LOG_LEVELS, "级别"))
        category = str(filters.get("category") or "").strip().lower()
        if category:
            parts.append("category = ?")
            params.append(_clean_choice(category, LOG_CATEGORIES, "事件类型"))
        status = str(filters.get("status") or "").strip().lower()
        if status:
            parts.append("status = ?")
            params.append(_clean_choice(status, LOG_STATUSES, "处理状态"))
        if keyword:
            like = f"%{keyword}%"
            parts.append("(title LIKE ? OR detail LIKE ? OR note LIKE ?)")
            params.extend([like, like, like])
        return " AND ".join(parts), params

    def summarize(self, conn: sqlite3.Connection) -> dict[str, object]:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END) AS open_count,
                SUM(CASE WHEN status = 'resolved' THEN 1 ELSE 0 END) AS resolved_count,
                SUM(CASE WHEN status = 'open' AND level IN ('critical', 'error') THEN 1 ELSE 0 END) AS urgent_open
            FROM alert_logs
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "open_count": int(row["open_count"] or 0),
            "resolved_count": int(row["resolved_count"] or 0),
            "urgent_open": int(row["urgent_open"] or 0),
        }

    def record_event(
        self,
        *,
        source: str,
        level: str,
        category: str,
        title: str,
        detail: str = "",
        occurred_at: str | None = None,
        status: str = "open",
        note: str = "",
    ) -> AlertLogRecord:
        """供监控主流程便捷写入告警/异常/维护事件记录。"""
        return self.create(
            {
                "source": source,
                "level": level,
                "category": category,
                "title": title,
                "detail": detail,
                "occurred_at": occurred_at or _now_iso(),
                "status": status,
                "note": note,
            }
        )


class DataManager:
    """仓储门面类：统一注册并多态调度 5 个功能模块的 CRUD 仓储。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path
        self.samples = SampleRepository(db_path)
        self.recharges = RechargeRepository(db_path)
        self.roommates = RoommateRepository(db_path)
        self.alert_rules = AlertRuleRepository(db_path)
        self.alert_logs = AlertLogRepository(db_path)
        self._registry: dict[str, BaseRepository] = {
            repo.resource_name: repo
            for repo in (self.samples, self.recharges, self.roommates, self.alert_rules, self.alert_logs)
        }

    @property
    def resources(self) -> tuple[str, ...]:
        return tuple(self._registry.keys())

    def get_repository(self, resource: str) -> BaseRepository:
        repo = self._registry.get((resource or "").strip())
        if repo is None:
            raise KeyError(f"未知的资源模块：{resource!r}")
        return repo

    def overview(self) -> dict[str, dict[str, object]]:
        """多态汇总全部 5 个模块的统计指标。"""
        result: dict[str, dict[str, object]] = {}
        with history_db._DB_LOCK:
            with closing(history_db._connect(self.db_path)) as conn:
                for name, repo in self._registry.items():
                    result[name] = {
                        "resource": name,
                        "display_name": repo.display_name,
                        "summary": repo.summarize(conn),
                    }
        return result


DEFAULT_MANAGER = DataManager()


def get_repository(resource: str) -> BaseRepository:
    return DEFAULT_MANAGER.get_repository(resource)
