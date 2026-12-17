"""
Discord Bot - 斜杠命令模块
包含所有斜杠命令和右键菜单的注册与处理
"""
import discord
from discord import app_commands
import os
import sys
import time
import subprocess
import asyncio
import aiohttp
from pathlib import Path

# 添加 shared 目录到 Python 路径
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from shared.message_queue import Message, MessageDirection, MessageStatus, MessageTag, ChannelType, AttachmentInfo
from shared.logger import get_logger
from shared.quota_monitor import fetch_quota_summary, parse_quota_entry
from shared.context_usage import build_context_bar
from shared.text_template import fill_template

log = get_logger("DiscordBot", "discord")


class DiscordCommandsMixin:
    """斜杠命令 Mixin"""

    async def _check_core_command_permission(self, interaction: discord.Interaction, command_name: str) -> bool:
        """核心命令权限检查：命令在 core_commands 列表中时，仅 core_allowed_users 白名单用户可执行。
        通过返回 True；不通过时发送无权限提示并返回 False。"""
        if command_name not in self.config.core_commands:
            return True
        if not self.config.core_allowed_users:
            return True
        if interaction.user.id in self.config.core_allowed_users:
            return True
        embed = discord.Embed(
            title="核心命令无权限",
            description=f"{interaction.user.mention}，`{command_name}` 是核心命令，仅限管理员使用。",
            color=discord.Color.red()
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return False

    async def _check_dm_permission(self, interaction: discord.Interaction) -> bool:
        """私聊白名单检查：仅对发生在私聊中的命令生效，非白名单用户拒绝执行。
        通过返回 True；不通过时发送无权限提示并返回 False。"""
        if not isinstance(interaction.channel, discord.DMChannel):
            return True
        if not self.config.allowed_dm_users:
            return True
        if interaction.user.id in self.config.allowed_dm_users:
            return True
        embed = discord.Embed(
            title="无权限",
            description=f"{interaction.user.mention}，您没有权限在此私聊中使用命令。",
            color=discord.Color.red()
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return False

    def _build_quota_embed(self, entries) -> discord.Embed:
        """构建额度查询 embed：entries 非空 → 绿色「🔋 剩余额度查询」；为空 → 红色「⚠️ 额度查询失败」"""
        if entries:
            # 窗口名（5小时 / 1周）作说明标题，进度条用行内代码
            embed = discord.Embed(
                title="🔋 剩余额度查询",
                color=discord.Color.green()
            )
            parsed = [parse_quota_entry(entry) for entry in entries]
            if len(parsed) == 1:
                # 只有一条时放说明区（没有窗口名时与最初版本一致）
                window, bar, text = parsed[0]
                head = f"`{bar}` {text}"
                if window:
                    head = f"**{window}**\n{head}"
                embed.description = head
            else:
                # 多条时每条一个字段，保证各条"标题到文本"的间距一致；
                # 除最后一条外在文本下方补一个空行，把各条隔开
                for i, (window, bar, text) in enumerate(parsed):
                    value = f"`{bar}` {text}"
                    if i < len(parsed) - 1:
                        value += "\n" + chr(0x200B)
                    embed.add_field(name=window or "额度", value=value, inline=False)
        else:
            embed = discord.Embed(
                title="⚠️ 额度查询失败",
                color=discord.Color.red()
            )
        return embed

    def _build_context_embed(self, tokens) -> discord.Embed:
        """构建上下文用量 embed：tokens 为真时展示进度条，否则提示暂无数据"""
        embed = discord.Embed(
            title="🧠 上下文用量查询",
            color=discord.Color.green()
        )
        if tokens:
            # 与 /quota 单条时的展示方式一致：进度条用行内代码
            bar, text = build_context_bar(tokens, self.config.context_window_tokens)
            embed.description = f"`{bar}` {text}"
        else:
            embed.description = "暂无数据：当前会话还没有产生过回复"
        return embed

    async def add_commands(self):
        """注册斜杠命令"""

        @self.tree.command(name="new", description="开始新的对话上下文（重置当前频道/私聊的会话）")
        async def reset_command(interaction: discord.Interaction):
            """重置当前频道/私聊的 Claude 会话"""
            # 检查用户权限
            if self.config.allowed_users:
                if interaction.user.id not in self.config.allowed_users:
                    embed = discord.Embed(
                        title="无权限",
                        description=f"{interaction.user.mention}，您没有权限执行此操作。",
                        color=discord.Color.red()
                    )
                    await interaction.response.send_message(embed=embed, ephemeral=True)
                    return

            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 判断当前是频道还是私聊
            is_dm = isinstance(interaction.channel, discord.DMChannel)

            # 判断是否需要发送提示卡片（before_new 等待可能超过 Discord 3 秒限制）
            deferred = False
            preset_msg = None
            if self.config.auto_trigger_before_new_enabled and self.config.auto_trigger_before_new_message:
                preset_msg = self.config.auto_trigger_before_new_message
                # 发送提示 Embed 卡片代替 defer
                embed = discord.Embed(
                    title="⏳ 正在进行会话收尾工作...",
                    color=discord.Color.blue()
                )
                embed.add_field(name="提示词内容", value=preset_msg, inline=False)
                embed.add_field(name="说明", value="处理完成后将自动重置会话。", inline=False)
                await interaction.response.send_message(embed=embed)
                deferred = True

            # 获取当前频道/私聊的会话工作目录
            session_key, old_session_id, _, working_dir = self.message_queue.get_or_create_session(
                self.config.working_directory,
                channel_id=interaction.channel.id if not is_dm else None,
                user_id=interaction.user.id if is_dm else None,
                is_dm=is_dm,
                use_temp_session=False,
                temp_session_key=None
            )

            # /new 前自动发送提示词
            if preset_msg:
                auto_msg = Message(
                    id=None,
                    direction=MessageDirection.TO_CLAUDE.value,
                    content=fill_template(
                        preset_msg,
                        username=interaction.user.display_name,
                        user_id=interaction.user.id,
                        channel_id=interaction.channel.id if not is_dm else 0,
                        channel_type='discord',
                        channel_name=interaction.channel.name if not is_dm else ''
                    ),
                    status=MessageStatus.PENDING.value,
                    discord_channel_id=interaction.channel.id if not is_dm else 0,
                    discord_message_id=0,
                    discord_user_id=interaction.user.id,
                    username=interaction.user.display_name,
                    is_dm=is_dm,
                    tag=MessageTag.SYSTEM.value,
                    channel_type=ChannelType.DISCORD.value,
                    attachments=[]
                )
                auto_message_id = self.message_queue.add_message(auto_msg)
                log.log(f"[自动触发] 已发送预设消息 #{auto_message_id} 到当前会话: {preset_msg[:50]}...")

                # 等待消息处理完成后再删除会话，否则消息会被路由到新会话
                max_wait = 120
                waited = 0
                while waited < max_wait:
                    await asyncio.sleep(1)
                    waited += 1
                    status = self.message_queue.get_message_status(auto_message_id)
                    if status in (MessageStatus.COMPLETED, MessageStatus.FAILED):
                        log.log(f"[自动触发] 消息 #{auto_message_id} 已处理完成 (状态: {status.value}, 等待 {waited}秒)")
                        break
                else:
                    log.log(f"[自动触发] 消息 #{auto_message_id} 等待超时 ({max_wait}秒)，继续执行 /new")

            # 清空当前频道/私聊的文件缓存
            cache_key = interaction.user.id if is_dm else interaction.channel.id
            if cache_key in self.pending_attachments:
                cleared_count = len(self.pending_attachments.pop(cache_key))
                log.log(f"[附件缓存] /new 触发清空 cache_key={cache_key}，丢弃 {cleared_count} 个缓存附件")

            # 删除会话（包括数据库记录和 Claude Code 会话文件）
            deleted = self.message_queue.delete_session(session_key, working_dir)

            # 验证重置：重新获取会话，应该生成新的 session_id
            session_key, new_session_id, session_created, _ = self.message_queue.get_or_create_session(
                self.config.working_directory,
                channel_id=interaction.channel.id if not is_dm else None,
                user_id=interaction.user.id if is_dm else None,
                is_dm=is_dm,
                use_temp_session=False,
                temp_session_key=None
            )

            # 发送结果（deferred 用 followup，否则用 response）
            send = interaction.followup.send if deferred else interaction.response.send_message

            if deleted:
                # 判断会话类型用于显示
                session_type = "私聊会话" if is_dm else f"频道 #{interaction.channel.name} 的会话"
                embed = discord.Embed(
                    title="会话已重置",
                    description=f"{interaction.user.mention}，{session_type}已成功重置！",
                    color=discord.Color.green()
                )
                embed.add_field(name="旧的 Session ID", value=f"`{old_session_id[:8]}...` (已删除)", inline=False)
                embed.add_field(name="新的 Session ID", value=f"`{new_session_id[:8]}...`", inline=False)
                embed.add_field(name="说明", value="下次对话将使用新的会话 ID 创建全新上下文。", inline=False)
                await send(embed=embed)
                log.log(f"[会话重置] 用户 {interaction.user.display_name} 重置了 {session_type}")
                log.log(f"[会话重置] Session Key: {session_key}")
                log.log(f"[会话重置] 旧 Session ID: {old_session_id} -> 新 Session ID: {new_session_id}")
                log.log(f"[会话重置] 已删除 Claude Code 会话文件: {working_dir}")
            else:
                embed = discord.Embed(
                    title="没有活跃会话",
                    description=f"{interaction.user.mention}，当前没有找到活跃的会话。",
                    color=discord.Color.orange()
                )
                embed.add_field(name="当前 Session ID", value=f"`{new_session_id[:8]}...`", inline=False)
                await send(embed=embed)

            # /new 后自动触发对话
            if self.config.auto_trigger_after_new_enabled:
                preset_msg = self.config.auto_trigger_after_new_message
                if preset_msg:
                    auto_msg = Message(
                        id=None,
                        direction=MessageDirection.TO_CLAUDE.value,
                        content=fill_template(
                            preset_msg,
                            username=interaction.user.display_name,
                            user_id=interaction.user.id,
                            channel_id=interaction.channel.id if not is_dm else 0,
                            channel_type='discord',
                            channel_name=interaction.channel.name if not is_dm else ''
                        ),
                        status=MessageStatus.PENDING.value,
                        discord_channel_id=interaction.channel.id if not is_dm else 0,
                        discord_message_id=0,
                        discord_user_id=interaction.user.id,
                        username=interaction.user.display_name,
                        is_dm=is_dm,
                        tag=MessageTag.SYSTEM.value,
                        channel_type=ChannelType.DISCORD.value,
                        attachments=[]
                    )
                    auto_message_id = self.message_queue.add_message(auto_msg)
                    log.log(f"[自动触发] 已发送预设消息 #{auto_message_id} 到新会话: {preset_msg[:50]}...")

        @self.tree.command(name="status", description="查看当前会话和系统状态")
        async def status_command(interaction: discord.Interaction):
            """查看当前会话状态"""
            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 判断当前是频道还是私聊
            is_dm = isinstance(interaction.channel, discord.DMChannel)

            # 获取当前频道/私聊的会话信息
            session_key, session_id, session_created, working_dir = self.message_queue.get_or_create_session(
                self.config.working_directory,
                channel_id=interaction.channel.id if not is_dm else None,
                user_id=interaction.user.id if is_dm else None,
                is_dm=is_dm,
                use_temp_session=False,
                temp_session_key=None
            )

            embed = discord.Embed(
                title="📊 IM-Claude-Bridge 状态",
                color=discord.Color.green()
            )

            # 显示会话类型
            session_type = "私聊会话" if is_dm else f"频道 #{interaction.channel.name}"
            embed.add_field(name="📋 会话类型", value=session_type, inline=False)

            # 显示 session ID 和状态（不显示 Key）
            session_info = f"**Session ID**: `{session_id[:8]}...`" if session_id else "`未生成`"
            session_info += f"\n**状态**: {'已创建' if session_created else '未创建'}"
            embed.add_field(name=f"{'✅' if session_created else '⏳'} 当前会话", value=session_info, inline=False)

            embed.add_field(name="📂 工作目录", value=f"`{working_dir}`", inline=False)

            if is_dm:
                mention_status = "不需要 @（私聊）"
            else:
                mention_required = self.message_queue.get_channel_mention_required(
                    interaction.channel.id,
                    default=self.config.mention_required
                )
                mention_status = "需要 @" if mention_required else "不需要 @"
            embed.add_field(name="💬 对话模式", value=mention_status, inline=False)

            # 消息排队模式（私聊固定引导模式）
            if is_dm:
                queue_status = "引导模式"
            else:
                queue_mode = self.message_queue.get_channel_queue_mode(interaction.channel.id)
                queue_status = ("排队模式"
                                if queue_mode == self.message_queue.QUEUE_MODE_QUEUE
                                else "引导模式")
            embed.add_field(name="🚦 消息排队", value=queue_status, inline=False)

            if is_dm:
                split_status = f"{'已开启' if self.config.enable_message_splitting else '已关闭'}（全局配置）"
            else:
                splitting = self.message_queue.get_channel_message_splitting(
                    interaction.channel.id,
                    default=self.config.enable_message_splitting
                )
                split_status = "已开启" if splitting else "已关闭"
            embed.add_field(name="✂️ 换行分割", value=split_status, inline=False)

            if is_dm:
                retain_status = "不适用（私聊）"
            else:
                retain = self.message_queue.get_channel_retain_unmentioned(interaction.channel.id, default=False)
                retain_status = "已开启" if retain else "已关闭"
            embed.add_field(name="🗂️ 历史保留", value=retain_status, inline=False)

            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="quota", description="查询 GLM Coding Plan 剩余额度")
        async def quota_command(interaction: discord.Interaction):
            """查询智谱 GLM Coding Plan 剩余额度"""
            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 额度接口最长 10 秒，先 defer 避免交互超时
            await interaction.response.defer()
            entries = await asyncio.to_thread(fetch_quota_summary)
            embed = self._build_quota_embed(entries)
            await interaction.followup.send(embed=embed)

        @self.tree.command(name="context", description="查询当前会话的上下文用量")
        async def context_command(interaction: discord.Interaction):
            """查询当前会话的上下文用量（只读本地库，不需要 defer）"""
            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 判断当前是频道还是私聊（取会话方式与 /status 一致）
            is_dm = isinstance(interaction.channel, discord.DMChannel)

            session_key, session_id, session_created, working_dir = self.message_queue.get_or_create_session(
                self.config.working_directory,
                channel_id=interaction.channel.id if not is_dm else None,
                user_id=interaction.user.id if is_dm else None,
                is_dm=is_dm,
                use_temp_session=False,
                temp_session_key=None
            )

            tokens = self.message_queue.sessions.get_context_usage(session_key)
            embed = self._build_context_embed(tokens)

            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="stop", description="停止 Discord Bridge 服务")
        async def stop_command(interaction: discord.Interaction):
            """停止 Discord Bridge 服务（需要 60 秒内再次使用 /stop 确认）"""
            # 检查用户权限
            if self.config.allowed_users:
                if interaction.user.id not in self.config.allowed_users:
                    embed = discord.Embed(
                        title="无权限",
                        description=f"{interaction.user.mention}，您没有权限执行此操作。",
                        color=discord.Color.red()
                    )
                    await interaction.response.send_message(embed=embed, ephemeral=True)
                    return

            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 检查核心命令权限
            if not await self._check_core_command_permission(interaction, "stop"):
                return

            import time
            user_id = interaction.user.id
            current_time = time.time()

            # 检查是否有未过期的停止请求
            if user_id in self.stop_requests:
                request_time = self.stop_requests[user_id]["timestamp"]
                time_diff = current_time - request_time

                if time_diff <= 60:  # 60 秒内再次使用 /stop
                    # 确认停止
                    del self.stop_requests[user_id]  # 清除记录

                    embed = discord.Embed(
                        title="正在停止服务",
                        description=f"{interaction.user.mention}，正在停止 Discord Bridge 服务...",
                        color=discord.Color.orange()
                    )
                    embed.add_field(name="说明", value="服务将在几秒钟后停止。", inline=False)
                    await interaction.response.send_message(embed=embed)
                    log.log(f"[停止命令] 用户 {interaction.user.display_name} 确认停止服务")

                    # 执行停止脚本（通过 manager）
                    import subprocess
                    import os

                    try:
                        script_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                        stop_script = os.path.join(script_dir, 'stop.bat')

                        if os.path.exists(stop_script):
                            subprocess.Popen(
                                ["cmd", "/c", stop_script],
                                cwd=script_dir,
                                creationflags=subprocess.CREATE_NO_WINDOW
                            )
                            log.log(f"✅ 停止命令已执行: stop.bat")
                        else:
                            embed = discord.Embed(
                                title="文件未找到",
                                description="找不到 stop.bat 文件",
                                color=discord.Color.red()
                            )
                            await interaction.followup.send(embed=embed)
                            log.log(f"⚠️  stop.bat 不存在: {stop_script}")

                    except Exception as e:
                        embed = discord.Embed(
                            title="停止失败",
                            description=f"错误: {str(e)}",
                            color=discord.Color.red()
                        )
                        await interaction.followup.send(embed=embed)
                        log.log(f"❌ 执行停止命令时出错: {e}")
                        import traceback
                        traceback.print_exc()

                    return

            # 第一次使用 /stop，记录请求
            self.stop_requests[user_id] = {"timestamp": current_time}

            embed = discord.Embed(
                title="确认停止服务",
                description=f"{interaction.user.mention}，确定要停止 Discord Bridge 服务吗？",
                color=discord.Color.orange()
            )
            embed.add_field(name="警告", value="此操作将停止 Bot 和 Bridge，服务将不再响应消息。", inline=False)
            embed.add_field(name="确认方式", value="如需确认，请在 60 秒内再次使用 `/stop` 命令", inline=False)
            await interaction.response.send_message(embed=embed)

            log.log(f"[停止命令] 用户 {interaction.user.display_name} 请求停止服务，等待再次确认...")

        @self.tree.command(name="restart", description="重启 Discord Bridge 服务")
        async def restart_command(interaction: discord.Interaction):
            """重启 Discord Bridge 服务"""
            # 检查用户权限
            if self.config.allowed_users:
                if interaction.user.id not in self.config.allowed_users:
                    embed = discord.Embed(
                        title="无权限",
                        description=f"{interaction.user.mention}，您没有权限执行此操作。",
                        color=discord.Color.red()
                    )
                    await interaction.response.send_message(embed=embed, ephemeral=True)
                    return

            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 检查核心命令权限
            if not await self._check_core_command_permission(interaction, "restart"):
                return

            # 发送确认消息
            embed = discord.Embed(
                title="正在重启服务",
                description=f"{interaction.user.mention}，正在重启 Discord Bridge 服务...",
                color=discord.Color.blue()
            )
            embed.add_field(name="说明", value="请稍候，服务将在几秒钟后重新启动。", inline=False)
            await interaction.response.send_message(embed=embed)
            log.log(f"[重启命令] 用户 {interaction.user.display_name} 触发了服务重启")

            # 执行重启脚本（直接调用 restart.bat，与 Web 界面行为一致）
            import subprocess
            import os

            try:
                # 获取项目根目录
                script_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                restart_script = os.path.join(script_dir, 'restart.bat')

                if os.path.exists(restart_script):
                    # 在后台无窗口执行 restart.bat
                    subprocess.Popen(
                        ["cmd", "/c", restart_script],
                        cwd=script_dir,
                        creationflags=subprocess.CREATE_NO_WINDOW
                    )
                    log.log(f"✅ 重启命令已执行: restart.bat")
                else:
                    embed = discord.Embed(
                        title="文件未找到",
                        description="找不到 restart.bat 文件",
                        color=discord.Color.red()
                    )
                    await interaction.followup.send(embed=embed)
                    log.log(f"⚠️  restart.bat 不存在: {restart_script}")

            except Exception as e:
                embed = discord.Embed(
                    title="重启失败",
                    description=f"错误: {str(e)}",
                    color=discord.Color.red()
                )
                await interaction.followup.send(embed=embed)
                log.log(f"❌ 执行重启命令时出错: {e}")
                import traceback
                traceback.print_exc()

        @self.tree.command(name="abort", description="中止当前正在处理的 Claude 响应")
        async def abort_command(interaction: discord.Interaction):
            """中止当前正在处理的 Claude 响应"""
            # 检查用户权限
            if self.config.allowed_users:
                if interaction.user.id not in self.config.allowed_users:
                    embed = discord.Embed(
                        title="无权限",
                        description="您没有权限执行此操作。",
                        color=discord.Color.red()
                    )
                    await interaction.response.send_message(embed=embed, ephemeral=True)
                    return

            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 查找正在处理的消息（匹配发送命令的频道或私聊）
            if interaction.channel.type == discord.ChannelType.private:
                processing_messages = self.message_queue.get_processing_messages(
                    channel_type=ChannelType.DISCORD.value,
                    user_id=interaction.user.id
                )
            else:
                processing_messages = self.message_queue.get_processing_messages(
                    channel_type=ChannelType.DISCORD.value,
                    channel_id=interaction.channel.id
                )

            if not processing_messages:
                embed = discord.Embed(
                    title="没有正在处理的响应",
                    description="当前没有正在处理的 Claude 响应。",
                    color=discord.Color.orange()
                )
                await interaction.response.send_message(embed=embed)
                return

            # 请求中止第一个处理中的消息
            message_to_abort = processing_messages[0]
            success = self.message_queue.request_abort(message_to_abort.id)

            if success:
                embed = discord.Embed(
                    title="已请求中止",
                    description=f"已请求中止消息 #{message_to_abort.id} 的处理",
                    color=discord.Color.orange()
                )
                embed.add_field(name="说明", value="Claude 响应将在几秒内停止...", inline=False)
                await interaction.response.send_message(embed=embed)
                log.log(f"[中止命令] 用户 {interaction.user.display_name} 请求中止消息 #{message_to_abort.id}")

                # 停止正在输入状态
                self.stop_typing_indicator(message_to_abort.id)
            else:
                embed = discord.Embed(
                    title="中止请求失败",
                    description="中止请求失败，请稍后重试。",
                    color=discord.Color.red()
                )
                await interaction.response.send_message(embed=embed)

        @self.tree.command(name="mention", description="切换当前频道是否需要 @")
        async def mention_command(interaction: discord.Interaction):
            """切换当前频道的 mention_required 设置"""
            # 检查用户权限
            if self.config.allowed_users:
                if interaction.user.id not in self.config.allowed_users:
                    embed = discord.Embed(
                        title="无权限",
                        description=f"{interaction.user.display_name}，您没有权限执行此操作。",
                        color=discord.Color.red()
                    )
                    await interaction.response.send_message(embed=embed, ephemeral=True)
                    return

            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 私聊中不可用
            if isinstance(interaction.channel, discord.DMChannel):
                embed = discord.Embed(
                    title="不可用",
                    description="私聊中无需切换，私聊始终不需要 @。",
                    color=discord.Color.red()
                )
                await interaction.response.send_message(embed=embed, ephemeral=True)
                return

            # 切换当前频道的设置
            channel_id = interaction.channel.id
            current = self.message_queue.get_channel_mention_required(
                channel_id,
                default=self.config.mention_required
            )
            new_value = not current
            self.message_queue.set_channel_mention_required(channel_id, new_value)

            # 构建响应
            status_text = "需要 @" if new_value else "不需要 @"
            target = f"频道 #{interaction.channel.name}"

            desc = f"{target} 的对话模式已切换为：**{status_text}**"
            if new_value:
                note = "现在需要 @机器人 才能触发对话"
            else:
                note = "现在不需要 @机器人，任何消息都会触发对话"

            embed = discord.Embed(
                title="💬 对话模式",
                description=desc,
                color=discord.Color.green()
            )
            embed.add_field(name="说明", value=note, inline=False)

            await interaction.response.send_message(embed=embed)
            log.log(f"[Mention命令] 用户 {interaction.user.display_name} 在{target}({channel_id}) 切换 mention_required 为 {new_value}")

        @self.tree.command(name="split", description="切换当前频道的换行分割模式")
        async def split_command(interaction: discord.Interaction):
            """切换当前频道的 message_splitting 设置"""
            # 检查用户权限
            if self.config.allowed_users:
                if interaction.user.id not in self.config.allowed_users:
                    embed = discord.Embed(
                        title="无权限",
                        description=f"{interaction.user.display_name}，您没有权限执行此操作。",
                        color=discord.Color.red()
                    )
                    await interaction.response.send_message(embed=embed, ephemeral=True)
                    return

            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 私聊中不可用
            if isinstance(interaction.channel, discord.DMChannel):
                embed = discord.Embed(
                    title="不可用",
                    description="私聊中无需切换，请使用全局配置。",
                    color=discord.Color.red()
                )
                await interaction.response.send_message(embed=embed, ephemeral=True)
                return

            # 切换当前频道的设置
            channel_id = interaction.channel.id
            current = self.message_queue.get_channel_message_splitting(
                channel_id,
                default=self.config.enable_message_splitting
            )
            new_value = not current
            self.message_queue.set_channel_message_splitting(channel_id, new_value)

            # 构建响应
            status_text = "已开启" if new_value else "已关闭"
            target = f"频道 #{interaction.channel.name}"

            desc = f"{target} 的换行分割已切换为：**{status_text}**"
            if new_value:
                note = "回复将按空行分割成多条消息发送"
            else:
                note = "回复将作为一条完整消息发送"

            embed = discord.Embed(
                title="✂️ 换行分割",
                description=desc,
                color=discord.Color.green()
            )
            embed.add_field(name="说明", value=note, inline=False)

            await interaction.response.send_message(embed=embed)
            log.log(f"[Split命令] 用户 {interaction.user.display_name} 在{target}({channel_id}) 切换 message_splitting 为 {new_value}")

        @self.tree.command(name="retain", description="切换当前频道是否保留未@消息（@时补发）")
        async def retain_command(interaction: discord.Interaction):
            """切换当前频道的 retain_unmentioned 设置"""
            # 检查用户权限
            if self.config.allowed_users:
                if interaction.user.id not in self.config.allowed_users:
                    embed = discord.Embed(
                        title="无权限",
                        description=f"{interaction.user.display_name}，您没有权限执行此操作。",
                        color=discord.Color.red()
                    )
                    await interaction.response.send_message(embed=embed, ephemeral=True)
                    return

            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 私聊中不可用
            if isinstance(interaction.channel, discord.DMChannel):
                embed = discord.Embed(
                    title="不可用",
                    description="私聊中无需此设置，私聊始终直接对话。",
                    color=discord.Color.red()
                )
                await interaction.response.send_message(embed=embed, ephemeral=True)
                return

            # 切换当前频道的设置
            channel_id = interaction.channel.id
            current = self.message_queue.get_channel_retain_unmentioned(channel_id, default=False)
            new_value = not current
            self.message_queue.set_channel_retain_unmentioned(channel_id, new_value)

            # 构建响应
            status_text = "已开启" if new_value else "已关闭"
            target = f"频道 #{interaction.channel.name}"

            desc = f"{target} 的历史保留模式已切换为：**{status_text}**"
            if new_value:
                note = "现在未 @ 机器人的消息会被暂存，下一条 @ 消息到达时一并补发给 Claude（同一个人连续的消息会合并显示）"
            else:
                note = "现在未 @ 机器人的消息会被直接丢弃，不保留"

            embed = discord.Embed(
                title="🗂️ 历史保留模式",
                description=desc,
                color=discord.Color.green()
            )
            embed.add_field(name="说明", value=note, inline=False)

            await interaction.response.send_message(embed=embed)
            log.log(f"[Retain命令] 用户 {interaction.user.display_name} 在{target}({channel_id}) 切换 retain_unmentioned 为 {new_value}")

        @self.tree.command(name="queuemode", description="切换当前频道的消息排队模式（引导/排队）")
        async def queuemode_command(interaction: discord.Interaction):
            """切换当前频道的 queue_mode 设置"""
            # 检查用户权限
            if self.config.allowed_users:
                if interaction.user.id not in self.config.allowed_users:
                    embed = discord.Embed(
                        title="无权限",
                        description=f"{interaction.user.display_name}，您没有权限执行此操作。",
                        color=discord.Color.red()
                    )
                    await interaction.response.send_message(embed=embed, ephemeral=True)
                    return

            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 私聊中不可用
            if isinstance(interaction.channel, discord.DMChannel):
                embed = discord.Embed(
                    title="不可用",
                    description="私聊中无需此设置，私聊始终使用引导模式。",
                    color=discord.Color.red()
                )
                await interaction.response.send_message(embed=embed, ephemeral=True)
                return

            # 切换当前频道的设置
            channel_id = interaction.channel.id
            current = self.message_queue.get_channel_queue_mode(channel_id)
            new_mode = (self.message_queue.QUEUE_MODE_QUEUE
                        if current == self.message_queue.QUEUE_MODE_GUIDE
                        else self.message_queue.QUEUE_MODE_GUIDE)
            self.message_queue.set_channel_queue_mode(channel_id, new_mode)

            # 构建响应
            target = f"频道 #{interaction.channel.name}"
            desc = f"{target} 的消息排队模式已切换为：**{'排队模式' if new_mode == self.message_queue.QUEUE_MODE_QUEUE else '引导模式'}**"
            if new_mode == self.message_queue.QUEUE_MODE_QUEUE:
                note = "新消息会排队等待当前回复处理完，每条排队消息都会收到提醒卡片；需要打断时用 /abort"
            else:
                note = "发送新消息时会自动静默打断当前回复，优先处理最新消息（默认模式）"

            embed = discord.Embed(
                title="🚦 消息排队模式",
                description=desc,
                color=discord.Color.green()
            )
            embed.add_field(name="说明", value=note, inline=False)

            await interaction.response.send_message(embed=embed)
            log.log(f"[QueueMode命令] 用户 {interaction.user.display_name} 在{target}({channel_id}) 切换 queue_mode 为 {new_mode}")

        @self.tree.context_menu(name="下载附件")
        async def download_context_menu(interaction: discord.Interaction, message: discord.Message):
            """右键消息下载附件（上下文菜单）"""
            import aiohttp
            from pathlib import Path

            log.log(f"[下载命令] 用户 {interaction.user.display_name} 右键点击消息 {message.id}")

            # 检查私聊权限
            if not await self._check_dm_permission(interaction):
                return

            # 检查消息是否有附件
            if not message.attachments:
                embed = discord.Embed(
                    title="无附件",
                    description=f"{interaction.user.mention}，这条消息没有附件。",
                    color=discord.Color.red()
                )
                await interaction.response.send_message(embed=embed, ephemeral=True)
                return

            # 使用配置的默认下载目录
            save_dir = Path(self.config.default_download_directory)
            save_dir.mkdir(parents=True, exist_ok=True)

            downloaded_files = []
            failed_files = []

            # 先响应，告知用户正在处理
            embed = discord.Embed(
                title="📥 正在下载附件",
                description=f"{interaction.user.mention}，正在下载 {len(message.attachments)} 个附件到 `{save_dir}`...",
                color=discord.Color.blue()
            )
            await interaction.response.send_message(embed=embed)
            # 获取原始消息以便后续编辑
            status_message = await interaction.original_response()

            # 下载所有附件
            async with aiohttp.ClientSession() as session:
                for attachment in message.attachments:
                    try:
                        # 检查映射表中是否已有该附件的本地文件名
                        mapped_filename = self.file_mapping.get_local_filename(attachment.id)
                        if mapped_filename:
                            # 使用映射表中的文件名
                            local_path = save_dir / mapped_filename
                            log.log(f"[下载命令] 使用已映射文件名: {mapped_filename}")
                        else:
                            # 处理文件名冲突
                            local_path = save_dir / attachment.filename
                            counter = 1
                            original_stem = Path(attachment.filename).stem
                            original_suffix = Path(attachment.filename).suffix

                            # 检查文件是否存在，如存在则添加后缀
                            while local_path.exists():
                                local_path = save_dir / f"{original_stem}_{counter}{original_suffix}"
                                counter += 1

                            # 记录映射关系
                            self.file_mapping.set_local_filename(attachment.id, local_path.name)

                        # 下载文件
                        async with session.get(attachment.url) as resp:
                            if resp.status == 200:
                                file_content = await resp.read()
                                with open(local_path, 'wb') as f:
                                    f.write(file_content)

                                downloaded_files.append({
                                    "id": attachment.id,
                                    "filename": attachment.filename,
                                    "local_filename": local_path.name,
                                    "local_path": str(local_path),
                                    "size": len(file_content)
                                })
                                log.log(f"[下载命令] ✓ 已下载: {attachment.filename} -> {local_path}")
                            else:
                                raise ValueError(f"HTTP {resp.status}")

                    except Exception as e:
                        failed_files.append({
                            "filename": attachment.filename,
                            "error": str(e)
                        })
                        log.log(f"[下载命令] ✗ 下载失败: {attachment.filename} - {e}")

            # 构建响应卡片
            success = len(failed_files) == 0
            result_embed = discord.Embed(
                title="附件下载完成" if success else "部分下载失败",
                color=discord.Color.green() if success else discord.Color.orange()
            )
            result_embed.add_field(name="保存目录", value=f"`{save_dir}`", inline=False)

            if downloaded_files:
                file_list = "\n".join(f"• **{f['filename']}** ({f['size']/1024:.1f} KB)" for f in downloaded_files)
                result_embed.add_field(name=f"成功 {len(downloaded_files)} 个", value=file_list, inline=False)

            if failed_files:
                fail_list = "\n".join(f"• **{f['filename']}**: {f['error']}" for f in failed_files)
                result_embed.add_field(name=f"失败 {len(failed_files)} 个", value=fail_list, inline=False)

            # 编辑原消息发送最终结果
            await status_message.edit(embed=result_embed)

            log.log(f"[下载命令] 用户 {interaction.user.display_name} 下载了 {len(downloaded_files)}/{len(message.attachments)} 个文件")
