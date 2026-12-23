from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import urllib.request

from .config import LOCAL_TOOLS_DIR


@dataclass
class AdbDevice:
    serial: str
    state: str
    model: str = ""
    device: str = ""
    transport_id: str = ""


def find_adb_binary() -> str | None:
    """설치된 adb.exe를 PATH, 로컬 .tools(android-sdk, platform-tools), Android SDK, WinGet 경로에서 찾는다."""
    env_adb = os.environ.get("ADB_PATH")
    if env_adb and Path(env_adb).is_file():
        return env_adb

    which = shutil.which("adb")
    if which:
        return which

    local_appdata = Path(os.environ.get("LOCALAPPDATA", ""))
    candidates = [
        LOCAL_TOOLS_DIR / "android-sdk" / "platform-tools" / "adb.exe",
        LOCAL_TOOLS_DIR / "platform-tools" / "adb.exe",
        local_appdata / "Android" / "Sdk" / "platform-tools" / "adb.exe",
        Path("C:/Android/platform-tools/adb.exe"),
    ]
    winget_dir = local_appdata / "Microsoft" / "WinGet" / "Packages"
    if winget_dir.is_dir():
        for pkg in winget_dir.glob("Google.PlatformTools*"):
            candidates.append(pkg / "platform-tools" / "adb.exe")

    for c in candidates:
        if c.is_file():
            return str(c)
    return None


class AdbBridge:
    """토스 네뷸라(Nebula)식 초경량 Stateless ADB + CDP 포트 브리지."""

    def __init__(self, adb_path: str | None = None, serial: str | None = None) -> None:
        self.adb_path = adb_path or find_adb_binary()
        self.serial = serial

    @property
    def available(self) -> bool:
        return self.adb_path is not None

    def _run(
        self, args: list[str], *, serial: str | None = None, timeout: float = 10.0, binary: bool = False
    ) -> subprocess.CompletedProcess:
        if not self.adb_path:
            raise RuntimeError(
                "adb 실행 파일을 찾을 수 없습니다. `powershell -File scripts/install-adb.ps1`로 설치하세요."
            )
        cmd = [self.adb_path]
        target_serial = serial if serial is not None else self.serial
        if target_serial:
            cmd.extend(["-s", target_serial])
        cmd.extend(args)
        return subprocess.run(
            cmd,
            capture_output=True,
            text=not binary,
            encoding=None if binary else "utf-8",
            errors=None if binary else "replace",
            timeout=timeout,
            check=False,
        )

    def kill_server(self) -> None:
        if not self.adb_path:
            return
        subprocess.run([self.adb_path, "kill-server"], capture_output=True, timeout=8.0, check=False)

    def list_devices(self) -> list[AdbDevice]:
        if not self.adb_path:
            return []
        proc = self._run(["devices", "-l"], serial="")
        devices: list[AdbDevice] = []
        for line in (proc.stdout or "").splitlines()[1:]:
            line = line.strip()
            if not line or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            meta: dict[str, str] = {}
            for token in parts[2:]:
                if ":" in token:
                    k, v = token.split(":", 1)
                    meta[k] = v
            devices.append(
                AdbDevice(
                    serial=serial,
                    state=state,
                    model=meta.get("model", ""),
                    device=meta.get("device", ""),
                    transport_id=meta.get("transport_id", ""),
                )
            )
        return devices

    def pick_ready_device(self) -> AdbDevice:
        devices = self.list_devices()
        if self.serial:
            for d in devices:
                if d.serial == self.serial:
                    if d.state != "device":
                        raise RuntimeError(
                            f"기기 `{d.serial}` 상태가 `{d.state}`입니다. 기기 부팅 또는 USB 디버깅 승인 상태를 확인하세요."
                        )
                    return d
            raise RuntimeError(f"지정한 시리얼 `{self.serial}` 기기를 찾을 수 없습니다.")

        ready = [d for d in devices if d.state == "device"]
        if not ready:
            unauthorized = [d for d in devices if d.state == "unauthorized"]
            if unauthorized:
                raise RuntimeError(
                    f"기기 `{unauthorized[0].serial}`가 연결됐지만 `unauthorized` 상태입니다. 디버깅 권한을 허용하세요."
                )
            raise RuntimeError(
                "연결된 안드로이드 기기나 실행 중인 에뮬레이터가 없습니다. `--auto-emulator` 옵션을 사용하거나 기기를 연결하세요."
            )
        self.serial = ready[0].serial
        return ready[0]

    def configure_chrome_fre_bypass(self, package: str = "com.android.chrome") -> None:
        """Chrome 최초 실행 시 Welcome/Sync/알림 온보딩 화면이 CDP 소켓 개방을 막지 않도록 설정한다."""
        dev = self.pick_ready_device()
        flags = "_ --disable-fre --no-default-browser-check --no-first-run"
        for path in ("/data/local/tmp/chrome-command-line", "/data/local/chrome-command-line"):
            self._run(["shell", f"echo '{flags}' > {path} && chmod 644 {path}"], serial=dev.serial, timeout=5.0)
        self._run(["shell", "am", "set-debug-app", "--persistent", package], serial=dev.serial, timeout=5.0)
        self._run(
            ["shell", "pm", "grant", package, "android.permission.POST_NOTIFICATIONS"],
            serial=dev.serial,
            timeout=5.0,
        )

    def detect_devtools_socket(self, serial: str) -> str:
        """실기기/에뮬레이터에서 열려 있는 Chrome/PWA DevTools abstract 소켓 이름을 찾는다."""
        proc = self._run(["shell", "cat", "/proc/net/unix"], serial=serial)
        sockets: list[str] = []
        for line in (proc.stdout or "").splitlines():
            if "@chrome_devtools_remote" in line or "@webview_devtools_remote" in line:
                at_idx = line.find("@")
                sock = line[at_idx + 1 :].strip()
                if sock and sock not in sockets:
                    sockets.append(sock)
        if "chrome_devtools_remote" in sockets:
            return "chrome_devtools_remote"
        return sockets[0] if sockets else "chrome_devtools_remote"

    def add_reverse_ports(self, ports: tuple[int, ...] = (5173, 4173, 8080)) -> list[int]:
        dev = self.pick_ready_device()
        reversed_ports: list[int] = []
        for port in ports:
            res = self._run(["reverse", f"tcp:{port}", f"tcp:{port}"], serial=dev.serial)
            if res.returncode == 0:
                reversed_ports.append(port)
        return reversed_ports

    def remove_reverse_ports(self, ports: tuple[int, ...] | None = None) -> None:
        dev = self.pick_ready_device()
        if ports is None:
            self._run(["reverse", "--remove-all"], serial=dev.serial)
            return
        for port in ports:
            self._run(["reverse", "--remove", f"tcp:{port}"], serial=dev.serial)

    def setup_pwa_tunnel(
        self,
        *,
        app_ports: tuple[int, ...] = (5173, 4173, 8080),
        cdp_port: int = 9222,
        open_url: str | None = None,
    ) -> dict[str, object]:
        """
        1) adb reverse: 안드로이드의 localhost:{5173,4173,8080}을 PC 개발 서버로 직결 (HTTPS 없이 Secure Context 확보)
        2) Chrome 최초 실행 플래그 설정 후 깨우기 및 대상 URL 오픈
        3) adb forward: 모바일 Chrome의 CDP 소켓을 PC localhost:9222로 포워딩
        """
        from .android_uiauto import AndroidUIAutomator

        dev = self.pick_ready_device()
        self.configure_chrome_fre_bypass()
        reversed_ports = self.add_reverse_ports(app_ports)

        # 화면 깨우기 및 잠금화면 해제
        self._run(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], serial=dev.serial)
        self._run(["shell", "wm", "dismiss-keyguard"], serial=dev.serial)

        target_view_url = open_url or "about:blank"
        self._run(
            [
                "shell",
                "am",
                "start",
                "-a",
                "android.intent.action.VIEW",
                "-d",
                target_view_url,
                "com.android.chrome",
            ],
            serial=dev.serial,
        )

        cdp_endpoint = f"http://127.0.0.1:{cdp_port}"
        uiauto = AndroidUIAutomator(self)
        deadline = time.time() + 18.0
        last_err = ""
        sock = "chrome_devtools_remote"

        while time.time() < deadline:
            sock = self.detect_devtools_socket(dev.serial)
            fwd = self._run(
                ["forward", f"tcp:{cdp_port}", f"localabstract:{sock}"],
                serial=dev.serial,
            )
            if fwd.returncode == 0:
                try:
                    with urllib.request.urlopen(f"{cdp_endpoint}/json/version", timeout=1.5) as resp:
                        version_info = json.loads(resp.read().decode("utf-8"))
                        return {
                            "device": dev,
                            "reversed_ports": reversed_ports,
                            "devtools_socket": sock,
                            "cdp_endpoint": cdp_endpoint,
                            "browser_version": version_info,
                        }
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
            # 최초 부팅 직후 Chrome 온보딩 버튼이 떠 있으면 자동 닫기 후 재시도
            uiauto.dismiss_chrome_onboarding()
            time.sleep(0.8)

        raise RuntimeError(
            f"안드로이드 Chrome CDP({cdp_endpoint}) 응답 대기 시간 초과 ({last_err}). "
            "기기/에뮬레이터에 Chrome이 설치되어 있고 화면 잠금이 해제되어 있는지 확인하세요."
        )

    def set_network(self, enabled: bool) -> None:
        """안드로이드 OS Wi-Fi 및 모바일 데이터를 토글한다 (오프라인 복구 및 해제 경합 재현용)."""
        dev = self.pick_ready_device()
        verb = "enable" if enabled else "disable"
        self._run(["shell", "svc", "wifi", verb], serial=dev.serial)
        self._run(["shell", "svc", "data", verb], serial=dev.serial)

    def set_screen_awake(self, awake: bool) -> None:
        """안드로이드 OS 하드웨어 전원 버튼(화면 잠금/켜기) 상태를 전환한다."""
        dev = self.pick_ready_device()
        if awake:
            self._run(["shell", "svc", "power", "stayon", "true"], serial=dev.serial)
            self._run(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], serial=dev.serial)
            self._run(["shell", "wm", "dismiss-keyguard"], serial=dev.serial)
        else:
            self._run(["shell", "svc", "power", "stayon", "false"], serial=dev.serial)
            self._run(["shell", "input", "keyevent", "KEYCODE_SLEEP"], serial=dev.serial)

    def get_power_state(self) -> dict[str, object]:
        """dumpsys power에서 실제 안드로이드 OS 화면 전원 상태(Awake/Asleep/Dozing)를 읽는다."""
        dev = self.pick_ready_device()
        res = self._run(["shell", "dumpsys", "power"], serial=dev.serial, timeout=6.0)
        text = res.stdout or ""
        wakefulness = "Unknown"
        display_blocker = ""
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("mWakefulness="):
                wakefulness = s.split("=", 1)[1].strip()
            elif s.startswith("mHoldingDisplaySuspendBlocker="):
                display_blocker = s.split("=", 1)[1].strip()
        interactive = wakefulness == "Awake" and display_blocker != "false"
        return {
            "wakefulness": wakefulness,
            "holdingDisplayBlocker": display_blocker or "unknown",
            "interactive": interactive,
        }

    def background_and_foreground_chrome(self, *, foreground: bool, package: str = "com.android.chrome") -> None:
        """안드로이드 홈 전환(백그라운드) 및 기존 Chrome 탭 포그라운드 복귀를 수행한다."""
        dev = self.pick_ready_device()
        if not foreground:
            self._run(["shell", "input", "keyevent", "KEYCODE_HOME"], serial=dev.serial, timeout=5.0)
        else:
            self._run(
                [
                    "shell",
                    "am",
                    "start",
                    "-n",
                    f"{package}/com.google.android.apps.chrome.Main",
                ],
                serial=dev.serial,
                timeout=5.0,
            )

    def emu_geo_fix(self, *, lat: float, lng: float) -> bool:
        """에뮬레이터 가상 GPS 위성 칩에 실제 좌표(longitude, latitude 순서)를 주입한다."""
        dev = self.pick_ready_device()
        res = self._run(["emu", "geo", "fix", f"{lng:.6f}", f"{lat:.6f}"], serial=dev.serial, timeout=5.0)
        return res.returncode == 0

    def set_app_location_permission(self, *, granted: bool, package: str = "com.android.chrome") -> None:
        """대상 브라우저 패키지의 Android OS 런타임 위치 권한(FINE/COARSE)을 부여하거나 회수한다."""
        dev = self.pick_ready_device()
        verb = "grant" if granted else "revoke"
        for perm in (
            "android.permission.ACCESS_FINE_LOCATION",
            "android.permission.ACCESS_COARSE_LOCATION",
        ):
            self._run(["shell", "pm", verb, package, perm], serial=dev.serial, timeout=5.0)
            if not granted:
                # pm revoke가 남기는 user-set/user-fixed 거부 플래그를 지워 실제 OS 권한 팝업(prompt)이 뜨게 한다
                for flag in ("user-set", "user-fixed"):
                    self._run(
                        ["shell", "pm", "clear-permission-flags", package, perm, flag],
                        serial=dev.serial,
                        timeout=5.0,
                    )

    def reset_chrome_app_data(self, package: str = "com.android.chrome") -> None:
        """Chrome 사이트별 위치 권한 캐시까지 완전히 초기화한 뒤 FRE 우회 플래그를 다시 세팅한다."""
        dev = self.pick_ready_device()
        self._run(["shell", "pm", "clear", package], serial=dev.serial, timeout=8.0)
        self.configure_chrome_fre_bypass(package=package)

    def capture_device_screenshot(self, out_path: Path) -> bool:
        dev = self.pick_ready_device()
        res = self._run(["exec-out", "screencap", "-p"], serial=dev.serial, binary=True, timeout=10.0)
        if res.returncode == 0 and res.stdout:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(res.stdout)
            return True
        return False
