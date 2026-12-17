"""
配置管理模块
"""
import yaml
import os
from pathlib import Path
from typing import Dict, List, Any

from shared.context_usage import DEFAULT_CONTEXT_WINDOW

# AI 工作中途查询卡片的消息条数间隔默认值
DEFAULT_WORK_NOTICE_INTERVAL = 30


class Config:
    """配置管理类"""

    def __init__(self, config_path: str = None):
        """初始化配置"""
        if config_path is None:
            # 默认配置文件路径
            project_root = Path(__file__).parent.parent
            config_path = project_root / "config" / "config.yaml"

        self.config_path = Path(config_path)
        self._config = self._load_config()

    def _load_config(self) -> Dict[str, Any]:
        """加载配置文件"""
        if not self.config_path.exists():
            raise FileNotFoundError(
                f"配置文件不存在: {self.config_path}\n"
                f"请复制 config.example.yaml 并重命名为 config.yaml"
            )

        with open(self.config_path, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f)

    @property
    def discord_token(self) -> str:
        """获取 Discord Token"""
        token = self._config.get('discord', {}).get('token')
        if not token or token == "YOUR_DISCORD_BOT_TOKEN_HERE":
            raise ValueError("请先在 config.yaml 中设置有效的 Discord Bot Token")
        return token

    @property
    def discord_proxy(self) -> str:
        """获取 Discord Bot 代理地址（http:// 格式，空字符串表示不配置代理）"""
        return str(self._config.get('discord', {}).get('proxy', '') or '')

    @property
    def allowed_channels(self) -> List[int]:
        """获取允许的频道 ID 列表"""
        return self._config.get('discord', {}).get('allowed_channels', [])

    @property
    def allowed_users(self) -> List[int]:
        """获取允许的用户 ID 列表"""
        return self._config.get('discord', {}).get('allowed_users', [])

    @property
    def allowed_dm_users(self) -> List[int]:
        """获取私聊白名单用户 ID 列表（空列表表示所有用户可私聊）"""
        return self._config.get('discord', {}).get('allowed_dm_users', [])

    @property
    def core_commands(self) -> List[str]:
        """获取核心命令列表（这些命令只允许 core_allowed_users 中的用户执行）"""
        return self._config.get('discord', {}).get('core_commands', [])

    @property
    def core_allowed_users(self) -> List[int]:
        """获取核心命令白名单用户 ID 列表（空列表表示核心命令不限制）"""
        return self._config.get('discord', {}).get('core_allowed_users', [])

    @property
    def claude_executable(self) -> str:
        """获取 Claude Code 可执行文件路径"""
        return self._config.get('claude', {}).get('executable', 'claude')

    @property
    def claude_timeout(self) -> int:
        """获取 Claude 超时时间"""
        return self._config.get('claude', {}).get('timeout', 300)

    @property
    def max_attempts(self) -> int:
        """获取 Claude Code 最大调用尝试次数（包括第一次调用）"""
        return self._config.get('claude', {}).get('max_attempts', 3)

    @property
    def working_directory(self) -> str:
        """获取工作目录"""
        wd = self._config.get('claude', {}).get('working_directory', '')
        if not wd:
            # 如果未配置，返回项目根目录
            return str(Path(__file__).parent.parent)
        # 转换为绝对路径
        if not os.path.isabs(wd):
            project_root = Path(__file__).parent.parent
            wd = project_root / wd
        return str(wd)

    @property
    def database_path(self) -> str:
        """获取消息队列数据库路径"""
        db_path = self._config.get('queue', {}).get('database_path', './shared/messages.db')
        # 转换为绝对路径
        if not os.path.isabs(db_path):
            project_root = Path(__file__).parent.parent
            db_path = project_root / db_path
        return str(db_path)

    @property
    def poll_interval(self) -> int:
        """获取轮询间隔（毫秒）"""
        return self._config.get('queue', {}).get('poll_interval', 500)

    @property
    def message_retention_hours(self) -> int:
        """获取消息保留时间（小时）"""
        return self._config.get('queue', {}).get('message_retention_hours', 24)

    @property
    def pending_unmentioned_retention_hours(self) -> int:
        """获取未@消息暂存保留时间（小时，0 = 永久保留，不自动清理）"""
        return self._config.get('queue', {}).get('pending_unmentioned_retention_hours', 24)

    @property
    def pending_unmentioned_max_count(self) -> int:
        """获取单次补发未@暂存消息的最大条数（0 = 不限制）"""
        return self._config.get('queue', {}).get('pending_unmentioned_max_count', 0)

    @property
    def startup_notification_channel(self) -> str:
        """获取启动通知频道 ID"""
        return self._config.get('discord', {}).get('startup_notification_channel', '')

    @property
    def startup_notification_user(self) -> str:
        """获取启动通知用户 ID（私聊）"""
        return self._config.get('discord', {}).get('startup_notification_user', '')

    @property
    def stickers_path(self) -> str:
        """获取表情包目录路径"""
        stickers_dir = self._config.get('discord', {}).get('stickers_path', './stickers')
        # 转换为绝对路径
        if not os.path.isabs(stickers_dir):
            project_root = Path(__file__).parent.parent
            stickers_dir = project_root / stickers_dir
        return str(stickers_dir)

    @property
    def mention_required(self) -> bool:
        """获取是否需要 @机器人 才能触发对话"""
        return self._config.get('discord', {}).get('mention_required', True)

    @property
    def default_download_directory(self) -> str:
        """获取默认文件下载目录"""
        download_dir = self._config.get('file_download', {}).get('default_directory', './downloads')
        # 转换为绝对路径
        if not os.path.isabs(download_dir):
            project_root = Path(__file__).parent.parent
            download_dir = project_root / download_dir
        return str(download_dir)

    @property
    def auto_trigger_before_new_enabled(self) -> bool:
        """获取是否启用 /new 前自动发送提示词"""
        return self._config.get('auto_trigger_before_new', {}).get('enabled', False)

    @property
    def auto_trigger_before_new_message(self) -> str:
        """获取 /new 前自动发送的预设用户消息内容"""
        return self._config.get('auto_trigger_before_new', {}).get('prompt_text', '')

    @property
    def auto_trigger_after_new_enabled(self) -> bool:
        """获取是否启用 /new 后自动触发对话"""
        return self._config.get('auto_trigger_after_new', {}).get('enabled', False)

    @property
    def auto_trigger_after_new_message(self) -> str:
        """获取 /new 后自动触发的预设用户消息内容"""
        return self._config.get('auto_trigger_after_new', {}).get('prompt_text', '')

    # 会话重启（restart_session 工具）配置

    @property
    def session_restart_default_delay(self) -> int:
        """获取会话重启默认唤醒延迟（秒）"""
        return int(self._config.get('session_restart', {}).get('default_delay', 5))

    @property
    def session_restart_wake_message(self) -> str:
        """获取会话重启自动唤醒消息内容"""
        return self._config.get('session_restart', {}).get(
            'wake_message', '[系统消息] 会话重启自动唤醒已成功，工具列表已刷新')

    # Typing indicator 配置

    @property
    def typing_indicator_max_retries(self) -> int:
        """获取 typing indicator 最大连续重试次数"""
        return self._config.get('typing_indicator', {}).get('max_retries', 3)

    @property
    def typing_indicator_retry_delay(self) -> int:
        """获取 typing indicator 重试等待时间（秒）"""
        return self._config.get('typing_indicator', {}).get('retry_delay', 5)

    # 超时配置

    @property
    def timeout_pending(self) -> int:
        """获取 PENDING 状态超时时间（秒）"""
        return self._config.get('timeout', {}).get('pending', 30)

    @property
    def max_concurrent_sessions(self) -> int:
        """获取最大并发 session 数（0 = 无限制）"""
        return self._config.get('claude', {}).get('max_concurrent_sessions', 5)

    @property
    def worker_idle_timeout(self) -> int:
        """获取 Worker 空闲超时时间（秒，0 = 永不清理）"""
        return self._config.get('claude', {}).get('worker_idle_timeout', 300)

    @property
    def tool_use_notification_enabled(self) -> bool:
        """获取是否启用工具调用通知"""
        return self._config.get('tool_use_notification', {}).get('enabled', False)

    @property
    def tool_emoji_mapping(self) -> Dict[str, str]:
        """获取工具 emoji 映射配置"""
        return self._config.get('tool_use_notification', {}).get('emoji_mapping', {})

    @property
    def cron_enabled(self) -> bool:
        """获取是否启用定时任务调度器"""
        return self._config.get('cron_scheduler', {}).get('enabled', True)

    @property
    def cron_storage_path(self) -> str:
        """获取定时任务存储路径"""
        storage_path = self._config.get('cron_scheduler', {}).get('storage_path', './shared/cron_jobs.json')
        # 转换为绝对路径
        if not os.path.isabs(storage_path):
            project_root = Path(__file__).parent.parent
            storage_path = project_root / storage_path
        return str(storage_path)

    # 消息队列配置

    @property
    def queue_send_interval(self) -> float:
        """获取消息队列的发送间隔（秒）"""
        return self._config.get('queue', {}).get('send_interval', 1.5)

    # 消息分割配置

    @property
    def enable_message_splitting(self) -> bool:
        """获取是否启用消息按空行分割功能"""
        return self._config.get('message_splitting', {}).get('enabled', True)

    # 语音消息配置

    @property
    def voice_message_direct_trigger(self) -> bool:
        """获取是否启用语音消息直接触发（微信语音 + Discord 语音条）"""
        return self._config.get('voice_message', {}).get('enabled', True)

    # 微信配置

    @property
    def weixin_enabled(self) -> bool:
        """获取是否启用微信 Bot"""
        return self._config.get('weixin', {}).get('enabled', False)

    @property
    def weixin_accounts_file(self) -> str:
        """获取微信账号存储文件路径"""
        accounts_file = self._config.get('weixin', {}).get('accounts_file', './config/weixin_accounts.json')
        # 转换为绝对路径
        if not os.path.isabs(accounts_file):
            project_root = Path(__file__).parent.parent
            accounts_file = project_root / accounts_file
        return str(accounts_file)

    @property
    def weixin_context_tokens_file(self) -> str:
        """获取微信 context token 持久化文件路径"""
        tokens_file = self._config.get('weixin', {}).get('context_tokens_file', './shared/context_tokens.json')
        # 转换为绝对路径
        if not os.path.isabs(tokens_file):
            project_root = Path(__file__).parent.parent
            tokens_file = project_root / tokens_file
        return str(tokens_file)

    @property
    def weixin_message_splitting_enabled(self) -> bool:
        """获取微信是否启用消息按空行分割功能"""
        return self._config.get('weixin', {}).get('message_splitting', {}).get('enabled', False)

    @property
    def weixin_tool_use_notification_enabled(self) -> bool:
        """获取微信是否启用工具调用通知"""
        return self._config.get('weixin', {}).get('tool_use_notification', {}).get('enabled', False)

    @property
    def weixin_file_mapping_path(self) -> str:
        """获取微信文件映射表路径（独立于 Discord）"""
        mapping_file = self._config.get('weixin', {}).get('file_mapping_path', './shared/weixin_file_mapping.json')
        # 转换为绝对路径
        if not os.path.isabs(mapping_file):
            project_root = Path(__file__).parent.parent
            mapping_file = project_root / mapping_file
        return str(mapping_file)

    @property
    def notify_weixin_username(self) -> str:
        """获取 notify_weixin 工具默认通知目标联系人的 username"""
        return self._config.get('weixin', {}).get('notify_weixin_username', '')

    @property
    def quota_hint_enabled(self) -> bool:
        """获取微信剩余额度提示开关（默认开启；关闭后只计数不拼提示）"""
        return bool(self._config.get('weixin', {}).get('quota_hint_enabled', True))

    # context_token 过期前刷新提醒配置

    @property
    def token_expiry_reminder_enabled(self) -> bool:
        """获取 context_token 过期前提醒开关（默认开启）"""
        return bool(self._config.get('weixin', {}).get('token_expiry_reminder', {}).get('enabled', True))

    @property
    def token_expiry_hours(self) -> float:
        """获取 context_token 有效期（小时，默认 24）"""
        return float(self._config.get('weixin', {}).get('token_expiry_reminder', {}).get('expiry_hours', 24.0))

    @property
    def token_remind_before_hours(self) -> float:
        """获取过期前多少小时提醒（默认 1）"""
        return float(self._config.get('weixin', {}).get('token_expiry_reminder', {}).get('remind_before_hours', 1.0))

    @property
    def token_expiry_reminder_message(self) -> str:
        """获取固定提醒内容"""
        return self._config.get('weixin', {}).get('token_expiry_reminder', {}).get('message', '')

    @property
    def token_expiry_reminder_recipient(self) -> str:
        """获取提醒接收人 username（空则运行时 fallback 到 notify_weixin_username）"""
        return self._config.get('weixin', {}).get('token_expiry_reminder', {}).get('recipient', '')

    @property
    def token_expiry_reminder_whitelist(self) -> list:
        """获取启用过期提醒计时的用户名白名单（仅白名单内的用户计时提醒）"""
        raw = self._config.get('weixin', {}).get('token_expiry_reminder', {}).get('whitelist', [])
        if isinstance(raw, list):
            return [str(u) for u in raw if u]
        return []

    @property
    def quota_monitor_enabled(self) -> bool:
        """获取智谱额度提示开关（每次响应发送完后追加智谱额度提示，默认开启）"""
        return bool(self._config.get('quota_monitor_enabled', True))

    @property
    def context_monitor_enabled(self) -> bool:
        """获取上下文用量提示开关（每次响应发送完后追加上下文用量提示，排在智谱额度提示前面，默认开启）"""
        return bool(self._config.get('context_monitor_enabled', True))

    @property
    def context_prompt_enabled(self) -> bool:
        """获取上下文用量注入开关（每条消息发给 AI 前在提示词开头附上当前上下文用量，默认开启）"""
        return bool(self._config.get('context_prompt_enabled', True))

    @property
    def context_window_tokens(self) -> int:
        """获取模型上下文窗口 tokens（默认 100 万；配置了非正数或非法值时回退默认值）"""
        raw = self._config.get('context_window_tokens', DEFAULT_CONTEXT_WINDOW)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_CONTEXT_WINDOW
        return value if value > 0 else DEFAULT_CONTEXT_WINDOW

    @property
    def work_notice_enabled(self) -> bool:
        """获取 AI 工作中途查询卡片开关（AI 工作过程中每连续发送 N 条消息插入一次上下文用量 + 智谱额度卡片，默认开启）"""
        return bool(self._config.get('work_notice_enabled', True))

    @property
    def work_notice_interval(self) -> int:
        """获取 AI 工作中途查询卡片的消息条数间隔（默认 30；配置了非正数或非法值时回退默认值）"""
        raw = self._config.get('work_notice_interval', DEFAULT_WORK_NOTICE_INTERVAL)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_WORK_NOTICE_INTERVAL
        return value if value > 0 else DEFAULT_WORK_NOTICE_INTERVAL

    @property
    def file_mapping_path(self) -> str:
        """获取文件映射表路径"""
        mapping_file = self._config.get('file_mapping', {}).get('path', './file_mapping.json')
        # 转换为绝对路径
        if not os.path.isabs(mapping_file):
            project_root = Path(__file__).parent.parent
            mapping_file = project_root / mapping_file
        return str(mapping_file)

    # MCP 服务器配置

    @property
    def mcp_transport(self) -> str:
        """获取 MCP 服务器传输模式（stdio 或 http）"""
        return self._config.get('mcp_server', {}).get('transport', 'http')

    @property
    def mcp_host(self) -> str:
        """获取 MCP 服务器 HTTP 模式监听地址"""
        return self._config.get('mcp_server', {}).get('host', '0.0.0.0')

    @property
    def mcp_port(self) -> int:
        """获取 MCP 服务器 HTTP 模式监听端口"""
        return self._config.get('mcp_server', {}).get('port', 3334)

    @property
    def web_server_host(self) -> str:
        """获取 Web 服务器监听地址"""
        return self._config.get('web_server', {}).get('host', '0.0.0.0')

    @property
    def web_server_port(self) -> int:
        """获取 Web 服务器监听端口"""
        return self._config.get('web_server', {}).get('port', 8088)

    # 外部 API 配置

    @property
    def external_api_token(self) -> str:
        """获取外部 API 鉴权 token（为空表示未配置，外部 API 将拒绝所有请求）"""
        token = self._config.get('external_api', {}).get('token', '')
        return str(token).strip() if token else ''

    @property
    def external_api_allowed_sources(self) -> List[str]:
        """获取外部 API 允许的来源列表（空列表表示不限制）"""
        sources = self._config.get('external_api', {}).get('allowed_sources', [])
        return [str(s) for s in sources if s] if sources else []

    def update_discord_mention_required(self, value: bool):
        """更新 Discord mention_required 配置并持久化到文件"""
        # 更新内存中的配置
        if 'discord' not in self._config:
            self._config['discord'] = {}
        self._config['discord']['mention_required'] = value

        # 持久化到配置文件
        # 读取文件原始内容，找到 discord 段并更新 mention_required
        import re
        with open(self.config_path, 'r', encoding='utf-8') as f:
            content = f.read()

        if re.search(r'mention_required:', content):
            # 已存在，更新值
            content = re.sub(
                r'mention_required:\s*\w+',
                f'mention_required: {str(value).lower()}',
                content
            )
        else:
            # 不存在，在 discord 段的 stickers_path 之后添加
            content = re.sub(
                r'(stickers_path:\s*[^\n]+)',
                f'\\1\n  # 是否需要 @机器人 才能触发对话\n  # true = 需要 @（默认），false = 不需要 @，任何消息都会触发\n  mention_required: {str(value).lower()}',
                content
            )

        with open(self.config_path, 'w', encoding='utf-8') as f:
            f.write(content)
