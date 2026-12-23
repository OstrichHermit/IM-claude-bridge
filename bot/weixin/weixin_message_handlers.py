"""
微信 Bot 消息处理模块
处理用户消息和附件引用消息
"""
import os
import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from shared.message_queue import Message, MessageDirection, MessageStatus, MessageTag, ChannelType, AttachmentInfo
from shared.logger import get_logger
from bot.weixin.weixin_media import MediaType, WeixinMediaHandler, WeixinFileMapping

log = get_logger("WeixinBot", "weixin")


class WeixinMessageHandlersMixin:
    """消息处理 Mixin"""

    async def _handle_message(self, msg: dict, account_id: str):
        """处理单条消息"""
        try:
            # 解析消息
            from_user_id = msg.get("from_user_id")
            message_type = msg.get("message_type")  # 1 = USER, 2 = BOT
            context_token = msg.get("context_token")

            # 更新 context_token 缓存（自动持久化到磁盘）
            # 无论消息类型，都保存最新的 context_token
            if context_token:
                self.context_tokens.set(from_user_id, context_token)
                # 用户发新消息 = 新 token = 发送额度重置
                try:
                    self.message_queue.reset_weixin_quota(from_user_id, context_token)
                except Exception as e:
                    log.log(f"⚠️ [{from_user_id}] 重置微信发送额度失败: {e}")

            # 只处理用户消息 (message_type = 1)
            if message_type != 1:
                return

            # 从配置中获取 user_id
            user_id_int = self.username_to_userid.get(from_user_id)
            if user_id_int is None:
                return

            self.id_to_username[user_id_int] = from_user_id

            # 解析消息内容（获取文本、引用的文件、本次下载的媒体文件）
            content, ref_files, downloaded_files = await self._parse_message_content(msg)

            # 把下载的媒体文件加入缓存（构建 AttachmentInfo 列表）
            if downloaded_files:
                if from_user_id not in self.pending_attachments:
                    self.pending_attachments[from_user_id] = []
                for f in downloaded_files:
                    file_size = 0
                    try:
                        file_size = os.path.getsize(f["file_path"])
                    except Exception:
                        pass
                    self.pending_attachments[from_user_id].append(AttachmentInfo(
                        id=0,  # 微信无附件 ID 概念，用 0 占位
                        filename=f["filename"],
                        size=file_size,
                        url=f"file://{f['file_path']}",
                        local_filename=f["filename"],
                        description=None
                    ))
                log.log(f"[附件缓存] 用户 {from_user_id} 新增 {len(downloaded_files)} 个媒体到缓存，当前共 {len(self.pending_attachments[from_user_id])} 个")

            # 如果没有内容：纯语音消息且开关开启时，构造语音描述文本直接触发 AI；
            # 其他纯媒体消息（图片/文件/视频）保持旧行为，仅缓存不触发
            if not content:
                if self.config.voice_message_direct_trigger:
                    voice_files = [f for f in downloaded_files if str(f.get("filename", "")).lower().endswith(".silk")]
                    if voice_files:
                        voice_file = voice_files[0]
                        duration = voice_file.get("duration")
                        if duration:
                            try:
                                duration = f"{float(duration):.1f}"
                                if duration.endswith(".0"):
                                    duration = duration[:-2]
                            except (TypeError, ValueError):
                                pass
                        # 微信自带转写结果：非空时直接带给 AI（省去转写）；为空时 AI 自行转写兜底
                        # 转写自带结尾标点，换行后再接文件路径，避免标点叠加
                        voice_text = str(voice_file.get("text") or "").strip()
                        parts = []
                        if duration:
                            parts.append(f"时长约{duration}秒")
                        if voice_text:
                            parts.append(f"微信自动转写：{voice_text}")
                        header = "[微信语音消息]"
                        if parts:
                            header += " " + "，".join(parts)
                        content = header + f"\n文件已保存在：{voice_file['file_path']}"
                        log.log(f"🎤 [{from_user_id}] 语音消息直接触发: {voice_file['filename']}")
                    else:
                        return
                else:
                    return

            log.log(f"📨 [{from_user_id}] 收到消息: {content[:50]}...")
            if ref_files:
                log.log(f"📎 引用了 {len(ref_files)} 个文件")

            # 检查是否是命令
            content_stripped = content.strip()
            if content_stripped.startswith("/"):
                await self._handle_command(from_user_id, content_stripped, account_id)
                return

            # 取出该用户的全部缓存附件
            # 注意：引用消息（ref_files 非空）与文件缓存互斥 ——
            # 有引用就只发引用的文件（对齐 Discord 那边的独立路由），
            # 同时清空缓存避免污染下一条文字消息
            cached_attachments = self.pending_attachments.pop(from_user_id, [])
            if ref_files:
                if cached_attachments:
                    log.log(f"[附件缓存] 用户 {from_user_id} 本条消息含引用，丢弃 {len(cached_attachments)} 个缓存附件")
                cached_attachments = []

            if cached_attachments:
                log.log(f"[附件缓存] 用户 {from_user_id} 文字消息触发发送，合并 {len(cached_attachments)} 个缓存附件，已清空缓存")

            # 构造消息队列消息
            # 合并 ref_files（引用消息附件）和 cached_attachments（缓存附件）
            attachments = None
            if ref_files or cached_attachments:
                attachments = []
                # 引用消息附件（保持原逻辑）
                for f in ref_files:
                    file_size = 0
                    try:
                        file_size = os.path.getsize(f["file_path"])
                    except Exception:
                        pass
                    attachments.append(AttachmentInfo(
                        id=int(f.get("message_id", 0)),
                        filename=f["filename"],
                        size=file_size,
                        url=f"file://{f['file_path']}",
                        local_filename=f["filename"],
                        description=None
                    ))
                # 缓存附件
                attachments.extend(cached_attachments)

            queue_msg = Message(
                id=None,
                direction=MessageDirection.TO_CLAUDE.value,
                content=content,
                status=MessageStatus.PENDING.value,
                discord_channel_id=user_id_int,  # 用发送者 ID 作为频道 ID
                discord_message_id=int(msg.get("message_id", 0)),
                discord_user_id=user_id_int,
                username=from_user_id,  # 这里直接存 "用户名"
                is_dm=True,  # 微信都是私聊
                is_external=False,
                tag=MessageTag.DEFAULT.value,
                channel_type=ChannelType.WEIXIN.value,  # 微信频道
                context_token=context_token,  # 保存 context_token 用于回复
                attachments=attachments  # 添加附件信息
            )

            # 写入消息队列
            message_id = self.message_queue.add_message(queue_msg)
            queue_msg.id = message_id

            # ====== 排队模式处理（guide 引导：自动静默打断；queue 排队：发提醒） ======
            try:
                queue_mode = self.message_queue.get_channel_queue_mode(user_id_int)
                # busy 判定排除自己，避免调度抢先置 PROCESSING 时被误判为"会话忙"（与 Discord 端一致）
                state = self.message_queue.get_session_queue_state(queue_msg, exclude_message_id=message_id)

                if queue_mode == self.message_queue.QUEUE_MODE_QUEUE:
                    # 排队模式：会话忙碌时，每条排队消息都发送提醒
                    if state["busy"]:
                        await self._send_direct_message(
                            from_user_id, account_id,
                            f"**📋 消息已排队**\n\n当前有消息正在处理，这条消息排在第 {state['waiting']} 位，前面处理完后会自动开始"
                        )
                        log.log(f"[排队模式] 消息 #{message_id} 已排队（第 {state['waiting']} 位），已发送提醒")
                elif state["busy"]:
                    # 引导模式：会话忙碌且无挂起提问时，自动静默打断当前处理
                    session_key = self.message_queue._calculate_session_key(queue_msg)
                    if not self.message_queue.get_pending_ask(session_key):
                        processing_messages = self.message_queue.get_processing_messages(
                            channel_type=ChannelType.WEIXIN.value,
                            user_id=user_id_int
                        )
                        for processing_msg in processing_messages:
                            if self.message_queue._calculate_session_key(processing_msg) != session_key:
                                continue
                            if processing_msg.id == message_id:
                                continue  # 不打断自己
                            if self.message_queue.request_abort(processing_msg.id, auto=True):
                                await self.stop_typing_indicator(processing_msg.id)
                                log.log(f"[引导模式] 新消息 #{message_id} 自动静默打断消息 #{processing_msg.id}")
                            break
            except Exception as e:
                log.log(f"⚠️ 排队模式处理失败: {e}")

            # 获取 typing ticket（如果还没有的话）
            if from_user_id not in self.typing_tickets:
                client = self.clients.get(account_id)
                if client:
                    try:
                        # 获取用户的原始 wxid
                        wxid = self.username_to_wxid.get(from_user_id, from_user_id)
                        config_result = await client.get_config(
                            ilink_user_id=wxid,
                            context_token=context_token or ""
                        )
                        typing_ticket = config_result.get("typing_ticket", "")
                        if typing_ticket:
                            self.typing_tickets[from_user_id] = typing_ticket
                    except Exception as e:
                        pass

            # 启动 typing indicator（确保 typing_ticket 存在）
            if from_user_id not in self.typing_tickets:
                client = self.clients.get(account_id)
                if client:
                    try:
                        wxid = self.username_to_wxid.get(from_user_id, from_user_id)
                        config_result = await client.get_config(
                            ilink_user_id=wxid,
                            context_token=context_token or ""
                        )
                        typing_ticket = config_result.get("typing_ticket", "")
                        if typing_ticket:
                            self.typing_tickets[from_user_id] = typing_ticket
                    except Exception as e:
                        pass

            # 尝试启动 typing indicator
            if from_user_id in self.typing_tickets:
                self.start_typing_indicator(message_id, from_user_id, account_id)

        except Exception as e:
            log.log(f"❌ 处理消息失败: {e}")

    async def _parse_message_content(self, msg: dict) -> tuple[str | None, list[dict], list[dict]]:
        """解析消息内容

        Returns:
            (文本内容, 引用的文件列表, 本次下载的媒体文件列表)
        """
        try:
            # 获取消息 ID，用于文件命名和引用消息映射
            message_id = msg.get("message_id", "")
            item_list = msg.get("item_list", [])
            if not item_list:
                return None, [], []

            content_parts = []
            ref_files = []
            downloaded_files = []

            for item in item_list:
                item_type = item.get("type")

                # 文本消息
                if item_type == MediaType.TEXT:
                    text_item = item.get("text_item", {})
                    text = text_item.get("text", "")

                    # 检查是否有引用消息
                    ref_msg = item.get("ref_msg")
                    if ref_msg:
                        _, found_files = self._parse_ref_message_and_lookup(ref_msg, msg.get("from_user_id", ""))
                        ref_files.extend(found_files)

                    content_parts.append(text)

                # 图片消息（只下载保存，不加入返回列表）
                elif item_type == MediaType.IMAGE:
                    filepath = await self.media_handler.download_media_item(
                        item,
                        label=f"inbound_{message_id}"
                    )
                    if filepath:
                        filename = Path(filepath).name
                        # 用入站 message_id 作为映射 key（微信引用消息协议只回传 msg_id）
                        self.file_mapping.add_file(str(message_id), filename)
                        log.log(f"📎 图片已下载: {filename} (message_id={message_id})")
                        downloaded_files.append({"file_path": filepath, "filename": filename})
                    # 图片消息不返回内容，不发送给 AI

                # 语音消息
                elif item_type == MediaType.VOICE:
                    if self.config.voice_message_direct_trigger:
                        filepath = await self.media_handler.download_media_item(
                            item,
                            label=f"inbound_{message_id}"
                        )
                        if filepath:
                            filename = Path(filepath).name
                            # 用入站 message_id 作为映射 key（与其他媒体一致，支持引用消息回查）
                            self.file_mapping.add_file(str(message_id), filename)
                            duration = None
                            try:
                                # 微信语音时长在 voice_item.playtime（毫秒），转秒
                                playtime = item.get("voice_item", {}).get("playtime")
                                if playtime is not None:
                                    duration = float(playtime) / 1000.0
                            except (TypeError, ValueError):
                                duration = None
                            # 微信自带转写结果（服务端转写，实测准确）
                            voice_text = str(item.get("voice_item", {}).get("text") or "").strip()
                            if voice_text:
                                log.log(f"🔍 语音自带转写: {voice_text[:50]}")
                            log.log(f"🎤 语音已下载: {filename} (message_id={message_id}, playtime={duration})")
                            downloaded_files.append({"file_path": filepath, "filename": filename, "duration": duration, "text": voice_text})
                    # 开关关闭时不下载，保持旧行为（静默忽略）

                # 文件消息（只下载保存，不加入返回列表）
                elif item_type == MediaType.FILE:
                    filepath = await self.media_handler.download_media_item(
                        item,
                        label=f"inbound_{message_id}"
                    )
                    if filepath:
                        filename = Path(filepath).name
                        # 用入站 message_id 作为映射 key
                        self.file_mapping.add_file(str(message_id), filename)
                        log.log(f"📎 文件已下载: {filename} (message_id={message_id})")
                        downloaded_files.append({"file_path": filepath, "filename": filename})
                    # 文件消息不返回内容，不发送给 AI

                # 视频消息（只下载保存，不加入返回列表）
                elif item_type == MediaType.VIDEO:
                    filepath = await self.media_handler.download_media_item(
                        item,
                        label=f"inbound_{message_id}"
                    )
                    if filepath:
                        filename = Path(filepath).name
                        # 用入站 message_id 作为映射 key
                        self.file_mapping.add_file(str(message_id), filename)
                        log.log(f"📎 视频已下载: {filename} (message_id={message_id})")
                        downloaded_files.append({"file_path": filepath, "filename": filename})
                    # 视频消息不返回内容，不发送给 AI

            # 如果只有媒体文件没有文字，返回 None（不发送给 AI）
            if not content_parts or all(not part.strip() for part in content_parts):
                return None, [], downloaded_files

            return "\n".join(content_parts), ref_files, downloaded_files

        except Exception as e:
            log.log(f"❌ 解析消息内容失败: {e}")
            return None, [], []

    def _parse_ref_message_and_lookup(self, ref_msg: dict, from_user_id: str) -> tuple[str, list[dict]]:
        """解析引用消息并从映射表中查找文件

        微信协议层引用消息的 ref_msg.message_item 只带 type=0 占位符和原消息 msg_id，
        没有任何 image/file 元数据。所以直接按 msg_id 查本地文件，再根据扩展名构造描述。

        Returns:
            (引用文本, 找到的文件列表)
        """
        parts = []
        found_files = []

        # 添加标题
        title = ref_msg.get("title")
        if title:
            parts.append(title)

        ref_item = ref_msg.get("message_item") or {}
        ref_msg_id = ref_item.get("msg_id")

        if ref_msg_id:
            local_filename = self.file_mapping.get_filename_by_msg_id(ref_msg_id)
            if local_filename:
                # 根据扩展名判断类型，构造人类可读描述
                ext = Path(local_filename).suffix.lower()
                if ext in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"):
                    parts.append(f"[引用图片: {local_filename}]")
                elif ext in (".mp4", ".mov", ".avi", ".mkv", ".webm"):
                    parts.append(f"[引用视频: {local_filename}]")
                else:
                    parts.append(f"[引用文件: {local_filename}]")

                file_path = str(self.media_handler.save_dir / local_filename)
                found_files.append({
                    "message_id": str(ref_msg_id),
                    "file_path": file_path,
                    "filename": local_filename,
                })
                log.log(f"📎 引用消息匹配成功: msg_id={ref_msg_id} → {local_filename}")
            else:
                log.log(f"⚠️ 引用消息未匹配到本地文件: msg_id={ref_msg_id}")

        return " | ".join(parts), found_files