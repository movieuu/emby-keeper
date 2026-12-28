from eventlet.patcher import monkey_patch

monkey_patch()

import binascii
import base64
import re
import atexit
import os
import pty
import select
import fcntl
from pathlib import Path
import struct
from subprocess import Popen, PIPE
import termios
import threading
import time
import signal

import tomlkit
import typer
from loguru import logger
from flask import Flask, render_template, request, redirect, url_for, jsonify, abort, Blueprint
from flask_socketio import SocketIO
from flask_login import LoginManager, login_user, login_required, current_user
from werkzeug.middleware.proxy_fix import ProxyFix

try:
    import tomllib
except ImportError:
    import tomli as tomllib

from pydantic import ValidationError

from embykeeper.config import config as ek_config
from embykeeper.cache import cache as ek_cache
from embykeeper.schema import Config, format_errors

from . import __version__

cli = typer.Typer()
app = Flask(__name__, static_folder="templates/assets", static_url_path=None)

# Apply the ProxyFix middleware to make the app aware of the proxy
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=1)

app.config["SECRET_KEY"] = os.urandom(24)
app.config["BASE_PREFIX"] = "/"

socketio = SocketIO(app, cors_allowed_origins="*")
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "main.login"

app.config["lock"] = threading.Lock()
app.config["args"] = []
app.config["fd"] = None
app.config["proc"] = None
app.config["hist"] = ""
app.config["faillog"] = []
app.config["config"] = ""
app.config["mongodb"] = ""
app.config["config_path"] = None
app.config["save_lock"] = threading.Lock()

version = f"V{__version__}"

# 创建蓝图
bp = Blueprint("main", __name__)


class DummyUser:
    def is_authenticated(self):
        return True

    def is_active(self):
        return True

    def is_anonymous(self):
        return False

    def get_id(self):
        return 0


@login_manager.user_loader
def load_user(_):
    return DummyUser()


def exit_handler():
    proc = app.config["proc"]
    if proc:
        kill_proc(proc)


@bp.route("/")
def index():
    return redirect(url_for("main.console"))


def is_authenticated():
    webpass = app.config.get("webpass", None)
    if (not webpass) or current_user.is_authenticated:
        return True
    else:
        return False


@bp.route("/console")
@login_required
def console():
    return render_template("console.html", version=version, prefix=app.config["BASE_PREFIX"])


@bp.route("/login", methods=["GET"])
def login():
    return render_template("login.html", version=version, prefix=app.config["BASE_PREFIX"])


@bp.route("/login", methods=["POST"])
def login_submit():
    password = request.form.get("password", "")
    webpass = os.environ.get("EK_WEBPASS", "")
    if not webpass:
        emsg = "后台没有设置控制台密码, 无法登录."
    elif sum(t > time.time() - 3600 for t in app.config["faillog"][-5:]) == 5:
        emsg = "一小时内有过多次失败登录, 请稍后再试."
    else:
        if password == webpass:
            login_user(DummyUser())
            return redirect(request.args.get("next") or url_for("main.index"))
        else:
            emsg = "密码错误, 请重试."
            app.config["faillog"].append(time.time())
    return render_template("login.html", emsg=emsg, version=version, prefix=app.config["BASE_PREFIX"])


def get_basedir() -> str:
    args = list(app.config.get("args") or [])
    for i, arg in enumerate(args):
        if arg in ("--basedir", "-B") and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith("--basedir="):
            return arg.split("=", 1)[1]
    return os.environ.get("EMBYKEEPERAPI_BASEDIR") or "/app"


def get_conf_file() -> Path:
    custom = os.environ.get("EK_CONFIG_FILE", "").strip()
    if custom:
        return Path(custom)
    return Path(get_basedir()) / "config.toml"


def atomic_write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def starter_config() -> str:
    return """# Embykeeper 配置文件 (已自动持久化到本地目录, 容器重建不会丢失)
# 直接在此页面修改并点击「保存」后, 会自动覆盖本地 config.toml 并重启后台任务生效。
# 也可以直接在宿主机编辑挂载目录中的 config.toml, 保存后刷新本页面即可看到最新内容。

[checkiner]
time_range = "<11:00AM,11:00PM>"  # 每日签到时间窗口
random_start = 60                 # 各站点随机错开时间 (分钟), 设为 0 则不随机延迟
timeout = 120                     # 单站点超时秒数
retries = 4                       # 失败最大重试次数
concurrency = 1                   # 同时签到的最大站点数 (设 2~3 可明显加快整轮速度)

# Telegram 账号: 复制下方示例去掉注释并填入手机号即可添加多个账号。
# 首次登录若未提供 session, 会自动尝试手机号验证码登录; 成功后凭据缓存在数据目录 cache.json 中。
# [[telegram.account]]
# phone = "+8613800138000"
# checkiner = true

# 常用站点筛选: 默认启用内置站点, 也可以指定全部站点排除社工库并追加自定义模板机器人:
# [site]
# checkiner = ["all", "-sgk", "templ_a<pilipili_robot>"]

# 模板 A (发送 /start 后点击签到按钮的机器人), 可指定自定义签到按钮名称:
# [checkiner."templ_a<pilipili_robot>"]
# name = "pilipili"
# bot_checkin_button = ["每日签到", "签到"]

# 模板 B (发送指令或群聊发言的机器人):
# [checkiner."templ_b<SomeBot>"]
# name = "示例"
# bot_checkin_cmd = ["/checkin"]
"""


def init_config_file():
    conf_file = get_conf_file()
    app.config["config_path"] = str(conf_file)
    conf_file.parent.mkdir(parents=True, exist_ok=True)

    text = None
    if conf_file.is_file() and conf_file.stat().st_size > 0:
        try:
            text = conf_file.read_text(encoding="utf-8")
            logger.info(f'已从本地文件加载配置: "{conf_file}"')
        except OSError as e:
            logger.error(f'读取配置文件 "{conf_file}" 失败: {e}')

    if text is None:
        env_config = os.environ.get("EK_CONFIG", "").strip()
        if env_config:
            try:
                raw = base64.b64decode(re.sub(r"\s+", "", env_config).encode()).decode()
                tomllib.loads(raw)
                text = raw.replace("\r\n", "\n")
                logger.info(f'已将环境变量 EK_CONFIG 迁移写入本地配置文件 "{conf_file}".')
            except Exception as e:
                logger.warning(f"解析环境变量 EK_CONFIG 失败, 未写入文件: {e}")

    if text is None and app.config.get("mongodb"):
        try:
            mongo_cfg = ek_cache.get("config", None)
            if mongo_cfg:
                raw = base64.b64decode(re.sub(r"\s+", "", mongo_cfg).encode()).decode()
                tomllib.loads(raw)
                text = raw.replace("\r\n", "\n")
                logger.info(f'已从 MongoDB 导出配置到本地配置文件 "{conf_file}".')
        except Exception as e:
            logger.warning(f"从 MongoDB 读取配置失败, 使用初始模板: {e}")

    if text is None:
        text = starter_config()
        logger.info(f'已生成初始配置文件 "{conf_file}", 请在网页中编辑后保存.')

    try:
        atomic_write_text(conf_file, text)
    except OSError as e:
        logger.error(f'写入配置文件 "{conf_file}" 失败 (请检查目录挂载与权限): {e}')

    app.config["config"] = base64.b64encode(text.encode()).decode()


@bp.route("/config", methods=["GET"])
@login_required
def config():
    return render_template(
        "config.html",
        version=version,
        prefix=app.config["BASE_PREFIX"],
        conf_path=app.config.get("config_path") or str(get_conf_file()),
    )


@bp.route("/config/current", methods=["GET"])
def config_current():
    if not is_authenticated():
        return "Not authenticated", 401
    conf_file = get_conf_file()
    if conf_file.is_file():
        try:
            text = conf_file.read_text(encoding="utf-8")
            if text.strip():
                return jsonify(text), 200
        except OSError:
            pass
    data = app.config["config"] if not app.config["mongodb"] else ek_cache.get("config", None)
    if not data:
        return "Config missing", 404
    try:
        data = base64.b64decode(re.sub(r"\s+", "", data).encode()).decode()
    except (binascii.Error, UnicodeDecodeError):
        logger.error("Config string malformed.")
        return "Config malformed", 400
    return jsonify(data), 200


@bp.route("/config/example", methods=["GET"])
def config_example():
    if not is_authenticated():
        return "Not authenticated", 401
    example, _ = Popen(["embykeeper", "--example-config"], stdout=PIPE, text=True).communicate()
    return jsonify(example), 200


@bp.route("/config/save", methods=["POST"])
def config_save():
    if not is_authenticated():
        return "Not authenticated", 401
    payload = request.get_json(silent=True) or {}
    data = payload.get("config", "")
    if not isinstance(data, str) or not data.strip():
        return "配置内容不能为空.", 400

    text = data.replace("\r\n", "\n")
    try:
        clean_dict = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return f"TOML 语法错误: {e}", 400

    try:
        cfg_model = Config(**clean_dict)
    except ValidationError as e:
        return f"配置项校验未通过 (未写入文件):\n{format_errors(e)}", 400

    with app.config["save_lock"]:
        conf_file = get_conf_file()
        try:
            atomic_write_text(conf_file, text)
        except OSError as e:
            return f"写入本地配置文件失败: {e}", 500

        encoded_data = base64.b64encode(text.encode()).decode()
        app.config["config"] = encoded_data
        app.config["config_path"] = str(conf_file)
        if app.config["mongodb"]:
            try:
                ek_cache.set("config", encoded_data)
            except Exception as e:
                logger.warning(f"同步配置到 MongoDB 失败 (本地文件已保存): {e}")

        logger.info(f'配置已保存并覆盖到本地文件: "{conf_file}"')
        has_accounts = bool(
            cfg_model.telegram.account or cfg_model.emby.account or cfg_model.subsonic.account
        )
        proc = app.config["proc"]
        if proc is not None and proc.poll() is None:
            logger.info("正在自动重启后台签到进程以应用新配置...")
            app.config["fd"] = None
            app.config["proc"] = None
            app.config["hist"] = ""
            kill_proc(proc)
            start_proc(instant=False)
        elif has_accounts:
            app.config["fd"] = None
            app.config["proc"] = None
            start_proc(instant=False)

    return jsonify({"saved": True, "path": str(conf_file)}), 200


@bp.route("/healthz")
def healthz():
    return "200 OK"


@bp.route("/heartbeat")
def heartbeat():
    if app.config["proc"] is None:
        start_proc()
        return jsonify({"status": "restarted", "pid": app.config["proc"].pid}), 201
    else:
        return jsonify({"status": "running", "pid": app.config["proc"].pid}), 200


@app.errorhandler(404)
def page_not_found(e):
    return render_template("404.html", version=version, prefix=app.config["BASE_PREFIX"]), 404


@socketio.on("pty-input", namespace="/pty")
def pty_input(data):
    if not is_authenticated():
        return
    with app.config["lock"]:
        if app.config["fd"]:
            i = data["input"].encode()
            os.write(app.config["fd"], i)


def set_size(fd, row, col, xpix=0, ypix=0):
    logger.debug(f"Resizing pty to: {row} {col}.")
    size = struct.pack("HHHH", row, col, xpix, ypix)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, size)


@socketio.on("resize", namespace="/pty")
def resize(data):
    logger.debug("Received resize socketio signal.")
    if not is_authenticated():
        return
    with app.config["lock"]:
        if app.config["fd"]:
            set_size(app.config["fd"], data["rows"], data["cols"])


@socketio.on("connect", namespace="/pty")
def handle_connect():
    logger.debug(f"Console connected from {request.sid}")


@socketio.on("disconnect", namespace="/pty")
def handle_disconnect(reason=""):
    logger.debug(f"Console disconnected from {request.sid} ({reason})")


@socketio.on_error_default
def default_error_handler(e):
    logger.error(f"SocketIO error occurred: {str(e)}")


def read_and_forward_pty_output():
    threading.current_thread().name = "pty_reader"
    max_read_bytes = 1024 * 20
    while True:
        if app.config["fd"]:
            try:
                with app.config["lock"]:
                    if app.config["fd"]:
                        data, _, _ = select.select([app.config["fd"]], [], [], 1.0)
                        if data:
                            output = os.read(app.config["fd"], max_read_bytes).decode(errors="ignore")
                            app.config["hist"] += output
                            socketio.emit("pty-output", {"output": output}, namespace="/pty")
                    else:
                        break
            except (select.error, OSError):
                break
        else:
            break
    logger.debug("PTY reader task ended")


def disconnect_on_proc_exit(proc: Popen):
    returncode = proc.wait()
    if proc == app.config["proc"]:
        logger.debug(f"Command exited with return code {returncode}.")
        output = f"\r\n\n程序已退出, 返回值 {returncode}. " "\r\n请您刷新页面以重新启动程序."
        app.config["hist"] += output
        socketio.emit("pty-output", {"output": output}, namespace="/pty")


def start_proc(instant=False):
    master_fd, slave_fd = pty.openpty()
    conf_file = Path(app.config.get("config_path") or get_conf_file())
    basedir = get_basedir()

    # 以磁盘上的 config.toml 为准启动子进程 (非 --public 模式), 使其自动监听并热重载本地文件修改
    raw_args = list(app.config.get("args") or [])
    clean_args = []
    skip_next = False
    for a in raw_args:
        if skip_next:
            skip_next = False
            continue
        if a in ("--basedir", "-B"):
            skip_next = True
            continue
        if a.startswith("--basedir="):
            continue
        if a in ("--public", "-P"):
            continue
        if not a.startswith("-") and a.endswith(".toml"):
            continue
        clean_args.append(a)

    args = ["embykeeper", str(conf_file), "--basedir", str(basedir), *clean_args]
    if instant:
        args.append("--instant")
    env = {
        **os.environ,
        "TZ": "Asia/Shanghai",
    }
    # 移除 EK_CONFIG, 避免环境变量覆盖或干扰文件配置的热加载
    env.pop("EK_CONFIG", None)
    p = Popen(
        args,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        preexec_fn=os.setsid,
    )
    try:
        os.close(slave_fd)
    except OSError:
        pass
    socketio.start_background_task(target=disconnect_on_proc_exit, proc=p)
    atexit.register(exit_handler)
    app.config["fd"] = master_fd
    app.config["proc"] = p
    logger.debug(f"Embykeeper started at: {p.pid}.")
    socketio.start_background_task(target=read_and_forward_pty_output)


@socketio.on("embykeeper_start", namespace="/pty")
def start(data, auth=True):
    logger.debug(f"Received embykeeper_start socketio signal from {request.sid}.")
    if not is_authenticated():
        logger.debug("Authentication failed.")
        return
    with app.config["lock"]:
        if app.config["fd"] and app.config["proc"] and app.config["proc"].poll() is None:
            logger.debug("Existing process found, resizing and sending history.")
            set_size(app.config["fd"], data["rows"], data["cols"])
            socketio.sleep(0.1)
            socketio.emit("pty-output", {"output": app.config["hist"]}, namespace="/pty", to=request.sid)
            logger.debug(f"Sent pty-output to {request.sid}, length: {len(app.config['hist'])}.")
        else:
            logger.debug("Starting new process.")
            start_proc(instant=data.get("instant", False))
            set_size(app.config["fd"], data["rows"], data["cols"])


@socketio.on("embykeeper_kill", namespace="/pty")
def kill():
    logger.debug("Received embykeeper_kill socketio signal.")
    if not is_authenticated():
        return
    with app.config["lock"]:
        proc = app.config["proc"]
        if proc is not None:
            app.config["fd"] = None
            app.config["proc"] = None
            app.config["hist"] = ""
            kill_proc(proc)
            proc.wait()


def kill_proc(proc: Popen):
    try:
        proc.send_signal(signal.SIGINT)
        # 给子进程最多 10 秒优雅退出 (关闭 Pyrogram SQLite 会话, 避免 closed database 异常)
        for _ in range(100):
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        logger.debug(f"Embykeeper killed: {proc.pid}.")
    except Exception as e:
        logger.error(f"Error killing process: {e}")


def set_static_url_path(app, prefix):
    app.static_url_path = f"{prefix}/assets"
    app.view_functions.pop("static", None)
    app.add_url_rule(
        f"{app.static_url_path}/<path:filename>", endpoint="static", view_func=app.send_static_file
    )


@cli.command(context_settings={"ignore_unknown_options": True, "allow_extra_args": True})
def run(
    ctx: typer.Context,
    port: int = typer.Option(1818, envvar="PORT", show_envvar=False),
    host: str = "0.0.0.0",
    debug: bool = False,
    wait: bool = False,
    prefix: str = typer.Option("", envvar="EK_BASE_PREFIX", help="Base URL prefix (e.g. /ek)"),
):
    from embykeeperapi.auth import validate_webpass

    try:
        validate_webpass()
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    app.config["args"] = ctx.args
    app.config["BASE_PREFIX"] = prefix.rstrip("/")
    set_static_url_path(app, app.config["BASE_PREFIX"])
    # 注册蓝图时设置 url_prefix
    app.register_blueprint(bp, url_prefix=app.config["BASE_PREFIX"])
    app.config["config"] = os.environ.get("EK_CONFIG", "")
    app.config["mongodb"] = os.environ.get("EK_MONGODB", "")
    if app.config["mongodb"]:
        ek_config.set(Config())
        ek_config.mongodb = app.config["mongodb"]
    init_config_file()
    if not wait:
        start_proc(instant=True)
    logger.info(f"Embykeeper webserver started at {host}:{port} with prefix {prefix or '/'}")
    socketio.run(app, port=port, host=host, debug=debug)


if __name__ == "__main__":
    cli()
