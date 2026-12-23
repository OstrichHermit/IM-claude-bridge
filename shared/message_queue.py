"""
消息队列系统
用于 Discord Bot 和 Claude Code 桥接服务之间的通信
"""
import sqlite3
import json
import time
import uuid
from datetime import datetime, timedelta
from typing import Optional, Dict, List
from dataclasses import dataclass, asdict
from enum import Enum

from shared.logger import get_logger

log = get_logger("MessageQueue", "bridge")


class MessageStatus(Enum):
    """消息状态枚举"""
    PENDING = "pending"      # 等待处理
    QUEUED = "queued"        # 已加入处理队列（防止重复扫描）
    PROCESSING = "processing" # 正在处理
    AI_STARTED = "ai_started" # AI 开始工作（新的中间状态）
    ABORTING = "aborting"     # 正在中止（用户手动 /abort）
    AUTO_ABORTING = "auto_aborting"  # 正在中止（引导模式新消息自动打断）
    COMPLETED = "completed"   # 已完成
    FAILED = "failed"        # 失败
    SKIPPED = "skipped"      # 已跳过（服务重启时清理旧消息）


class MessageDirection(Enum):
    """消息方向枚举"""
    TO_CLAUDE = "to_claude"    # Discord -> Claude
    TO_DISCORD = "to_discord"  # Claude -> Discord


class FileDownloadRequestStatus(Enum):
    """文件下载请求状态枚举"""
    PENDING = "pending"        # 等待处理
    PROCESSING = "processing"  # 正在处理
    COMPLETED = "completed"    # 已完成
    FAILED = "failed"          # 失败


class MessageRequestStatus(Enum):
    """纯文本消息发送请求状态枚举"""
    PENDING = "pending"        # 等待处理
    PROCESSING = "processing"  # 正在处理
    COMPLETED = "completed"    # 已完成
    FAILED = "failed"          # 失败


class MessageTag(Enum):
    """消息标签枚举"""
    DEFAULT = "default"          # 默认标签
    TASK = "task"                # 任务消息
    REMINDER = "reminder"          # 提醒消息
    SYSTEM = "system"            # 系统注入消息（会话重启唤醒等，走原会话、不拼 sender_info、响应照常发送）


class ChannelType(Enum):
    """频道类型枚举"""
    DISCORD = "discord"          # Discord 频道
    WEIXIN = "weixin"            # 微信频道


@dataclass
class AttachmentInfo:
    """附件信息数据类"""
    id: int  # Discord 附件 ID（唯一标识）
    filename: str  # Discord 原始文件名
    size: int  # 文件大小（字节）
    url: str  # 文件 URL
    local_filename: Optional[str] = None  # 本地实际文件名
    description: Optional[str] = None  # 文件描述


@dataclass
class Message:
    """消息数据类"""
    id: Optional[int]
    direction: str
    content: str
    status: str
    discord_channel_id: int
    discord_message_id: int
    discord_user_id: int
    username: str
    response: Optional[str] = None
    error: Optional[str] = None
    is_dm: bool = False  # 是否为私聊消息
    is_external: bool = False  # 是否为外部插入的消息（非真实 Discord 消息）
    tag: str = MessageTag.DEFAULT.value  # 消息标签
    channel_type: str = ChannelType.DISCORD.value  # 频道类型（discord/weixin）
    context_token: Optional[str] = None  # 微信消息上下文 token（用于回复）
    attachments: Optional[List[AttachmentInfo]] = None  # 附件信息列表
    streaming_response: Optional[str] = None  # 流式响应内容
    pending_history: Optional[str] = None  # retain 模式暂存的未@历史补发块（session_worker 拼在 sender_info 之前）
    recovered_groups: Optional[List[str]] = None  # 捞回合并后的完整条目时序（旧→新，含"说："前缀行与附件行），链式捞回时优先用它还原
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

    def to_dict(self) -> Dict:
        """转换为字典"""
        return asdict(self)


@dataclass
class FileDownloadRequest:
    """文件下载请求数据类"""
    id: Optional[int]
    discord_message_id: int  # Discord 消息 ID
    discord_channel_id: int  # Discord 频道/私聊 ID
    save_directory: str  # 保存目录路径
    status: str  # 请求状态
    downloaded_files: Optional[str] = None  # 已下载文件列表（JSON 格式）
    error: Optional[str] = None  # 错误信息
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

    def to_dict(self) -> Dict:
        """转换为字典"""
        return asdict(self)


@dataclass
class MessageRequest:
    """纯文本消息发送请求数据类"""
    id: Optional[int] = None
    content: str = ""  # 消息内容
    user_id: Optional[int] = None  # Discord 用户 ID（发送私聊）
    channel_id: Optional[int] = None  # Discord 频道 ID（发送到频道）
    use_embed: bool = True  # 是否使用 Embed 格式
    embed_title: Optional[str] = None  # Embed 标题
    embed_color: Optional[int] = None  # Embed 颜色（十进制）
    tag: str = MessageTag.DEFAULT.value  # 消息标签
    status: str = MessageRequestStatus.PENDING.value  # 请求状态
    result: Optional[str] = None  # 执行结果（JSON 格式）
    error: Optional[str] = None  # 错误信息
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

    def to_dict(self) -> Dict:
        """转换为字典"""
        return asdict(self)


class MessageQueue:
    """消息队列管理器（精简版，只做编排和委托）"""

    def __init__(self, db_path: str):
        """初始化消息队列"""
        self.db_path = db_path
        self._init_database()

        # 初始化各个 Manager
        from shared.session_manager import SessionManager
        from shared.tool_use_tracker import ToolUseTracker
        from shared.sequence_manager import MessageSequenceManager

        self._sessions = SessionManager(db_path)
        self._tool_uses = ToolUseTracker(db_path)
        self._sequences = MessageSequenceManager(db_path)

    def _init_database(self):
        """初始化数据库表"""
        from shared.schema import SchemaManager
        SchemaManager(self.db_path).init_database()

    # ========== 属性：代理到各 Manager ==========

    @property
    def sessions(self):
        """会话管理器"""
        return self._sessions

    @property
    def tool_uses(self):
        """工具调用追踪器"""
        return self._tool_uses

    @property
    def sequences(self):
        """消息序列管理器"""
        return self._sequences

    def add_message(self, message: Message) -> int:
        """添加新消息到队列"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        now = datetime.now().isoformat()
        message.created_at = now
        message.updated_at = now

        # 将附件信息转换为 JSON 字符串
        attachments_json = None
        if message.attachments:
            attachments_list = [
                {
                    "id": a.id,
                    "filename": a.filename,
                    "local_filename": a.local_filename,
                    "size": a.size,
                    "url": a.url,
                    "description": a.description
                }
                for a in message.attachments
            ]
            attachments_json = json.dumps(attachments_list)

        cursor.execute("""
            INSERT INTO messages (
                direction, content, status,
                discord_channel_id, discord_message_id,
                discord_user_id, username,
                response, error, is_dm, is_external, tag, channel_type, context_token, attachments, pending_history, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            message.direction,
            message.content,
            message.status,
            message.discord_channel_id,
            message.discord_message_id,
            message.discord_user_id,
            message.username,
            message.response,
            message.error,
            1 if message.is_dm else 0,
            1 if message.is_external else 0,
            message.tag,
            message.channel_type,
            message.context_token,
            attachments_json,
            message.pending_history,
            message.created_at,
            message.updated_at
        ))

        message_id = cursor.lastrowid
        conn.commit()
        conn.close()

        return message_id


    def get_pending_messages_by_session(self) -> dict:
        """
        获取所有 PENDING 消息，按 session_key 分组

        用于并发处理架构：不同 session 的消息可以并发处理

        Returns:
            {session_key: [Message, ...]} 按会话分组的消息字典
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        # 查询所有 PENDING 消息
        cursor.execute("""
            SELECT id, direction, content, status,
                   discord_channel_id, discord_message_id,
                   discord_user_id, username,
                   response, error, is_dm, is_external, tag, channel_type, context_token, attachments, created_at, updated_at,
                   pending_history
            FROM messages
            WHERE status = ? AND direction = ?
            ORDER BY created_at ASC
        """, (MessageStatus.PENDING.value, MessageDirection.TO_CLAUDE.value))

        rows = cursor.fetchall()
        conn.close()

        # 按 session_key 分组
        messages_by_session = {}
        for row in rows:
            # 解析消息对象
            attachments = None
            if row[15]:  # attachments 索引变化了
                try:
                    attachments_data = json.loads(row[15])
                    attachments = [
                        AttachmentInfo(
                            id=a["id"],
                            filename=a["filename"],
                            local_filename=a.get("local_filename"),
                            size=a["size"],
                            url=a["url"],
                            description=a.get("description")
                        )
                        for a in attachments_data
                    ]
                except (json.JSONDecodeError, KeyError):
                    pass

            message = Message(
                id=row[0],
                direction=row[1],
                content=row[2],
                status=row[3],
                discord_channel_id=row[4],
                discord_message_id=row[5],
                discord_user_id=row[6],
                username=row[7],
                response=row[8],
                error=row[9],
                is_dm=bool(row[10]),
                is_external=bool(row[11]),
                tag=row[12] or MessageTag.DEFAULT.value,
                channel_type=row[13] or ChannelType.DISCORD.value,
                context_token=row[14],
                attachments=attachments,
                created_at=row[16],
                updated_at=row[17],
                pending_history=row[18]
            )

            # 计算 session_key
            session_key = self._calculate_session_key(message)

            if session_key not in messages_by_session:
                messages_by_session[session_key] = []
            messages_by_session[session_key].append(message)

        return messages_by_session

    def _calculate_session_key(self, message: Message) -> str:
        """
        计算消息的 session_key

        Args:
            message: 消息对象

        Returns:
            session_key 字符串
        """
        # 外部消息（task/reminder）：使用临时 session
        if message.is_external and message.tag in (MessageTag.TASK.value, MessageTag.REMINDER.value):
            return f"temp_{message.id}"
        # 私聊消息
        elif message.is_dm:
            return f"dm_{message.discord_user_id}"
        # 频道消息
        else:
            return f"channel_{message.discord_channel_id}"

    def update_status(self, message_id: int, status: MessageStatus,
                     response: Optional[str] = None, error: Optional[str] = None):
        """更新消息状态"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        now = datetime.now().isoformat()

        if response is not None:
            cursor.execute("""
                UPDATE messages
                SET status = ?, response = ?, updated_at = ?
                WHERE id = ?
            """, (status.value, response, now, message_id))
        elif error is not None:
            cursor.execute("""
                UPDATE messages
                SET status = ?, error = ?, updated_at = ?
                WHERE id = ?
            """, (status.value, error, now, message_id))
        else:
            cursor.execute("""
                UPDATE messages
                SET status = ?, updated_at = ?
                WHERE id = ?
            """, (status.value, now, message_id))

        conn.commit()
        conn.close()

    def update_message_content(self, message_id: int, content: str, recovered_groups: list = None):
        """更新消息内容（捞回合并后持久化，保证被再次打断时链式捞回不丢内容）

        recovered_groups: 合并后的完整条目时序（旧→新）一并持久化；
                          传 None 表示不变更该列。
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        now = datetime.now().isoformat()
        if recovered_groups is not None:
            cursor.execute("""
                UPDATE messages
                SET content = ?, recovered_groups = ?, updated_at = ?
                WHERE id = ?
            """, (content, json.dumps(recovered_groups, ensure_ascii=False), now, message_id))
        else:
            cursor.execute("""
                UPDATE messages
                SET content = ?, updated_at = ?
                WHERE id = ?
            """, (content, now, message_id))
        conn.commit()
        conn.close()

    def update_streaming_response(self, message_id: int, streaming_response: str):
        """更新流式响应（实时更新部分响应内容）

        Args:
            message_id: 消息 ID
            streaming_response: 流式响应内容（部分响应）
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        now = datetime.now().isoformat()

        cursor.execute("""
            UPDATE messages
            SET streaming_response = ?, last_stream_update = ?, updated_at = ?
            WHERE id = ?
        """, (streaming_response, now, now, message_id))

        conn.commit()
        conn.close()

    def add_tool_use(self, message_id: int, tool_name: str, tool_input: dict, tool_use_id: str = None) -> int:
        """添加工具调用信息（代理到 ToolUseTracker）"""
        return self._tool_uses.add_tool_use(message_id, tool_name, tool_input, tool_use_id)

    def get_tool_uses(self, message_id: int) -> list:
        """获取消息的所有工具调用（代理到 ToolUseTracker）"""
        return self._tool_uses.get_tool_uses(message_id)

    def add_content_block(self, message_id: int, block_index: int, block_type: str, block_data: dict = None):
        """添加 content block 信息（代理到 ToolUseTracker）"""
        self._tool_uses.add_content_block(message_id, block_index, block_type, block_data)

    def get_content_blocks(self, message_id: int) -> list:
        """获取消息的所有 content blocks（代理到 ToolUseTracker）"""
        return self._tool_uses.get_content_blocks(message_id)

    def save_tool_use_message_ref(self, message_id: int, tool_use_index: int, discord_message_id: int, channel_id: int, is_dm: bool, channel_type: str = 'discord'):
        """保存工具调用卡片的 Discord 消息引用（代理到 ToolUseTracker）"""
        self._tool_uses.save_tool_use_message_ref(message_id, tool_use_index, discord_message_id, channel_id, is_dm, channel_type)

    def get_tool_use_message_ref(self, message_id: int, tool_use_index: int) -> Optional[dict]:
        """获取工具调用卡片的 Discord 消息引用（代理到 ToolUseTracker）"""
        return self._tool_uses.get_tool_use_message_ref(message_id, tool_use_index)

    def save_tool_use_result(self, message_id: int, tool_use_index: int, success: bool):
        """保存工具执行结果（代理到 ToolUseTracker）"""
        self._tool_uses.save_tool_use_result(message_id, tool_use_index, success)

    def get_pending_tool_use_results(self, channel_type: str = None) -> List[dict]:
        """获取待处理的工具执行结果（代理到 ToolUseTracker）"""
        return self._tool_uses.get_pending_tool_use_results(channel_type)

    def mark_tool_use_result_processed(self, message_id: int, tool_use_index: int):
        """标记工具执行结果为已处理（代理到 ToolUseTracker）"""
        self._tool_uses.mark_tool_use_result_processed(message_id, tool_use_index)

    def request_abort(self, message_id: int, auto: bool = False) -> bool:
        """请求中止消息处理

        原子操作：仅当消息仍处于 PROCESSING/AI_STARTED 时才会置为中止状态，
        避免与处理完成的状态更新发生竞态（覆盖 COMPLETED 导致发送流程卡死）。

        Args:
            message_id: 消息 ID
            auto: 是否为引导模式自动打断（无部分响应时不发送占位提示）

        Returns:
            是否成功请求中止
        """
        try:
            target = MessageStatus.AUTO_ABORTING if auto else MessageStatus.ABORTING
            import sqlite3
            conn = sqlite3.connect(self.db_path)
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "UPDATE messages SET status = ?, updated_at = ? WHERE id = ? AND status IN (?, ?)",
                    (target.value, datetime.now().isoformat(), message_id,
                     MessageStatus.PROCESSING.value, MessageStatus.AI_STARTED.value)
                )
                conn.commit()
                return cursor.rowcount > 0
            finally:
                conn.close()
        except Exception as e:
            log.log(f"❌ 请求中止失败: {e}")
            return False

    def is_aborting(self, message_id: int) -> bool:
        """检查消息是否正在中止（手动或自动）

        Args:
            message_id: 消息 ID

        Returns:
            消息是否正在中止
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT status FROM messages WHERE id = ?", (message_id,))
        row = cursor.fetchone()
        conn.close()
        return bool(row) and row[0] in (MessageStatus.ABORTING.value, MessageStatus.AUTO_ABORTING.value)

    def mark_message_aborted(self, message_id: int):
        """给已结束的消息打打断标记（写 error 字段，不动 status/response）

        用于区分"正常完成"和"被打断后结束"：后者不发送智谱额度提示。
        abort 分支 update_status 时 response 优先写入会跳过 error，
        因此必须在 update_status 之后单独调用本方法补标记。
        """
        try:
            import sqlite3
            conn = sqlite3.connect(self.db_path)
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "UPDATE messages SET error = ?, updated_at = ? WHERE id = ?",
                    ("aborted", datetime.now().isoformat(), message_id)
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            log.log(f"⚠️ 打打断标记失败: 消息 #{message_id}: {e}")

    def is_message_aborted(self, message_id: int) -> bool:
        """检查消息是否因打断而结束（引导模式自动打断或手动中止）

        判定依据：状态为 SKIPPED（自动打断无部分响应），或 error 字段
        含 "aborted" 标记（手动中止/有部分响应的打断，状态会流转回
        PROCESSING，只能靠 error 标记识别）。

        Args:
            message_id: 消息 ID

        Returns:
            消息是否因打断而结束
        """
        status = self.get_message_status(message_id)
        if status == MessageStatus.SKIPPED:
            return True
        if status is None:
            return False
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT error FROM messages WHERE id = ?", (message_id,))
            row = cursor.fetchone()
            return bool(row) and bool(row[0]) and "aborted" in row[0]
        finally:
            conn.close()

    def get_message_status(self, message_id: int) -> Optional[MessageStatus]:
        """获取消息状态

        Args:
            message_id: 消息 ID

        Returns:
            消息状态枚举值，如果消息不存在则返回 None
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT status FROM messages WHERE id = ?", (message_id,))
        row = cursor.fetchone()
        conn.close()
        if row:
            try:
                return MessageStatus(row[0])
            except ValueError:
                return None
        return None

    def get_streaming_messages(self, channel_type: str = None, limit: int = 100) -> List[dict]:
        """批量获取有待发送流式响应的消息

        Args:
            channel_type: 频道类型过滤（discord/weixin），None 表示所有频道
            limit: 返回数量限制

        Returns:
            消息列表，每条消息包含 id, username, discord_channel_id, streaming_response, response, status
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        if channel_type:
            cursor.execute("""
                SELECT id, username, discord_channel_id, streaming_response, response, status
                FROM messages
                WHERE status IN (?, ?)
                  AND channel_type = ?
                  AND streaming_response IS NOT NULL
                  AND streaming_response != ''
                ORDER BY created_at ASC
                LIMIT ?
            """, (MessageStatus.PROCESSING.value, MessageStatus.AI_STARTED.value, channel_type, limit))
        else:
            cursor.execute("""
                SELECT id, username, discord_channel_id, streaming_response, response, status
                FROM messages
                WHERE status IN (?, ?)
                  AND streaming_response IS NOT NULL
                  AND streaming_response != ''
                ORDER BY created_at ASC
                LIMIT ?
            """, (MessageStatus.PROCESSING.value, MessageStatus.AI_STARTED.value, limit))

        rows = cursor.fetchall()
        conn.close()

        return [
            {
                "id": row[0],
                "username": row[1],
                "discord_channel_id": row[2],
                "streaming_response": row[3] or "",
                "response": row[4] or "",
                "status": row[5]
            }
            for row in rows
        ]

    def is_ai_response_complete(self, message_id: int) -> bool:
        """检查 AI 响应是否已完成（即 Claude Bridge 输出"处理成功"）

        当状态为 PROCESSING（AI 响应完成，正在等待/正在发送消息）或 COMPLETED/FAILED/SKIPPED 时返回 True

        Args:
            message_id: 消息 ID

        Returns:
            AI 响应是否已完成
        """
        status = self.get_message_status(message_id)
        if status is None:
            return False
        # AI 响应完成的状态：PROCESSING（Claude Bridge 已输出"处理成功"）、COMPLETED、FAILED、SKIPPED
        return status in (
            MessageStatus.PROCESSING,
            MessageStatus.COMPLETED,
            MessageStatus.FAILED,
            MessageStatus.SKIPPED
        )

    def get_processing_messages(self, channel_type: str = None, channel_id: int = None, user_id: int = None) -> List[Message]:
        """获取正在处理的消息

        Args:
            channel_type: 频道类型过滤（discord/weixin），None 表示获取所有频道
            channel_id: 频道 ID 过滤，用于匹配特定频道的消息
            user_id: 用户 ID 过滤，用于匹配特定用户的私聊消息

        Returns:
            正在处理的消息列表
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        conditions = ["status IN (?, ?)"]
        params = [MessageStatus.PROCESSING.value, MessageStatus.AI_STARTED.value]

        if channel_type:
            conditions.append("channel_type = ?")
            params.append(channel_type)

        if channel_id:
            conditions.append("discord_channel_id = ?")
            params.append(channel_id)

        if user_id:
            conditions.append("discord_user_id = ?")
            params.append(user_id)

        query = f"""
            SELECT id, direction, content, status,
                   discord_channel_id, discord_message_id,
                   discord_user_id, username,
                   response, error, is_dm, is_external, tag, channel_type, context_token, attachments, streaming_response, created_at, updated_at
            FROM messages
            WHERE {' AND '.join(conditions)}
            ORDER BY created_at DESC
        """
        cursor.execute(query, params)

        rows = cursor.fetchall()
        conn.close()

        messages = []
        for row in rows:
            # 解析 attachments JSON
            attachments_json = row[15]
            attachments = []
            if attachments_json:
                try:
                    attachments_list = json.loads(attachments_json)
                    attachments = [AttachmentInfo(**a) for a in attachments_list]
                except:
                    pass

            message = Message(
                id=row[0],
                direction=row[1],
                content=row[2],
                status=row[3],
                discord_channel_id=row[4],
                discord_message_id=row[5],
                discord_user_id=row[6],
                username=row[7],
                response=row[8],
                error=row[9],
                is_dm=bool(row[10]),
                is_external=bool(row[11]),
                tag=row[12] if row[12] else MessageTag.DEFAULT.value,
                channel_type=row[13] if row[13] else ChannelType.DISCORD.value,
                context_token=row[14],
                attachments=attachments,
                streaming_response=row[16],
                created_at=row[17],
                updated_at=row[18]
            )
            messages.append(message)

        return messages

    def get_response(self, discord_message_id: int) -> Optional[Message]:
        """获取 Discord 消息的响应"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT id, direction, content, status,
                   discord_channel_id, discord_message_id,
                   discord_user_id, username,
                   response, error, is_dm, is_external, tag, channel_type, context_token, attachments, created_at, updated_at
            FROM messages
            WHERE discord_message_id = ? AND direction = ?
            AND status IN (?, ?)
            ORDER BY created_at DESC
            LIMIT 1
        """, (discord_message_id, MessageDirection.TO_CLAUDE.value,
              MessageStatus.COMPLETED.value, MessageStatus.PROCESSING.value))

        row = cursor.fetchone()
        conn.close()

        if row:
            # 解析附件信息
            attachments = None
            if row[15]:
                try:
                    attachments_data = json.loads(row[15])
                    attachments = [
                        AttachmentInfo(
                            id=a["id"],
                            filename=a["filename"],
                            local_filename=a.get("local_filename"),
                            size=a["size"],
                            url=a["url"],
                            description=a.get("description")
                        )
                        for a in attachments_data
                    ]
                except (json.JSONDecodeError, KeyError):
                    pass

            return Message(
                id=row[0],
                direction=row[1],
                content=row[2],
                status=row[3],
                discord_channel_id=row[4],
                discord_message_id=row[5],
                discord_user_id=row[6],
                username=row[7],
                response=row[8],
                error=row[9],
                is_dm=bool(row[10]),
                is_external=bool(row[11]),
                tag=row[12] if row[12] else MessageTag.DEFAULT.value,
                channel_type=row[13] if row[13] else ChannelType.DISCORD.value,
                context_token=row[14],
                attachments=attachments,
                created_at=row[16],
                updated_at=row[17]
            )
        return None

    def cleanup_old_messages(self, retention_hours: int = 24):
        """清理旧消息"""
        if retention_hours == 0:
            return  # 0 表示永久保留

        cutoff_time = datetime.now() - timedelta(hours=retention_hours)

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            DELETE FROM messages
            WHERE created_at < ? AND status = ?
        """, (cutoff_time.isoformat(), MessageStatus.COMPLETED.value))

        deleted_count = cursor.rowcount
        conn.commit()
        conn.close()

        return deleted_count

    # ========== 频道设置管理（mention_required 按频道独立管理） ==========

    def get_channel_mention_required(self, channel_id: int, default: bool = True) -> bool:
        """获取指定频道的 mention_required 设置

        Args:
            channel_id: 频道 ID
            default: 频道未配置时的默认值

        Returns:
            该频道的 mention_required 值，未配置时返回 default
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT mention_required FROM channel_settings WHERE channel_id = ?",
                (str(channel_id),)
            )
            row = cursor.fetchone()
        finally:
            conn.close()

        if row is None:
            return default
        return bool(row[0])

    def set_channel_mention_required(self, channel_id: int, value: bool):
        """设置指定频道的 mention_required 值

        Args:
            channel_id: 频道 ID
            value: 是否需要 @
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO channel_settings (channel_id, mention_required, message_splitting, updated_at)
                   VALUES (?, ?, NULL, CURRENT_TIMESTAMP)
                   ON CONFLICT(channel_id) DO UPDATE SET
                       mention_required = excluded.mention_required,
                       updated_at = CURRENT_TIMESTAMP""",
                (str(channel_id), int(value))
            )
            conn.commit()
        finally:
            conn.close()

    def remove_channel_mention_required(self, channel_id: int):
        """删除指定频道的 mention_required 设置（恢复全局默认）

        Args:
            channel_id: 频道 ID
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM channel_settings WHERE channel_id = ?",
                (str(channel_id),)
            )
            conn.commit()
        finally:
            conn.close()

    # ========== 频道设置管理（message_splitting 按频道独立管理） ==========

    def get_channel_message_splitting(self, channel_id: int, default: bool = True) -> bool:
        """获取指定频道的 message_splitting 设置

        Args:
            channel_id: 频道 ID
            default: 频道未配置时的默认值

        Returns:
            该频道的 message_splitting 值，未配置时返回 default
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT message_splitting FROM channel_settings WHERE channel_id = ?",
                (str(channel_id),)
            )
            row = cursor.fetchone()
        finally:
            conn.close()

        if row is None or row[0] is None:
            return default
        return bool(row[0])

    def set_channel_message_splitting(self, channel_id: int, value: bool):
        """设置指定频道的 message_splitting 值

        Args:
            channel_id: 频道 ID
            value: 是否启用换行分割
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO channel_settings (channel_id, mention_required, message_splitting, updated_at)
                   VALUES (?, 1, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(channel_id) DO UPDATE SET
                       message_splitting = excluded.message_splitting,
                       updated_at = CURRENT_TIMESTAMP""",
                (str(channel_id), int(value))
            )
            conn.commit()
        finally:
            conn.close()

    def remove_channel_message_splitting(self, channel_id: int):
        """删除指定频道的 message_splitting 设置（恢复全局默认）

        Args:
            channel_id: 频道 ID
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE channel_settings SET message_splitting = NULL WHERE channel_id = ?",
                (str(channel_id),)
            )
            conn.commit()
        finally:
            conn.close()

    # ========== 频道设置管理（queue_mode 排队模式：guide 引导 / queue 排队） ==========

    QUEUE_MODE_GUIDE = "guide"  # 引导模式：新消息自动静默打断当前处理（默认）
    QUEUE_MODE_QUEUE = "queue"  # 排队模式：新消息排队等待，第一条排队消息发提醒

    def get_channel_queue_mode(self, channel_id: int, default: str = QUEUE_MODE_GUIDE) -> str:
        """获取指定频道的排队模式

        Args:
            channel_id: 频道 ID（微信端为发送者数字 ID）
            default: 频道未配置时的默认值

        Returns:
            'guide' 或 'queue'，未配置时返回 default
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT queue_mode FROM channel_settings WHERE channel_id = ?",
                (str(channel_id),)
            )
            row = cursor.fetchone()
        finally:
            conn.close()

        if row is None or row[0] is None:
            return default
        return row[0] if row[0] in (self.QUEUE_MODE_GUIDE, self.QUEUE_MODE_QUEUE) else default

    def set_channel_queue_mode(self, channel_id: int, value: str):
        """设置指定频道的排队模式

        Args:
            channel_id: 频道 ID（微信端为发送者数字 ID）
            value: 'guide' 或 'queue'
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO channel_settings (channel_id, mention_required, queue_mode, updated_at)
                   VALUES (?, 1, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(channel_id) DO UPDATE SET
                       queue_mode = excluded.queue_mode,
                       updated_at = CURRENT_TIMESTAMP""",
                (str(channel_id), value)
            )
            conn.commit()
        finally:
            conn.close()

    def get_session_queue_state(self, message: Message, exclude_message_id: int = None) -> dict:
        """查询消息所属会话的队列状态（忙碌 + 排队数）

        仅统计 tag='default' 的消息；task/reminder 走独立临时会话，不参与判断。

        Args:
            message: 刚入队的消息（用于计算目标 session_key）
            exclude_message_id: 从忙碌判定中排除的消息 id（传本次刚入队的消息，
                避免调度抢先把它置为 PROCESSING 时被误判为"会话忙"而自我打断/误发排队卡片）

        Returns:
            {"busy": 同会话是否有 PROCESSING/AI_STARTED 消息（不含被排除的那条）,
             "waiting": 同会话 PENDING/QUEUED 状态消息数（含刚入队的这条）}
        """
        import sqlite3

        target_key = self._calculate_session_key(message)

        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            # response IS NULL：PROCESSING 且响应已写入 = AI 阶段已结束、正在发送序列的尾巴期，
            # worker 实际已空闲，不算忙碌（否则会误触发排队提醒/误打断）
            if message.is_dm:
                cursor.execute("""
                    SELECT id, is_dm, discord_channel_id, discord_user_id, tag, status
                    FROM messages
                    WHERE status IN (?, ?, ?, ?)
                      AND response IS NULL
                      AND tag = ?
                      AND channel_type = ?
                      AND discord_user_id = ?
                """, (MessageStatus.PENDING.value, MessageStatus.QUEUED.value,
                      MessageStatus.PROCESSING.value, MessageStatus.AI_STARTED.value,
                      MessageTag.DEFAULT.value, message.channel_type, message.discord_user_id))
            else:
                cursor.execute("""
                    SELECT id, is_dm, discord_channel_id, discord_user_id, tag, status
                    FROM messages
                    WHERE status IN (?, ?, ?, ?)
                      AND response IS NULL
                      AND tag = ?
                      AND channel_type = ?
                      AND discord_channel_id = ?
                """, (MessageStatus.PENDING.value, MessageStatus.QUEUED.value,
                      MessageStatus.PROCESSING.value, MessageStatus.AI_STARTED.value,
                      MessageTag.DEFAULT.value, message.channel_type, message.discord_channel_id))
            rows = cursor.fetchall()
        finally:
            conn.close()

        busy = False
        waiting = 0
        for row in rows:
            row_message = Message(
                id=row[0], direction=MessageDirection.TO_CLAUDE.value, content="",
                status=row[5], discord_channel_id=row[2], discord_message_id=0,
                discord_user_id=row[3], username="", is_dm=bool(row[1]), tag=row[4],
                channel_type=message.channel_type
            )
            if self._calculate_session_key(row_message) != target_key:
                continue
            is_busy_row = row[5] in (MessageStatus.PROCESSING.value, MessageStatus.AI_STARTED.value)
            is_self = exclude_message_id is not None and row[0] == exclude_message_id
            if is_busy_row and not is_self:
                busy = True
            if not is_busy_row:
                waiting += 1

        return {"busy": busy, "waiting": waiting}

    def get_auto_aborted_for_merge(self, message: Message) -> List[Message]:
        """取同会话中"被自动打断且内容未送达 AI"的消息，并标记为已捞回

        引导模式自动打断时，无部分响应的消息内容 AI 从未见过（静默丢弃会丢消息），
        由下一条出队的消息通过本方法捞回，合并进上下文。

        Args:
            message: 刚出队的消息（用于定位同 session）

        Returns:
            被捞回的消息列表（按 id 升序，即按发送时间排序）
        """
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            if message.is_dm:
                cursor.execute("""
                    SELECT id, is_dm, discord_channel_id, discord_user_id, username, content, attachments, recovered_groups
                    FROM messages
                    WHERE error = 'auto_aborted_pending_merge'
                      AND tag = 'default'
                      AND channel_type = ?
                      AND discord_user_id = ?
                    ORDER BY id ASC
                """, (message.channel_type, message.discord_user_id))
            else:
                cursor.execute("""
                    SELECT id, is_dm, discord_channel_id, discord_user_id, username, content, attachments, recovered_groups
                    FROM messages
                    WHERE error = 'auto_aborted_pending_merge'
                      AND tag = 'default'
                      AND channel_type = ?
                      AND discord_channel_id = ?
                    ORDER BY id ASC
                """, (message.channel_type, message.discord_channel_id))
            rows = cursor.fetchall()

            recovered = []
            for row in rows:
                # 原子标记已捞回（防止并发重复捞回）
                cursor.execute(
                    "UPDATE messages SET error = ? WHERE id = ? AND error = 'auto_aborted_pending_merge'",
                    (f"auto_aborted_merged_to_{message.id}", row[0])
                )
                if cursor.rowcount > 0:
                    attachments = None
                    if row[6]:
                        try:
                            attachments_data = json.loads(row[6])
                            attachments = [
                                AttachmentInfo(
                                    id=a["id"], filename=a["filename"],
                                    local_filename=a.get("local_filename"), size=a["size"],
                                    url=a["url"], description=a.get("description")
                                )
                                for a in attachments_data
                            ]
                        except (json.JSONDecodeError, KeyError):
                            pass
                    recovered_groups = None
                    if row[7]:
                        try:
                            parsed = json.loads(row[7])
                            if isinstance(parsed, list):
                                recovered_groups = parsed
                        except json.JSONDecodeError:
                            pass
                    recovered.append(Message(
                        id=row[0], direction=MessageDirection.TO_CLAUDE.value,
                        content=row[5], status=MessageStatus.SKIPPED.value,
                        discord_channel_id=row[2], discord_message_id=0,
                        discord_user_id=row[3], username=row[4],
                        is_dm=bool(row[1]), tag=MessageTag.DEFAULT.value,
                        channel_type=message.channel_type, attachments=attachments,
                        recovered_groups=recovered_groups
                    ))
            conn.commit()
        finally:
            conn.close()

        return recovered

    # ========== 频道设置管理（retain_unmentioned 按频道独立管理） ==========

    def get_channel_retain_unmentioned(self, channel_id: int, default: bool = False) -> bool:
        """获取指定频道的 retain_unmentioned 设置（未配置或 NULL 时返回 default=False）

        Args:
            channel_id: 频道 ID
            default: 频道未配置时的默认值

        Returns:
            该频道的 retain_unmentioned 值，未配置时返回 default
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT retain_unmentioned FROM channel_settings WHERE channel_id = ?",
                (str(channel_id),)
            )
            row = cursor.fetchone()
        finally:
            conn.close()

        if row is None or row[0] is None:
            return default
        return bool(row[0])

    def set_channel_retain_unmentioned(self, channel_id: int, value: bool):
        """设置指定频道的 retain_unmentioned 值

        Args:
            channel_id: 频道 ID
            value: 是否保留未@消息
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO channel_settings (channel_id, mention_required, retain_unmentioned, updated_at)
                   VALUES (?, 1, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(channel_id) DO UPDATE SET
                       retain_unmentioned = excluded.retain_unmentioned,
                       updated_at = CURRENT_TIMESTAMP""",
                (str(channel_id), int(value))
            )
            conn.commit()
        finally:
            conn.close()

    # ========== 暂存未@消息管理（retain 模式） ==========

    def add_pending_unmentioned(self, channel_id: int, user_id: int, username: str, content: str) -> int:
        """暂存一条未@消息，返回新记录 id

        Args:
            channel_id: 频道 ID
            user_id: 用户 Discord ID
            username: 用户显示名
            content: 消息内容（含附件名注释）

        Returns:
            新记录 id
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO pending_unmentioned_messages (channel_id, discord_user_id, username, content)
                   VALUES (?, ?, ?, ?)""",
                (channel_id, user_id, username, content)
            )
            conn.commit()
            return cursor.lastrowid
        finally:
            conn.close()

    def get_pending_unmentioned(self, channel_id: int, limit: int = 0, retention_hours: int = 24) -> list:
        """取出指定频道暂存的未@消息（按时间正序），并顺带清理超时的旧记录

        Args:
            channel_id: 频道 ID
            limit: 单次最多返回条数（0 = 不限制）
            retention_hours: 暂存保留时长（小时，超时记录在读取时清理，0 = 永久保留）

        Returns:
            list of dict: [{"user_id": int, "username": str, "content": str}, ...]
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            # 清理该频道超时的旧记录（created_at 为 CURRENT_TIMESTAMP 即 UTC 时间）
            if retention_hours > 0:
                cursor.execute(
                    "DELETE FROM pending_unmentioned_messages WHERE channel_id = ? AND created_at < datetime('now', ?)",
                    (channel_id, f'-{int(retention_hours)} hours')
                )
            # limit <= 0 表示不限制条数，全部取出
            if limit and limit > 0:
                cursor.execute(
                    """SELECT discord_user_id, username, content FROM pending_unmentioned_messages
                       WHERE channel_id = ? ORDER BY id DESC LIMIT ?""",
                    (channel_id, limit)
                )
            else:
                cursor.execute(
                    """SELECT discord_user_id, username, content FROM pending_unmentioned_messages
                       WHERE channel_id = ? ORDER BY id DESC""",
                    (channel_id,)
                )
            rows = cursor.fetchall()
            conn.commit()
        finally:
            conn.close()

        return [
            {"user_id": row[0], "username": row[1], "content": row[2]}
            for row in reversed(rows)
        ]

    def clear_pending_unmentioned(self, channel_id: int) -> int:
        """删除指定频道全部暂存记录，返回删除条数

        Args:
            channel_id: 频道 ID

        Returns:
            删除的记录条数
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM pending_unmentioned_messages WHERE channel_id = ?",
                (channel_id,)
            )
            deleted = cursor.rowcount
            conn.commit()
            return deleted
        finally:
            conn.close()

    def count_pending_unmentioned(self, channel_id: int) -> int:
        """统计指定频道暂存条数

        Args:
            channel_id: 频道 ID

        Returns:
            暂存记录条数
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM pending_unmentioned_messages WHERE channel_id = ?",
                (channel_id,)
            )
            row = cursor.fetchone()
            return row[0] if row else 0
        finally:
            conn.close()

    def get_or_create_session(
        self,
        base_working_dir: str,
        channel_id: int = None,
        user_id: int = None,
        is_dm: bool = False,
        use_temp_session: bool = False,
        temp_session_key: str = None
    ) -> tuple[str, str, bool, str]:
        """获取或创建会话的工作目录（代理到 SessionManager）"""
        return self._sessions.get_or_create_session(
            base_working_dir, channel_id, user_id, is_dm, use_temp_session, temp_session_key
        )

    def get_claude_session_path(self, working_dir: str) -> str:
        """获取 Claude Code 会话文件路径（代理到 SessionManager）"""
        return self._sessions.get_claude_session_path(working_dir)

    def delete_claude_session_files(self, working_dir: str) -> bool:
        """删除 Claude Code 的会话文件（代理到 SessionManager）"""
        return self._sessions.delete_claude_session_files(working_dir)

    def get_latest_session_id(self, working_dir: str) -> str:
        """获取 Claude Code 最新的 session_id（代理到 SessionManager）"""
        return self._sessions.get_latest_session_id(working_dir)

    def update_session_id(self, session_key: str, session_id: str):
        """更新会话的 session_id（代理到 SessionManager）"""
        self._sessions.update_session_id(session_key, session_id)

    def mark_session_created(self, session_key: str):
        """标记会话已创建（代理到 SessionManager）"""
        self._sessions.mark_session_created(session_key)

    def cleanup_old_sessions(self, days: int = 7):
        """清理超过指定天数未使用的会话（代理到 SessionManager）"""
        return self._sessions.cleanup_old_sessions(days)

    def delete_session(self, session_key: str, working_dir: str = None) -> bool:
        """删除指定会话（代理到 SessionManager）"""
        return self._sessions.delete_session(session_key, working_dir)

    # ========== AskUserQuestion 挂起/恢复相关（代理到 SessionManager） ==========

    def set_pending_ask(self, session_key: str, payload: dict) -> bool:
        """设置 session 的 pending_ask（代理到 SessionManager）"""
        return self._sessions.set_pending_ask(session_key, payload)

    def get_pending_ask(self, session_key: str) -> Optional[dict]:
        """读取 pending_ask（代理到 SessionManager）"""
        return self._sessions.get_pending_ask(session_key)

    def clear_pending_ask(self, session_key: str) -> bool:
        """清除 pending_ask（代理到 SessionManager）"""
        return self._sessions.clear_pending_ask(session_key)

    def list_pending_asks(self) -> list[dict]:
        """列出所有 pending_ask 非空的 session（代理到 SessionManager）

        Returns:
            [{session_key, pending_ask}, ...]，按 last_used_at 升序。
        """
        return self._sessions.list_pending_asks()

    def set_ask_view_message_id(self, session_key: str, message_id: int) -> bool:
        """记录已发送的 AskUserQuestion View 卡片消息 ID（代理到 SessionManager）"""
        return self._sessions.set_ask_view_message_id(session_key, message_id)

    def get_ask_view_message_id(self, session_key: str):
        """读取已发送的 View 卡片消息 ID（代理到 SessionManager）

        Returns:
            Discord 消息 ID (int)，未发送过返回 None
        """
        return self._sessions.get_ask_view_message_id(session_key)

    def clear_ask_view(self, session_key: str) -> bool:
        """同时清除 pending_ask 和 ask_view_message_id（代理到 SessionManager）"""
        return self._sessions.clear_ask_view(session_key)

    # ========== 上下文用量相关 ==========

    def save_context_usage(self, session_key: Optional[str], message_id: Optional[int], tokens: int):
        """记录一次 Claude 调用结束时的上下文已用 tokens（绝不抛异常，失败只打日志）

        tokens <= 0 直接返回；session_key 非空则更新 sessions 表（会话级，供提示词注入 / 查询命令用），
        message_id 非空则更新 messages 表对应行（消息级，供响应发送完后追加上下文用量提示）。

        Args:
            session_key: 会话标识（临时会话在 sessions 表里没有记录，更新不到也不算错）
            message_id: 消息 ID
            tokens: 上下文已用 tokens
        """
        try:
            if not tokens or tokens <= 0:
                return
            if session_key:
                self._sessions.update_context_usage(session_key, tokens)
            if message_id:
                conn = sqlite3.connect(self.db_path)
                try:
                    cursor = conn.cursor()
                    cursor.execute(
                        "UPDATE messages SET context_usage = ? WHERE id = ?",
                        (int(tokens), message_id)
                    )
                    conn.commit()
                finally:
                    conn.close()
        except Exception as e:
            log.log(f"⚠️ 保存上下文用量失败（已忽略）: {e}")

    def get_message_context_usage(self, message_id: Optional[int]) -> Optional[int]:
        """读取某条消息对应那次 Claude 调用结束时的上下文已用 tokens

        Args:
            message_id: 消息 ID

        Returns:
            上下文已用 tokens，没有记录返回 None（出错也返回 None，只打日志）
        """
        try:
            if not message_id:
                return None
            conn = sqlite3.connect(self.db_path)
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT context_usage FROM messages WHERE id = ?", (message_id,))
                row = cursor.fetchone()
            finally:
                conn.close()

            if not row or row[0] is None:
                return None
            return int(row[0])
        except Exception as e:
            log.log(f"⚠️ 读取消息上下文用量失败（已忽略）: {e}")
            return None

    def get_message_by_id(self, message_id: int) -> Optional[Message]:
        """根据消息 ID 查询消息（完整字段）

        Args:
            message_id: 消息 ID

        Returns:
            Message 对象，找不到返回 None。
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT id, direction, content, status,
                       discord_channel_id, discord_message_id,
                       discord_user_id, username,
                       response, error, is_dm, is_external, tag, channel_type, context_token, attachments, created_at, updated_at,
                       pending_history
                FROM messages
                WHERE id = ?
            """, (message_id,))
            row = cursor.fetchone()
        finally:
            conn.close()

        if not row:
            return None

        # 解析附件
        attachments = None
        if row[15]:
            try:
                attachments_list = json.loads(row[15])
                attachments = [
                    AttachmentInfo(
                        id=a.get("id"),
                        filename=a.get("filename", ""),
                        size=a.get("size", 0),
                        url=a.get("url", ""),
                        local_filename=a.get("local_filename"),
                        description=a.get("description"),
                    )
                    for a in attachments_list
                ]
            except Exception:
                attachments = None

        return Message(
            id=row[0],
            direction=row[1],
            content=row[2],
            status=row[3],
            discord_channel_id=row[4],
            discord_message_id=row[5],
            discord_user_id=row[6],
            username=row[7],
            response=row[8],
            error=row[9],
            is_dm=bool(row[10]),
            is_external=bool(row[11]),
            tag=row[12] or MessageTag.DEFAULT.value,
            channel_type=row[13] or ChannelType.DISCORD.value,
            context_token=row[14],
            attachments=attachments,
            created_at=row[16],
            updated_at=row[17],
            pending_history=row[18],
        )


    def add_file_download_request(self, download_request: FileDownloadRequest) -> int:
        """添加文件下载请求到队列"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        now = datetime.now().isoformat()
        download_request.created_at = now
        download_request.updated_at = now

        cursor.execute("""
            INSERT INTO file_download_requests (
                discord_message_id, discord_channel_id, save_directory,
                status, downloaded_files, error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            download_request.discord_message_id,
            download_request.discord_channel_id,
            download_request.save_directory,
            download_request.status,
            download_request.downloaded_files,
            download_request.error,
            download_request.created_at,
            download_request.updated_at
        ))

        request_id = cursor.lastrowid
        conn.commit()
        conn.close()

        return request_id

    def get_next_file_download_request(self) -> Optional[FileDownloadRequest]:
        """获取下一个待处理的文件下载请求"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT id, discord_message_id, discord_channel_id, save_directory,
                   status, downloaded_files, error, created_at, updated_at
            FROM file_download_requests
            WHERE status = ?
            ORDER BY created_at ASC
            LIMIT 1
        """, (FileDownloadRequestStatus.PENDING.value,))

        row = cursor.fetchone()
        conn.close()

        if row:
            return FileDownloadRequest(
                id=row[0],
                discord_message_id=row[1],
                discord_channel_id=row[2],
                save_directory=row[3],
                status=row[4],
                downloaded_files=row[5],
                error=row[6],
                created_at=row[7],
                updated_at=row[8]
            )
        return None

    def update_file_download_request_status(self, request_id: int, status: FileDownloadRequestStatus,
                                           downloaded_files: Optional[str] = None, error: Optional[str] = None):
        """更新文件下载请求状态"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        now = datetime.now().isoformat()

        if downloaded_files is not None:
            cursor.execute("""
                UPDATE file_download_requests
                SET status = ?, downloaded_files = ?, updated_at = ?
                WHERE id = ?
            """, (status.value, downloaded_files, now, request_id))
        elif error is not None:
            cursor.execute("""
                UPDATE file_download_requests
                SET status = ?, error = ?, updated_at = ?
                WHERE id = ?
            """, (status.value, error, now, request_id))
        else:
            cursor.execute("""
                UPDATE file_download_requests
                SET status = ?, updated_at = ?
                WHERE id = ?
            """, (status.value, now, request_id))

        conn.commit()
        conn.close()

    def get_file_download_request(self, request_id: int, timeout: float = 60.0) -> Optional[FileDownloadRequest]:
        """
        获取文件下载请求及其结果（等待处理完成）

        Args:
            request_id: 请求 ID
            timeout: 超时时间（秒），默认 60 秒

        Returns:
            完成的文件下载请求，如果超时或失败则返回 None
        """
        import time
        start_time = time.time()

        while time.time() - start_time < timeout:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()

            cursor.execute("""
                SELECT id, discord_message_id, discord_channel_id, save_directory,
                       status, downloaded_files, error, created_at, updated_at
                FROM file_download_requests
                WHERE id = ?
            """, (request_id,))

            row = cursor.fetchone()
            conn.close()

            if row:
                request = FileDownloadRequest(
                    id=row[0],
                    discord_message_id=row[1],
                    discord_channel_id=row[2],
                    save_directory=row[3],
                    status=row[4],
                    downloaded_files=row[5],
                    error=row[6],
                    created_at=row[7],
                    updated_at=row[8]
                )

                # 如果已完成或失败，返回结果
                if request.status in (FileDownloadRequestStatus.COMPLETED.value, FileDownloadRequestStatus.FAILED.value):
                    return request

            # 等待一段时间后重试
            time.sleep(0.5)

        return None

    def cleanup_old_file_download_requests(self, retention_hours: int = 24):
        """清理旧的文件下载请求"""
        if retention_hours == 0:
            return

        cutoff_time = datetime.now() - timedelta(hours=retention_hours)

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            DELETE FROM file_download_requests
            WHERE created_at < ? AND status IN (?, ?)
        """, (cutoff_time.isoformat(), FileDownloadRequestStatus.COMPLETED.value, FileDownloadRequestStatus.FAILED.value))

        deleted_count = cursor.rowcount
        conn.commit()
        conn.close()

        return deleted_count

    def delete_session(self, session_key: str, working_dir: str = None) -> bool:
        """
        删除指定会话（包括数据库记录和 Claude Code 会话文件）

        Args:
            session_key: 会话标识
            working_dir: 工作目录（可选），用于删除 Claude Code 会话文件

        Returns:
            是否成功删除
        """
        import os
        from pathlib import Path

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            DELETE FROM sessions WHERE session_key = ?
        """, (session_key,))

        deleted = cursor.rowcount > 0
        conn.commit()
        conn.close()

        # 如果提供了工作目录，同时删除 Claude Code 的会话文件
        if working_dir and deleted:
            try:
                self.delete_claude_session_files(working_dir)
            except Exception as e:
                log.log(f"⚠️ 删除 Claude 会话文件时出错: {e}")

        return deleted

    def add_message_request(self, message_request: MessageRequest) -> int:
        """添加消息发送请求到队列"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        now = datetime.now().isoformat()
        message_request.created_at = now
        message_request.updated_at = now

        cursor.execute("""
            INSERT INTO message_requests (
                content, user_id, channel_id, use_embed,
                embed_title, embed_color, tag, status, result, error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            message_request.content,
            message_request.user_id,
            message_request.channel_id,
            1 if message_request.use_embed else 0,
            message_request.embed_title,
            message_request.embed_color,
            message_request.tag,
            message_request.status,
            message_request.result,
            message_request.error,
            message_request.created_at,
            message_request.updated_at
        ))

        request_id = cursor.lastrowid
        conn.commit()
        conn.close()

        return request_id

    def get_next_message_request(self) -> Optional[MessageRequest]:
        """获取下一个待处理的消息发送请求"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT id, content, user_id, channel_id, use_embed,
                   embed_title, embed_color, tag, status, result, error, created_at, updated_at
            FROM message_requests
            WHERE status = ?
            ORDER BY created_at ASC
            LIMIT 1
        """, (MessageRequestStatus.PENDING.value,))

        row = cursor.fetchone()
        conn.close()

        if row:
            return MessageRequest(
                id=row[0],
                content=row[1],
                user_id=row[2],
                channel_id=row[3],
                use_embed=bool(row[4]),
                embed_title=row[5],
                embed_color=row[6],
                tag=row[7] or MessageTag.DEFAULT.value,
                status=row[8],
                result=row[9],
                error=row[10],
                created_at=row[11],
                updated_at=row[12]
            )
        return None

    def update_message_request_status(self, request_id: int, status: MessageRequestStatus,
                                   result: Optional[str] = None, error: Optional[str] = None):
        """更新消息发送请求状态"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        now = datetime.now().isoformat()

        if result is not None:
            cursor.execute("""
                UPDATE message_requests
                SET status = ?, result = ?, updated_at = ?
                WHERE id = ?
            """, (status.value, result, now, request_id))
        elif error is not None:
            cursor.execute("""
                UPDATE message_requests
                SET status = ?, error = ?, updated_at = ?
                WHERE id = ?
            """, (status.value, error, now, request_id))
        else:
            cursor.execute("""
                UPDATE message_requests
                SET status = ?, updated_at = ?
                WHERE id = ?
            """, (status.value, now, request_id))

        conn.commit()
        conn.close()

    def get_message_request(self, request_id: int, timeout: float = 30.0) -> Optional[MessageRequest]:
        """
        获取消息发送请求及其结果（等待处理完成）

        Args:
            request_id: 请求 ID
            timeout: 超时时间（秒），默认 30 秒

        Returns:
            完成的消息请求，如果超时或失败则返回 None
        """
        import time
        start_time = time.time()

        while time.time() - start_time < timeout:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()

            cursor.execute("""
                SELECT id, content, user_id, channel_id, use_embed,
                       embed_title, embed_color, tag, status, result, error, created_at, updated_at
                FROM message_requests
                WHERE id = ?
            """, (request_id,))

            row = cursor.fetchone()
            conn.close()

            if row:
                request = MessageRequest(
                    id=row[0],
                    content=row[1],
                    user_id=row[2],
                    channel_id=row[3],
                    use_embed=bool(row[4]),
                    embed_title=row[5],
                    embed_color=row[6],
                    tag=row[7] or MessageTag.DEFAULT.value,
                    status=row[8],
                    result=row[9],
                    error=row[10],
                    created_at=row[11],
                    updated_at=row[12]
                )

                # 如果已完成或失败，返回结果
                if request.status in (MessageRequestStatus.COMPLETED.value, MessageRequestStatus.FAILED.value):
                    return request

            # 等待一段时间后重试
            time.sleep(0.5)

        return None

    def cleanup_old_message_requests(self, retention_hours: int = 24):
        """清理旧的消息发送请求"""
        if retention_hours == 0:
            return

        cutoff_time = datetime.now() - timedelta(hours=retention_hours)

        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            DELETE FROM message_requests
            WHERE created_at < ? AND status IN (?, ?)
        """, (cutoff_time.isoformat(), MessageRequestStatus.COMPLETED.value, MessageRequestStatus.FAILED.value))

        deleted_count = cursor.rowcount
        conn.commit()
        conn.close()

    # ========== 微信通知 outbox（notify_weixin） ==========

    def add_notify(self, username: Optional[str], content: str, source_desc: Optional[str] = None,
                   file_paths: Optional[List[str]] = None) -> int:
        """添加微信通知到 outbox（file_paths 非空时以 JSON 数组写入 file_paths 列，供 notify_weixin_file 发附件；纯文字通知写 NULL）"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        file_paths_json = json.dumps(file_paths, ensure_ascii=False) if file_paths else None
        cursor.execute("""
            INSERT INTO weixin_notify_outbox (username, content, status, created_at, source_desc, file_paths)
            VALUES (?, ?, 'pending', ?, ?, ?)
        """, (username, content, datetime.now().isoformat(), source_desc, file_paths_json))

        notify_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return notify_id

    def get_pending_notifies(self, limit: int = 5) -> List[dict]:
        """获取待发送的微信通知（按 id 升序；file_paths 解析为 list，纯文字通知为 None）"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT id, username, content, status, source_desc, file_paths
            FROM weixin_notify_outbox
            WHERE status = 'pending'
            ORDER BY id ASC
            LIMIT ?
        """, (limit,))
        rows = cursor.fetchall()
        conn.close()

        result = []
        for row in rows:
            file_paths = None
            if row[5]:
                try:
                    parsed = json.loads(row[5])
                    file_paths = parsed if isinstance(parsed, list) else None
                except (ValueError, TypeError) as e:
                    log.log(f"⚠️ 微信通知 #{row[0]} file_paths 解析失败（当作无附件处理）: {e}")
                    file_paths = None
            result.append({
                "id": row[0], "username": row[1], "content": row[2], "status": row[3],
                "source_desc": row[4], "file_paths": file_paths,
            })
        return result

    # ========== Discord 频道名缓存（notify_weixin 来源前缀用） ==========

    def upsert_channel_name(self, channel_id: int, name: str):
        """更新 Discord 频道名缓存（存在则更新，不存在则插入）"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            INSERT INTO discord_channels (channel_id, name, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                name = excluded.name,
                updated_at = excluded.updated_at
        """, (channel_id, name, datetime.now().isoformat()))

        conn.commit()
        conn.close()

    def get_channel_name(self, channel_id: int) -> Optional[str]:
        """获取 Discord 频道名缓存"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT name FROM discord_channels WHERE channel_id = ?
        """, (channel_id,))
        row = cursor.fetchone()
        conn.close()

        return row[0] if row else None

    # ========== 微信发送额度计数（context_token 每条 10 条额度） ==========

    def reset_weixin_quota(self, username: str, token: str):
        """重置微信发送额度（用户发新消息 = 新 token = 额度重置）"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            INSERT OR REPLACE INTO weixin_quota (username, token, used, updated_at)
            VALUES (?, ?, 0, ?)
        """, (username, token, datetime.now().isoformat()))

        conn.commit()
        conn.close()

    def incr_weixin_quota(self, username: str, token: str) -> int:
        """累加微信发送额度并返回已用条数

        规则：无记录或 token 与存量不一致（新 token = 新额度）时按 used=0 起算并更新 token。
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT token, used FROM weixin_quota WHERE username = ?
        """, (username,))
        row = cursor.fetchone()

        if row is None or row[0] != token:
            used = 0
        else:
            used = row[1] or 0

        used += 1

        cursor.execute("""
            INSERT OR REPLACE INTO weixin_quota (username, token, used, updated_at)
            VALUES (?, ?, ?, ?)
        """, (username, token, used, datetime.now().isoformat()))

        conn.commit()
        conn.close()
        return used

    def mark_notify_finished(self, notify_id: int, error: Optional[str] = None):
        """标记微信通知为终态（error 为空 → sent，否则 failed）"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        now = datetime.now().isoformat()
        if error:
            cursor.execute("""
                UPDATE weixin_notify_outbox
                SET status = 'failed', error = ?, sent_at = ?
                WHERE id = ?
            """, (error, now, notify_id))
        else:
            cursor.execute("""
                UPDATE weixin_notify_outbox
                SET status = 'sent', sent_at = ?
                WHERE id = ?
            """, (now, notify_id))

        conn.commit()
        conn.close()

    # ========== 消息序列相关方法 ==========

    def add_message_sequence(self, message_id: int, sequence_index: int, content_block_index: int,
                            item_type: str, item_data: dict, tool_use_index: int = None):
        """添加消息序列项（代理到 MessageSequenceManager）"""
        self._sequences.add_message_sequence(message_id, sequence_index, content_block_index, item_type, item_data, tool_use_index)

    def get_pending_message_sequences(self, message_id: int, limit: int = 10) -> list:
        """获取待发送的消息序列（代理到 MessageSequenceManager）"""
        return self._sequences.get_pending_message_sequences(message_id, limit)

    def get_messages_with_pending_sequences(self, channel_type: str, limit: int = 1) -> List[dict]:
        """获取有待发送序列的消息列表（代理到 MessageSequenceManager）"""
        return self._sequences.get_messages_with_pending_sequences(channel_type, limit)

    def mark_sequence_sent(self, sequence_id: int):
        """标记消息序列项为已发送（代理到 MessageSequenceManager）"""
        self._sequences.mark_sequence_sent(sequence_id)

    def get_max_sequence_index(self, message_id: int) -> int:
        """获取指定消息的最大 sequence_index（代理到 MessageSequenceManager）"""
        return self._sequences.get_max_sequence_index(message_id)

    def get_message_sequences_stats(self, message_id: int) -> dict:
        """获取消息序列统计信息（代理到 MessageSequenceManager）"""
        return self._sequences.get_message_sequences_stats(message_id)

    def cleanup_message_sequences(self, message_id: int):
        """清理已发送的消息序列（代理到 MessageSequenceManager）"""
        return self._sequences.cleanup_message_sequences(message_id)

    def is_last_text_sequence(self, message_id: int, sequence_id: int) -> bool:
        """判断是否为该消息最后一条 text 序列（代理到 MessageSequenceManager）"""
        return self._sequences.is_last_text_sequence(message_id, sequence_id)
