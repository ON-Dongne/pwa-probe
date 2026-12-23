"""
포터블 헤드리스 Android Emulator(AVD) 수명주기 관리자.

Android Studio나 관리자 권한 없이 `pwa-probe/.tools/android-sdk` 및 `.tools/avd` 아래의
포터블 에뮬레이터(`emulator-5554`)를 필요한 순간에만 헤드리스로 부팅하고,
OS 레벨 검증이 끝나면 에뮬레이터와 `adb.exe` 데몬까지 완전히 종료(Zero-Background)한다.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time
from typing import Any

from .adb_bridge import AdbBridge, find_adb_binary
from .config import LOCAL_TOOLS_DIR

DEFAULT_AVD_NAME = "ondongne_api34"
DEFAULT_EMULATOR_PORT = 5554
CHROME_PACKAGE = "com.android.chrome"


def find_sdk_root() -> Path | None:
    for env_key in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        val = os.environ.get(env_key)
        if val and Path(val).is_dir():
            return Path(val)

    local_appdata = Path(os.environ.get("LOCALAPPDATA", ""))
    candidates = [
        LOCAL_TOOLS_DIR / "android-sdk",
        local_appdata / "Android" / "Sdk",
        Path("C:/Android"),
    ]
    for c in candidates:
        if (c / "emulator" / "emulator.exe").is_file() or (c / "cmdline-tools").is_dir():
            return c
    return None


def find_avd_home() -> Path:
    env_avd = os.environ.get("ANDROID_AVD_HOME")
    if env_avd and Path(env_avd).is_dir():
        return Path(env_avd)
    portable_avd = LOCAL_TOOLS_DIR / "avd"
    if portable_avd.is_dir():
        return portable_avd
    user_avd = Path.home() / ".android" / "avd"
    if user_avd.is_dir():
        return user_avd
    return portable_avd


def find_emulator_binary() -> str | None:
    sdk = find_sdk_root()
    if sdk:
        exe = sdk / "emulator" / "emulator.exe"
        if exe.is_file():
            return str(exe)
    return None


def build_android_env() -> dict[str, str]:
    env = os.environ.copy()
    sdk = find_sdk_root()
    avd_home = find_avd_home()
    jdk21 = Path.home() / ".jdks" / "ms-21.0.12.1"
    if not env.get("JAVA_HOME") and jdk21.is_dir():
        env["JAVA_HOME"] = str(jdk21)

    prepend_paths: list[str] = []
    if env.get("JAVA_HOME"):
        prepend_paths.append(str(Path(env["JAVA_HOME"]) / "bin"))
    if sdk:
        env["ANDROID_SDK_ROOT"] = str(sdk)
        env["ANDROID_HOME"] = str(sdk)
        prepend_paths.append(str(sdk / "platform-tools"))
        prepend_paths.append(str(sdk / "emulator"))
    env["ANDROID_AVD_HOME"] = str(avd_home)

    if prepend_paths:
        env["PATH"] = ";".join(prepend_paths) + ";" + env.get("PATH", "")
    return env


def list_avds() -> list[str]:
    emu = find_emulator_binary()
    if not emu:
        return []
    proc = subprocess.run(
        [emu, "-list-avds"],
        env=build_android_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10.0,
        check=False,
    )
    return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip() and not line.startswith("INFO")]


class ManagedAndroidEmulator:
    """필요할 때만 헤드리스로 부팅하고 검증 종료 시 흔적 없이 정리하는 Android Emulator 래퍼."""

    def __init__(
        self,
        *,
        avd_name: str = DEFAULT_AVD_NAME,
        port: int = DEFAULT_EMULATOR_PORT,
        headless: bool = True,
    ) -> None:
        self.avd_name = avd_name
        self.port = port
        self.serial = f"emulator-{port}"
        self.headless = headless
        self._proc: subprocess.Popen[Any] | None = None
        self._started_by_us = False

    def ensure_running(self, *, timeout_sec: float = 150.0) -> str:
        adb_bin = find_adb_binary()
        if not adb_bin:
            raise RuntimeError(
                "adb.exe를 찾을 수 없습니다. 먼저 `powershell -ExecutionPolicy Bypass -File scripts/install-emulator.ps1`를 실행하세요."
            )
        adb = AdbBridge(adb_path=adb_bin, serial=self.serial)

        # 이미 부팅 완료된 에뮬레이터가 있으면 재사용한다
        for dev in adb.list_devices():
            if dev.serial == self.serial and dev.state == "device":
                if self._is_boot_completed(adb):
                    self._started_by_us = False
                    self.prepare_os_environment(adb)
                    return self.serial

        emu_exe = find_emulator_binary()
        if not emu_exe:
            raise RuntimeError(
                "포터블 Android Emulator가 설치되어 있지 않습니다. "
                "`powershell -ExecutionPolicy Bypass -File scripts/install-emulator.ps1`로 설치하세요."
            )

        avds = list_avds()
        if self.avd_name not in avds:
            if avds:
                self.avd_name = avds[0]
            else:
                raise RuntimeError(
                    f"생성된 AVD(`{self.avd_name}`)가 없습니다. "
                    "`powershell -ExecutionPolicy Bypass -File scripts/install-emulator.ps1`를 실행하세요."
                )

        cmd = [
            emu_exe,
            "-avd",
            self.avd_name,
            "-port",
            str(self.port),
            "-no-audio",
            "-no-boot-anim",
            "-gpu",
            "swiftshader_indirect",
            "-no-snapshot-save",
        ]
        if self.headless:
            cmd.append("-no-window")

        env = build_android_env()
        subprocess.run([adb_bin, "start-server"], env=env, capture_output=True, check=False)
        self._proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._started_by_us = True

        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(
                    f"Android Emulator(`{self.avd_name}`)가 부팅 중 종료되었습니다 (exit={self._proc.returncode})."
                )
            if self._is_boot_completed(adb):
                self.prepare_os_environment(adb)
                return self.serial
            time.sleep(1.5)

        self.stop(kill_adb_server=True)
        raise RuntimeError(f"Android Emulator(`{self.avd_name}`) 부팅 대기 시간 초과 ({timeout_sec}s).")

    def _is_boot_completed(self, adb: AdbBridge) -> bool:
        res = adb._run(["shell", "getprop", "sys.boot_completed"], serial=self.serial, timeout=5.0)
        if (res.stdout or "").strip() != "1":
            return False
        pm_res = adb._run(["shell", "pm", "path", CHROME_PACKAGE], serial=self.serial, timeout=5.0)
        return pm_res.returncode == 0 and "package:" in (pm_res.stdout or "")

    def prepare_os_environment(self, adb: AdbBridge) -> None:
        """
        헤드리스 에뮬레이터가 결정론적으로 동작하도록 OS 설정을 고정한다:
          1) 시스템 애니메이션 0배속 (uiautomator 다이얼로그 지연 제거)
          2) 잠금화면 해제 및 초기 GPS 위성 좌표 주입
          3) Chrome 최초 실행 안내(FRE) 우회 플래그 및 알림 권한 사전 부여
        """
        s = self.serial
        # userdebug 이미지에서는 root 권한으로 command-line 파일을 확실히 읽게 한다 (user 이미지면 무시됨)
        adb._run(["root"], serial=s, timeout=6.0)
        time.sleep(0.5)

        for scale_key in (
            "window_animation_scale",
            "transition_animation_scale",
            "animator_duration_scale",
        ):
            adb._run(["shell", "settings", "put", "global", scale_key, "0"], serial=s, timeout=5.0)

        adb._run(["shell", "svc", "power", "stayon", "true"], serial=s, timeout=5.0)
        adb._run(["shell", "input", "keyevent", "KEYCODE_WAKEUP"], serial=s, timeout=5.0)
        adb._run(["shell", "wm", "dismiss-keyguard"], serial=s, timeout=5.0)

        # OS 위치 서비스 활성화 + 시드 좌표(역삼역 인근) 하드웨어 GPS 주입
        adb._run(["shell", "cmd", "location", "set-location-enabled", "true"], serial=s, timeout=5.0)
        adb.emu_geo_fix(lat=37.5006, lng=127.0364)

        # Chrome 최초 실행(Welcome/Sync/Notification) 차단 플래그 기록
        adb.configure_chrome_fre_bypass()

    def stop(self, *, kill_adb_server: bool = False) -> None:
        adb_bin = find_adb_binary()
        adb = AdbBridge(adb_path=adb_bin, serial=self.serial) if adb_bin else None
        if adb and (self._started_by_us or self._proc is not None):
            adb._run(["emu", "kill"], serial=self.serial, timeout=8.0)

        if self._proc is not None:
            try:
                self._proc.wait(timeout=15.0)
            except subprocess.TimeoutExpired:
                pass
            if self._proc.poll() is None:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(self._proc.pid)],
                    capture_output=True,
                    check=False,
                )
                try:
                    self._proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
            self._proc = None

        if adb:
            wait_end = time.time() + 6.0
            while time.time() < wait_end:
                still = [d for d in adb.list_devices() if d.serial == self.serial]
                if not still:
                    break
                time.sleep(0.5)

        if kill_adb_server and adb_bin:
            time.sleep(0.5)
            subprocess.run([adb_bin, "kill-server"], capture_output=True, timeout=8.0, check=False)
            # Windows에서 qemu/emulator 및 adb 자식 프로세스가 완전히 내려갈 때까지 짧게 확인
            cleanup_deadline = time.time() + 8.0
            while time.time() < cleanup_deadline:
                chk = subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        "@(Get-Process adb*, qemu*, emulator* -ErrorAction SilentlyContinue).Count",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if (chk.stdout or "").strip() == "0":
                    break
                time.sleep(0.6)
