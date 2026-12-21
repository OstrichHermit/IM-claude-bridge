"""
Discord Bot - 消息序列发送模块
负责按顺序发送消息序列（文本、表情包、工具调用卡片等）
"""
import discord
import asyncio
import os
import time
import traceback
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from shared.message_queue import MessageStatus
from shared.logger import get_logger
from shared.quota_monitor import fetch_quota_summary
from shared.context_usage import format_context_usage

log = get_logger("DiscordBot", "discord")


class DiscordSequenceSenderMixin:
    """消息序列发送 Mixin"""

    async def _send_quota_notice(self, channel, message_id=None):
        """响应全部发送完后追加提示：先上下文用量、后智谱额度（失败静默；被打断的响应不提示）"""
        try:
            context_enabled = self.config.context_monitor_enabled
            quota_enabled = self.config.quota_monitor_enabled
            if not channel or not (context_enabled or quota_enabled):
                return
            # 打断结束的响应（引导模式自动打断 / 手动中止）不发提示
            if message_id is not None and self.message_queue.is_message_aborted(message_id):
                return
            # 1. 上下文用量：读本地库（消息级），有统计值才发
            if context_enabled and message_id is not None:
                tokens = self.message_queue.get_message_context_usage(message_id)
                if tokens:
                    await channel.send(f"```\n{format_context_usage(tokens, self.config.context_window_tokens)}\n```")
            # 2. 智谱额度
            if quota_enabled:
                entries = await asyncio.to_thread(fetch_quota_summary)
                if not entries:
                    return
                for entry in entries:
                    await channel.send(f"```\n{entry}\n```")
        except Exception as e:
            log.log(f"⚠️ 额度提示发送失败（已忽略）: {e}")

    async def _send_work_notice(self, channel, message_id=None):
        """AI 工作过程中每隔 N 条已发消息插入一次查询卡片：先上下文用量、后智谱额度（样式同 /context 和 /quota；失败静默）"""
        try:
            context_enabled = self.config.context_monitor_enabled
            quota_enabled = self.config.quota_monitor_enabled
            if not channel or not (context_enabled or quota_enabled):
                return
            if message_id is not None and self.message_queue.is_message_aborted(message_id):
                return
            # 1. 上下文用量：读本地库（message_delta 实时落库的值），有统计值才发
            if context_enabled and message_id is not None:
                tokens = self.message_queue.get_message_context_usage(message_id)
                if tokens:
                    await channel.send(embed=self._build_context_embed(tokens))
            # 2. 智谱额度：查不到就不发（工作中途不发红色失败卡片）
            if quota_enabled:
                entries = await asyncio.to_thread(fetch_quota_summary)
                if entries:
                    await channel.send(embed=self._build_quota_embed(entries))
        except Exception as e:
            log.log(f"⚠️ 工作中途查询卡片发送失败（已忽略）: {e}")

    def _quota_notice_wait_for_ask(self, message_id):
        """AskUserQuestion 挂起且提问卡片尚未发出时返回 True：结尾提示让位等待，
        保证顺序为提问卡片在前、上下文/额度提示在后（提问卡片由 check_pending_asks_loop 独立轮询发出）。

        超过 8 秒仍未发出则放行（兜底：提问卡片发送失败时提示不至于永久卡住）
        """
        try:
            for item in self.message_queue.list_pending_asks():
                payload = item.get("pending_ask") or {}
                if payload.get("message_id") != message_id:
                    continue
                if self.message_queue.get_ask_view_message_id(item.get("session_key")) is not None:
                    return False
                entry = self.pending_messages.get(message_id)
                if entry is not None:
                    now = time.monotonic()
                    deadline = entry.get("ask_notice_deadline")
                    if deadline is None:
                        entry["ask_notice_deadline"] = now + 8.0
                        log.log(f"⏳ [消息 #{message_id}] AskUserQuestion 卡片未发出，上下文/额度提示让位等待")
                    elif now >= deadline:
                        return False
                return True
        except Exception as e:
            log.log(f"⚠️ AskUserQuestion 提示顺序检查失败（忽略）: {e}")
        return False

    async def check_message_sequences(self):
        """检查并发送消息序列（统一的发送任务）"""
        await self.wait_until_ready()

        log.log("🌊 消息序列检查任务已启动")

        # 追踪每个消息的发送状态
        message_states = {}

        while not self.is_closed():
            try:
                # 获取有待发送序列的消息
                messages = self.message_queue.get_messages_with_pending_sequences('discord', limit=1)

                if not messages:
                    # 没有待发送的序列，检查 pending_messages 中的消息是否完成
                    for message_id in list(self.pending_messages.keys()):
                        stats = self.message_queue.get_message_sequences_stats(message_id)

                        # 检查 AI 响应是否已完成，且所有序列都已发送
                        if stats["total"] > 0 and stats["total"] == stats["sent"] and self.message_queue.is_ai_response_complete(message_id):
                            # AskUserQuestion 挂起时等提问卡片发出后再发提示（保证卡片顺序）
                            if self._quota_notice_wait_for_ask(message_id):
                                continue
                            # 先取 channel 引用（必须在清理缓存前），发送智谱额度提示
                            channel = (self.pending_messages.get(message_id) or {}).get("channel")
                            await self._send_quota_notice(channel, message_id)
                            # 1. 停止正在输入状态
                            self.stop_typing_indicator(message_id)
                            # 2. 所有序列都已发送，清理数据库相关序列
                            self.message_queue.cleanup_message_sequences(message_id)
                            # 3. 更新消息状态为 COMPLETED（防止重复加载）
                            self.message_queue.update_status(message_id, MessageStatus.COMPLETED)
                            # 4. 清理内存缓存，防止内存泄漏
                            if message_id in message_states:
                                del message_states[message_id]
                            if message_id in self.pending_messages:
                                del self.pending_messages[message_id]

                    # 等待一会儿再检查
                    await asyncio.sleep(0.5)
                    continue

                message_info = messages[0]
                message_id = message_info['id']
                channel_id = message_info['discord_channel_id']
                user_id = message_info['discord_user_id']
                is_dm = message_info['is_dm']
                username = message_info['username']

                try:

                    # 发现未追踪的消息：立即占位 + 启动 typing indicator（和微信 bot 一致的兜底机制）
                    if message_id not in self.pending_messages:
                        log.log(f"📨 [消息 #{message_id}] 已加载未追踪消息: {username}")

                        # 解析频道
                        channel = None
                        if is_dm:
                            user = self.get_user(user_id)
                            if not user:
                                try:
                                    user = await self.fetch_user(user_id)
                                except (discord.NotFound, Exception):
                                    pass
                            if user:
                                try:
                                    channel = await user.create_dm()
                                except (discord.NotFound, discord.Forbidden):
                                    pass
                        else:
                            channel = self.get_channel(channel_id)

                        if channel:
                            typing_task = asyncio.create_task(
                                self._maintain_typing_indicator(channel)
                            )
                            self.pending_messages[message_id] = {
                                "channel": channel,
                                "user_message": None,
                                "confirmation_msg": None,
                                "start_time": asyncio.get_event_loop().time(),
                                "content": "",
                                "notified_processing": False,
                                "typing_task": typing_task,
                                "typing_active": True,
                            }
                        else:
                            # 频道解析失败，仍然占位（避免重复尝试解析）
                            self.pending_messages[message_id] = {
                                "channel": None,
                                "user_message": None,
                                "confirmation_msg": None,
                                "start_time": asyncio.get_event_loop().time(),
                                "content": "",
                                "notified_processing": False,
                                "typing_task": None,
                                "typing_active": False,
                            }

                    # 初始化消息状态
                    if message_id not in message_states:
                        message_states[message_id] = {"pending": [], "sent": 0}

                    # 获取待发送的序列项（每次只取一条，确保严格按顺序发送）
                    pending_sequences = self.message_queue.get_pending_message_sequences(message_id, limit=1)

                    if not pending_sequences:
                        # 没有待发送的序列，检查是否完成
                        stats = self.message_queue.get_message_sequences_stats(message_id)
                        log.log(f"🔍 [消息 #{message_id}] 序列统计: total={stats['total']}, pending={stats['pending']}, sent={stats['sent']}")

                        # 检查 AI 响应是否已完成，且所有序列都已发送
                        if stats["total"] > 0 and stats["pending"] == 0 and self.message_queue.is_ai_response_complete(message_id):
                            # AskUserQuestion 挂起时等提问卡片发出后再发提示（保证卡片顺序）
                            if self._quota_notice_wait_for_ask(message_id):
                                await asyncio.sleep(0.1)
                                continue
                            log.log(f"✅ [消息 #{message_id}] 所有序列已发送，停止 typing indicator")
                            # 先取 channel 引用（必须在清理缓存前），发送智谱额度提示
                            channel = (self.pending_messages.get(message_id) or {}).get("channel")
                            await self._send_quota_notice(channel, message_id)
                            # 1. 停止正在输入状态
                            self.stop_typing_indicator(message_id)
                            # 2. 所有序列都已发送，清理数据库相关序列
                            self.message_queue.cleanup_message_sequences(message_id)
                            # 3. 更新消息状态为 COMPLETED（防止重复加载）
                            self.message_queue.update_status(message_id, MessageStatus.COMPLETED)
                            # 4. 清理内存缓存，防止内存泄漏
                            if message_id in message_states:
                                del message_states[message_id]
                            if message_id in self.pending_messages:
                                del self.pending_messages[message_id]
                        else:
                            # 还未完成，等待下一轮
                            await asyncio.sleep(0.1)
                        continue

                    # 获取频道
                    if is_dm:
                        user = self.get_user(user_id)
                        if not user:
                            try:
                                user = await self.fetch_user(user_id)
                            except discord.NotFound:
                                # 用户不存在，标记消息为失败并清理
                                log.log(f"❌ 消息 #{message_id} 发送失败: 用户不存在 (user_id={user_id})")
                                self.message_queue.cleanup_message_sequences(message_id)
                                self.message_queue.update_status(message_id, MessageStatus.FAILED, error=f"用户不存在: {user_id}")
                                continue
                            except Exception as e:
                                log.log(f"⚠️  获取用户失败: {user_id}, 错误: {e}")
                                continue
                        if not user:
                            continue
                        try:
                            channel = await user.create_dm()
                        except discord.NotFound:
                            # 无法创建 DM（用户不存在），标记消息为失败
                            log.log(f"❌ 消息 #{message_id} 发送失败: 无法创建私聊频道 (user_id={user_id})")
                            self.message_queue.cleanup_message_sequences(message_id)
                            self.message_queue.update_status(message_id, MessageStatus.FAILED, error=f"无法创建私聊频道: {user_id}")
                            continue
                        except discord.Forbidden:
                            # 没有权限创建 DM
                            log.log(f"❌ 消息 #{message_id} 发送失败: 没有权限创建私聊频道 (user_id={user_id})")
                            self.message_queue.cleanup_message_sequences(message_id)
                            self.message_queue.update_status(message_id, MessageStatus.FAILED, error=f"没有权限创建私聊频道: {user_id}")
                            continue
                    else:
                        channel = self.get_channel(channel_id)
                        if not channel:
                            # 频道不存在，标记消息为失败并清理
                            log.log(f"❌ 消息 #{message_id} 发送失败: 频道不存在 (channel_id={channel_id})")
                            self.message_queue.cleanup_message_sequences(message_id)
                            self.message_queue.update_status(message_id, MessageStatus.FAILED, error=f"频道不存在: {channel_id}")
                            continue

                    # 发送序列项（只有一条）
                    seq = pending_sequences[0]
                    seq_id = seq["id"]
                    seq_index = seq["sequence_index"]
                    item_type = seq["item_type"]
                    item_data = seq["item_data"]
                    tool_use_index = seq.get("tool_use_index")  # 获取工具调用索引

                    try:
                        message_sent = False
                        if item_type == "text":
                            # 发送文本消息
                            text = item_data.get("text", "")
                            if text and text.strip():
                                await self._send_long_message(channel, text.strip())
                                message_sent = True

                        elif item_type == "sticker":
                            # 表情包：从 item_data 获取文件路径，发送为图片
                            sticker_path = item_data.get("file_path", "") if item_data else ""
                            if sticker_path and os.path.exists(sticker_path):
                                try:
                                    file = discord.File(sticker_path)
                                    await channel.send(file=file)
                                    message_sent = True
                                    log.log(f"✅ [消息 #{message_id}] 已发送表情包: {os.path.basename(sticker_path)}")
                                except Exception as e:
                                    log.log(f"❌ [消息 #{message_id}] 表情包发送失败: {sticker_path} - {e}")
                            else:
                                log.log(f"⚠️ [消息 #{message_id}] 表情包文件不存在: {sticker_path}")

                        elif item_type == "tool_use":
                            # 发送工具调用通知（直接发送，不使用队列）
                            tool_name = item_data.get("name", "")
                            tool_input = item_data.get("input", {})

                            # 过滤管理命令的工具调用通知（避免噪音）
                            should_skip = False
                            if tool_name == "Bash" and tool_input.get("command"):
                                command = tool_input["command"]
                                management_keywords = ["restart.bat", "stop.bat", "start.bat", "shutdown.bat", "im_claude_bridge_manager.py"]
                                if any(keyword in command.lower() for keyword in management_keywords):
                                    should_skip = True

                            # AskUserQuestion 由 check_pending_asks_loop 轮询接管，
                            # 这里跳过 Embed 卡片渲染（避免重复发送）。
                            # 仍保留 tool_use_messages 记录（用于工具卡片染色）。
                            if tool_name == "AskUserQuestion":
                                should_skip = True

                            if not should_skip:
                                # 构建工具调用Embed
                                TOOL_EMOJIS = self.config.tool_emoji_mapping
                                is_mcp = tool_name.startswith('mcp__')

                                if is_mcp:
                                    parts = tool_name.split('__')
                                    if len(parts) >= 3:
                                        mcp_server = parts[1]
                                        mcp_tool = parts[2]
                                        display_title = f"MCP {mcp_server}"
                                        emoji = TOOL_EMOJIS.get(tool_name)
                                        if emoji is None:
                                            emoji = TOOL_EMOJIS.get(mcp_server, "🔧")

                                        embed = discord.Embed(
                                            title=f"{emoji} {display_title}",
                                            color=discord.Color.blue()
                                        )
                                        embed.description = mcp_tool
                                    else:
                                        emoji = TOOL_EMOJIS.get(tool_name, "🔧")
                                        embed = discord.Embed(
                                            title=f"{emoji} {tool_name}",
                                            color=discord.Color.blue()
                                        )
                                        embed.description = "无参数"
                                else:
                                    emoji = TOOL_EMOJIS.get(tool_name, "🔧")
                                    embed = discord.Embed(
                                        title=f"{emoji} {tool_name}",
                                        color=discord.Color.blue()
                                    )

                                    # 智能显示参数（为每个工具定制显示内容）
                                    display_value = None

                                    if tool_name == 'Read':
                                        # Read: 显示文件路径
                                        display_value = tool_input.get('file_path', '无路径')
                                    elif tool_name == 'Write':
                                        # Write: 显示文件路径
                                        display_value = tool_input.get('file_path', '无路径')
                                    elif tool_name == 'Edit':
                                        # Edit: 显示文件路径
                                        display_value = tool_input.get('file_path', '无路径')
                                    elif tool_name == 'Glob':
                                        # Glob: 显示路径和 pattern
                                        pattern = tool_input.get('pattern', '无 pattern')
                                        path = tool_input.get('path', '')
                                        if path:
                                            display_value = f"{path}: {pattern}"
                                        else:
                                            display_value = pattern
                                    elif tool_name == 'Grep':
                                        # Grep: 显示 pattern
                                        display_value = tool_input.get('pattern', '无 pattern')
                                    elif tool_name == 'Bash':
                                        # Bash: 显示命令（截断）
                                        cmd = tool_input.get('command', '')
                                        if len(cmd) > 100:
                                            cmd = cmd[:97] + "..."
                                        display_value = cmd
                                    elif tool_name == 'WebSearch':
                                        # WebSearch: 显示 query
                                        display_value = tool_input.get('query', '无 query')
                                    elif tool_name == 'Skill':
                                        # Skill: 显示 skill 名称
                                        display_value = tool_input.get('skill', '无 skill')
                                    elif tool_name == 'Agent':
                                        # Agent: 显示描述和 subagent_type
                                        desc = tool_input.get('description', '')
                                        subagent = tool_input.get('subagent_type', 'general-purpose')
                                        display_value = f"{subagent}: {desc}"
                                    elif tool_name == 'EnterPlanMode':
                                        # EnterPlanMode: 无需显示参数
                                        display_value = "进入计划模式"
                                    elif tool_name == 'ExitPlanMode':
                                        # ExitPlanMode: 无需显示参数
                                        display_value = "退出计划模式"
                                    elif tool_name == 'AskUserQuestion':
                                        # AskUserQuestion: 显示每个问题的内容和选项
                                        questions = tool_input.get('questions', [])
                                        question_lines = []
                                        for i, q in enumerate(questions, 1):
                                            question_text = q.get('question', '无问题')
                                            question_lines.append(f"Q{i}: {question_text}")

                                            # 显示选项
                                            options = q.get('options', [])
                                            if options:
                                                for opt in options:
                                                    label = opt.get('label', '无标签')
                                                    desc = opt.get('description', '')
                                                    if desc:
                                                        question_lines.append(f"  - {label}: {desc}")
                                                    else:
                                                        question_lines.append(f"  - {label}")

                                        display_value = '\n'.join(question_lines)
                                    elif tool_name == 'TodoWrite':
                                        # TodoWrite: 显示所有任务（不截断）
                                        todos = tool_input.get('todos', [])

                                        if not todos:
                                            display_value = "无任务"
                                        else:
                                            # 统计各状态任务数量
                                            status_counts = {'pending': 0, 'in_progress': 0, 'completed': 0}
                                            for todo in todos:
                                                status = todo.get('status', 'pending')
                                                if status in status_counts:
                                                    status_counts[status] += 1

                                            # 构建任务列表（按状态分组：已完成 → 进行中 → 待办中）
                                            todo_lines = []

                                            # 1. 显示已完成任务
                                            completed_tasks = [t for t in todos if t.get('status') == 'completed']
                                            if completed_tasks:
                                                todo_lines.append("已完成:")
                                                for todo in completed_tasks:
                                                    content = todo.get('content', '')
                                                    todo_lines.append(f"  • {content}")
                                                todo_lines.append("")

                                            # 2. 显示进行中任务
                                            in_progress_tasks = [t for t in todos if t.get('status') == 'in_progress']
                                            if in_progress_tasks:
                                                todo_lines.append("进行中:")
                                                for todo in in_progress_tasks:
                                                    active_form = todo.get('activeForm', todo.get('content', ''))
                                                    todo_lines.append(f"  • {active_form}")
                                                todo_lines.append("")

                                            # 3. 显示待办中任务
                                            pending_tasks = [t for t in todos if t.get('status') == 'pending']
                                            if pending_tasks:
                                                todo_lines.append("📋 待办中:")
                                                for todo in pending_tasks:
                                                    content = todo.get('content', '')
                                                    todo_lines.append(f"  • {content}")
                                                todo_lines.append("")

                                            # 添加进度统计
                                            total = len(todos)
                                            completed = status_counts['completed']
                                            if completed > 0:
                                                todo_lines.append(f"进度: {completed}/{total} ({completed*100//total}%)")
                                            else:
                                                todo_lines.append(f"总任务: {total} 个")

                                            display_value = '\n'.join(todo_lines)
                                    elif tool_name == 'CronCreate':
                                        # CronCreate: 显示 cron 表达式
                                        display_value = tool_input.get('cron', '无 cron')
                                    elif tool_name == 'CronDelete':
                                        # CronDelete: 显示任务 ID
                                        display_value = tool_input.get('id', '无 id')
                                    elif tool_name == 'CronList':
                                        # CronList: 无参数
                                        display_value = "列出定时任务"
                                    elif tool_name == 'TaskOutput':
                                        # TaskOutput: 显示任务 ID
                                        display_value = tool_input.get('task_id', '无 id')
                                    elif tool_name == 'TaskStop':
                                        # TaskStop: 显示任务 ID
                                        display_value = tool_input.get('task_id', '无 id')
                                    elif tool_name == 'NotebookEdit':
                                        # NotebookEdit: 显示 notebook 路径
                                        display_value = tool_input.get('notebook_path', '无路径')
                                    elif tool_name == 'ListMcpResourcesTool':
                                        # ListMcpResourcesTool: 显示服务器名
                                        display_value = tool_input.get('server', '全部服务器')
                                    elif tool_name == 'ReadMcpResourceTool':
                                        # ReadMcpResourceTool: 显示服务器和 URI
                                        server = tool_input.get('server', '')
                                        uri = tool_input.get('uri', '')
                                        display_value = f"{server}: {uri}"
                                    elif tool_name == 'EnterWorktree':
                                        # EnterWorktree: 显示名称
                                        display_value = tool_input.get('name', '默认名称')
                                    elif tool_name == 'ExitWorktree':
                                        # ExitWorktree: 显示操作
                                        action = tool_input.get('action', 'keep')
                                        display_value = f"操作: {action}"
                                    elif 'prompt' in tool_input:
                                        # 有 prompt 字段的工具（完整显示，不截断）
                                        display_value = tool_input['prompt']
                                    else:
                                        # 其他工具：显示第一个参数
                                        if tool_input:
                                            first_key = list(tool_input.keys())[0]
                                            first_value = str(tool_input[first_key])
                                            if len(first_value) > 50:
                                                first_value = first_value[:47] + "..."
                                            display_value = f"{first_key}: {first_value}"
                                        else:
                                            display_value = "无参数"

                                    if display_value:
                                        embed.description = display_value
                                    else:
                                        embed.description = "无参数"

                                # 直接发送Embed（不使用队列）
                                sent_message = await channel.send(embed=embed)
                                message_sent = True

                                # 保存消息引用（用于后续更新）
                                if sent_message:
                                    # 使用正确的tool_use_index（而不是sequence_index）
                                    # 私聊时 channel_id 为 None，需存 user_id 供轮询器 get_user 定位 DM 频道
                                    ref_tool_use_index = tool_use_index if tool_use_index is not None else seq_index
                                    self.message_queue.save_tool_use_message_ref(
                                        message_id,
                                        ref_tool_use_index,
                                        sent_message.id,
                                        user_id if is_dm else channel_id,
                                        is_dm,
                                        channel_type='discord'
                                    )

                        elif item_type == "file":
                            # 文件发送：从 item_data 获取文件路径列表，发送为 Discord 文件
                            file_paths = item_data.get("file_paths", []) if item_data else []
                            valid_files = []
                            for fp in file_paths:
                                if os.path.exists(fp):
                                    valid_files.append(discord.File(fp))

                            if valid_files:
                                try:
                                    await channel.send(files=valid_files)
                                    message_sent = True
                                    log.log(f"✅ [消息 #{message_id}] 已发送 {len(valid_files)} 个文件")
                                except Exception as e:
                                    log.log(f"❌ [消息 #{message_id}] 文件发送失败: {e}")
                            else:
                                log.log(f"⚠️ [消息 #{message_id}] 没有有效的文件可发送")

                        # 标记为已发送
                        self.message_queue.mark_sequence_sent(seq_id)

                        # AI 工作中途查询卡片：每实际发出 interval 条消息插一次（AI 已跑完则由末尾的 _send_quota_notice 负责，不重复发）
                        if message_sent:
                            state = message_states[message_id]
                            state["sent"] = state.get("sent", 0) + 1
                            interval = self.config.work_notice_interval
                            if (self.config.work_notice_enabled and interval > 0
                                    and state["sent"] % interval == 0
                                    and not self.message_queue.is_ai_response_complete(message_id)):
                                await self._send_work_notice(channel, message_id)

                        # 控制发送速率，避免触发Discord速率限制
                        await asyncio.sleep(self.config.queue_send_interval)

                    except discord.NotFound as e:
                        # 频道/用户不存在，标记消息为失败并清理
                        log.log(f"❌ 消息 #{message_id} 发送失败: 资源不存在 - {e}")
                        self.message_queue.cleanup_message_sequences(message_id)
                        self.message_queue.update_status(message_id, MessageStatus.FAILED, error=f"资源不存在: {e}")
                        traceback.print_exc()
                    except discord.Forbidden as e:
                        # 没有权限，标记消息为失败并清理
                        log.log(f"❌ 消息 #{message_id} 发送失败: 没有权限 - {e}")
                        self.message_queue.cleanup_message_sequences(message_id)
                        self.message_queue.update_status(message_id, MessageStatus.FAILED, error=f"没有权限: {e}")
                        traceback.print_exc()
                    except Exception as e:
                        log.log(f"❌ 发送序列项失败: 消息#{message_id}, 序列#{seq_index}, 错误: {e}")
                        traceback.print_exc()

                except Exception as e:
                    log.log(f"❌ 处理消息序列失败: 消息#{message_id}, 错误: {e}")
                    traceback.print_exc()

                # 极小延迟，避免无消息时CPU空转
                await asyncio.sleep(0.01)

            except Exception as e:
                log.log(f"❌ 检查消息序列时出错: {e}")
                traceback.print_exc()
                await asyncio.sleep(5)
