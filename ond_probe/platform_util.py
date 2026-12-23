"""윈도우와 맥·리눅스에서 다르게 해야 하는 것(실행 파일 이름, 셸, 프로세스 종료)을 한곳에 모은다."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys

IS_WINDOWS = os.name == "nt"

# 에뮬레이터 그래픽 방식. 맥(애플 실리콘)은 소프트웨어 방식에서 three.js의 WebGL 화면이 끊겨 크롬이 WebGL을 막으므로
# 맥 GPU를 쓰는 host로 띄운다. 다른 OS는 원래 값을 쓴다. OND_PROBE_EMU_GPU로 바꿀 수 있다
DEFAULT_EMU_GPU = "host" if sys.platform == "darwin" else "swiftshader_indirect"

# 에뮬레이터 설치 안내 문구
INSTALL_EMULATOR_HINT = (
    "`powershell -ExecutionPolicy Bypass -File scripts/install-emulator.ps1`"
    if IS_WINDOWS
    else "`bash scripts/install-emulator.sh`"
)
INSTALL_ADB_HINT = "`powershell -File scripts/install-adb.ps1`" if IS_WINDOWS else INSTALL_EMULATOR_HINT


def exe(path: Path) -> Path:
    """윈도우에서는 .exe를 붙인다."""
    return path.with_name(path.name + ".exe") if IS_WINDOWS else path


def shell_cmd(args: list[str]) -> list[str]:
    """npm·npx처럼 윈도우에서 .cmd로 깔리는 명령을 부를 때 쓴다."""
    return ["cmd", "/c", *args] if IS_WINDOWS else list(args)


def popen_group_kwargs() -> dict:
    """자식까지 한 번에 내릴 수 있게 맥·리눅스에서는 새 프로세스 그룹으로 띄운다."""
    return {} if IS_WINDOWS else {"start_new_session": True}


def kill_tree(proc: subprocess.Popen) -> None:
    """proc과 그 자식 프로세스를 강제로 내린다."""
    if proc.poll() is not None:
        return
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


def count_android_processes() -> int:
    """남아 있는 adb·qemu·emulator 프로세스 수."""
    if IS_WINDOWS:
        chk = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "@(Get-Process adb*, qemu*, emulator* -ErrorAction SilentlyContinue).Count"],
            capture_output=True, text=True, check=False,
        )
        try:
            return int((chk.stdout or "0").strip() or 0)
        except ValueError:
            return 0
    total = 0
    for pattern in ("^adb", "qemu-system", "/emulator/emulator"):
        chk = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, check=False)
        total += len([ln for ln in chk.stdout.splitlines() if ln.strip()])
    return total


def default_sdk_candidates(local_tools_dir: Path) -> list[Path]:
    """포터블 .tools 다음으로 OS마다 Android Studio가 까는 기본 위치를 본다."""
    if IS_WINDOWS:
        local_appdata = Path(os.environ.get("LOCALAPPDATA", ""))
        return [local_tools_dir / "android-sdk", local_appdata / "Android" / "Sdk", Path("C:/Android")]
    return [
        local_tools_dir / "android-sdk",
        Path.home() / "Library" / "Android" / "sdk",
        Path.home() / "Android" / "Sdk",
    ]
