"""
智谱额度窗口名测试（shared/quota_monitor.py）

用假响应对象替换 urllib.request.urlopen，绝不发真实网络请求；
ANTHROPIC_AUTH_TOKEN 换成假 key，绝不读真实 ~/.claude/settings.json。
"""
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent.resolve()
sys.path.insert(0, str(PROJECT_ROOT))

from shared import quota_monitor
from shared.quota_monitor import fetch_quota_summary, parse_quota_entry


class _FakeResponse:
    """支持 context manager 的假 urlopen 响应"""

    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _patch_api(monkeypatch, limits):
    """把额度接口换成返回固定 limits 的假响应，并给一个假 API key"""
    payload = json.dumps({"data": {"level": "pro", "limits": limits}}).encode("utf-8")

    def fake_urlopen(req, timeout=10):
        return _FakeResponse(payload)

    monkeypatch.setattr(quota_monitor.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "fake-key")


def test_fetch_quota_summary_week_window(tmp_path, monkeypatch):
    """unit=6 的窗口按接口真实形状是 1 周（nextResetTime ~6.75 天后），不是 1 个月"""
    _patch_api(monkeypatch, [
        {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "percentage": 13, "usage": 12000, "nextResetTime": 1797531066952},
        {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "percentage": 17, "usage": 60000, "nextResetTime": 1798099814981},
    ])

    entries = fetch_quota_summary()

    assert entries is not None
    assert len(entries) == 2
    assert "5小时 已用 13%" in entries[0]
    assert "1周 已用 17%" in entries[1]
    assert all("个月" not in entry for entry in entries)
    # 进度条按百分比四舍五入到整格：13% → 1 格，17% → 2 格
    assert entries[0].startswith("▓░░░░░░░░░ ")
    assert entries[1].startswith("▓▓░░░░░░░░ ")


def test_fetch_quota_summary_skips_unknown_types(tmp_path, monkeypatch):
    """TOKENS_LIMIT / CREDIT_LIMIT 之外的类型跳过；窗口文案不再出现'个月'"""
    _patch_api(monkeypatch, [
        {"type": "SOMETHING_ELSE", "unit": 6, "number": 1, "percentage": 17, "nextResetTime": 1798099814981},
        {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "percentage": 17, "usage": 60000, "nextResetTime": 1798099814981},
    ])

    entries = fetch_quota_summary()

    assert entries is not None
    assert len(entries) == 1
    assert "1周 已用 17%" in entries[0]


def test_parse_quota_entry_week_window():
    """parse_quota_entry 能拆出"1周"窗口名、进度条和其余文字"""
    window, bar, text = parse_quota_entry("▓░░░░░░░░░ 1周 已用 17% / 12-24 16:11 重置")
    assert window == "1周"
    assert bar == "▓░░░░░░░░░"
    assert text == "已用 17% / 12-24 16:11 重置"
