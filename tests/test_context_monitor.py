"""
上下文用量监控测试（shared/context_usage.py + 配置开关 + 数据库读写 + 提示词注入 + 两端展示）

全部使用 tmp_path 临时库 / 临时配置，绝不读写真实 shared/messages.db 和真实 config.yaml；
模块级 logger 与 SessionWorker 的日志一律换成 Recorder，不往线上日志文件里写。
端到端用例沿用 test_process_utils 的做法：真实的 SessionWorker._call_claude_cli + 假 claude 脚本进程。
"""
import asyncio
import json
import sqlite3
import sys
import time
import types
from pathlib import Path

import discord
import pytest
import yaml

# 添加项目根目录到 Python 路径
PROJECT_ROOT = Path(__file__).parent.parent.resolve()
sys.path.insert(0, str(PROJECT_ROOT))

from bridge import session_worker
from bot.discord.discord_commands import DiscordCommandsMixin
from shared.config import DEFAULT_WORK_NOTICE_INTERVAL, Config
from shared.context_usage import (
    DEFAULT_CONTEXT_WINDOW,
    build_context_bar,
    context_percentage,
    format_context_usage,
    format_usage_text,
    format_window_tokens,
    usage_to_context_tokens,
)
from shared.message_queue import Message, MessageDirection, MessageQueue, MessageStatus, MessageTag

SESSION_ID = "11111111-2222-3333-4444-555555555555"
USER_ID = 4321
USERNAME = "测试用户"
PROMPT = "帮我看看这个文件"

CONTEXT_LINE_12 = "▓░░░░░░░░░ 上下文 已用 12% / 1M Tokens"
QUOTA_ENTRY = "▓░░░░░░░░░ 5小时 已用 12% / 08:00 重置"


class _Recorder:
    """记录日志行的假 logger（不往线上日志文件里写）"""

    def __init__(self):
        self.lines = []

    def log(self, message):
        self.lines.append(message)


# ========== usage_to_context_tokens ==========

def test_usage_to_context_tokens_sums_three_input_fields():
    """上下文已用 = input + cache_creation + cache_read，output_tokens 不计入"""
    usage = {
        "input_tokens": 1000,
        "cache_creation_input_tokens": 2000,
        "cache_read_input_tokens": 3000,
        "output_tokens": 500,
    }
    assert usage_to_context_tokens(usage) == 6000


def test_usage_to_context_tokens_ignores_output_only():
    """只有 output_tokens 时算 0"""
    assert usage_to_context_tokens({"output_tokens": 500}) == 0


def test_usage_to_context_tokens_partial_fields():
    """部分字段缺失时其余字段照常求和"""
    assert usage_to_context_tokens({"input_tokens": 100, "cache_read_input_tokens": 20}) == 120
    assert usage_to_context_tokens({"cache_creation_input_tokens": 50}) == 50


@pytest.mark.parametrize("usage", [
    None,
    "not a dict",
    123,
    [],
    {},
    {"input_tokens": None, "cache_creation_input_tokens": None, "cache_read_input_tokens": None},
    {"input_tokens": "123", "cache_creation_input_tokens": [], "cache_read_input_tokens": {}},
    {"input_tokens": True},
])
def test_usage_to_context_tokens_tolerates_bad_input(usage):
    """非 dict / 字段缺失 / None / 非数字 都按 0 算，不抛异常"""
    assert usage_to_context_tokens(usage) == 0


# ========== format_window_tokens / format_usage_text / context_percentage / 进度条 ==========

@pytest.mark.parametrize("n, expected", [
    (1_000_000, "1M"),
    (2_000_000, "2M"),
    (1_500_000, "1.5M"),
    (500_000, "500K"),
    (200_000, "200K"),
    (128_000, "128K"),
    (10_000, "10K"),
    (1_000, "1K"),
    (999, "999"),
    (0, "0"),
])
def test_format_window_tokens(n, expected):
    """百万以上用 M、千以上用 K，整数不带小数"""
    assert format_window_tokens(n) == expected


def test_format_usage_text():
    """用量文字只有百分比和窗口：已用 12% / 1M Tokens"""
    assert format_usage_text(118_729, 1_000_000) == "已用 12% / 1M Tokens"
    assert format_usage_text(50_000, 200_000) == "已用 25% / 200K Tokens"


def test_context_percentage_rounds():
    assert context_percentage(0, 1_000_000) == 0
    assert context_percentage(118_729, 1_000_000) == 12
    assert context_percentage(950_000, 1_000_000) == 95
    assert context_percentage(1_000_000, 1_000_000) == 100
    assert context_percentage(1_234, 10_000) == 12
    assert context_percentage(100_000, 200_000) == 50  # 窗口可配置


def test_context_percentage_caps_at_100():
    """超过窗口时封顶 100"""
    assert context_percentage(5_000_000, 1_000_000) == 100


def test_context_percentage_not_negative():
    assert context_percentage(-5, 1_000_000) == 0


@pytest.mark.parametrize("bad_window", [0, -1, 0.0, None, "", "abc", [1]])
def test_context_percentage_falls_back_to_default_window(bad_window):
    """窗口为非正数 / 非法值时按 DEFAULT_CONTEXT_WINDOW 算，不抛异常"""
    assert context_percentage(120_000, bad_window) == 12


def test_build_context_bar_zero_is_all_empty():
    bar, text = build_context_bar(0, 1_000_000)
    assert bar == "░" * 10
    assert text == "上下文 已用 0% / 1M Tokens"


def test_build_context_bar_12_percent_is_one_cell():
    bar, text = build_context_bar(118_729, 1_000_000)
    assert bar == "▓░░░░░░░░░"
    assert text == "上下文 已用 12% / 1M Tokens"


@pytest.mark.parametrize("used", [950_000, 990_000, 1_000_000, 5_000_000])
def test_build_context_bar_95_and_above_is_full(used):
    bar, _ = build_context_bar(used, 1_000_000)
    assert bar == "▓" * 10


def test_build_context_bar_matches_quota_bar_algorithm():
    """进度条算法与智谱额度条目完全一致（10 格，四舍五入到整格），逐个百分比比对"""
    for percentage in range(101):
        quota_bar = "▓" * int(percentage / 10 + 0.5)
        quota_bar = quota_bar + "░" * max(0, 10 - len(quota_bar))
        bar, text = build_context_bar(percentage * 10_000, 1_000_000)
        assert bar == quota_bar, f"percentage={percentage}"
        assert text.startswith(f"上下文 已用 {percentage}% ")


def test_build_context_bar_falls_back_when_window_invalid():
    bar, text = build_context_bar(118_729, 0)
    assert bar == "▓░░░░░░░░░"
    assert text == "上下文 已用 12% / 1M Tokens"


def test_format_context_usage_full_string():
    assert format_context_usage(118_729, 1_000_000) == CONTEXT_LINE_12


# ========== 配置开关 ==========

def _config_with(tmp_path, values: dict) -> Config:
    """用临时 yaml 构造 Config（不读真实 config.yaml）"""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(values, allow_unicode=True), encoding="utf-8")
    return Config(str(path))


def test_config_defaults(tmp_path):
    config = _config_with(tmp_path, {})
    assert config.context_monitor_enabled is True
    assert config.context_prompt_enabled is True
    assert DEFAULT_CONTEXT_WINDOW == 1_000_000
    assert config.context_window_tokens == DEFAULT_CONTEXT_WINDOW


def test_config_reads_yaml_keys(tmp_path):
    config = _config_with(tmp_path, {
        "context_monitor_enabled": False,
        "context_prompt_enabled": False,
        "context_window_tokens": 200_000,
    })
    assert config.context_monitor_enabled is False
    assert config.context_prompt_enabled is False
    assert config.context_window_tokens == 200_000


def test_config_window_accepts_numeric_string(tmp_path):
    config = _config_with(tmp_path, {"context_window_tokens": "200000"})
    assert config.context_window_tokens == 200_000


@pytest.mark.parametrize("bad", [0, -5, "abc", "", None, [1]])
def test_config_window_falls_back_on_invalid_value(tmp_path, bad):
    config = _config_with(tmp_path, {"context_window_tokens": bad})
    assert config.context_window_tokens == DEFAULT_CONTEXT_WINDOW


def test_config_work_notice_defaults(tmp_path):
    """不写 key：工作中途卡片默认开、间隔 30"""
    config = _config_with(tmp_path, {})
    assert config.work_notice_enabled is True
    assert config.work_notice_interval == 30
    assert DEFAULT_WORK_NOTICE_INTERVAL == 30


def test_config_work_notice_reads_yaml_keys(tmp_path):
    config = _config_with(tmp_path, {
        "work_notice_enabled": False,
        "work_notice_interval": 15,
    })
    assert config.work_notice_enabled is False
    assert config.work_notice_interval == 15


@pytest.mark.parametrize("bad", [0, -5, "abc", "", None, [1]])
def test_config_work_notice_interval_falls_back_on_invalid_value(tmp_path, bad):
    """非正数 / 非法值都回退 30"""
    config = _config_with(tmp_path, {"work_notice_interval": bad})
    assert config.work_notice_interval == DEFAULT_WORK_NOTICE_INTERVAL


@pytest.mark.parametrize("raw, expected", [("40", 40), (45.0, 45)])
def test_config_work_notice_interval_accepts_numeric_values(tmp_path, raw, expected):
    """数字字符串 / 浮点数都能读"""
    config = _config_with(tmp_path, {"work_notice_interval": raw})
    assert config.work_notice_interval == expected


# ========== 数据库读写 ==========

@pytest.fixture()
def queue(tmp_path):
    """临时库上的 MessageQueue（构造时自动跑迁移）"""
    return MessageQueue(str(tmp_path / "messages.db"))


def _make_session(queue, working_dir):
    """拿一个私聊会话的 session_key"""
    session_key, _, _, _ = queue.get_or_create_session(
        working_dir, channel_id=None, user_id=USER_ID, is_dm=True
    )
    return session_key


def _add_message(queue, content="你好") -> int:
    """往队列里塞一条私聊消息，返回 message_id"""
    message = Message(
        id=None,
        direction=MessageDirection.TO_CLAUDE.value,
        content=content,
        status=MessageStatus.PENDING.value,
        discord_channel_id=0,
        discord_message_id=0,
        discord_user_id=USER_ID,
        username=USERNAME,
        is_dm=True,
    )
    return queue.add_message(message)


def test_migration_adds_context_usage_columns(tmp_path):
    """新库自动迁移到 version 14，sessions / messages 表都有 context_usage 列"""
    db_path = tmp_path / "messages.db"
    MessageQueue(str(db_path))  # 构造即迁移
    conn = sqlite3.connect(str(db_path))
    try:
        version = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
        sessions_cols = [row[1] for row in conn.execute("PRAGMA table_info(sessions)")]
        messages_cols = [row[1] for row in conn.execute("PRAGMA table_info(messages)")]
    finally:
        conn.close()
    assert version >= 14
    assert "context_usage" in sessions_cols
    assert "context_usage" in messages_cols


def test_save_and_read_context_usage(tmp_path, queue):
    """save_context_usage 后会话级 / 消息级都能读回；再次保存是覆盖"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)

    assert queue.sessions.get_context_usage(session_key) is None
    assert queue.get_message_context_usage(message_id) is None

    queue.save_context_usage(session_key, message_id, 6000)
    assert queue.sessions.get_context_usage(session_key) == 6000
    assert queue.get_message_context_usage(message_id) == 6000

    queue.save_context_usage(session_key, message_id, 118729)
    assert queue.sessions.get_context_usage(session_key) == 118729
    assert queue.get_message_context_usage(message_id) == 118729


def test_update_context_usage_does_not_touch_last_used_at(tmp_path, queue):
    """记录用量不改 last_used_at（它只由 get_or_create_session 维护）"""
    session_key = _make_session(queue, str(tmp_path))
    frozen = "2000-01-01T00:00:00"
    conn = sqlite3.connect(queue.db_path)
    try:
        conn.execute("UPDATE sessions SET last_used_at = ? WHERE session_key = ?", (frozen, session_key))
        conn.commit()
    finally:
        conn.close()

    assert queue.sessions.update_context_usage(session_key, 4321) is True

    conn = sqlite3.connect(queue.db_path)
    try:
        row = conn.execute(
            "SELECT context_usage, last_used_at FROM sessions WHERE session_key = ?", (session_key,)
        ).fetchone()
    finally:
        conn.close()
    assert row == (4321, frozen)


def test_save_context_usage_ignores_non_positive_tokens(tmp_path, queue):
    """tokens <= 0 直接返回，不写库也不抛异常"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)

    for tokens in (0, -100, None):
        queue.save_context_usage(session_key, message_id, tokens)

    assert queue.sessions.get_context_usage(session_key) is None
    assert queue.get_message_context_usage(message_id) is None


def test_save_context_usage_tolerates_missing_rows(tmp_path, queue):
    """message_id 不存在 / session 在 sessions 表里没有记录（如临时会话）时都不抛异常"""
    session_key = _make_session(queue, str(tmp_path))

    queue.save_context_usage(session_key, 999999, 100)  # 消息不存在：会话级照常更新
    assert queue.sessions.get_context_usage(session_key) == 100
    assert queue.get_message_context_usage(999999) is None

    queue.save_context_usage("temp_123", None, 100)  # 临时会话没有记录：静默忽略
    assert queue.sessions.get_context_usage("temp_123") is None
    assert queue.sessions.update_context_usage("temp_123", 100) is False

    assert queue.get_message_context_usage(None) is None


def test_session_context_usage_logs_and_returns_false_on_error(queue, monkeypatch):
    """session_manager 读写出错：写日志、返回 False / None，不抛异常"""
    from shared import session_manager

    recorder = _Recorder()
    monkeypatch.setattr(session_manager, "log", recorder)

    def boom():
        raise RuntimeError("db boom")

    monkeypatch.setattr(queue.sessions, "_get_connection", boom)

    assert queue.sessions.update_context_usage("dm_1", 100) is False
    assert queue.sessions.get_context_usage("dm_1") is None
    assert any("更新上下文用量失败" in line and "db boom" in line for line in recorder.lines)
    assert any("读取上下文用量失败" in line for line in recorder.lines)


def test_save_context_usage_never_raises(tmp_path, queue, monkeypatch):
    """message_queue 层读写出错：只打 ⚠️ 日志，绝不抛异常"""
    from shared import message_queue as message_queue_module

    recorder = _Recorder()
    monkeypatch.setattr(message_queue_module, "log", recorder)
    monkeypatch.setattr(queue, "db_path", str(tmp_path / "no_such_dir" / "messages.db"))

    queue.save_context_usage(None, 1, 100)  # 库打不开
    queue.save_context_usage(None, 1, "abc")  # tokens 非数字
    assert queue.get_message_context_usage(1) is None

    assert sum("保存上下文用量失败" in line for line in recorder.lines) == 2
    assert any("读取消息上下文用量失败" in line for line in recorder.lines)


# ========== 提示词注入：_build_context_line ==========

def _make_worker(queue, tmp_path, **overrides) -> session_worker.SessionWorker:
    """构造 SessionWorker：配置用 SimpleNamespace（只给本功能用得到的字段），日志换成 Recorder"""
    values = {
        "context_prompt_enabled": True,
        "context_window_tokens": DEFAULT_CONTEXT_WINDOW,
        "stickers_path": str(tmp_path / "stickers"),
        "max_attempts": 1,
        "claude_timeout": 30,
        "claude_executable": sys.executable,
        "working_directory": str(tmp_path),
        "enable_message_splitting": False,
        "weixin_message_splitting_enabled": False,
    }
    values.update(overrides)
    worker = session_worker.SessionWorker(f"dm_{USER_ID}", types.SimpleNamespace(**values), queue)
    worker._log = _Recorder()
    return worker


def test_build_context_line_with_data(tmp_path, queue):
    session_key = _make_session(queue, str(tmp_path))
    queue.sessions.update_context_usage(session_key, 118729)

    line = _make_worker(queue, tmp_path)._build_context_line(session_key)

    assert line.startswith("[上下文用量]")
    assert line == "[上下文用量] 已用 12% / 1M Tokens"


def test_build_context_line_uses_configured_window(tmp_path, queue):
    session_key = _make_session(queue, str(tmp_path))
    queue.sessions.update_context_usage(session_key, 50_000)

    line = _make_worker(queue, tmp_path, context_window_tokens=200_000)._build_context_line(session_key)

    assert line == "[上下文用量] 已用 25% / 200K Tokens"


def test_build_context_line_without_data(tmp_path, queue):
    """新会话（还没统计过）/ 会话不存在 / 没有 session_key：都返回 None"""
    worker = _make_worker(queue, tmp_path)
    session_key = _make_session(queue, str(tmp_path))

    assert worker._build_context_line(session_key) is None
    assert worker._build_context_line("dm_999999") is None
    assert worker._build_context_line(None) is None
    assert worker._build_context_line("") is None


def test_build_context_line_never_raises(tmp_path):
    """取用量过程出错（这里是 message_queue 没有 sessions）：返回 None 并记日志，不影响正常调用"""
    worker = _make_worker(types.SimpleNamespace(), tmp_path)

    assert worker._build_context_line("dm_1") is None
    assert any("读取上下文用量失败" in line for line in worker._log.lines)


# ========== 端到端：真实 _call_claude_cli + 假 claude 脚本 ==========

# 假 claude 脚本：argv[1] 事件文件（每行一个 stream-json 事件）原样写到 stdout；
# argv[2] 退出码；argv[3] 输出完事件后先挂起多少秒（模拟还没跑完就被打断）；
# argv[4]/argv[5] 可选：前 split_at 行先写、sleep(gap) 后再写余下行（模拟两段分批到达）
FAKE_CLAUDE_SCRIPT = (
    "import sys, time\n"
    "events_path, exit_code, hang = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])\n"
    "split_at = int(sys.argv[4]) if len(sys.argv) > 4 else 0\n"
    "gap = float(sys.argv[5]) if len(sys.argv) > 5 else 0.0\n"
    "sys.stdout.reconfigure(encoding='utf-8')\n"
    "with open(events_path, 'r', encoding='utf-8') as fh:\n"
    "    lines = fh.readlines()\n"
    "if split_at:\n"
    "    sys.stdout.write(''.join(lines[:split_at]))\n"
    "    sys.stdout.flush()\n"
    "    time.sleep(gap)\n"
    "sys.stdout.write(''.join(lines[split_at:]))\n"
    "sys.stdout.flush()\n"
    "if hang > 0:\n"
    "    time.sleep(hang)\n"
    "sys.exit(exit_code)\n"
)

# input 100 + cache_creation 50 + cache_read 20 = 170（output 不计入）
USAGE_SMALL = {"input_tokens": 100, "cache_creation_input_tokens": 50, "cache_read_input_tokens": 20, "output_tokens": 10}
# input 1000 + cache_creation 2000 + cache_read 3000 = 6000
USAGE_LARGE = {"input_tokens": 1000, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 3000, "output_tokens": 500}
# 真实流里 assistant 事件自带的 usage 就是这个样子：全是 0（真实数字在同一次调用收尾的 message_delta 里）
USAGE_ZERO = {"input_tokens": 0, "output_tokens": 0}


def _init_event():
    return {"type": "system", "subtype": "init", "session_id": SESSION_ID}


def _assistant_event(message_id, content, usage):
    return {
        "type": "assistant",
        "message": {"id": message_id, "type": "message", "role": "assistant", "content": content, "usage": usage},
    }


def _delta_event(usage, parent_tool_use_id=None):
    """每次 API 调用收尾的 message_delta（开了 --include-partial-messages 才有）：真实的 usage 只在这里"""
    return {
        "type": "stream_event",
        "event": {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage},
        "parent_tool_use_id": parent_tool_use_id,
    }


def _ask_assistant_event():
    """含 AskUserQuestion 工具调用的 assistant 事件（bridge 拦截就认它）

    usage 是全 0 的形状（真实数字在收尾的 message_delta 里），拦截时不能靠它取用量。
    """
    return _assistant_event(
        "msg_ask",
        [{
            "type": "tool_use",
            "id": "toolu_ask",
            "name": "AskUserQuestion",
            "input": {
                "questions": [{
                    "question": "选 A 还是 B？",
                    "header": "选择",
                    "options": [{"label": "A"}, {"label": "B"}],
                    "multiSelect": False,
                }],
            },
        }],
        USAGE_ZERO,
    )


def _three_assistant_events():
    """init + 第一次调用（text / tool_use 两个事件 + 收尾的 message_delta）+ 第二次调用（用量更大）

    模拟真实流的形状：assistant 事件自带的 usage 全是 0，真实用量在同一次调用收尾的 message_delta 里。
    """
    return [
        _init_event(),
        _assistant_event("msg_1", [{"type": "text", "text": "先看看文件"}], USAGE_ZERO),
        _assistant_event("msg_1", [{"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "a.txt"}}], USAGE_ZERO),
        _delta_event(USAGE_SMALL),
        _assistant_event("msg_2", [{"type": "text", "text": "看完了"}], USAGE_ZERO),
        _delta_event(USAGE_LARGE),
    ]


def _run_call_cli(monkeypatch, tmp_path, worker, events, *, exit_code=0, hang=0.0, split_at=0, gap=0.0, **call_kwargs):
    """用真实的 SessionWorker._call_claude_cli 跑一次，把"claude 可执行文件"换成一个假脚本进程

    create_subprocess_exec 包一层：命令行最前面插上假脚本及其参数，bridge 拼的参数原样保留在后面。
    split_at/gap 传给假脚本做分两段写流（模拟 assistant 事件先到、message_delta 后到）。
    返回 (往外抛的错误文本或 None, 响应文本或 None, bridge 实际传给 claude 的 prompt 列表)。
    """
    script_path = tmp_path / "fake_claude.py"
    script_path.write_text(FAKE_CLAUDE_SCRIPT, encoding="utf-8")
    events_path = tmp_path / "events.jsonl"
    events_path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

    real_spawn = asyncio.create_subprocess_exec
    spawned = []
    prompts = []

    async def fake_spawn(executable, *args, **kwargs):
        assert executable == sys.executable and "--output-format" in args and "stream-json" in args
        # 不开这个开关流里就没有 message_delta，用量取不到
        assert "--include-partial-messages" in args
        prompts.append(args[-1])  # bridge 把 prompt 放在最后一个位置参数
        process = await real_spawn(
            sys.executable, str(script_path), str(events_path), str(exit_code), str(hang),
            str(split_at), str(gap), *args, **kwargs
        )
        spawned.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

    async def scenario():
        error = None
        response = None
        try:
            response = await worker._call_claude_cli(
                prompt=PROMPT,
                session_id=SESSION_ID,
                session_created=True,
                working_dir=str(tmp_path),
                username=USERNAME,
                user_id=USER_ID,
                is_dm=True,
                **call_kwargs,
            )
        except Exception as e:  # 测试要拿到 bridge 往外抛的错误文本
            error = str(e)
        # _call_claude_cli 没收掉的进程（比如被模拟成打断失败的）由测试自己收掉，不留到事件循环关闭之后
        for process in spawned:
            if process.returncode is None:
                process.kill()
            await process.wait()
        return error, response

    error, response = asyncio.run(scenario())
    return error, response, prompts


def test_call_cli_stores_last_usage_not_sum(tmp_path, queue, monkeypatch):
    """流里多次 API 调用：落库的是最后一次调用收尾 message_delta 的 input+cache_creation+cache_read

    不是累加，也不看 assistant 事件里全为 0 的 usage。
    """
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    worker = _make_worker(queue, tmp_path)

    error, response, prompts = _run_call_cli(
        monkeypatch, tmp_path, worker, _three_assistant_events(), session_key=session_key, message_id=message_id
    )

    assert error is None
    assert response == "先看看文件\n看完了"
    assert queue.sessions.get_context_usage(session_key) == 6000  # 不是 170（第一条）也不是 6340（累加）
    assert queue.get_message_context_usage(message_id) == 6000
    # 调用前库里没有用量：本轮不注入（本轮的用量要等这次调用结束才落库）
    assert prompts == [f"{USERNAME}（{USER_ID}）在 Discord 私聊中说：{PROMPT}"]


def test_call_cli_saves_usage_live_on_each_delta(tmp_path, queue, monkeypatch):
    """每次 message_delta 都实时落库（供工作中途的查询卡片读当前值），finally 里再落最终值

    3 次 delta（170 → 170 → 6000）+ finally 1 次 = 4 次 save_context_usage，最终库值 6000。
    """
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    worker = _make_worker(queue, tmp_path)

    real_save = queue.save_context_usage
    calls = []

    def recording_save(sk, mid, tokens):
        calls.append((sk, mid, tokens))
        real_save(sk, mid, tokens)

    monkeypatch.setattr(queue, "save_context_usage", recording_save)

    events = [
        _init_event(),
        _assistant_event("msg_1", [{"type": "text", "text": "先看看文件"}], USAGE_ZERO),
        _delta_event(USAGE_SMALL),  # 实时落库 170
        _assistant_event("msg_2", [{"type": "text", "text": "还在看"}], USAGE_ZERO),
        _delta_event(USAGE_SMALL),  # 实时落库 170（覆盖）
        _assistant_event("msg_3", [{"type": "text", "text": "看完了"}], USAGE_ZERO),
        _delta_event(USAGE_LARGE),  # 实时落库 6000
    ]

    error, response, _ = _run_call_cli(
        monkeypatch, tmp_path, worker, events, session_key=session_key, message_id=message_id
    )

    assert error is None
    assert response == "先看看文件\n还在看\n看完了"
    assert len(calls) == 4  # 3 次实时 + 1 次 finally
    assert [tokens for _, _, tokens in calls] == [170, 170, 6000, 6000]
    assert calls[-1] == (session_key, message_id, 6000)
    assert queue.sessions.get_context_usage(session_key) == 6000
    assert queue.get_message_context_usage(message_id) == 6000


def test_call_cli_ignores_subagent_usage(tmp_path, queue, monkeypatch):
    """子代理（Agent 工具）的事件带 parent_tool_use_id，排在最后也不记：落库的是主线程最后一次调用的 usage"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    worker = _make_worker(queue, tmp_path)

    subagent_events = [
        {**_assistant_event("msg_sub_1", [{"type": "text", "text": "子代理在想"}], USAGE_ZERO),
         "parent_tool_use_id": "toolu_agent"},
        {**_assistant_event("msg_sub_2", [{"type": "tool_use", "id": "toolu_x", "name": "Read", "input": {}}], USAGE_ZERO),
         "parent_tool_use_id": "toolu_agent"},
        _delta_event(USAGE_LARGE, parent_tool_use_id="toolu_agent"),
    ]
    events = [
        _init_event(),
        _assistant_event("msg_1", [{"type": "text", "text": "派个子代理"}], USAGE_ZERO),
        {**_assistant_event("msg_1", [{"type": "tool_use", "id": "toolu_agent", "name": "Agent", "input": {}}], USAGE_ZERO),
         "parent_tool_use_id": None},  # 主线程事件的 parent_tool_use_id 为 null，照常处理
        _delta_event(USAGE_SMALL, parent_tool_use_id=None),
        *subagent_events,
    ]

    error, _, _ = _run_call_cli(
        monkeypatch, tmp_path, worker, events, session_key=session_key, message_id=message_id
    )

    assert error is None
    assert queue.sessions.get_context_usage(session_key) == 170  # 不是子代理的 6000
    assert queue.get_message_context_usage(message_id) == 170


def test_call_cli_ignores_unusable_usage(tmp_path, queue, monkeypatch):
    """message_delta 的 usage 没有输入类字段（算出来是 0）时不覆盖已有的有效值；其余 stream_event 一律忽略"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    worker = _make_worker(queue, tmp_path)

    events = [
        _init_event(),
        _assistant_event("msg_1", [{"type": "text", "text": "好"}], USAGE_LARGE),  # assistant 自带的 usage 不看
        _delta_event(USAGE_SMALL),
        {"type": "stream_event", "event": {"type": "message_start", "message": {"usage": USAGE_LARGE}},
         "parent_tool_use_id": None},
        _delta_event({"output_tokens": 500}),  # 只有输出：算 0，不覆盖
        {"type": "stream_event", "event": {"usage": USAGE_LARGE}},  # 没有 event.type
    ]

    error, _, _ = _run_call_cli(
        monkeypatch, tmp_path, worker, events, session_key=session_key, message_id=message_id
    )

    assert error is None
    assert queue.sessions.get_context_usage(session_key) == 170
    assert queue.get_message_context_usage(message_id) == 170


def test_call_cli_no_usage_when_stream_has_no_delta(tmp_path, queue, monkeypatch):
    """流里没有 message_delta（比如没开 --include-partial-messages）：不落库，也不报错"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    worker = _make_worker(queue, tmp_path)

    events = [_init_event(), _assistant_event("msg_1", [{"type": "text", "text": "好"}], USAGE_ZERO)]

    error, response, _ = _run_call_cli(
        monkeypatch, tmp_path, worker, events, session_key=session_key, message_id=message_id
    )

    assert error is None
    assert response == "好"
    assert queue.sessions.get_context_usage(session_key) is None
    assert queue.get_message_context_usage(message_id) is None


def test_call_cli_ask_interception_saves_delta_usage(tmp_path, queue, monkeypatch):
    """AskUserQuestion 拦截后要等本轮 message_delta 到达再杀进程，用量照常落库

    真实流里 assistant 事件按 block 逐个提前发出，触发拦截时收尾的 message_delta 往往还在后面
    （真实探针实测）。两段分批写入模拟这个顺序：立即退出就会漏记上下文用量（消息结尾只剩额度卡片）。
    """
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    worker = _make_worker(queue, tmp_path)

    events = [
        _init_event(),
        _ask_assistant_event(),
        _delta_event(USAGE_SMALL),  # 拦截信号已设置后才能到达的 delta（gap 后写入）
    ]

    error, response, _ = _run_call_cli(
        monkeypatch, tmp_path, worker, events,
        session_key=session_key, message_id=message_id,
        split_at=2, gap=0.5, hang=30.0,  # 写完 ask 事件先停 0.5s 再写 delta，然后挂起等 bridge 杀
    )

    assert error is None
    assert response is None  # 被拦截：没有响应文本
    assert worker._pending_ask_payload is not None  # 拦截信号已交给 _process_message
    assert worker._pending_ask_payload["questions"][0]["header"] == "选择"
    assert queue.get_message_context_usage(message_id) == 170
    assert queue.sessions.get_context_usage(session_key) == 170


def test_call_cli_ask_interception_deadline_when_no_delta(tmp_path, queue, monkeypatch):
    """拦截后 message_delta 一直不来（流卡死）：3 秒兜底退出杀进程，不挂死、不报错、不留用量"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    worker = _make_worker(queue, tmp_path)

    events = [_init_event(), _ask_assistant_event()]

    error, response, _ = _run_call_cli(
        monkeypatch, tmp_path, worker, events,
        session_key=session_key, message_id=message_id, hang=30.0,
    )

    assert error is None
    assert response is None
    assert worker._pending_ask_payload is not None
    assert queue.get_message_context_usage(message_id) is None
    assert queue.sessions.get_context_usage(session_key) is None


def test_call_cli_injects_context_line_when_enabled(tmp_path, queue, monkeypatch):
    """开关开 + 上一轮有用量：用量行拼在 prompt 最前面，空行隔开"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    queue.sessions.update_context_usage(session_key, 118729)
    worker = _make_worker(queue, tmp_path, context_prompt_enabled=True)

    _, _, prompts = _run_call_cli(
        monkeypatch, tmp_path, worker, _three_assistant_events(), session_key=session_key, message_id=message_id
    )

    assert len(prompts) == 1
    assert prompts[0].startswith("[上下文用量] 已用 12% / 1M Tokens\n\n")
    assert prompts[0].endswith(f"{USERNAME}（{USER_ID}）在 Discord 私聊中说：{PROMPT}")


def test_call_cli_no_injection_when_prompt_disabled(tmp_path, queue, monkeypatch):
    """context_prompt_enabled=False：库里有用量也不注入"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    queue.sessions.update_context_usage(session_key, 118729)
    worker = _make_worker(queue, tmp_path, context_prompt_enabled=False)

    _, _, prompts = _run_call_cli(
        monkeypatch, tmp_path, worker, _three_assistant_events(), session_key=session_key, message_id=message_id
    )

    assert prompts == [f"{USERNAME}（{USER_ID}）在 Discord 私聊中说：{PROMPT}"]


def test_call_cli_no_injection_for_system_tag(tmp_path, queue, monkeypatch):
    """系统注入消息：有用量也不注入，prompt 原样不动"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    queue.sessions.update_context_usage(session_key, 118729)
    worker = _make_worker(queue, tmp_path)

    _, _, prompts = _run_call_cli(
        monkeypatch, tmp_path, worker, _three_assistant_events(),
        session_key=session_key, message_id=message_id, message_tag=MessageTag.SYSTEM.value,
    )

    assert prompts == [PROMPT]


def test_call_cli_records_usage_when_claude_fails(tmp_path, queue, monkeypatch):
    """claude 返回错误码：异常照常往外抛，但已经发生的调用占用过的上下文照样落库"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    worker = _make_worker(queue, tmp_path)

    error, response, _ = _run_call_cli(
        monkeypatch, tmp_path, worker, _three_assistant_events(), exit_code=3,
        session_key=session_key, message_id=message_id,
    )

    assert response is None
    assert error == "经过 1 次调用尝试后仍然失败: Claude Code 返回错误码 3"
    assert queue.sessions.get_context_usage(session_key) == 6000
    assert queue.get_message_context_usage(message_id) == 6000


def test_call_cli_records_usage_when_aborted(tmp_path, queue, monkeypatch):
    """被打断：进程被杀、消息标记 aborted，但打断前已经收到的 usage 照样落库"""
    session_key = _make_session(queue, str(tmp_path))
    message_id = _add_message(queue)
    worker = _make_worker(queue, tmp_path)

    # 假脚本一次性输出 assistant 事件和收尾的 message_delta 后长眠；等序列落库（说明 usage 也已收到）后再"按下中止"
    real_is_aborting = queue.is_aborting

    def abort_once_streamed(message_id):
        if queue.get_message_sequences_stats(message_id)["total"] > 0:
            return True
        return real_is_aborting(message_id)

    monkeypatch.setattr(queue, "is_aborting", abort_once_streamed)
    events = [
        _init_event(),
        _assistant_event("msg_1", [{"type": "text", "text": "先看看文件"}], USAGE_ZERO),
        _delta_event(USAGE_SMALL),
    ]

    error, response, _ = _run_call_cli(
        monkeypatch, tmp_path, worker, events, hang=60, session_key=session_key, message_id=message_id
    )

    assert error is None
    assert response == "先看看文件"
    assert queue.is_message_aborted(message_id) is True
    assert queue.sessions.get_context_usage(session_key) == 170
    assert queue.get_message_context_usage(message_id) == 170


# ========== Discord 尾巴：_send_quota_notice 先上下文用量后智谱额度 ==========

class _FakeChannel:
    """记录 channel.send 内容的假 Discord 频道"""

    def __init__(self):
        self.sent = []
        self.embeds = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)
        if kwargs.get("embed"):
            self.embeds.append(kwargs["embed"])


class _QueueStub:
    """只带尾巴发送用得到的方法的假消息队列"""

    def __init__(self, usage=None, aborted=False):
        self.usage = usage
        self.aborted = aborted

    def is_message_aborted(self, message_id):
        return self.aborted

    def get_message_context_usage(self, message_id):
        return self.usage


def _discord_sender(monkeypatch, *, usage=None, aborted=False, context_enabled=True, quota_enabled=True,
                    quota_entries=(QUOTA_ENTRY,), work_notice_enabled=True, work_notice_interval=30):
    """_send_quota_notice / _send_work_notice 的最小运行环境：假 config / 假队列，额度查询换成假函数（不发网络请求）

    sender 同时混入 DiscordCommandsMixin，走真实的 _build_context_embed / _build_quota_embed embed 构建。
    返回 (sender, 额度接口调用记录, 模块日志记录器)
    """
    from bot.discord import discord_sequence_sender as module

    recorder = _Recorder()
    monkeypatch.setattr(module, "log", recorder)

    fetch_calls = []

    def fake_fetch():  # 真实的 fetch_quota_summary 是同步函数（生产代码经 asyncio.to_thread 调用）
        fetch_calls.append(1)
        return list(quota_entries) if quota_entries else None

    monkeypatch.setattr(module, "fetch_quota_summary", fake_fetch)

    class _Sender(module.DiscordSequenceSenderMixin, DiscordCommandsMixin):
        pass

    sender = _Sender()
    sender.config = types.SimpleNamespace(
        context_monitor_enabled=context_enabled,
        quota_monitor_enabled=quota_enabled,
        context_window_tokens=DEFAULT_CONTEXT_WINDOW,
        work_notice_enabled=work_notice_enabled,
        work_notice_interval=work_notice_interval,
    )
    sender.message_queue = _QueueStub(usage=usage, aborted=aborted)
    return sender, fetch_calls, recorder


def test_discord_notice_sends_context_then_quota(monkeypatch):
    """两个开关都开：先发上下文用量（单条代码块），再发智谱额度"""
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729)
    channel = _FakeChannel()

    asyncio.run(sender._send_quota_notice(channel, message_id=1))

    assert channel.sent == [f"```\n{CONTEXT_LINE_12}\n```", f"```\n{QUOTA_ENTRY}\n```"]
    assert fetch_calls == [1]


def test_discord_notice_context_only(monkeypatch):
    """只开上下文用量：不发智谱额度，也不去查额度接口"""
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729, quota_enabled=False)
    channel = _FakeChannel()

    asyncio.run(sender._send_quota_notice(channel, message_id=1))

    assert channel.sent == [f"```\n{CONTEXT_LINE_12}\n```"]
    assert fetch_calls == []


def test_discord_notice_quota_only(monkeypatch):
    """只开智谱额度：行为与改动前一致"""
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729, context_enabled=False)
    channel = _FakeChannel()

    asyncio.run(sender._send_quota_notice(channel, message_id=1))

    assert channel.sent == [f"```\n{QUOTA_ENTRY}\n```"]
    assert fetch_calls == [1]


def test_discord_notice_both_disabled(monkeypatch):
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729, context_enabled=False, quota_enabled=False)
    channel = _FakeChannel()

    asyncio.run(sender._send_quota_notice(channel, message_id=1))

    assert channel.sent == []
    assert fetch_calls == []


def test_discord_notice_without_usage_still_sends_quota(monkeypatch):
    """库里还没有这条消息的用量（或没传 message_id）：跳过上下文用量，智谱额度照发"""
    sender, _, _ = _discord_sender(monkeypatch, usage=None)
    channel = _FakeChannel()

    asyncio.run(sender._send_quota_notice(channel, message_id=1))
    asyncio.run(sender._send_quota_notice(channel))  # message_id=None

    assert channel.sent == [f"```\n{QUOTA_ENTRY}\n```", f"```\n{QUOTA_ENTRY}\n```"]


def test_discord_notice_skips_aborted_message(monkeypatch):
    """被打断的消息：两种提示都不发"""
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729, aborted=True)
    channel = _FakeChannel()

    asyncio.run(sender._send_quota_notice(channel, message_id=1))

    assert channel.sent == []
    assert fetch_calls == []


def test_discord_notice_skips_without_channel(monkeypatch):
    """没有 channel 引用：什么都不发"""
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729)

    asyncio.run(sender._send_quota_notice(None, message_id=1))

    assert fetch_calls == []


def test_discord_notice_never_raises(monkeypatch):
    """读用量出错：被外层 try/except 兜住，只打日志"""
    sender, _, recorder = _discord_sender(monkeypatch, usage=118729)

    def boom(message_id):
        raise RuntimeError("db boom")

    sender.message_queue.get_message_context_usage = boom
    channel = _FakeChannel()

    asyncio.run(sender._send_quota_notice(channel, message_id=1))

    assert channel.sent == []
    assert any("额度提示发送失败" in line and "db boom" in line for line in recorder.lines)


# ========== 工作中途查询卡片：_send_work_notice 先上下文用量后智谱额度（embed 样式同 /context 和 /quota） ==========

CONTEXT_EMBED_TITLE = "🧠 上下文用量查询"
QUOTA_EMBED_TITLE = "🔋 剩余额度查询"


def test_discord_work_notice_sends_context_then_quota(monkeypatch):
    """usage 有值、额度有值：先发上下文用量 embed，再发智谱额度 embed"""
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729)
    channel = _FakeChannel()

    asyncio.run(sender._send_work_notice(channel, message_id=1))

    assert [e.title for e in channel.embeds] == [CONTEXT_EMBED_TITLE, QUOTA_EMBED_TITLE]
    assert channel.embeds[0].description == "`▓░░░░░░░░░` 上下文 已用 12% / 1M Tokens"
    assert channel.embeds[0].color == discord.Color.green()
    assert channel.embeds[1].description == "**5小时**\n`▓░░░░░░░░░` 已用 12% / 08:00 重置"
    assert fetch_calls == [1]


def test_discord_work_notice_skips_context_without_usage(monkeypatch):
    """库里还没有这条消息的实时用量：只发智谱额度那一张"""
    sender, _, _ = _discord_sender(monkeypatch, usage=None)
    channel = _FakeChannel()

    asyncio.run(sender._send_work_notice(channel, message_id=1))

    assert [e.title for e in channel.embeds] == [QUOTA_EMBED_TITLE]


def test_discord_work_notice_skips_quota_when_fetch_fails(monkeypatch):
    """工作中途查不到额度：不发红色失败卡片，只发上下文用量"""
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729, quota_entries=())
    channel = _FakeChannel()

    asyncio.run(sender._send_work_notice(channel, message_id=1))

    assert [e.title for e in channel.embeds] == [CONTEXT_EMBED_TITLE]
    assert fetch_calls == [1]


def test_discord_work_notice_respects_switches(monkeypatch):
    # 两个开关都关：什么都不发，也不去查额度接口
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729, context_enabled=False, quota_enabled=False)
    channel = _FakeChannel()

    asyncio.run(sender._send_work_notice(channel, message_id=1))

    assert channel.embeds == []
    assert fetch_calls == []

    # 只开 context：只发上下文用量
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729, quota_enabled=False)
    channel = _FakeChannel()

    asyncio.run(sender._send_work_notice(channel, message_id=1))

    assert [e.title for e in channel.embeds] == [CONTEXT_EMBED_TITLE]
    assert fetch_calls == []


def test_discord_work_notice_skips_aborted_message(monkeypatch):
    """被打断的消息：两种卡片都不发"""
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729, aborted=True)
    channel = _FakeChannel()

    asyncio.run(sender._send_work_notice(channel, message_id=1))

    assert channel.embeds == []
    assert fetch_calls == []


def test_discord_work_notice_skips_without_channel(monkeypatch):
    """没有 channel 引用：什么都不发"""
    sender, fetch_calls, _ = _discord_sender(monkeypatch, usage=118729)

    asyncio.run(sender._send_work_notice(None, message_id=1))

    assert fetch_calls == []


def test_discord_work_notice_never_raises(monkeypatch):
    """读实时用量出错：被外层 try/except 兜住，只打日志"""
    sender, _, recorder = _discord_sender(monkeypatch, usage=118729)

    def boom(message_id):
        raise RuntimeError("db boom")

    sender.message_queue.get_message_context_usage = boom
    channel = _FakeChannel()

    asyncio.run(sender._send_work_notice(channel, message_id=1))

    assert channel.embeds == []
    assert any("工作中途查询卡片发送失败" in line and "db boom" in line for line in recorder.lines)


# ========== 计数触发：跑真实的 check_message_sequences 循环 ==========

class _SequenceQueueStub:
    """check_message_sequences 的假队列：一条消息 + total 条 text 序列，逐条吐出，发完即完成"""

    def __init__(self, total, usage=118729):
        self.total = total
        self.usage = usage
        self.sequences = [
            {"id": i + 1, "sequence_index": i, "item_type": "text", "item_data": {"text": f"段落 {i + 1}"}}
            for i in range(total)
        ]
        self.sent_ids = []
        self.message = {
            "id": 1, "discord_channel_id": 555, "discord_user_id": USER_ID,
            "is_dm": False, "username": USERNAME,
        }

    def get_messages_with_pending_sequences(self, channel_type, limit=1):
        return [self.message] if len(self.sent_ids) < self.total else []

    def get_pending_message_sequences(self, message_id, limit=1):
        pending = [s for s in self.sequences if s["id"] not in self.sent_ids]
        return pending[:limit]

    def get_message_sequences_stats(self, message_id):
        sent = len(self.sent_ids)
        return {"total": self.total, "pending": self.total - sent, "sent": sent}

    def is_ai_response_complete(self, message_id):
        return len(self.sent_ids) >= self.total

    def mark_sequence_sent(self, seq_id):
        self.sent_ids.append(seq_id)

    def is_message_aborted(self, message_id):
        return False

    def get_message_context_usage(self, message_id):
        return self.usage

    def save_tool_use_message_ref(self, *args, **kwargs):
        pass

    def cleanup_message_sequences(self, message_id):
        pass

    def update_status(self, message_id, status, **kwargs):
        pass


def _loop_sender(monkeypatch, total, *, work_notice_enabled=True, work_notice_interval=30, queue=None):
    """真实 check_message_sequences 的最小运行环境：纯 mixin 实例 + 打桩的 Client 方法，_send_work_notice 换成记录器"""
    from bot.discord import discord_sequence_sender as module

    monkeypatch.setattr(module, "log", _Recorder())

    if queue is None:
        queue = _SequenceQueueStub(total)
    sender = module.DiscordSequenceSenderMixin()
    sender.message_queue = queue
    sender.pending_messages = {}
    sender.config = types.SimpleNamespace(
        queue_send_interval=0,
        work_notice_enabled=work_notice_enabled,
        work_notice_interval=work_notice_interval,
    )
    sender._closed = False
    channel = _FakeChannel()

    async def wait_until_ready():
        pass

    def is_closed():
        return sender._closed

    def get_channel(channel_id):
        return channel

    async def _maintain_typing_indicator(ch):
        pass

    async def _send_long_message(ch, text):
        pass

    async def _send_quota_notice(ch, message_id=None):
        pass

    def stop_typing_indicator(message_id):
        sender._closed = True  # 完成流程走完后让循环退出

    work_notices = []

    async def record_work_notice(ch, message_id=None):
        # 触发瞬间的已发序列快照（message_id 是数据库消息 id，恒为 1，区分不了第几次触发）
        work_notices.append((ch, message_id, list(queue.sent_ids)))

    sender.wait_until_ready = wait_until_ready
    sender.is_closed = is_closed
    sender.get_channel = get_channel
    sender._maintain_typing_indicator = _maintain_typing_indicator
    sender._send_long_message = _send_long_message
    sender._send_quota_notice = _send_quota_notice
    sender.stop_typing_indicator = stop_typing_indicator
    sender._send_work_notice = record_work_notice
    return sender, queue, channel, work_notices


def test_check_message_sequences_triggers_work_notice_every_interval(monkeypatch):
    """发 65 条 text、interval=30：恰好在第 30、60 条实际发出后各插一次卡片，末尾 AI 已完成时不重复发"""
    sender, queue, channel, work_notices = _loop_sender(monkeypatch, total=65, work_notice_interval=30)

    asyncio.run(sender.check_message_sequences())

    assert queue.sent_ids == list(range(1, 66))
    assert [snapshot for _, _, snapshot in work_notices] == [list(range(1, 31)), list(range(1, 61))]
    assert all(ch is channel for ch, _, _ in work_notices)


def test_check_message_sequences_work_notice_disabled(monkeypatch):
    """开关关：全量发送但一次卡片都不插"""
    sender, queue, _, work_notices = _loop_sender(monkeypatch, total=65, work_notice_enabled=False)

    asyncio.run(sender.check_message_sequences())

    assert work_notices == []
    assert queue.sent_ids == list(range(1, 66))


def test_check_message_sequences_no_notice_below_interval(monkeypatch):
    """只发 29 条、interval=30：不到间隔，全程不插卡片"""
    sender, queue, _, work_notices = _loop_sender(monkeypatch, total=29, work_notice_interval=30)

    asyncio.run(sender.check_message_sequences())

    assert work_notices == []
    assert queue.sent_ids == list(range(1, 30))


# ========== AskUserQuestion 让位：提问卡片未发出时，结尾上下文/额度提示等卡片发出后再发 ==========

class _AskAwareQueueStub(_SequenceQueueStub):
    """在序列队列基础上补充 AskUserQuestion 挂起相关方法

    ask_message_id=None 表示没有挂起的提问；flip_after=N 表示 list_pending_asks 被第 N 次
    调用后视为提问卡片已发出（模拟 check_pending_asks_loop 的独立轮询在等待期间发出卡片）
    """

    def __init__(self, total, *, ask_message_id=1, flip_after=None):
        super().__init__(total)
        self.ask_message_id = ask_message_id
        self.ask_calls = 0
        self.flip_after = flip_after
        self.ask_view_message_id = None

    def list_pending_asks(self):
        self.ask_calls += 1
        if self.ask_message_id is None:
            return []
        if self.flip_after is not None and self.ask_calls >= self.flip_after:
            self.ask_view_message_id = 999  # 提问卡片此刻发出
        return [{"session_key": "discord:555:1", "pending_ask": {"message_id": self.ask_message_id, "questions": []}}]

    def get_ask_view_message_id(self, session_key):
        return self.ask_view_message_id


def _ask_guard_sender(monkeypatch, *, pending_ask=None, view_id=None):
    """_quota_notice_wait_for_ask 的最小环境：pending_ask 为 1 号消息的挂起提问（None=无挂起）"""
    from bot.discord import discord_sequence_sender as module

    recorder = _Recorder()
    monkeypatch.setattr(module, "log", recorder)

    sender = module.DiscordSequenceSenderMixin()
    sender.message_queue = types.SimpleNamespace(
        list_pending_asks=lambda: [{"session_key": "discord:555:1", "pending_ask": pending_ask}] if pending_ask else [],
        get_ask_view_message_id=lambda session_key: view_id,
    )
    sender.pending_messages = {1: {"channel": None}}
    return sender, recorder


def test_ask_guard_waits_when_card_not_sent(monkeypatch):
    """挂起提问存在且卡片未发出：返回 True 让位，并记录 8 秒兜底截止时刻"""
    sender, recorder = _ask_guard_sender(monkeypatch, pending_ask={"message_id": 1, "questions": []}, view_id=None)

    assert sender._quota_notice_wait_for_ask(1) is True
    assert sender.pending_messages[1]["ask_notice_deadline"] > 0
    assert any("让位等待" in line for line in recorder.lines)


def test_ask_guard_passes_once_card_sent(monkeypatch):
    """提问卡片已发出（ask_view_message_id 落库）：返回 False，提示照发"""
    sender, _ = _ask_guard_sender(monkeypatch, pending_ask={"message_id": 1, "questions": []}, view_id=999)

    assert sender._quota_notice_wait_for_ask(1) is False


def test_ask_guard_ignores_other_messages_ask(monkeypatch):
    """挂起提问属于别的消息：不阻塞当前消息的提示"""
    sender, _ = _ask_guard_sender(monkeypatch, pending_ask={"message_id": 2, "questions": []}, view_id=None)

    assert sender._quota_notice_wait_for_ask(1) is False


def test_ask_guard_passes_without_pending_ask(monkeypatch):
    """没有挂起的提问：提示照发"""
    sender, _ = _ask_guard_sender(monkeypatch, pending_ask=None)

    assert sender._quota_notice_wait_for_ask(1) is False


def test_ask_guard_passes_after_deadline(monkeypatch):
    """超过 8 秒卡片仍未发出：放行，提示不至于永久卡住"""
    sender, _ = _ask_guard_sender(monkeypatch, pending_ask={"message_id": 1, "questions": []}, view_id=None)
    sender.pending_messages[1]["ask_notice_deadline"] = time.monotonic() - 0.1

    assert sender._quota_notice_wait_for_ask(1) is False


def test_ask_guard_never_raises(monkeypatch):
    """队列查询出错：吞掉异常返回 False，提示照发"""
    from bot.discord import discord_sequence_sender as module

    recorder = _Recorder()
    monkeypatch.setattr(module, "log", recorder)

    sender = module.DiscordSequenceSenderMixin()

    def boom():
        raise RuntimeError("db boom")

    sender.message_queue = types.SimpleNamespace(list_pending_asks=boom, get_ask_view_message_id=lambda k: None)
    sender.pending_messages = {}

    assert sender._quota_notice_wait_for_ask(1) is False
    assert any("顺序检查失败" in line and "db boom" in line for line in recorder.lines)


def test_check_message_sequences_defers_quota_notice_until_ask_card_sent(monkeypatch):
    """AskUserQuestion 挂起且提问卡片未发出：结尾提示让位等待，卡片发出后才发（且只发一次）"""
    queue = _AskAwareQueueStub(total=2, flip_after=3)
    sender, _, channel, _ = _loop_sender(monkeypatch, total=2, work_notice_enabled=False, queue=queue)

    quota_calls = []

    async def record_quota_notice(ch, message_id=None):
        quota_calls.append(message_id)

    sender._send_quota_notice = record_quota_notice

    asyncio.run(sender.check_message_sequences())

    assert queue.sent_ids == [1, 2]
    assert queue.ask_view_message_id == 999  # 提问卡片在等待期间被"发出"
    assert quota_calls == [1]  # 结尾提示只发一次，且发生在卡片发出之后


def test_check_message_sequences_quota_notice_not_blocked_without_ask(monkeypatch):
    """没有 AskUserQuestion 挂起：结尾提示不被阻塞，照常发出"""
    queue = _AskAwareQueueStub(total=2, ask_message_id=None)
    sender, _, channel, _ = _loop_sender(monkeypatch, total=2, work_notice_enabled=False, queue=queue)

    quota_calls = []

    async def record_quota_notice(ch, message_id=None):
        quota_calls.append(message_id)

    sender._send_quota_notice = record_quota_notice

    asyncio.run(sender.check_message_sequences())

    assert queue.sent_ids == [1, 2]
    assert quota_calls == [1]


# ========== 微信尾巴：最后一条 text 的顺序是 正文 → 上下文用量 → 智谱额度 ==========

class _FakeWeixinClient:
    """记录 send_message 文本的假微信客户端"""

    def __init__(self):
        self.sent = []

    async def send_message(self, to_user_id=None, text=None, context_token=None):
        self.sent.append(text)


class _WeixinQueueStub:
    """只带 check_message_sequences 用得到的方法的假消息队列：一条消息、一条 text 序列（发完即完成）"""

    def __init__(self, usage=None):
        self.usage = usage
        self.sequences = [{"id": 7, "sequence_index": 0, "item_type": "text", "item_data": {"text": "这是正文"}}]
        self.messages = [{
            "id": 1, "discord_channel_id": 0, "discord_user_id": USER_ID, "is_dm": True,
            "channel_type": "weixin", "username": USERNAME, "context_token": "ctx-token",
        }]

    def get_messages_with_pending_sequences(self, channel_type, limit=1):
        return self.messages if self.sequences else []

    def get_pending_message_sequences(self, message_id, limit=1):
        return self.sequences

    def get_message_sequences_stats(self, message_id):
        return {"total": 1, "pending": 0, "sent": 1}

    def get_pending_tool_use_results(self):
        return []

    def is_ai_response_complete(self, message_id):
        return True

    def is_last_text_sequence(self, message_id, seq_id):
        return True

    def get_message_context_usage(self, message_id):
        return self.usage

    def incr_weixin_quota(self, username, token):
        return 1

    def mark_sequence_sent(self, seq_id):
        self.sequences = []

    def cleanup_message_sequences(self, message_id):
        pass

    def update_status(self, message_id, status, **kwargs):
        pass


def _weixin_sender(monkeypatch, *, usage=None, context_enabled=True, quota_enabled=True, quota_entries=(QUOTA_ENTRY,)):
    """check_message_sequences 的最小运行环境：假队列 / 假客户端，额度查询换成假函数"""
    from bot.weixin import weixin_sequence_sender as module

    monkeypatch.setattr(module, "log", _Recorder())

    def fake_fetch():  # 真实的 fetch_quota_summary 是同步函数（生产代码经 asyncio.to_thread 调用）
        return list(quota_entries) if quota_entries else None

    monkeypatch.setattr(module, "fetch_quota_summary", fake_fetch)

    sender = module.WeixinSequenceSenderMixin()
    sender.config = types.SimpleNamespace(
        quota_monitor_enabled=quota_enabled,
        context_monitor_enabled=context_enabled,
        context_window_tokens=DEFAULT_CONTEXT_WINDOW,
        quota_hint_enabled=False,  # 不拼"剩余可发送消息数量"，只看本功能的尾巴
        queue_send_interval=0,
    )
    sender.message_queue = _WeixinQueueStub(usage=usage)
    sender.running = True
    sender.accounts = [types.SimpleNamespace(wxid="wx-1", bot_id="bot-1")]
    sender.username_to_wxid = {USERNAME: "wx-1"}
    sender.clients = {"bot-1": _FakeWeixinClient()}
    sender.context_tokens = {USERNAME: "ctx-token"}
    sender.typing_tickets = {USERNAME: "typing-ticket"}
    sender.pending_messages = {}

    async def _no_op_typing(*args, **kwargs):
        return None

    sender._maintain_typing_indicator = _no_op_typing

    async def stop_typing(message_id):
        sender.running = False  # 完成流程走完后让循环退出

    sender.stop_typing_indicator = stop_typing
    return sender


@pytest.mark.parametrize(
    "usage, context_enabled, quota_enabled, expected",
    [
        (118729, True, True, f"这是正文\n\n`{CONTEXT_LINE_12}`\n\n`{QUOTA_ENTRY}`"),
        (118729, True, False, f"这是正文\n\n`{CONTEXT_LINE_12}`"),
        (118729, False, True, f"这是正文\n\n`{QUOTA_ENTRY}`"),
        (118729, False, False, "这是正文"),
        (None, True, False, "这是正文"),
    ],
)
def test_weixin_tail_order(monkeypatch, usage, context_enabled, quota_enabled, expected):
    """正文 → 上下文用量 → 智谱额度；开关关或没数据时对应的那段不拼"""
    sender = _weixin_sender(monkeypatch, usage=usage, context_enabled=context_enabled, quota_enabled=quota_enabled)

    asyncio.run(sender.check_message_sequences())

    assert sender.clients["bot-1"].sent == [expected]


# ========== /context 命令（Discord + 微信） ==========

class _FakeTree:
    """记录注册的斜杠命令：名字 → (description, 处理协程)"""

    def __init__(self):
        self.commands = {}

    def command(self, *, name, description):
        def decorator(func):
            self.commands[name] = (description, func)
            return func

        return decorator

    def context_menu(self, *, name):
        def decorator(func):
            return func

        return decorator


class _FakeResponse:
    def __init__(self):
        self.sent = []

    async def send_message(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def _make_interaction(channel_id):
    """频道（非私聊）里的交互：频道对象只需要有 id"""
    return types.SimpleNamespace(
        channel=types.SimpleNamespace(id=channel_id),
        user=types.SimpleNamespace(id=USER_ID),
        response=_FakeResponse(),
    )


def _discord_commands(queue, tmp_path):
    """跑一遍真实的 add_commands，拿到注册好的 /context 处理协程"""
    from bot.discord.discord_commands import DiscordCommandsMixin

    harness = DiscordCommandsMixin()
    harness.tree = _FakeTree()
    harness.config = types.SimpleNamespace(
        working_directory=str(tmp_path), allowed_dm_users=[], context_window_tokens=DEFAULT_CONTEXT_WINDOW,
    )
    harness.message_queue = queue
    asyncio.run(harness.add_commands())
    return harness


def test_discord_context_command_with_data(tmp_path, queue):
    harness = _discord_commands(queue, tmp_path)
    queue.get_or_create_session(str(tmp_path), channel_id=555, user_id=None, is_dm=False)
    queue.sessions.update_context_usage("channel_555", 118729)
    description, handler = harness.tree.commands["context"]
    interaction = _make_interaction(channel_id=555)

    assert description == "查询当前会话的上下文用量"
    asyncio.run(handler(interaction))

    ((_, kwargs),) = interaction.response.sent
    embed = kwargs["embed"]
    assert embed.title == "🧠 上下文用量查询"
    assert embed.color == discord.Color.green()
    assert embed.description == "`▓░░░░░░░░░` 上下文 已用 12% / 1M Tokens"


def test_discord_context_command_without_data(tmp_path, queue):
    harness = _discord_commands(queue, tmp_path)
    _, handler = harness.tree.commands["context"]
    interaction = _make_interaction(channel_id=556)

    asyncio.run(handler(interaction))

    ((_, kwargs),) = interaction.response.sent
    assert kwargs["embed"].title == "🧠 上下文用量查询"
    assert kwargs["embed"].description == "暂无数据：当前会话还没有产生过回复"


def _weixin_commands(queue, tmp_path):
    """微信命令 Mixin 的最小运行环境：_send_direct_message 换成记录器"""
    from bot.weixin.weixin_commands import WeixinCommandsMixin

    harness = WeixinCommandsMixin()
    harness.config = types.SimpleNamespace(working_directory=str(tmp_path), context_window_tokens=DEFAULT_CONTEXT_WINDOW)
    harness.message_queue = queue
    harness.username_to_userid = {USERNAME: USER_ID}
    harness.clients = {"bot-1": object()}
    sent = []

    async def fake_send(to_user_id, account_bot_id, text):
        sent.append(text)

    harness._send_direct_message = fake_send
    return harness, sent


def test_weixin_context_command_with_data(tmp_path, queue):
    harness, sent = _weixin_commands(queue, tmp_path)
    queue.get_or_create_session(str(tmp_path), channel_id=None, user_id=USER_ID, is_dm=True)
    queue.sessions.update_context_usage(f"dm_{USER_ID}", 118729)

    asyncio.run(harness._cmd_context(USERNAME, "bot-1"))

    assert sent == ["**🧠 上下文用量查询**\n\n`▓░░░░░░░░░` 上下文 已用 12% / 1M Tokens"]


def test_weixin_context_command_without_data(tmp_path, queue):
    harness, sent = _weixin_commands(queue, tmp_path)

    asyncio.run(harness._cmd_context(USERNAME, "bot-1"))

    assert sent == ["**🧠 上下文用量查询**\n\n暂无数据：当前会话还没有产生过回复"]


def test_weixin_context_command_unknown_user(tmp_path, queue):
    harness, sent = _weixin_commands(queue, tmp_path)

    asyncio.run(harness._cmd_context("陌生人", "bot-1"))

    assert sent == ["**⚠️ 未找到用户配置**\n\n用户 `陌生人` 的配置不存在"]


def test_weixin_context_dispatch_and_help(tmp_path, queue):
    """/context 能分发到 _cmd_context；帮助文本里 /context 排在 /quota 后面"""
    harness, sent = _weixin_commands(queue, tmp_path)

    asyncio.run(harness._handle_command(USERNAME, "/context", "bot-1"))
    assert sent == ["**🧠 上下文用量查询**\n\n暂无数据：当前会话还没有产生过回复"]

    asyncio.run(harness._handle_command(USERNAME, "/noop", "bot-1"))
    assert "`/quota` - 查询剩余额度\n\n`/context` - 查询上下文用量\n\n`/queuemode`" in sent[-1]


# ========== get_session_queue_state 排除自己（Ask 挂起后直接回复防自我打断） ==========

def _dm_message(queue, content="你好") -> int:
    """塞一条私聊 default 消息并返回 id"""
    message = Message(
        id=None,
        direction=MessageDirection.TO_CLAUDE.value,
        content=content,
        status=MessageStatus.PENDING.value,
        discord_channel_id=0,
        discord_message_id=0,
        discord_user_id=USER_ID,
        username=USERNAME,
        is_dm=True,
    )
    return queue.add_message(message)


def test_queue_state_excludes_self_from_busy(queue):
    """唯一 PROCESSING 是自己时：不排除 busy=True（旧竞态根源），排除后 busy=False"""
    self_id = _dm_message(queue)
    queue.update_status(self_id, MessageStatus.PROCESSING)
    msg = queue.get_message_by_id(self_id)

    state_raw = queue.get_session_queue_state(msg)
    assert state_raw["busy"] is True

    state = queue.get_session_queue_state(msg, exclude_message_id=self_id)
    assert state["busy"] is False


def test_queue_state_other_processing_still_busy_when_excluding_self(queue):
    """别人在处理、自己刚入队：排除自己后 busy 仍为 True，waiting 含自己（排队位次不变）"""
    other_id = _dm_message(queue, content="旧消息")
    queue.update_status(other_id, MessageStatus.PROCESSING)
    self_id = _dm_message(queue, content="新消息")
    msg = queue.get_message_by_id(self_id)

    state = queue.get_session_queue_state(msg, exclude_message_id=self_id)
    assert state["busy"] is True
    assert state["waiting"] == 1


def test_queue_state_excluding_self_keeps_waiting_count(queue):
    """自己在跑、后面还有一条排队：排除自己后 busy 由排队的 PENDING 之外的人决定，waiting 不丢"""
    processing_id = _dm_message(queue, content="挂着 ask 的旧消息")
    queue.update_status(processing_id, MessageStatus.PROCESSING, response="部分响应")
    self_id = _dm_message(queue, content="直接回复的新消息")
    queue.update_status(self_id, MessageStatus.PROCESSING)
    later_id = _dm_message(queue, content="再后来的一条")
    msg = queue.get_message_by_id(self_id)

    state = queue.get_session_queue_state(msg, exclude_message_id=self_id)
    assert state["busy"] is False  # 旧消息有响应（AI 阶段已结束不算忙），自己是被排除的那个
    assert state["waiting"] == 1  # later 那条 PENDING 仍计数


def test_queue_state_self_processing_with_response_not_busy(queue):
    """PROCESSING 且已有部分响应 = AI 阶段结束正在发尾巴，本来就只算发尾巴不算忙（排除与否都 False）"""
    self_id = _dm_message(queue)
    queue.update_status(self_id, MessageStatus.PROCESSING, response="部分")
    msg = queue.get_message_by_id(self_id)

    assert queue.get_session_queue_state(msg)["busy"] is False
    assert queue.get_session_queue_state(msg, exclude_message_id=self_id)["busy"] is False
