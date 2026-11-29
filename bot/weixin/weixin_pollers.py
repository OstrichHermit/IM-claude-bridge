"""
微信 Bot 轮询任务模块
处理工具执行结果检查和 typing indicator
"""
import asyncio
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from shared.logger import get_logger
from shared.message_queue import ChannelType

log = get_logger("WeixinBot", "weixin")

# 微信 context_token 每条 token 的可发送消息上限（用户发新消息会刷新 token 重置额度）
WEIXIN_QUOTA_LIMIT = 10


class WeixinPollersMixin:
    """轮询任务 Mixin"""

    async def check_pending_asks_loop(self):
        """扫描 sessions.pending_ask，发送纯文本展示后立即 clear

        微信端不做交互（没有 View/Modal），只把问题和选项作为纯文本展示给用户，
        然后立即 clear pending_ask，让 SessionWorker 恢复。
        用户后续消息会作为新 prompt 发给 Claude（自然语言回答）。
        """
        log.log("🤔 [AskUserQuestion][微信] 挂起扫描任务已启动")
        while self.running:
            try:
                pending_list = self.message_queue.list_pending_asks()
                if not pending_list:
                    await asyncio.sleep(1.0)
                    continue

                for item in pending_list:
                    try:
                        session_key = item.get("session_key")
                        payload = item.get("pending_ask") or {}
                        questions = payload.get("questions") or []
                        message_id = payload.get("message_id")

                        # 异常情况：没有问题或没有 message_id，直接 clear
                        if not questions or message_id is None:
                            self.message_queue.clear_pending_ask(session_key)
                            continue

                        # 通过 message_id 查原消息拿元数据
                        original_msg = self.message_queue.get_message_by_id(message_id)
                        if not original_msg:
                            self.message_queue.clear_pending_ask(session_key)
                            continue

                        # 只处理微信频道的 ask（Discord 的由 Discord Bot 处理）
                        if original_msg.channel_type != ChannelType.WEIXIN.value:
                            continue

                        # 构造纯文本展示
                        text = self._format_ask_text(questions)

                        # 发送展示消息
                        sent = await self._send_ask_text(original_msg, text)

                        # 立即 clear pending_ask（让 Worker 恢复）
                        self.message_queue.clear_pending_ask(session_key)

                        if sent:
                            log.log(
                                f"✅ [AskUserQuestion][微信] 已发送展示并 clear: "
                                f"session={session_key}, message #{message_id}, "
                                f"{len(questions)} 个问题"
                            )
                    except Exception as e:
                        log.log(f"❌ [AskUserQuestion][微信] 处理挂起项失败: {e}")
            except Exception as e:
                log.log(f"❌ check_pending_asks_loop 错误: {e}")

            await asyncio.sleep(1.0)

    def _format_ask_text(self, questions: list) -> str:
        """根据 questions 数组构造纯文本展示

        格式示例：
            ❓ AskUserQuestion

            Q1: 你想用什么库？
            1. React — React 框架
            2. Vue — Vue 框架

            Q2: 需要支持深色模式吗？
            1. 需要
            2. 不需要

            （请直接回复消息告诉我你的选择）
        """
        lines: list[str] = ["❓ AskUserQuestion", ""]

        for i, q in enumerate(questions):
            q_text = q.get("question", "（无问题）")
            lines.append(f"Q{i + 1}: {q_text}")

            options = q.get("options", []) or []
            for opt_idx, opt in enumerate(options):
                label = opt.get("label", "无标签")
                desc = opt.get("description", "")
                if desc:
                    lines.append(f"{opt_idx + 1}. {label} — {desc}")
                else:
                    lines.append(f"{opt_idx + 1}. {label}")

            # 问题之间空一行
            if i < len(questions) - 1:
                lines.append("")

        lines.append("")
        lines.append("（请直接回复消息告诉我你的选择）")
        return "\n".join(lines)

    async def _send_ask_text(self, original_msg, text: str) -> bool:
        """发送 AskUserQuestion 展示文本到原消息对应的微信会话

        Returns:
            True 表示发送成功，False 表示发送失败（pending_ask 仍然会被调用方 clear）。
        """
        username = original_msg.username or ""

        # 选择正确的账号（参考 check_tool_use_results 的逻辑）
        target_account = None
        to_user_id = username

        if username in self.username_to_wxid:
            target_wxid = self.username_to_wxid.get(username)
            for account in self.accounts:
                if account.wxid == target_wxid:
                    target_account = account
                    break
            to_user_id = username
        elif len(self.accounts) == 1:
            target_account = self.accounts[0]
            to_user_id = username
        else:
            # 多账号且无法确定：用第一个有 context_token 的账号
            if self.context_tokens.get(username) is not None:
                target_account = self.accounts[0]
                to_user_id = username
            else:
                log.log(f"⚠️ [AskUserQuestion][微信] 无法确定账号: username={username}")
                return False

        if not target_account:
            log.log(f"⚠️ [AskUserQuestion][微信] 找不到目标账号: username={username}")
            return False

        client = self.clients.get(target_account.bot_id)
        if not client:
            log.log(f"⚠️ [AskUserQuestion][微信] 找不到 client: bot_id={target_account.bot_id}")
            return False

        context_token = self.context_tokens.get(username) or original_msg.context_token or ""

        # 微信消息长度限制：分割发送（每段最多 500 字符）
        MAX_LEN = 500
        chunks: list[str] = []
        if len(text) <= MAX_LEN:
            chunks.append(text)
        else:
            # 按行分割，累积不超过 MAX_LEN
            buf = ""
            for line in text.split("\n"):
                if len(buf) + len(line) + 1 > MAX_LEN:
                    if buf:
                        chunks.append(buf)
                    buf = line
                else:
                    buf = buf + "\n" + line if buf else line
            if buf:
                chunks.append(buf)

        try:
            for i, chunk in enumerate(chunks):
                await client.send_message(
                    to_user_id=to_user_id,
                    text=chunk,
                    context_token=context_token,
                )
            return True
        except Exception as send_error:
            log.log(f"❌ [AskUserQuestion][微信] 发送展示失败: {send_error}")
            return False

    async def check_notify_outbox_loop(self):
        """轮询 weixin_notify_outbox，把 pending 通知发送到微信（全部终态化，不重试）

        每条通知 = 可选文字（content 非空时先发一条，拼来源前缀 + 额度提示）+ 可选文件列表（file_paths，逐个发送，每个文件计一次额度）
        """
        log.log("📣 [NotifyWeixin] 通知 outbox 轮询任务已启动")
        while self.running:
            try:
                pending_notifies = self.message_queue.get_pending_notifies(limit=5)

                for item in pending_notifies:
                    try:
                        username = item.get("username") or self.config.notify_weixin_username
                        content = item.get("content", "") or ""
                        file_paths = item.get("file_paths") or []

                        # 解析 target_account：优先按 username_to_wxid 匹配，找不到且只有单账号就用 accounts[0]
                        target_account = None
                        if username and username in self.username_to_wxid:
                            target_wxid = self.username_to_wxid.get(username)
                            for account in self.accounts:
                                if account.wxid == target_wxid:
                                    target_account = account
                                    break
                        elif len(self.accounts) == 1:
                            target_account = self.accounts[0]

                        if not target_account:
                            self.message_queue.mark_notify_finished(item["id"], error="no target account")
                            continue

                        client = self.clients.get(target_account.bot_id)
                        if not client:
                            self.message_queue.mark_notify_finished(item["id"], error="no client")
                            continue

                        token = self.context_tokens.get(username)
                        if not token:
                            self.message_queue.mark_notify_finished(item["id"], error="no context_token")
                            continue

                        send_errors = []  # 收集文字 / 各文件的失败原因，用于终态化时写 error
                        text_sent = False
                        files_sent = 0

                        # ---- 文字部分：仅 content 非空时发送（纯文件通知跳过） ----
                        if content:
                            text = content
                            # 拼接来源前缀（来源描述非空时拼在正文最前面；前缀后空一行让引用块独立结束，避免吞掉正文）
                            source_desc = item.get("source_desc")
                            if source_desc:
                                text = f"{source_desc}\n\n{text}"

                            # 累加额度并拼接额度提示（x = 本条发完后剩余条数；开关关闭时只计数不拼提示）
                            try:
                                used = self.message_queue.incr_weixin_quota(username, token)
                                if self.config.quota_hint_enabled:
                                    remaining = WEIXIN_QUOTA_LIMIT - used
                                    text = f"{text}\n\n`剩余可发送消息数量：{remaining}`"
                            except Exception as e:
                                log.log(f"⚠️ [NotifyWeixin] 累加额度失败，不拼额度提示: {e}")

                            try:
                                await client.send_message(
                                    to_user_id=username,
                                    text=text,
                                    context_token=token
                                )
                                text_sent = True
                                log.log(f"📣 [NotifyWeixin] 已发送通知 #{item['id']} -> {username}")
                            except Exception as e:
                                send_errors.append(f"文字发送失败: {e}")
                                log.log(f"❌ [NotifyWeixin] 发送通知 #{item['id']} 失败: {e}")

                        # ---- 文件部分：逐个发送，每个文件计一次额度；单个失败不阻断后续文件 ----
                        for fp in file_paths:
                            file_name = os.path.basename(fp)
                            if not os.path.exists(fp):
                                send_errors.append(f"文件不存在: {fp}")
                                log.log(f"❌ [NotifyWeixin] 发送文件 #{item['id']} 失败，文件不存在: {fp}")
                                continue
                            try:
                                # 文件同样占用一条发送额度（不拼提示，文件消息带不了文字）
                                try:
                                    self.message_queue.incr_weixin_quota(username, token)
                                except Exception as e:
                                    log.log(f"⚠️ [NotifyWeixin] 累加额度失败（文件）: {e}")
                                await self._send_file_to_weixin(client, username, fp, token, target_account.user_id)
                                files_sent += 1
                                log.log(f"📣 [NotifyWeixin] 已发送文件 #{item['id']} -> {username}: {file_name}")
                            except Exception as e:
                                send_errors.append(f"文件 {file_name} 发送失败: {e}")
                                log.log(f"❌ [NotifyWeixin] 发送文件 #{item['id']} 失败 {file_name}: {e}")

                        # ---- 收尾终态化：全部成功 → sent；部分失败 → failed（error 留痕）；一个都没发成 → failed ----
                        if not text_sent and files_sent == 0:
                            self.message_queue.mark_notify_finished(
                                item["id"], error="; ".join(send_errors) if send_errors else "empty notify"
                            )
                        elif send_errors:
                            self.message_queue.mark_notify_finished(
                                item["id"], error="部分发送失败: " + "; ".join(send_errors)
                            )
                        else:
                            self.message_queue.mark_notify_finished(item["id"])
                    except Exception as e:
                        self.message_queue.mark_notify_finished(item["id"], error=str(e))
                        log.log(f"❌ [NotifyWeixin] 处理通知 #{item.get('id')} 失败: {e}")
            except Exception as e:
                log.log(f"❌ check_notify_outbox_loop 错误: {e}")

            await asyncio.sleep(0.5)

    async def check_token_expiry_loop(self):
        """轮询 context_token 最后刷新时间，过期前发一条固定提醒（只做 24 小时超时维度）

        token 距最后刷新超过 (expiry_hours - remind_before_hours) 小时且未提醒过时，
        通过 message_queue.add_notify 发提醒；token 刷新（set）后自动可再次提醒。
        """
        log.log("⏰ [TokenExpiry] context_token 过期提醒任务已启动")
        while self.running:
            try:
                # 未启用时跳过处理，但继续运行循环以便配置更改后能生效
                if not self.config.token_expiry_reminder_enabled:
                    await asyncio.sleep(60)
                    continue

                # 提醒接收人：优先配置的 recipient，为空则 fallback 到 notify_weixin_username
                recipient = self.config.token_expiry_reminder_recipient or self.config.notify_weixin_username
                if not recipient:
                    log.log("⚠️ [TokenExpiry] 未配置提醒接收人（recipient / notify_weixin_username），跳过本轮")
                    await asyncio.sleep(60)
                    continue

                now = datetime.now()
                threshold_hours = self.config.token_expiry_hours - self.config.token_remind_before_hours
                whitelist = self.config.token_expiry_reminder_whitelist

                for username, token in self.context_tokens.get_all().items():
                    # 白名单外的用户不启用过期计时
                    if username not in whitelist:
                        continue

                    updated = self.context_tokens.get_updated_at(username)
                    # 无时间基准（老数据且未刷新过）时跳过，等用户下次发消息 set 后才开始计时
                    if not updated:
                        continue

                    try:
                        dt = datetime.fromisoformat(updated)
                    except (ValueError, TypeError):
                        continue

                    age_hours = (now - dt).total_seconds() / 3600

                    # 达到提醒阈值且该 token 未提醒过
                    if age_hours >= threshold_hours and self._expiry_reminded.get(username) != token:
                        self.message_queue.add_notify(recipient, self.config.token_expiry_reminder_message)
                        self._expiry_reminded[username] = token
                        log.log(
                            f"⏰ [TokenExpiry] 已发送过期提醒: username={username}, "
                            f"age_hours={age_hours:.2f}, threshold_hours={threshold_hours}, recipient={recipient}"
                        )
            except Exception as e:
                log.log(f"❌ check_token_expiry_loop 错误: {e}")

            await asyncio.sleep(60)

    async def check_tool_use_results(self):
        """定期检查工具执行结果并发送工具调用通知"""
        while self.running:
            try:
                # 检查是否启用微信工具调用通知
                if not self.config.weixin_tool_use_notification_enabled:
                    # 禁用时跳过处理，但继续运行循环以便配置更改后能生效
                    await asyncio.sleep(5)
                    continue

                # 获取待处理的工具执行结果（只处理微信频道的）
                pending_results = self.message_queue.get_pending_tool_use_results(channel_type='weixin')

                for result in pending_results:
                    message_id = result['message_id']
                    tool_use_index = result['tool_use_index']
                    success = result['success']

                    try:
                        # 从数据库获取消息信息
                        import sqlite3
                        conn = sqlite3.connect(self.config.database_path)
                        cursor = conn.cursor()
                        cursor.execute("""
                                       SELECT username, discord_channel_id, context_token
                                       FROM messages
                                       WHERE id = ?
                                       """, (message_id,))
                        row = cursor.fetchone()
                        conn.close()

                        if not row:
                            # 找不到消息信息，标记为已处理
                            self.message_queue.mark_tool_use_result_processed(message_id, tool_use_index)
                            continue

                        username, channel_id, msg_context_token = row

                        # 根据用户名选择正确的账号
                        if not self.accounts:
                            continue

                        # 检查 username 是配置的用户名还是原始 wxid
                        target_account = None
                        to_user_id = username  # 默认使用原始 username

                        if username in self.username_to_wxid:
                            # username 是配置的用户名（如 "用户名"）
                            # 从用户名获取对应的 wxid
                            target_wxid = self.username_to_wxid.get(username)
                            # 找到包含该 wxid 的账号
                            for account in self.accounts:
                                if account.wxid == target_wxid:
                                    target_account = account
                                    break
                            # 使用配置的用户名（send_message 会自动转换为 wxid）
                            to_user_id = username
                        elif len(self.accounts) == 1:
                            # 只有一个账号，直接使用它
                            target_account = self.accounts[0]
                            # username 是原始 wxid（外部联系人），直接使用
                            to_user_id = username
                        else:
                            # 多个账号，无法确定使用哪个
                            # 检查是否有 context_token，如果有则使用第一个有 token 的账号
                            if self.context_tokens.get(username) is not None:
                                # 有 context_token，使用第一个账号
                                target_account = self.accounts[0]
                                to_user_id = username
                            else:
                                # 没有 context_token，跳过这条消息
                                # 标记为已处理，避免重复处理
                                self.message_queue.mark_tool_use_result_processed(message_id, tool_use_index)
                                continue

                        if not target_account:
                            # 标记为已处理
                            self.message_queue.mark_tool_use_result_processed(message_id, tool_use_index)
                            continue

                        client = self.clients.get(target_account.bot_id)
                        if not client:
                            # 标记为已处理
                            self.message_queue.mark_tool_use_result_processed(message_id, tool_use_index)
                            continue

                        # 获取 context_token
                        # 优先从缓存获取，如果没有则使用消息保存的 context_token
                        context_token = self.context_tokens.get(username) or msg_context_token or ""

                        if not context_token:
                            # 标记为已处理，避免重复处理
                            self.message_queue.mark_tool_use_result_processed(message_id, tool_use_index)
                            continue

                        # 获取工具调用信息
                        tool_uses = self.message_queue.get_tool_uses(message_id)
                        if tool_use_index >= len(tool_uses):
                            # 标记为已处理
                            self.message_queue.mark_tool_use_result_processed(message_id, tool_use_index)
                            continue

                        tool_use = tool_uses[tool_use_index]
                        tool_name = tool_use.get('name', '')
                        tool_input = tool_use.get('input', {})

                        # AskUserQuestion 由 check_pending_asks_loop 接管，跳过默认工具通知
                        if tool_name == 'AskUserQuestion':
                            self.message_queue.mark_tool_use_result_processed(message_id, tool_use_index)
                            continue

                        # 构建工具调用通知文本

                        # 从配置文件读取工具 emoji 映射
                        TOOL_EMOJIS = self.config.tool_emoji_mapping

                        # 检查是否是 MCP 工具
                        is_mcp = tool_name.startswith('mcp__')

                        if is_mcp:
                            # MCP 工具：提取服务器名和工具名
                            parts = tool_name.split('__')
                            if len(parts) >= 3:
                                mcp_server = parts[1]
                                mcp_tool = parts[2]

                                emoji = TOOL_EMOJIS.get(tool_name)
                                if emoji is None:
                                    emoji = TOOL_EMOJIS.get(mcp_server, "🔧")

                                tool_title = f"**{emoji} MCP `{mcp_server}`**"
                                tool_desc = f"`{mcp_tool}`"
                            else:
                                emoji = TOOL_EMOJIS.get(tool_name, "🔧")
                                tool_title = f"**{emoji} `{tool_name}`**"
                                tool_desc = "无参数"
                        else:
                            emoji = TOOL_EMOJIS.get(tool_name, "🔧")
                            tool_title = f"**{emoji} `{tool_name}`**"

                            # 智能显示参数（为每个工具定制显示内容）
                            tool_desc = None

                            if tool_name == 'Read':
                                tool_desc = f"`{tool_input.get('file_path', '无路径')}`"
                            elif tool_name == 'Write':
                                tool_desc = f"`{tool_input.get('file_path', '无路径')}`"
                            elif tool_name == 'Edit':
                                tool_desc = f"`{tool_input.get('file_path', '无路径')}`"
                            elif tool_name == 'Glob':
                                pattern = tool_input.get('pattern', '无 pattern')
                                path = tool_input.get('path', '')
                                if path:
                                    tool_desc = f"`{path}`: `{pattern}`"
                                else:
                                    tool_desc = f"`{pattern}`"
                            elif tool_name == 'Grep':
                                tool_desc = f"`{tool_input.get('pattern', '无 pattern')}`"
                            elif tool_name == 'Bash':
                                cmd = tool_input.get('command', '')
                                if len(cmd) > 100:
                                    cmd = cmd[:97] + "..."
                                tool_desc = f"`{cmd}`"
                            elif tool_name == 'WebSearch':
                                tool_desc = f"`{tool_input.get('query', '无 query')}`"
                            elif tool_name == 'Skill':
                                tool_desc = f"`{tool_input.get('skill', '无 skill')}`"
                            elif tool_name == 'Agent':
                                desc = tool_input.get('description', '')
                                subagent = tool_input.get('subagent_type', 'general-purpose')
                                tool_desc = f"`{subagent}`: {desc}"
                            elif tool_name == 'EnterPlanMode':
                                tool_desc = "进入计划模式"
                            elif tool_name == 'ExitPlanMode':
                                tool_desc = "退出计划模式"
                            elif 'prompt' in tool_input:
                                tool_desc = tool_input['prompt']
                                if len(tool_desc) > 50:
                                    tool_desc = tool_desc[:47] + "..."
                            else:
                                tool_desc = "无参数"

                        # 构建通知文本（只显示状态 emoji，不显示"成功"/"失败"文字）
                        notification_text = tool_title

                        if tool_desc and tool_desc != "无参数":
                            notification_text += f"\n\n{tool_desc}"

                        # 确保 typing_ticket 存在（如果不存在，自动获取）
                        if username not in self.typing_tickets:
                            try:
                                wxid = self.username_to_wxid.get(username, username)
                                config_result = await client.get_config(
                                    ilink_user_id=wxid,
                                    context_token=context_token or ""
                                )
                                typing_ticket = config_result.get("typing_ticket", "")
                                if typing_ticket:
                                    self.typing_tickets[username] = typing_ticket
                            except Exception as e:
                                pass

                        # 发送通知到微信
                        try:
                            await client.send_message(
                                to_user_id=to_user_id,
                                text=notification_text,
                                context_token=context_token
                            )
                            log.log(f"🔧 [消息 #{message_id}] 已发送工具调用通知: {tool_name} - {'成功' if success else '失败'}")
                        except Exception as send_error:
                            log.log(f"❌ [消息 #{message_id}] 发送工具调用通知失败: {send_error}")
                            # 标记为已处理，避免无限重试
                            self.message_queue.mark_tool_use_result_processed(message_id, tool_use_index)
                            continue

                    except Exception as e:
                        log.log(f"❌ 发送工具调用通知失败: 消息#{message_id}, 工具#{tool_use_index}, 错误: {e}")

                    # 标记为已处理
                    self.message_queue.mark_tool_use_result_processed(message_id, tool_use_index)

                # 等待一段时间再检查（1秒）
                await asyncio.sleep(1)

            except Exception as e:
                log.log(f"❌ 检查工具执行结果时出错: {e}")
                await asyncio.sleep(5)

    async def _maintain_typing_indicator(self, client: "WeixinClient", ilink_user_id: str, typing_ticket: str, stop_event: asyncio.Event):
        """
        维持 typing indicator（正在输入状态）

        使用持续刷新模式，每 8 秒刷新一次（微信 typing ticket 默认持续 10 秒）

        Args:
            client: 微信客户端
            ilink_user_id: 用户 ID（原始 wxid）
            typing_ticket: typing 票据
            stop_event: 停止事件
        """
        retry_count = 0
        max_retries = 3
        retry_delay = 5

        try:
            while self.running and not stop_event.is_set():
                try:
                    # 微信 typing indicator 默认持续 10 秒
                    # 我们每 8 秒刷新一次，确保有足够余量避免中断
                    await client.send_typing(
                        ilink_user_id=ilink_user_id,
                        typing_ticket=typing_ticket,
                        status=1  # 1 = 正在输入
                    )
                    # 使用 wait_for 来响应停止事件，最多等待 8 秒
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=8)
                        # stop_event 被设置，退出循环
                        break
                    except asyncio.TimeoutError:
                        # 8 秒超时，继续下一轮循环
                        pass

                    # 成功完成一次循环，重置重试计数
                    retry_count = 0

                except asyncio.CancelledError:
                    # 任务被取消，正常退出
                    break
                except Exception as e:
                    retry_count += 1

                    if retry_count >= max_retries:
                        break
                    # 使用 wait_for 来响应停止事件
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=retry_delay)
                        break
                    except asyncio.TimeoutError:
                        pass

        except asyncio.CancelledError:
            # 任务被取消，正常退出
            pass

    def start_typing_indicator(self, message_id: int, from_user_id: str, account_bot_id: str):
        """
        启动指定消息对应的 typing indicator 任务

        Args:
            message_id: 消息记录在数据库中的唯一 ID
            from_user_id: 用户名（如"用户名"）
            account_bot_id: 微信账号 bot_id
        """
        client = self.clients.get(account_bot_id)
        if not client:
            return

        # 获取用户的原始 wxid
        wxid = self.username_to_wxid.get(from_user_id)
        if not wxid:
            return

        # 检查是否已经有 typing ticket
        typing_ticket = self.typing_tickets.get(from_user_id)
        if not typing_ticket:
            return

        # 创建停止事件
        stop_event = asyncio.Event()

        # 创建 typing indicator 任务
        typing_task = asyncio.create_task(
            self._maintain_typing_indicator(client, wxid, typing_ticket, stop_event)
        )

        # 保存到 pending_messages
        self.pending_messages[message_id] = {
            "typing_task": typing_task,
            "typing_stop_event": stop_event,
            "typing_active": True,
            "from_user_id": from_user_id,
            "account_bot_id": account_bot_id
        }

    async def stop_typing_indicator(self, message_id: int):
        """
        停止指定消息对应的 typing indicator 任务

        Args:
            message_id: 消息记录在数据库中的唯一 ID
        """
        # 从 pending_messages 字典中找到这个消息记录并取消它的 typing_task
        if message_id in self.pending_messages:
            msg_info = self.pending_messages[message_id]
            task = msg_info.get("typing_task")
            stop_event = msg_info.get("typing_stop_event")
            from_user_id = msg_info.get("from_user_id")
            account_bot_id = msg_info.get("account_bot_id")

            # 检查是否已经在停止状态
            if not msg_info.get("typing_active", False):
                # 已经停止，静默返回
                return

            # 首先设置停止事件，这会立即停止 _maintain_typing_indicator 循环
            if stop_event:
                stop_event.set()

            # 然后发送取消状态给微信 API
            if from_user_id and account_bot_id:
                client = self.clients.get(account_bot_id)
                typing_ticket = self.typing_tickets.get(from_user_id)
                if client and typing_ticket:
                    try:
                        wxid = self.username_to_wxid.get(from_user_id)
                        if wxid:
                            await client.send_typing(
                                ilink_user_id=wxid,
                                typing_ticket=typing_ticket,
                                status=2  # 2 = 取消输入
                            )
                    except Exception as e:
                        pass

            # 取消任务（如果还在运行）
            if task and not task.done():
                task.cancel()  # 这会触发 _maintain_typing_indicator 中的 CancelledError
                try:
                    await task  # 等待任务完全停止
                except asyncio.CancelledError:
                    pass

            # 更新状态为已停止
            msg_info["typing_active"] = False
            msg_info["typing_task"] = None
        else:
            # 消息不在缓存中，可能已经被清理，静默返回
            pass