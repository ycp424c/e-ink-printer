"""Kimi Coding Plan 套餐额度查询。

接口：GET https://api.kimi.com/coding/v1/usages
鉴权：Authorization: Bearer <api_key>
兼容旧版 usage/limits 计数，以及新版 usages 中的 used_ratio/reset_time。
缺少有效额度时只读查询 /me，区分 Free 账户与未知的空响应。
"""

from __future__ import annotations

import json
import math
import urllib.request
from datetime import datetime

import config
from balances.base import AccountBalance, WindowUsage, error_balance

USAGES_URL = "https://api.kimi.com/coding/v1/usages"
ACCOUNT_URL = "https://api.kimi.com/coding/v1/me"
# plan 模式：剩余配额低于该值时红色高亮
ALERT_REMAINING = 20

LEVEL_LABELS = {
    "LEVEL_BASIC": "基础",
    "LEVEL_INTERMEDIATE": "中阶",
    "LEVEL_ADVANCED": "高阶",
    "LEVEL_PRO": "专业",
}


def _fmt_reset(iso: object) -> str:
    if not isinstance(iso, str) or not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
        return dt.strftime("%m-%d %H:%M")
    except ValueError:
        return iso[:16]


def _get_json(url: str, key: str) -> object:
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


def _get_usages(key: str) -> object:
    return _get_json(USAGES_URL, key)


def _get_account(key: str) -> object:
    return _get_json(ACCOUNT_URL, key)


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _count_window(label: str, detail: object) -> tuple[WindowUsage | None, bool]:
    detail = _mapping(detail)
    limit = _number(detail.get("limit"))
    used = _number(detail.get("used"))
    remaining = _number(detail.get("remaining"))
    if limit is None or limit <= 0 or (used is None and remaining is None):
        return None, False
    if used is None:
        used = max(0.0, limit - remaining)
    if remaining is None:
        remaining = max(0.0, limit - used)
    reset = _fmt_reset(detail.get("resetTime"))
    return WindowUsage(
        label=label,
        pct=min(100.0, round(used / limit * 100.0, 8)),
        sub=f"重置 {reset}" if reset else "",
    ), remaining < ALERT_REMAINING


def _usage_windows(body: dict) -> tuple[list[WindowUsage], bool]:
    windows: dict[str, WindowUsage] = {}
    weekly, quota_low = _count_window("套餐", body.get("usage"))
    if weekly is not None:
        windows["limit_7d"] = weekly
    limits = body.get("limits")
    for item in limits if isinstance(limits, list) else []:
        item = _mapping(item)
        window = _mapping(item.get("window"))
        if window.get("duration") == 300 and window.get("timeUnit", "TIME_UNIT_MINUTE") == "TIME_UNIT_MINUTE":
            five_hour, _ = _count_window("5h窗", item.get("detail"))
            if five_hour is not None:
                windows["limit_5h"] = five_hour
                break

    usages = _mapping(body.get("usages"))
    # limit_month_code 是月总用量中 Coding 的构成，不是独立额度窗口。
    for key, label in (("limit_7d", "周窗"), ("limit_5h", "5h窗"), ("limit_month_total", "月总")):
        entry = _mapping(usages.get(key))
        ratio = _number(entry.get("used_ratio"))
        if ratio is None:
            continue
        reset = _fmt_reset(entry.get("reset_time"))
        current = WindowUsage(label=label, pct=min(100.0, round(ratio * 100.0, 8)), sub=f"重置 {reset}" if reset else "")
        previous = windows.get(key)
        # 上游曾同时返回相互矛盾的计数/比例；保留较高用量，避免把耗尽显示为 0%。
        if previous is None or current.pct > previous.pct:
            windows[key] = current

    # 屏幕优先显示主套餐和 5h 窗口；额外的周窗口保留在数据层。
    order = ("limit_month_total", "limit_5h", "limit_7d") if "limit_month_total" in windows else ("limit_7d", "limit_5h")
    return [windows[key] for key in order if key in windows], quota_low


def _missing_usage_balance(key: str) -> AccountBalance:
    result = error_balance("KIMI", "用量接口未返回额度，请核对订阅")
    try:
        account = _mapping(_get_account(key))
    except Exception:  # noqa: BLE001 - 辅助查询失败不能掩盖原始额度缺失。
        return result
    tier = account.get("user_level_name")
    if not isinstance(tier, str) or not tier.strip():
        return result
    tier = tier.strip()[:24]
    if tier.casefold() == "free":
        result.headline = "无套餐额度"
        result.sub = "账户 Free，请核对 Coding 订阅"
    else:
        result.sub = f"账户 {tier}，接口未返回额度"
    result.raw = result.sub
    return result


def fetch() -> AccountBalance:
    key = config.kimi_api_key()
    if not key:
        return error_balance("KIMI", "未找到 Kimi API Key（cc-switch 或 .env）")
    try:
        body = _get_usages(key)
    except Exception as exc:  # noqa: BLE001
        return error_balance("KIMI", f"请求失败: {exc}")

    if not isinstance(body, dict):
        return error_balance("KIMI", "用量响应格式异常，未返回有效额度")
    window_usages, quota_low = _usage_windows(body)
    if not window_usages:
        return _missing_usage_balance(key)

    membership = _mapping(_mapping(body.get("user")).get("membership"))
    level = membership.get("level")
    level = level if isinstance(level, str) else ""
    plan = LEVEL_LABELS.get(level, level.replace("LEVEL_", ""))
    usage_pct = window_usages[0].pct
    return AccountBalance(
        name="KIMI",
        headline=f"{int(usage_pct)}%",
        plan=f"Coding Plan · {plan}" if plan else "Coding Plan",
        sub=window_usages[0].sub,
        usage_pct=usage_pct,
        alert=quota_low or any(window.pct > 80 for window in window_usages),
        windows=window_usages,
        raw=f"level={level} windows={len(window_usages)}",
    )


if __name__ == "__main__":
    r = fetch()
    print(json.dumps({k: getattr(r, k) for k in ("name", "headline", "plan", "sub", "usage_pct", "status", "alert", "raw")}, ensure_ascii=False, indent=2))
