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
    """설치된 adb.exe를 PATH, 로컬 .tools, Android SDK, WinGet 패키지 경로에서 찾는다."""
    env_adb = os.environ.get("ADB_PATH")
    if env_adb and Path(env_adb).is_file():
        return env_adb

    which = shutil.which("adb")
    if which:
        return which

    local_appdata = Path(os.environ.get("LOCALAPPDATA", ""))
    candidates = [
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
        target_serial = serial or self.serial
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

    def list_devices(self) -> list[AdbDevice]:
        if not self.adb_path:
            return []
        proc = self._run(["devices", "-l"], serial=None)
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
                            f"기기 `{d.serial}` 상태가 `{d.state}`입니다. 휴대폰 화면에서 USB 디버깅 허용 팝업을 승인하세요."
                        )
                    return d
            raise RuntimeError(f"지정한 시리얼 `{self.serial}` 기기를 찾을 수 없습니다.")

        ready = [d for d in devices if d.state == "device"]
        if not ready:
            unauthorized = [d for d in devices if d.state == "unauthorized"]
            if unauthorized:
                raise RuntimeError(
                    f"기기 `{unauthorized[0].serial}`가 연결됐지만 `unauthorized` 상태입니다. 휴대폰에서 USB 디버깅을 허용하세요."
                )
            raise RuntimeError(
                "연결된 안드로이드 기기가 없습니다. USB 연결(또는 `adb connect IP:PORT` 무선 디버깅)을 확인하세요."
            )
        self.serial = ready[0].serial
        return ready[0]

    def detect_devtools_socket(self, serial: str) -> str:
        """실기기에서 열려 있는 Chrome/PWA DevTools abstract 소켓 이름을 찾는다."""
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

    def setup_pwa_tunnel(
        self,
        *,
        app_ports: tuple[int, ...] = (5173, 4173, 8080),
        cdp_port: int = 9222,
        open_url: str | None = None,
    ) -> dict[str, object]:
        """
        1) adb reverse: 휴대폰의 localhost:{5173,4173,8080}을 PC 개발 서버로 직결 (HTTPS 없이 Secure Context 확보)
        2) Chrome 깨우기 & 대상 URL 오픈
        3) adb forward: 휴대폰 모바일 Chrome의 CDP 소켓을 PC localhost:9222로 포워딩
        """
        dev = self.pick_ready_device()
        reversed_ports: list[int] = []
        for port in app_ports:
            res = self._run(["reverse", f"tcp:{port}", f"tcp:{port}"], serial=dev.serial)
            if res.returncode == 0:
                reversed_ports.append(port)

        # 화면 깨우기
        self._run(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], serial=dev.serial)

        if open_url:
            self._run(
                [
                    "shell",
                    "am",
                    "start",
                    "-a",
                    "android.intent.action.VIEW",
                    "-d",
                    open_url,
                    "com.android.chrome",
                ],
                serial=dev.serial,
            )
            time.sleep(1.5)

        sock = self.detect_devtools_socket(dev.serial)
        fwd = self._run(
            ["forward", f"tcp:{cdp_port}", f"localabstract:{sock}"],
            serial=dev.serial,
        )
        if fwd.returncode != 0:
            raise RuntimeError(f"CDP 포트 포워딩 실패: {fwd.stderr.strip()}")

        cdp_endpoint = f"http://127.0.0.1:{cdp_port}"
        version_info = self._wait_for_cdp(cdp_endpoint, timeout_sec=8.0)
        return {
            "device": dev,
            "reversed_ports": reversed_ports,
            "devtools_socket": sock,
            "cdp_endpoint": cdp_endpoint,
            "browser_version": version_info,
        }

    @staticmethod
    def _wait_for_cdp(cdp_endpoint: str, timeout_sec: float = 8.0) -> dict[str, object]:
        deadline = time.time() + timeout_sec
        last_err = ""
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{cdp_endpoint}/json/version", timeout=1.5) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
                time.sleep(0.4)
        raise RuntimeError(
            f"실기기 Chrome CDP({cdp_endpoint}) 응답 대기 시간 초과 ({last_err}). "
            "휴대폰에서 Chrome 앱이 켜져 있고 잠금이 해제되어 있는지 확인하세요."
        )

    def set_network(self, enabled: bool) -> None:
        """실기기 Wi-Fi/모바일 데이터를 토글한다 (오프라인 복구·해제 경합 실기기 재현용)."""
        dev = self.pick_ready_device()
        verb = "enable" if enabled else "disable"
        self._run(["shell", "svc", "wifi", verb], serial=dev.serial)
        self._run(["shell", "svc", "data", verb], serial=dev.serial)

    def set_screen_awake(self, awake: bool) -> None:
        """실기기 화면 잠금/켜기 (60초 위치 단절 및 Wake Lock 복구 실기기 재현용)."""
        dev = self.pick_ready_device()
        key = "KEYCODE_WAKEUP" if awake else "KEYCODE_SLEEP"
        self._run(["shell", "input", "keyevent", key], serial=dev.serial)

    def capture_device_screenshot(self, out_path: Path) -> bool:
        dev = self.pick_ready_device()
        res = self._run(["exec-out", "screencap", "-p"], serial=dev.serial, binary=True, timeout=10.0)
        if res.returncode == 0 and res.stdout:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(res.stdout)
            return True
        return False
