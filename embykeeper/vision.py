"""智谱 AI (BigModel) 视觉与文本辅助接口.

无需官方 Embykeeper 云端服务器, 通过环境变量 ZHIPU_API_KEY 启用:
- ZHIPU_API_KEY: 智谱开放平台 API Key (https://open.bigmodel.cn/)
- ZHIPU_VISION_MODEL: 视觉模型, 默认 glm-4v-flash (免费)
- ZHIPU_TEXT_MODEL: 文本模型, 默认 glm-4-flash (免费, 用于智能回答兜底)
"""

import base64
import os
from typing import Iterable, Optional, Tuple

import httpx
from loguru import logger

ZHIPU_API_URL = "https://open.bigmodel.cn/api/paas/v4/chat/completions"


def zhipu_api_key() -> str:
    return os.environ.get("ZHIPU_API_KEY", "").strip()


def zhipu_vision_model() -> str:
    return os.environ.get("ZHIPU_VISION_MODEL", "glm-4v-flash").strip() or "glm-4v-flash"


def zhipu_text_model() -> str:
    return os.environ.get("ZHIPU_TEXT_MODEL", "glm-4-flash").strip() or "glm-4-flash"


async def _chat(payload: dict, timeout: float = 30) -> Optional[str]:
    key = zhipu_api_key()
    if not key:
        return None
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(ZHIPU_API_URL, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"].strip()


def _char_range_hint(char_range) -> str:
    if char_range is None:
        return ""
    hints = {
        0: "验证码只包含数字 0-9。",
        1: "验证码只包含小写英文字母 a-z。",
        2: "验证码只包含大写英文字母 A-Z。",
        3: "验证码包含大小写英文字母。",
        4: "验证码包含数字和小写英文字母。",
        5: "验证码包含数字和大写英文字母。",
        6: "验证码包含数字和大小写英文字母。",
    }
    try:
        val = int(char_range)
        return hints.get(val, "")
    except (TypeError, ValueError):
        name = str(char_range)
        for k, v in hints.items():
            if name.endswith(f" {k}") or name.split(".")[-1] == {
                0: "NUMBER",
                1: "LLETTER",
                2: "ULETTER",
                3: "LLETTER_ULETTER",
                4: "NUMBER_LLETTER",
                5: "NUMBER_ULETTER",
                6: "NUMBER_LLETTER_ULETTER",
            }.get(k, ""):
                return v
    return ""


async def zhipu_ocr_image(
    image_bytes: bytes,
    char_range=None,
    expected_len: Optional[Iterable[int]] = None,
    timeout: float = 30,
) -> Optional[str]:
    """使用智谱视觉模型识别图片字符验证码, 失败时返回 None."""
    if not zhipu_api_key() or not image_bytes:
        return None

    prompt_parts = [
        "这是一张 Telegram 机器人签到验证码图片。",
        "请准确识别图片中需要输入的验证码字符。",
        "注意区分易混淆字符 (如 0/O、1/I/l、5/S、8/B、2/Z)，严格按照图片中字符的大小写输出。",
    ]
    hint = _char_range_hint(char_range)
    if hint:
        prompt_parts.append(hint)
    if expected_len:
        if isinstance(expected_len, (int, str)):
            lens = [str(expected_len)]
        else:
            lens = [str(n) for n in expected_len]
        if lens:
            prompt_parts.append(f"验证码长度应为 {', '.join(lens)} 位。")
    prompt_parts.append("只输出验证码本身，禁止输出任何解释、空格、引号、标点或多余文字。")

    b64 = base64.b64encode(image_bytes).decode("utf-8")
    payload = {
        "model": zhipu_vision_model(),
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                    {"type": "text", "text": "".join(prompt_parts)},
                ],
            }
        ],
        "temperature": 0.01,
        "max_tokens": 64,
    }
    try:
        result = await _chat(payload, timeout=timeout)
        if not result:
            return None
        cleaned = (
            result.replace("“", "")
            .replace("”", "")
            .replace('"', "")
            .replace("'", "")
            .replace("`", "")
            .replace(" ", "")
            .replace("\n", "")
            .strip()
        )
        return cleaned or None
    except Exception as e:
        logger.warning(f"智谱验证码识别失败: {e}")
        return None


async def zhipu_gpt(prompt: str, timeout: float = 25) -> Tuple[Optional[str], Optional[str]]:
    """使用智谱文本模型进行智能回答, 返回与 Link.gpt 相同的 (answer, by) 结构."""
    if not zhipu_api_key():
        return None, None
    payload = {
        "model": zhipu_text_model(),
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "max_tokens": 512,
    }
    try:
        answer = await _chat(payload, timeout=timeout)
        return answer, f"zhipu({zhipu_text_model()})"
    except Exception as e:
        logger.warning(f"智谱智能回答调用失败: {e}")
        return None, None
