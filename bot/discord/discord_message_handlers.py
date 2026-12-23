"""
Discord Bot - 消息处理模块
处理用户消息和附件引用消息
"""
import discord
import asyncio
import aiohttp
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from shared.message_queue import Message, MessageDirection, MessageStatus, MessageTag, ChannelType, AttachmentInfo
from shared.logger import get_logger

log = get_logger("DiscordBot", "discord")


class DiscordMessageHandlersMixin:
    """消息处理 Mixin"""

    async def handle_user_message(self, message: discord.Message):
        """处理用户消息"""
        try:
            import aiohttp
            from pathlib import Path

            # 移除 bot 提及，提取实际内容
            content = message.content
            for mention in message.mentions:
                if mention == self.user:
                    content = content.replace(f"<@{mention.id}>", "").replace(f"<@!{mention.id}>", "")
                    break

            content = content.strip()

            # 检查并处理附件
            attachment_infos = None
            downloaded_files = []
            if message.attachments:
                log.log(f"[附件检测] 用户 {message.author.display_name} 发送了 {len(message.attachments)} 个附件")
                downloaded_files = await self._download_message_attachments(message)

                # 构建附件信息对象列表
                if downloaded_files:
                    attachment_infos = []
                    for f in downloaded_files:
                        attachment_infos.append(AttachmentInfo(
                            id=f['id'],
                            filename=f['local_filename'],  # 使用本地文件名
                            local_filename=f['local_filename'],
                            size=f['size'],
                            url=f"file://{f['local_path']}",  # 使用本地文件路径
                            description=None
                        ))
                    log.log(f"[附件处理] 成功处理 {len(attachment_infos)} 个附件")

            # 单独 @ bot（无内容无附件）：作为有效触发消息转发给 Claude，而不是报错
            if not content and not attachment_infos:
                content = "[该用户只发送了 @ 提及，没有附带文字内容]"

            # 检测是否为私聊消息
            is_dm = isinstance(message.channel, discord.DMChannel)

            # 计算缓存 key（私聊用 user_id，频道用 channel_id）
            cache_key = message.author.id if is_dm else message.channel.id

            # 文件缓存逻辑：
            # - 纯附件消息（无文字）→ 加入缓存，不创建 Message
            # - 文字消息（无论有无附件）→ 把新附件加入缓存，然后取出全部缓存合并到本次 Message
            if attachment_infos:
                if cache_key not in self.pending_attachments:
                    self.pending_attachments[cache_key] = []
                self.pending_attachments[cache_key].extend(attachment_infos)
                log.log(f"[附件缓存] cache_key={cache_key} 新增 {len(attachment_infos)} 个附件，当前共 {len(self.pending_attachments[cache_key])} 个")

            # 纯附件消息：附件已加入缓存
            # 语音条且开关开启时：构造语音描述文本直接触发 AI；其他纯附件保持旧行为（仅缓存不触发）
            if not content:
                if self.config.voice_message_direct_trigger:
                    voice_att = self._find_voice_attachment(message, downloaded_files)
                    if voice_att is not None:
                        local_path, duration = voice_att
                        if duration:
                            duration_str = f"{duration:.1f}"
                            if duration_str.endswith(".0"):
                                duration_str = duration_str[:-2]
                            content = f"[Discord 语音消息] 时长约{duration_str}秒，文件已保存在：{local_path}"
                        else:
                            content = f"[Discord 语音消息] 文件已保存在：{local_path}"
                        log.log(f"🎤 [消息] 语音条直接触发: {Path(local_path).name}")
                    else:
                        log.log(f"[消息缓存] 用户 {message.author.display_name} 发送了纯附件，已缓存不发 AI")
                        return
                else:
                    log.log(f"[消息缓存] 用户 {message.author.display_name} 发送了纯附件，已缓存不发 AI")
                    return

            # retain 模式：取出该频道暂存的未@历史消息，格式化为补发历史块
            # 存入 Message.pending_history 独立字段（不拼进 content），由 session_worker 拼在 sender_info 之前
            pending_history = None
            if not is_dm:
                try:
                    pending_msgs = self.message_queue.get_pending_unmentioned(
                        message.channel.id,
                        limit=self.config.pending_unmentioned_max_count,
                        retention_hours=self.config.pending_unmentioned_retention_hours
                    )
                    if pending_msgs:
                        pending_history = self._format_pending_history(pending_msgs)
                        removed = self.message_queue.clear_pending_unmentioned(message.channel.id)
                        log.log(f"[历史补发] 频道 {message.channel.id} 合并 {removed} 条未@历史消息")
                except Exception as e:
                    log.log(f"❌ 取出未@历史消息失败: {e}")

            # 获取会话信息，检查是否为首次对话
            session_key, session_id, session_created, _ = self.message_queue.get_or_create_session(
                self.config.working_directory,
                channel_id=message.channel.id if not is_dm else None,
                user_id=message.author.id if is_dm else None,
                is_dm=is_dm,
                use_temp_session=False,
                temp_session_key=None
            )

            # 文字消息：取出该 cache_key 下全部缓存附件，合并到本次 Message
            cached_attachments = self.pending_attachments.pop(cache_key, [])
            final_attachments = cached_attachments if cached_attachments else None

            if cached_attachments:
                log.log(f"[附件缓存] cache_key={cache_key} 文字消息触发发送，合并 {len(cached_attachments)} 个缓存附件，已清空缓存")

            # 创建消息对象（默认标签）
            msg = Message(
                id=None,
                direction=MessageDirection.TO_CLAUDE.value,
                content=content if content else "",  # 允许空内容，当只有附件时
                status=MessageStatus.PENDING.value,
                discord_channel_id=message.channel.id,
                discord_message_id=message.id,
                discord_user_id=message.author.id,
                username=message.author.display_name,
                is_dm=is_dm,
                tag=MessageTag.DEFAULT.value,
                channel_type=ChannelType.DISCORD.value,  # Discord 频道
                attachments=final_attachments,  # 传入合并后的附件信息
                pending_history=pending_history  # 未@历史补发块（独立字段，None 表示无）
            )

            # 添加到消息队列（状态为 PENDING，等待 Claude Bridge 接收）
            message_id = self.message_queue.add_message(msg)

            # ====== AskUserQuestion 挂起期间发新消息 = 跳过提问 ======
            # worker 在挂起期间不消费任何新消息，卡片按钮是唯一出口；把"直接发新消息"也变成合法出口：
            # 清掉 pending_ask + ask_view_message_id，卡片灰化去按钮，新消息随后正常排队处理
            try:
                if self.message_queue.get_pending_ask(session_key):
                    view_msg_id = self.message_queue.get_ask_view_message_id(session_key)
                    if self.message_queue.clear_ask_view(session_key):
                        await self._mark_ask_view_skipped(message.channel, view_msg_id)
                        log.log(
                            f"⏭️ [AskUserQuestion] 新消息 #{message_id} 跳过挂起提问: session={session_key}"
                        )
            except Exception as e:
                log.log(f"⚠️ [AskUserQuestion] 新消息跳过挂起提问失败: {e}")

            # ====== 排队模式处理（guide 引导：自动静默打断；queue 排队：发提醒卡片） ======
            try:
                queue_mode = self.message_queue.get_channel_queue_mode(msg.discord_channel_id)
                # busy 判定排除自己：clear_ask_view 的 await 期间调度器可能已把本条置为
                # PROCESSING，不排除会把"自己在跑"当成"会话忙"，引导模式会自我打断、排队模式会误发卡片
                state = self.message_queue.get_session_queue_state(msg, exclude_message_id=message_id)

                if queue_mode == self.message_queue.QUEUE_MODE_QUEUE:
                    # 排队模式：会话忙碌时，每条排队消息都发送提醒卡片
                    if state["busy"]:
                        notice_embed = discord.Embed(
                            title="📋 消息已排队",
                            description=f"当前有消息正在处理，这条消息排在第 {state['waiting']} 位，前面处理完后会自动开始",
                            color=discord.Color.orange()
                        )
                        await message.channel.send(embed=notice_embed)
                        log.log(f"[排队模式] 消息 #{message_id} 已排队（第 {state['waiting']} 位），已发送提醒卡片")
                elif state["busy"]:
                    # 引导模式：会话忙碌且无挂起提问时，自动静默打断当前处理
                    session_key = self.message_queue._calculate_session_key(msg)
                    if not self.message_queue.get_pending_ask(session_key):
                        processing_messages = self.message_queue.get_processing_messages(
                            channel_type=ChannelType.DISCORD.value,
                            channel_id=None if is_dm else message.channel.id,
                            user_id=message.author.id if is_dm else None
                        )
                        for processing_msg in processing_messages:
                            if self.message_queue._calculate_session_key(processing_msg) != session_key:
                                continue
                            if processing_msg.id == message_id:
                                continue  # 不打断自己
                            if self.message_queue.request_abort(processing_msg.id, auto=True):
                                self.stop_typing_indicator(processing_msg.id)
                                log.log(f"[引导模式] 新消息 #{message_id} 自动静默打断消息 #{processing_msg.id}")
                            break
            except Exception as e:
                log.log(f"⚠️ 排队模式处理失败: {e}")

            # 频道消息：缓存频道名（notify_weixin 来源前缀用）
            if not is_dm:
                try:
                    self.message_queue.upsert_channel_name(message.channel.id, message.channel.name)
                except Exception as e:
                    log.log(f"⚠️ 缓存频道名失败: {e}")

            # 打印日志，包含附件信息
            total_files = len(final_attachments) if final_attachments else 0
            attach_info = f" (+{total_files}个附件)" if total_files else ""
            log.log(f"[消息 #{message_id}] 收到来自 {message.author.display_name} 的消息: {content[:50] if content else '(仅附件)'}...{attach_info} ({'私聊' if is_dm else '频道'})")

            # 不发送确认消息，直接启动 typing indicator
            typing_task = asyncio.create_task(
                self._maintain_typing_indicator(message.channel)
            )

            self.pending_messages[message_id] = {
                "channel": message.channel,
                "user_message": message,
                "confirmation_msg": None,  # 无确认消息
                "start_time": asyncio.get_event_loop().time(),
                "content": content[:50],
                "notified_processing": False,
                "typing_task": typing_task,
                "typing_active": True,
            }
            log.log(f"[消息 #{message_id}] 已启动 typing indicator")

        except Exception as e:
            log.log(f"❌ 处理消息时出错: {e}")
            import traceback
            traceback.print_exc()
            await message.channel.send(f"❌ 处理消息时出错: {str(e)}")

    async def _mark_ask_view_skipped(self, channel, view_msg_id) -> None:
        """把挂起的 AskUserQuestion 卡片标记为已跳过（去按钮 + 灰化 + footer 标注），失败只记日志不抛出"""
        if not view_msg_id:
            return
        try:
            card = await channel.fetch_message(int(view_msg_id))
        except Exception as e:
            log.log(f"⚠️ [AskUserQuestion] 取回提问卡片 {view_msg_id} 失败，跳过标记: {e}")
            return
        try:
            embed = card.embeds[0] if card.embeds else None
            if embed is not None:
                footer_text = (embed.footer.text or "") if embed.footer else ""
                embed.set_footer(text=f"{footer_text}\n⏭️ 已跳过：用户直接发送了新消息")
                embed.colour = discord.Color.greyple()
            await card.edit(embed=embed, view=None)
            log.log(f"✅ [AskUserQuestion] 提问卡片已标记为跳过: message {view_msg_id}")
        except Exception as e:
            log.log(f"⚠️ [AskUserQuestion] 标记提问卡片跳过失败: {e}")

    async def _download_message_attachments(self, message: discord.Message) -> list[dict]:
        """下载消息的所有附件到本地下载目录，返回下载结果列表（下载失败的附件自动跳过）"""
        save_dir = Path(self.config.default_download_directory)
        save_dir.mkdir(parents=True, exist_ok=True)

        downloaded_files = []
        async with aiohttp.ClientSession() as session:
            for attachment in message.attachments:
                try:
                    # 检查映射表中是否已有该附件的本地文件名
                    mapped_filename = self.file_mapping.get_local_filename(attachment.id)
                    if mapped_filename:
                        # 使用映射表中的文件名
                        local_path = save_dir / mapped_filename
                        log.log(f"[附件下载] 使用已映射文件名: {mapped_filename}")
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
                            log.log(f"[附件下载] ✓ 已下载: {attachment.filename} -> {local_path}")
                        else:
                            raise ValueError(f"HTTP {resp.status}")

                except Exception as e:
                    log.log(f"[附件下载] ✗ 下载失败: {attachment.filename} - {e}")

        return downloaded_files

    def _format_pending_history(self, pending_msgs: list) -> str:
        """把暂存的未@消息格式化为补发历史块；同一个人连续发送的多条消息合并到同一个"说："前缀下，逐行排列"""
        lines = ["[历史消息补发：以下是本频道中在你被 @ 之前、未被转发而暂存的消息，按时间顺序排列，同一个人连续发送的消息合并在同一个前缀下。", ""]
        groups = []  # 每组 [user_id, username, [contents]]
        for m in pending_msgs:
            if groups and groups[-1][0] == m["user_id"]:
                groups[-1][2].append(m["content"])
            else:
                groups.append([m["user_id"], m["username"], [m["content"]]])
        for i, (user_id, username, contents) in enumerate(groups):
            lines.append(f"{username}（{user_id}）说：")
            lines.extend(contents)
            if i < len(groups) - 1:
                lines.append("")
        lines.append("]")
        return "\n".join(lines)

    def _find_voice_attachment(self, message: discord.Message, downloaded_files: list) -> tuple | None:
        """识别语音条附件

        Returns:
            (本地文件绝对路径, 时长秒数或None)，不是语音条返回 None
        """
        is_voice_msg = False
        try:
            flags = message.flags
            # discord.py >= 2.3 的语音条 flag（不同版本属性名为 is_voice_message 或 voice）
            is_voice = getattr(flags, "is_voice_message", None)
            if is_voice is None:
                is_voice = getattr(flags, "voice", None)
            if is_voice is True:
                is_voice_msg = True
        except Exception:
            pass

        for f in downloaded_files:
            filename = str(f.get("filename", ""))
            if is_voice_msg or ("voice-message" in filename.lower() and filename.lower().endswith(".ogg")):
                # 从对应 attachment 对象容错读取时长
                duration = None
                for att in message.attachments:
                    if att.filename == filename:
                        duration = getattr(att, "duration_secs", None)
                        if duration is None:
                            duration = getattr(att, "duration", None)
                        break
                return (f.get("local_path"), duration)
        return None

    async def handle_file_download_command(self, message: discord.Message):
        """处理附件引用消息（转发/回复消息）"""
        try:
            # 获取原始消息的 ID 和频道 ID
            original_message_id = message.reference.message_id
            original_channel_id = message.reference.channel_id

            log.log(f"[附件引用] 用户 {message.author.display_name} 引用了消息 {original_message_id}")

            # 获取原始消息
            channel = self.get_channel(original_channel_id)
            if not channel:
                # 可能是私聊频道，尝试获取
                try:
                    channel = await self.fetch_channel(original_channel_id)
                except discord.NotFound:
                    await message.channel.send(f"❌ 找不到原始消息")
                    return
                except discord.Forbidden:
                    await message.channel.send(f"❌ 没有权限访问原始消息")
                    return

            try:
                original_message = await channel.fetch_message(original_message_id)
            except discord.NotFound:
                await message.channel.send(f"❌ 找不到原始消息")
                return
            except discord.Forbidden:
                await message.channel.send(f"❌ 没有权限访问原始消息")
                return

            # 检查消息是否有附件
            if not original_message.attachments:
                await message.channel.send(f"❌ 原始消息没有附件")
                return

            # 构建附件信息对象列表
            attachment_infos = []
            for attachment in original_message.attachments:
                # 查询映射表获取本地文件名
                local_filename = self.file_mapping.get_local_filename(attachment.id)

                # 如果文件已下载，使用本地文件名和本地路径
                if local_filename:
                    from pathlib import Path
                    save_dir = Path(self.config.default_download_directory)
                    local_path = save_dir / local_filename
                    display_filename = local_filename
                    file_url = f"file://{local_path}"
                else:
                    # 文件未下载，使用 Discord 信息
                    display_filename = attachment.filename
                    file_url = attachment.url

                attachment_infos.append(AttachmentInfo(
                    id=attachment.id,
                    filename=display_filename,  # 优先使用本地文件名
                    local_filename=local_filename,
                    size=attachment.size,
                    url=file_url,  # 优先使用本地路径
                    description=attachment.description
                ))

            log.log(f"[附件引用] 检测到 {len(attachment_infos)} 个附件")
            for idx, att in enumerate(attachment_infos, 1):
                log.log(f"  附件 {idx}: {att.filename} ({att.size} 字节)")

            # 移除 bot 提及，提取用户输入的内容
            content = message.content
            for mention in message.mentions:
                if mention == self.user:
                    content = content.replace(f"<@{mention.id}>", "").replace(f"<@!{mention.id}>", "")
                    break
            content = content.strip()

            # 单独 @ bot 引用附件消息：作为有效触发消息转发给 Claude，而不是报错
            if not content:
                content = "[该用户引用了带附件的消息，没有附带文字内容]"

            # 检测是否为私聊消息
            is_dm = isinstance(message.channel, discord.DMChannel)

            # 获取会话信息
            session_key, session_id, session_created, _ = self.message_queue.get_or_create_session(
                self.config.working_directory,
                channel_id=message.channel.id if not is_dm else None,
                user_id=message.author.id if is_dm else None,
                is_dm=is_dm,
                use_temp_session=False,
                temp_session_key=None
            )

            # 显示"正在输入"状态
            async with message.channel.typing():
                # 创建消息对象（附件信息作为独立参数传递）
                msg = Message(
                    id=None,
                    direction=MessageDirection.TO_CLAUDE.value,
                    content=content,  # 只包含用户输入，不包含附件信息
                    status=MessageStatus.PENDING.value,
                    discord_channel_id=message.channel.id,
                    discord_message_id=message.id,
                    discord_user_id=message.author.id,
                    username=message.author.display_name,
                    is_dm=is_dm,
                    tag=MessageTag.DEFAULT.value,
                    channel_type=ChannelType.DISCORD.value,  # Discord 频道
                    attachments=attachment_infos  # 附件信息作为独立参数
                )

                # 添加到消息队列
                message_id = self.message_queue.add_message(msg)

                # 频道消息：缓存频道名（notify_weixin 来源前缀用）
                if not is_dm:
                    try:
                        self.message_queue.upsert_channel_name(message.channel.id, message.channel.name)
                    except Exception as e:
                        log.log(f"⚠️ 缓存频道名失败: {e}")

                log.log(f"[消息 #{message_id}] 收到来自 {message.author.display_name} 的附件引用消息 ({'私聊' if is_dm else '频道'})")

                # 直接回复模式（固定启用）：不发送确认消息，直接启动 typing indicator
                typing_task = asyncio.create_task(
                    self._maintain_typing_indicator(message.channel)
                )

                self.pending_messages[message_id] = {
                    "channel": message.channel,
                    "user_message": message,
                    "confirmation_msg": None,  # 无确认消息
                    "start_time": asyncio.get_event_loop().time(),
                    "content": content[:50] if content else "(空消息)",
                    "notified_processing": False,
                    "typing_task": typing_task,
                    "typing_active": True,
                }
                log.log(f"[消息 #{message_id}] 已启动 typing indicator")

        except Exception as e:
            log.log(f"❌ 处理附件引用消息时出错: {e}")
            import traceback
            traceback.print_exc()
            await message.channel.send(f"❌ 处理消息时出错: {str(e)}")
