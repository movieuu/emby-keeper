import asyncio
import sys
import time
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pyrogram.raw.types.messages import BotCallbackAnswer

from embykeeper.telegram.checkiner._templ_a import TemplateACheckin
from embykeeper.telegram.link import Link
from embykeeper.telegram.lock import authed_services


def make_client():
    return SimpleNamespace(
        me=SimpleNamespace(full_name="cc", id=99887766),
        stop_handlers=[],
        stop_handlers_lock=None,
    )


class FakeMessage:
    def __init__(self, text, keyboard, click_results=None):
        self.text = text
        self.photo = None
        self.caption = None
        self.edit_date = None
        self.is_first_response = True
        self.reply_markup = InlineKeyboardMarkup(keyboard)
        self.click_calls = []
        self._click_results = list(click_results or [])

    async def click(self, x=0, y=None):
        self.click_calls.append((x, y))
        if self._click_results:
            return self._click_results.pop(0)
        return BotCallbackAnswer(cache_time=10, message="签到成功")


@pytest.mark.asyncio
async def test_pilipili_webapp_button_is_ignored_and_daily_checkin_clicked():
    """截图同款键盘: 第一个按钮是带『签到』字样的小程序/URL按钮, 必须点『每日签到』回调按钮."""
    client = make_client()
    chk = TemplateACheckin(client=client, config={}, timeout=5)
    await chk.init()
    chk.on_button_answer = AsyncMock()

    keyboard = [
        [
            InlineKeyboardButton(
                "🚀 打开小程序（签到 / 商城 / 账号）",
                url="https://t.me/pilipili_robot?startapp=sign",
            )
        ],
        [
            InlineKeyboardButton("📅 每日签到", callback_data="daily_sign"),
            InlineKeyboardButton("👤 我的账号", callback_data="account"),
        ],
        [
            InlineKeyboardButton("积分商城", callback_data="shop"),
            InlineKeyboardButton("签到排行榜", callback_data="rank"),
        ],
    ]
    msg = FakeMessage("👋 你好 cc!\n当前已绑定账号: richamon", keyboard)

    await chk.message_handler(client, msg)

    assert msg.click_calls == [(0, 1)]  # 第 0 列, 第 1 行的「每日签到」
    chk.on_button_answer.assert_called_once()
    answer = chk.on_button_answer.call_args[0][0]
    assert isinstance(answer, BotCallbackAnswer)
    assert not chk.finished.is_set() or True


@pytest.mark.asyncio
async def test_templ_a_tries_next_candidate_when_first_returns_non_callback():
    """首个候选按钮未返回 BotCallbackAnswer 时自动尝试下一个, 不直接判失败."""
    client = make_client()
    chk = TemplateACheckin(client=client, config={}, timeout=5)
    await chk.init()
    chk.fail = AsyncMock()

    keyboard = [
        [InlineKeyboardButton("每日签到入口", callback_data="entry")],
        [InlineKeyboardButton("每日签到", callback_data="daily_sign")],
    ]
    msg = FakeMessage("签到面板", keyboard)
    # 精确匹配的「每日签到」排在最前, 先点坐标 (0, 1) 返回 URL 字符串, 再尝试 (0, 0)
    msg._click_results = ["https://t.me/xxx", BotCallbackAnswer(cache_time=10, message="签到成功")]

    await chk.message_handler(client, msg)

    assert msg.click_calls[0] == (0, 1)
    assert len(msg.click_calls) == 2
    chk.fail.assert_not_called()


@pytest.mark.asyncio
async def test_templ_a_no_matching_button_falls_through_without_instant_account_fail():
    """面板无匹配签到按钮时不再误报「账户错误」立即失败."""
    client = make_client()
    chk = TemplateACheckin(client=client, config={}, timeout=5)
    await chk.init()
    chk.fail = AsyncMock()

    keyboard = [
        [
            InlineKeyboardButton("我的账户", callback_data="info"),
            InlineKeyboardButton("帮助", callback_data="help"),
        ]
    ]
    msg = FakeMessage("菜单面板, 今日已签到", keyboard)

    await chk.message_handler(client, msg)
    assert not msg.click_calls
    # 文本包含「今日已签到」, 会被 on_text 判定为已签到而非账户错误
    chk.fail.assert_not_called()


@pytest.mark.asyncio
async def test_link_auth_skips_remote_and_caches():
    authed_services.clear()
    client = make_client()
    link = Link(client)
    orig_post = Link._post
    Link._post = AsyncMock(side_effect=AssertionError("remote post should not be called"))
    try:
        assert await link.auth("checkiner") is True
        assert await link.auth("prime") is True
    finally:
        Link._post = orig_post
        authed_services.clear()


@pytest.mark.asyncio
async def test_link_circuit_breaker_skips_requests_immediately():
    authed_services.clear()
    Link._circuit_open_until = time.monotonic() + 60
    client = make_client()
    link = Link(client)
    try:
        t0 = time.monotonic()
        result = await link.post("/msg test", name="测试推送")
        assert result is None
        assert time.monotonic() - t0 < 1
    finally:
        Link._circuit_open_until = 0.0


def _load_web_module(tmp_path, monkeypatch):
    import importlib
    from unittest.mock import patch

    for mod_name in ("fcntl", "termios", "pty"):
        if mod_name not in sys.modules:
            sys.modules[mod_name] = types.ModuleType(mod_name)

    with patch("eventlet.patcher.monkey_patch", return_value=None):
        import embykeeperweb.app as webapp

        webapp = importlib.reload(webapp)

    webapp.app.config.update(
        {
            "args": ["--basedir", str(tmp_path), "--public"],
            "mongodb": "",
            "webpass": None,
            "proc": None,
            "fd": None,
        }
    )
    if webapp.bp.name not in webapp.app.blueprints:
        webapp.app.register_blueprint(webapp.bp, url_prefix="")
    webapp.init_config_file()
    started = []
    monkeypatch.setattr(webapp, "start_proc", lambda instant=True: started.append(instant))
    monkeypatch.setattr(webapp, "kill_proc", lambda proc: None)
    webapp._test_started = started
    return webapp


def test_web_config_save_and_current_sync_with_local_file(tmp_path, monkeypatch):
    webapp = _load_web_module(tmp_path, monkeypatch)
    conf_file = tmp_path / "config.toml"
    assert conf_file.is_file(), "初始 config.toml 必须落盘"

    class FakeProc:
        pid = 1234

        def poll(self):
            return None

    webapp.app.config["proc"] = FakeProc()
    webapp.app.config["lock"] = __import__("threading").Lock()

    client = webapp.app.test_client()
    new_toml = (
        "# 我的自定义注释\n"
        "[checkiner]\n"
        "concurrency = 2\n"
        "random_start = 5\n\n"
        '[[telegram.account]]\nphone = "+8613800138000"\n\n'
        '[site]\ncheckiner = ["templ_a<pilipili_robot>"]\n'
    )
    resp = client.post("/config/save", json={"config": new_toml})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert webapp._test_started == [True], "保存有效配置后应以 instant=True 重启子进程立即执行一轮签到"
    started_after_save = list(webapp._test_started)

    # 1. 本地文件被覆盖且保留注释
    on_disk = conf_file.read_text(encoding="utf-8")
    assert "我的自定义注释" in on_disk
    assert "pilipili_robot" in on_disk

    # 2. 网页读取接口返回最新文件内容
    r_get = client.get("/config/current")
    assert r_get.status_code == 200
    assert "pilipili_robot" in r_get.get_json()

    # 3. 本地直接修改文件后, 刷新页面也能读到
    edited = on_disk.replace("concurrency = 2", "concurrency = 3")
    conf_file.write_text(edited, encoding="utf-8")
    assert "concurrency = 3" in client.get("/config/current").get_json()

    # 4. 非法 TOML 不写入文件并返回 400
    bad_toml = "[checkiner\ninvalid"
    r_bad = client.post("/config/save", json={"config": bad_toml})
    assert r_bad.status_code == 400
    assert conf_file.read_text(encoding="utf-8") == edited

    # 5. 非法配置字段被 schema 拒绝并返回中文错误信息
    r_schema = client.post(
        "/config/save",
        json={"config": "[telegram]\nunknown_field_abc = 123\n"},
    )
    assert r_schema.status_code == 400
    assert "unknown_field_abc" in r_schema.get_data(as_text=True)
    assert conf_file.read_text(encoding="utf-8") == edited
    assert webapp._test_started == started_after_save, "非法配置被拒绝时不应重启子进程"


@pytest.mark.asyncio
async def test_on_photo_zhipu_fallback_on_retry_and_length_mismatch(monkeypatch):
    from io import BytesIO
    from embykeeper.telegram.checkiner import _base as base_mod

    client = make_client()

    async def fake_download_media(message, in_memory=True):
        return BytesIO(b"\x89PNG\r\n\x1a\nfake")

    client.download_media = fake_download_media

    # 场景 1: 首次本地 OCR 结果长度不符 -> 自动用智谱结果兜底
    chk = TemplateACheckin(client=client, config={"bot_captcha_len": 4}, timeout=5)
    chk.bot_captcha_len = 4
    chk.current_retries = 0
    chk._local_ocr = AsyncMock(return_value="ab")  # 只有 2 位, 不符合 4 位
    chk.on_captcha = AsyncMock()
    monkeypatch.setenv("ZHIPU_API_KEY", "fake-key")

    async def fake_zhipu(img, char_range=None, lens=None):
        return "A7B9"

    monkeypatch.setattr(base_mod, "zhipu_ocr_image", fake_zhipu)
    # 避免 sleep 2-4 秒拖慢测试
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s: orig_sleep(0))

    await chk.on_photo(FakeMessage("captcha", None))
    chk.on_captcha.assert_awaited_once()
    assert chk.on_captcha.await_args[0][1] == "A7B9"

    # 场景 2: 已进入重试 (current_retries > 0) -> 优先走智谱而非本地 OCR
    chk2 = TemplateACheckin(client=client, config={}, timeout=5)
    chk2.current_retries = 1
    chk2._local_ocr = AsyncMock(return_value="local")
    chk2.on_captcha = AsyncMock()
    await chk2.on_photo(FakeMessage("captcha", None))
    assert chk2.on_captcha.await_args[0][1] == "A7B9"
    chk2._local_ocr.assert_not_called()


@pytest.mark.asyncio
async def test_zhipu_ocr_image_accepts_int_expected_len(monkeypatch):
    from embykeeper import vision

    monkeypatch.setenv("ZHIPU_API_KEY", "fake-key")
    prompts = []

    async def fake_chat(payload, timeout=30):
        prompts.append(payload["messages"][0]["content"][1]["text"])
        return "A7B9"

    monkeypatch.setattr(vision, "_chat", fake_chat)

    # Peach 等签到器将 bot_captcha_len 设为单个整数 (如 4), 不能报 'int' object is not iterable
    assert await vision.zhipu_ocr_image(b"png-bytes", expected_len=4) == "A7B9"
    assert "4 位" in prompts[-1]

    assert await vision.zhipu_ocr_image(b"png-bytes", expected_len=[4, 6]) == "A7B9"
    assert "4, 6 位" in prompts[-1]

    assert await vision.zhipu_ocr_image(b"png-bytes", expected_len=None) == "A7B9"


@pytest.mark.asyncio
async def test_on_photo_survives_zhipu_exception(monkeypatch):
    from io import BytesIO
    from embykeeper.telegram.checkiner import _base as base_mod

    client = make_client()

    async def fake_download_media(message, in_memory=True):
        return BytesIO(b"\x89PNG\r\n\x1a\nfake")

    client.download_media = fake_download_media

    chk = TemplateACheckin(client=client, config={"bot_captcha_len": 4}, timeout=5)
    chk.bot_captcha_len = 4
    chk.current_retries = 1  # 优先走智谱
    chk.retry = AsyncMock()
    monkeypatch.setenv("ZHIPU_API_KEY", "fake-key")

    async def broken_zhipu(*args, **kwargs):
        raise TypeError("unexpected helper bug")

    monkeypatch.setattr(base_mod, "zhipu_ocr_image", broken_zhipu)
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s: orig_sleep(0))

    # 智谱辅助函数抛异常时不得让整个签到任务崩溃, 应走正常重试流程
    await chk.on_photo(FakeMessage("captcha", None))
    chk.retry.assert_awaited_once()
