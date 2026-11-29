"""ADB 设备与模拟器：连接、截图、输入、启动与关闭。"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

BUNDLED_ADB = Path(__file__).resolve().parents[1] / "platform-tools" / "adb.exe"
_OFFLINE_MESSAGES = {"error: closed", "error: device offline", "error: no devices/emulators found"}


class AdbError(RuntimeError):
    """ADB 调用失败。"""


class AdbTransportError(AdbError):
    """设备连接断开。截图恢复和自动启动模拟器要区分这一类错误。"""


class AdbInputDenied(AdbError):
    """模拟器拒绝注入输入，之后的界面操作同样会失败。"""


def _hidden() -> dict:
    # 由 pythonw 启动的控制台程序默认各带一个可见窗口。
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def _resolve_adb(value: str) -> str:
    value = (value or "").strip().strip('"')
    if value.lower() in {"builtin", "内置"}:
        if not BUNDLED_ADB.is_file():
            raise AdbError("内置 ADB 缺失，请指定 adb.exe 的完整路径")
        return str(BUNDLED_ADB)
    if value.lower() in {"adb", "adb.exe"} and BUNDLED_ADB.is_file():
        return str(BUNDLED_ADB)
    if Path(value).is_dir():
        if not (Path(value) / "adb.exe").is_file():
            raise AdbError(f"ADB 文件夹中没有 adb.exe: {value}")
        return str((Path(value) / "adb.exe").resolve())
    if os.name == "nt" and not os.path.isabs(value):
        found = shutil.which(value)
        if found:
            return os.path.abspath(found)
    return value


class Device:
    def __init__(self, emulator: dict):
        self.adb = _resolve_adb(emulator.get("adb_path", "builtin"))
        self.auto = emulator["serial"].strip().lower() in {"auto", "自动"}
        self.serial = emulator["serial"].strip()
        self.package = emulator["package"]
        self.emulator_path = emulator.get("executable", "")
        self.emulator_args = emulator.get("arguments", [])
        self.launch_delay = float(emulator.get("launch_delay", 10))
        self.cancel = threading.Event()
        self._owned: subprocess.Popen | None = None
        self._screencap = ("exec-out", "screencap", "-p")

    # ---- 取消与等待 ----

    def _check(self) -> None:
        from .runner import Cancelled
        if self.cancel.is_set():
            raise Cancelled()

    def wait(self, seconds: float) -> None:
        self._check()
        self.cancel.wait(max(0, seconds))
        self._check()

    @staticmethod
    def _budget(limit: float, deadline: float | None) -> float:
        if deadline is None:
            return limit
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AdbError("设备操作已达到总时限")
        return min(limit, remaining)

    # ---- 子进程 ----

    def _execute(self, command: list[str], timeout: float) -> subprocess.CompletedProcess:
        self._check()
        options = _hidden()
        if os.name == "nt" and command[0] == self.adb:
            # ADB 启动的共享守护进程会继承工作目录；放到系统目录，避免占用程序目录。
            options["cwd"] = os.environ["SystemRoot"]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
        deadline = time.monotonic() + timeout
        try:
            while True:
                self._check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    out, err = process.communicate(timeout=min(0.1, remaining))
                except subprocess.TimeoutExpired:
                    continue
                self._check()
                return subprocess.CompletedProcess(command, process.returncode, out, err)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate()

    def _launch_failure(self, exc: Exception) -> AdbError:
        if isinstance(exc, PermissionError):
            return AdbError(f"ADB 无法执行: {self.adb}。请确认路径指向 adb.exe，并检查文件是否被安全软件阻止。原始错误: {exc}")
        return AdbError(f"ADB 执行失败: {self.adb}: {exc}")

    def _run(self, *args: str, timeout: float = 30, binary: bool = False) -> str | bytes:
        try:
            result = self._execute([self.adb, "-s", self.serial, *args], timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise self._launch_failure(exc) from exc
        if result.returncode:
            message = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
            transport = message.lower() in _OFFLINE_MESSAGES | {f"error: device '{self.serial.lower()}' not found"}
            raise (AdbTransportError if transport else AdbError)(f"ADB 返回错误: {message}")
        return result.stdout if binary else result.stdout.decode("utf-8", errors="replace").strip()

    # ---- 连接 ----

    def connect(self, *, rediscover: bool = True, deadline: float | None = None) -> None:
        if rediscover and self.auto:
            self._use_mumu_address(deadline)
            if self.serial.lower() in {"auto", "自动"}:  # MuMu 没有给出地址时才做通用检测
                self.serial = self._detect(deadline)
        connect_message = ""
        if ":" in self.serial:
            # 带端口的是 TCP 设备，先让 ADB 服务端连上它。
            try:
                result = self._execute([self.adb, "connect", self.serial], self._budget(15, deadline))
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise self._launch_failure(exc) from exc
            connect_message = (result.stdout + result.stderr).decode("utf-8", errors="replace").strip()
        for attempt in range(4):
            self._check()
            try:
                state = self._run("get-state", timeout=self._budget(5, deadline))
                if state == "device":
                    return
                if state == "offline":
                    raise AdbTransportError(f"设备未就绪: {self.serial} ({state})")
                raise AdbError(f"设备未就绪: {self.serial} ({state})")
            except AdbError as exc:
                if attempt == 3:
                    detail = f"；连接响应: {connect_message}" if connect_message else ""
                    raise type(exc)(f"无法连接设备 {self.serial}: {exc}{detail}") from exc
                # connect 的应答可能早于传输通道就绪，稍等后重试。
                self.wait(self._budget(0.5 * (attempt + 1), deadline))

    def _use_mumu_address(self, deadline: float | None) -> None:
        """MuMu 退出后可能留下失效的 ADB 连接并在下次启动时换端口；只为明确配置的实例取地址。"""
        executable = Path(self.emulator_path)
        if executable.name.lower() != "mumumanager.exe":
            return
        if not (self.auto or self.serial.startswith(("127.0.0.1:", "localhost:", "emulator-"))):
            return
        index = None
        for position, arg in enumerate(self.emulator_args):
            if arg in {"-v", "--vmindex"} and position + 1 < len(self.emulator_args):
                index = self.emulator_args[position + 1]
            elif arg.startswith("--vmindex="):
                index = arg.split("=", 1)[1]
            if index is not None:
                break
        if index is None and not any(arg in {"-v", "--vmindex"} for arg in self.emulator_args):
            return
        if not (index or "").isdigit():
            raise AdbError("MuMu 实例编号无效")
        try:
            result = self._execute([str(executable), "info", "-v", index], self._budget(10, deadline))
            if result.returncode:
                raise AdbError(f"无法确认 MuMu 实例 {index}，未选择其他设备")
            info = json.loads(result.stdout.decode("utf-8-sig"))
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise AdbError(f"无法读取 MuMu 实例 {index} 的设备信息") from exc
        if not isinstance(info, dict) or str(info.get("index")) != index:
            raise AdbError(f"MuMu 返回的实例与配置 {index} 不符")
        if info.get("is_process_started") is False or info.get("is_android_started") is False:
            raise AdbTransportError(f"MuMu 实例 {index} 尚未启动完成")
        port, host = info.get("adb_port"), info.get("adb_host_ip", "127.0.0.1")
        if type(port) is int and 0 < port < 65536 and host in {"127.0.0.1", "localhost"}:
            self.serial = f"{host}:{port}"
        else:
            raise AdbError(f"MuMu 实例 {index} 未提供有效的本地 ADB 地址")

    def _detect(self, deadline: float | None) -> str:
        """自动模式下只接受唯一的一台模拟器，不在多台之间猜测。"""
        try:
            result = self._execute([self.adb, "devices"], self._budget(15, deadline))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise self._launch_failure(exc) from exc
        if result.returncode:
            raise AdbError(result.stderr.decode("utf-8", errors="replace").strip())
        devices = []
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[1] == "device" and fields[0].startswith(("127.0.0.1:", "localhost:", "emulator-")):
                devices.append(fields[0])
        if len(devices) == 1:
            return devices[0]
        if devices:
            raise AdbError("检测到多个模拟器，请填写要使用的设备地址: " + "、".join(devices))
        raise AdbTransportError("未检测到已连接的模拟器，请开启模拟器 ADB 调试，并填写模拟器设置中显示的实际 ADB 地址")

    def wait_until_ready(self, timeout: float = 120) -> None:
        deadline = time.monotonic() + timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                self.connect(deadline=deadline)
                if self._manager_ready(deadline):
                    return
                last_error = AdbError("Android 包管理器尚未就绪")
            except AdbError as exc:
                last_error = exc
            self.wait(min(2, max(0, deadline - time.monotonic())))
        raise AdbError(f"模拟器启动超时: {last_error}")

    def _manager_ready(self, deadline: float | None = None) -> bool:
        output = self._run("shell", "pm", "path", "android", timeout=self._budget(5, deadline))
        return any(line.startswith("package:") for line in output.splitlines())

    def installed(self) -> bool:
        output = self._run("shell", "pm", "path", self.package)
        if any(line.startswith("package:") for line in output.splitlines()):
            return True
        if not self._manager_ready():
            raise AdbError("Android 包管理器尚未就绪，无法确认游戏安装状态")
        return False

    # ---- 画面 ----

    def screen(self, *, recover_transport: bool = True) -> bytes:
        """截图（PNG）。失败时换另一种截图命令重试，连接断开时重连一次。"""
        errors, transport_failed, reset = [], False, False
        preferred, alternative = self._screencap, ("shell", "-T", "screencap", "-p")
        deadline = time.monotonic() + 30
        for command in (preferred, alternative, preferred):
            self._check()
            if time.monotonic() >= deadline:
                break
            try:
                if reset:
                    # 只重置本设备的通道，不影响共用 ADB 服务端的其他模拟器和工具。
                    if ":" in self.serial:
                        self._execute([self.adb, "disconnect", self.serial], self._budget(5, deadline))
                    else:
                        self._run("reconnect", timeout=self._budget(5, deadline))
                    self.connect(rediscover=False, deadline=deadline)
                    reset = False
                data = self._run(*command, timeout=self._budget(10, deadline), binary=True)
                _validate_png(data)
                self._screencap = command
                return data
            except (AdbError, OSError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, AdbTransportError):
                    if not recover_transport:
                        raise
                    transport_failed = reset = True
                errors.append(str(exc))
        kind = AdbTransportError if transport_failed else AdbError
        raise kind(f"模拟器截图失败（{self.serial}），限定次数和时间内未恢复。"
                   "请确认对应模拟器已启动并能正常显示画面，必要时重启该实例后重试。详情: " + "；".join(errors))

    def size(self) -> tuple[int, int]:
        from PIL import Image
        with Image.open(io.BytesIO(self.screen())) as image:
            return image.size

    # ---- 输入 ----

    def tap(self, x: int, y: int) -> None:
        self._input("点按", "tap", str(x), str(y))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 400) -> None:
        self._input("滑动/长按", "swipe", str(x1), str(y1), str(x2), str(y2), str(duration_ms))

    def key(self, code: int) -> None:
        self._input("按键", "keyevent", str(code))

    def _input(self, action: str, *args: str) -> None:
        try:
            self._run("shell", "input", *args)
        except AdbError as exc:
            if "INJECT_EVENTS" not in str(exc):
                raise
            # 输入可能已经部分执行，不能重发。
            raise AdbInputDenied(
                f"模拟器拒绝{action}输入（INJECT_EVENTS），本轮已停止。"
                "请重启模拟器后重试；如果仍失败，请检查模拟器的 ADB 输入授权。"
                f"原始错误: {exc}") from exc

    def foreground_package(self) -> str | None:
        output = self._run("shell", "dumpsys", "activity", "activities")
        match = re.search(r"(?:topResumedActivity|mResumedActivity|ResumedActivity)[:=]\s*ActivityRecord\{[^\n]*?\bu\d+\s+([\w.]+)/", output)
        return match.group(1) if match else None

    def launch_game(self) -> None:
        """通过桌面入口启动游戏。不同渠道的入口 Activity 不同，先解析再启动。"""
        intent = ("-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER")
        failures = []
        for resolver in (("cmd", "package"), ("pm",)):
            try:
                output = self._run("shell", *resolver, "resolve-activity", "--brief", *intent, "-p", self.package)
                component = next((line.strip() for line in reversed(output.splitlines())
                                  if re.fullmatch(re.escape(self.package) + r"/[\w.$]+", line.strip())), None)
                if component is None:
                    failures.append(f"{' '.join(resolver)}: {output}")
                    continue
                output = self._run("shell", "am", "start", *intent, "-n", component)
                # Android 工具可能在返回码为 0 时输出失败信息。
                if re.search(r"(?im)^\s*(?:error\b|exception\b|securityexception\b)", output):
                    raise AdbError(output)
                return
            except AdbError as exc:
                failures.append(str(exc))
        try:
            output = self._run("shell", "monkey", "-p", self.package, "-c", "android.intent.category.LAUNCHER", "1")
            if re.search(r"(?i)monkey aborted|no activities found|inaccessible or not found", output):
                raise AdbError(output)
        except AdbError as exc:
            failures.append(str(exc))
            raise AdbError(f"无法启动游戏 {self.package}，请确认游戏已安装且包名与渠道一致。"
                           + " 启动详情: " + "；".join(failures)) from exc

    # ---- 模拟器进程 ----

    def start_emulator(self) -> None:
        self._check()
        if not self.emulator_path:
            return
        path = Path(self.emulator_path).expanduser()
        if not path.is_file():
            raise AdbError(f"模拟器程序不存在: {path}")
        self._owned = subprocess.Popen([str(path), *self.emulator_args], cwd=str(path.parent), **_hidden())
        self.wait(self.launch_delay)

    def owns_live_emulator(self) -> bool:
        return self._owned is not None and self._owned.poll() is None

    def stop_emulator(self) -> None:
        """只关闭本程序启动、且仍在运行的模拟器。"""
        process = self._owned
        if process is None or process.poll() is not None:
            return
        player = Path(self.emulator_path).expanduser().resolve()
        console = player.with_name("ldconsole.exe")
        if player.name.lower() == "dnplayer.exe" and console.is_file():
            # 雷电：按进程号确认实例后正常退出，避免关错实例。失败时仍可用自己持有的进程句柄兜底。
            try:
                listed = subprocess.run([str(console), "list2"], cwd=player.parent, check=True,
                                        capture_output=True, timeout=4, **_hidden())
                index = _ldplayer_index(listed.stdout, process.pid)
                if index is not None and process.poll() is None:
                    subprocess.run([str(console), "quit", "--index", str(index)], cwd=player.parent,
                                   check=True, capture_output=True, timeout=8, **_hidden())
                    process.wait(timeout=10)
                    return
            except (OSError, subprocess.SubprocessError):
                pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _ldplayer_index(listing: bytes, process_id: int) -> int | None:
    """从 `ldconsole list2` 的输出里找出进程号对应的实例。旧版 7 列，新版追加宽、高、DPI。"""
    instances: dict[int, int] = {}
    for row in listing.splitlines():
        if not row.strip():
            continue
        fields = [field.strip() for field in row.split(b",")]
        if len(fields) not in (7, 10) or not fields[0].isdigit() or fields[4] not in (b"0", b"1"):
            return None
        try:
            index, pid = int(fields[0]), int(fields[5])
        except ValueError:
            return None
        if index in instances:
            return None
        instances[index] = pid
    matches = [index for index, pid in instances.items() if pid == process_id]
    return matches[0] if len(matches) == 1 else None


def _validate_png(data: bytes) -> None:
    from PIL import Image
    try:
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("不是 PNG 数据")
        with Image.open(io.BytesIO(data)) as screenshot:
            screenshot.verify()
    except (OSError, ValueError, SyntaxError) as exc:
        raise AdbError(f"模拟器截图无效或不完整: {exc}") from exc
