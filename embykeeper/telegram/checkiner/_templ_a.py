import asyncio
import random
from typing import List, Optional, Tuple, Union

import emoji
from loguru import logger
from pydantic import BaseModel, ValidationError
from pyrogram.types import Message
from pyrogram.errors import MessageIdInvalid, RPCError
from pyrogram.raw.types.messages import BotCallbackAnswer

from embykeeper.utils import to_iterable

from . import BotCheckin

__ignore__ = True


class TemplateACheckinConfig(BaseModel):
    # fmt: off
    name: Optional[str] = None  # 签到器的名称
    use_button_answer: bool = None  # 点击按钮后等待并识别响应
    bot_text_ignore_answer: Union[str, List[str]] = None  # 忽略的响应文本
    bot_fail_keywords: Union[str, List[str]] = None  # 签到错误将重试时检测的关键词 (暂不支持regex), 置空使用内置关键词表
    bot_success_keywords: Union[str, List[str]] = None  # 成功时检测的关键词 (暂不支持regex), 置空使用内置关键词表
    bot_success_pat: Optional[str] = None  # 当接收到成功消息后, 从消息中提取数字的模式
    bot_captcha_len: Optional[int] = None  # 验证码长度的可能范围
    bot_text_ignore: Union[str, List[str]] = None  # 当含有列表中的关键词, 即忽略该消息, 置空不限制
    bot_checkin_caption_pat: Optional[str] = None  # 当 Bot 返回图片时, 仅当符合该 regex 才识别为验证码, 置空不限制
    bot_checkin_cmd: Optional[str] = None  # Bot 依次执行的签到命令
    bot_use_captcha: Optional[bool] = None  # 当 Bot 返回图片时, 识别验证码并调用 on_captcha
    bot_checkin_button: Union[str, List[str]] = None  # 签到按钮文本 (按列表顺序优先匹配)
    bot_checkin_button_exclude: Union[str, List[str]] = None  # 排除的按钮文本关键词
    templ_panel_keywords: Union[str, List[str]] = None  # 面板关键词
    # fmt: on


class TemplateACheckin(BotCheckin):
    bot_text_ignore_answer = ["Done"]
    use_button_answer = True
    bot_checkin_cmd = "/start"
    # 按顺序优先匹配: 优先「每日签到」而不是普通「签到」或名称里带签到的功能按钮
    bot_checkin_button = ["每日签到", "每日簽到", "签到", "簽到", "打卡"]
    bot_checkin_button_exclude = ["排行", "记录", "规则", "说明", "明细", "榜", "商城"]
    templ_panel_keywords = None

    async def init(self):
        try:
            self.t_config = TemplateACheckinConfig.model_validate(self.config)
        except ValidationError as e:
            self.log.warning(f"初始化失败: 签到自定义模板 A 的配置错误:\n{e}")
            return False

        self.name = self.t_config.name or self.name
        self.use_button_answer = (
            self.t_config.use_button_answer
            if self.t_config.use_button_answer is not None
            else self.use_button_answer
        )
        self.bot_text_ignore_answer = self.t_config.bot_text_ignore_answer or self.bot_text_ignore_answer
        self.bot_fail_keywords = self.t_config.bot_fail_keywords or self.bot_fail_keywords
        self.bot_success_keywords = self.t_config.bot_success_keywords or self.bot_success_keywords
        self.bot_success_pat = self.t_config.bot_success_pat or self.bot_success_pat
        self.bot_captcha_len = self.t_config.bot_captcha_len or self.bot_captcha_len
        self.bot_text_ignore = self.t_config.bot_text_ignore or self.bot_text_ignore
        self.bot_checkin_caption_pat = self.t_config.bot_checkin_caption_pat or self.bot_checkin_caption_pat
        self.bot_checkin_cmd = self.t_config.bot_checkin_cmd or self.bot_checkin_cmd
        self.bot_checkin_button = self.t_config.bot_checkin_button or self.bot_checkin_button
        self.bot_checkin_button_exclude = (
            self.t_config.bot_checkin_button_exclude or self.bot_checkin_button_exclude
        )
        self.templ_panel_keywords = self.t_config.templ_panel_keywords or self.templ_panel_keywords
        self.bot_use_captcha = (
            self.t_config.bot_use_captcha
            if self.t_config.bot_use_captcha is not None
            else self.bot_use_captcha
        )

        self.log = logger.bind(scheme="telechecker", name=self.name, username=self.client.me.full_name)
        return True

    def _candidate_buttons(self, message: Message) -> List[Tuple[int, int, str]]:
        """按优先级收集纯回调签到按钮的 (列号, 行号, 文本).

        严格排除 URL / WebApp(小程序) / 登录链接按钮, 避免点击到带「签到」字样的跳转按钮。
        """
        keyboard = getattr(message.reply_markup, "inline_keyboard", None) or []
        excludes = to_iterable(self.bot_checkin_button_exclude)
        patterns = to_iterable(self.bot_checkin_button)

        candidates: List[Tuple[int, int, str]] = []
        seen = set()

        for pat in patterns:
            for exact_pass in (True, False):
                for ri, row in enumerate(keyboard):
                    for ci, btn in enumerate(row):
                        if (ri, ci) in seen:
                            continue
                        # 只点有 callback_data 的回调按钮
                        if not getattr(btn, "callback_data", None):
                            continue
                        if (
                            getattr(btn, "url", None)
                            or getattr(btn, "web_app", None)
                            or getattr(btn, "login_url", None)
                        ):
                            continue

                        text = btn.text or ""
                        if any(ex in text for ex in excludes):
                            continue

                        clean_text = emoji.replace_emoji(text, "").replace(" ", "").strip()
                        if exact_pass:
                            ok = clean_text == pat or text.strip() == pat
                        else:
                            ok = pat in text
                        if ok:
                            candidates.append((ci, ri, text))
                            seen.add((ri, ci))
        return candidates

    async def message_handler(self, client, message: Message):
        text = message.caption or message.text
        keyboard = getattr(message.reply_markup, "inline_keyboard", None) or []
        if (
            text
            and keyboard
            and (
                (
                    self.templ_panel_keywords
                    and any(keyword in text for keyword in to_iterable(self.templ_panel_keywords))
                )
                or (getattr(message, "is_first_response", False) and not message.edit_date)
            )
        ):
            candidates = self._candidate_buttons(message)
            if candidates:
                for ci, ri, btn_text in candidates:
                    await asyncio.sleep(random.uniform(0.5, 1.5))
                    try:
                        # 按坐标点击, 避免同名按钮误点第一个
                        answer: BotCallbackAnswer = await message.click(ci, ri)
                    except TimeoutError:
                        self.log.debug("点击签到按钮无响应, 可能按钮未正确处理点击回复. 一般来说不影响签到.")
                        return
                    except MessageIdInvalid:
                        continue
                    except (ValueError, RPCError) as e:
                        self.log.debug(f"点击按钮 [{btn_text}] 失败 ({type(e).__name__}), 尝试其他候选按钮.")
                        continue

                    if isinstance(answer, BotCallbackAnswer):
                        await self.on_button_answer(answer)
                        return
                    self.log.debug(
                        f"按钮 [{btn_text}] 未返回回调结果 ({type(answer).__name__}), 尝试下一个候选按钮."
                    )
                    continue

                self.log.info(
                    f"候选签到按钮均未成功返回回调, 当前按钮: {[b.text for r in keyboard for b in r]}."
                )
            else:
                all_keys = [b.text for r in keyboard for b in r]
                self.log.info(f"面板消息中未匹配到签到回调按钮 (当前按钮: {all_keys}), 继续按文本消息处理.")

        if message.text and "请先点击下面加入我们的" in message.text:
            self.log.warning(f"签到失败: 账户错误 (机器人提示需先加入关联频道/群组: {message.text[:80]}).")
            return await self.fail()

        await super().message_handler(client, message)

    async def on_button_answer(self, answer: BotCallbackAnswer):
        if self.use_button_answer:
            if not isinstance(answer, BotCallbackAnswer):
                self.log.debug(f"按钮响应非回调文本 ({type(answer).__name__}), 忽略并继续等待消息.")
                return
            if answer.message and not any(ignore in answer.message for ignore in self.bot_text_ignore_answer):
                await self.on_text(Message(id=0, text=answer.message), answer.message)


def use(**kw):
    return type("TemplatedClass", (TemplateACheckin,), kw)
