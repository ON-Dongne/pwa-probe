#!/usr/bin/env bash
# ON동네 PWA Tier-2(OS 레벨 ADB 검증)용 포터블 Android Emulator + AVD(API 34, 360x800) 설치 스크립트 (맥·리눅스).
# install-emulator.ps1과 같은 일을 한다. Android Studio 없이 pwa-probe/.tools 아래에 cmdline-tools, emulator,
# system-image, AVD를 만든다. 사용법: bash scripts/install-emulator.sh [AVD이름]
set -euo pipefail

AVD_NAME="${1:-ondongne_api34}"
PROBE_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TOOLS_DIR="$PROBE_ROOT/.tools"
SDK_ROOT="$TOOLS_DIR/android-sdk"
AVD_HOME="$TOOLS_DIR/avd"
CMDLINE_LATEST="$SDK_ROOT/cmdline-tools/latest"

case "$(uname -s)" in
  Darwin) OS_TAG=mac ;;
  Linux) OS_TAG=linux ;;
  *) echo "지원하지 않는 OS: $(uname -s)" >&2; exit 1 ;;
esac
# 애플 실리콘·ARM 리눅스는 arm64 이미지라야 하드웨어 가속으로 뜬다
case "$(uname -m)" in
  arm64|aarch64) ABI=arm64-v8a ;;
  *) ABI=x86_64 ;;
esac
SYSTEM_IMAGE="${SYSTEM_IMAGE:-system-images;android-34;google_apis;$ABI}"

# sdkmanager는 JDK 17 이상이 필요하다
if [ -z "${JAVA_HOME:-}" ] && [ -x /usr/libexec/java_home ]; then
  JAVA_HOME="$(/usr/libexec/java_home -v 17+ 2>/dev/null || true)"
fi
if [ -n "${JAVA_HOME:-}" ]; then
  export JAVA_HOME
  export PATH="$JAVA_HOME/bin:$PATH"
fi
export ANDROID_SDK_ROOT="$SDK_ROOT" ANDROID_HOME="$SDK_ROOT" ANDROID_AVD_HOME="$AVD_HOME"

mkdir -p "$SDK_ROOT/cmdline-tools" "$AVD_HOME"

if [ ! -x "$CMDLINE_LATEST/bin/sdkmanager" ]; then
  ZIP_URL="https://dl.google.com/android/repository/commandlinetools-${OS_TAG}-11076708_latest.zip"
  TMP="$(mktemp -d)"
  echo "[*] Google Android Command-line Tools 다운로드 중..."
  curl -fL --progress-bar -o "$TMP/cmdline-tools.zip" "$ZIP_URL"
  unzip -q "$TMP/cmdline-tools.zip" -d "$TMP/extract"
  rm -rf "$CMDLINE_LATEST"
  mv "$TMP/extract/cmdline-tools" "$CMDLINE_LATEST"
  rm -rf "$TMP"
fi

SDKMANAGER="$CMDLINE_LATEST/bin/sdkmanager"
AVDMANAGER="$CMDLINE_LATEST/bin/avdmanager"

echo "[*] SDK 라이선스 승인 및 에뮬레이터 패키지 설치 중 ($SYSTEM_IMAGE)..."
yes | "$SDKMANAGER" --sdk_root="$SDK_ROOT" --licenses >/dev/null || true
"$SDKMANAGER" --sdk_root="$SDK_ROOT" "platform-tools" "emulator" "platforms;android-34" "$SYSTEM_IMAGE"

echo "[*] AVD($AVD_NAME, 1080x2400 @ 480dpi = 360x800 CSS px) 생성 중..."
echo "no" | "$AVDMANAGER" create avd -n "$AVD_NAME" -k "$SYSTEM_IMAGE" -d "pixel_5" --force

CONFIG_INI="$AVD_HOME/$AVD_NAME.avd/config.ini"
if [ -f "$CONFIG_INI" ]; then
  python3 - "$CONFIG_INI" <<'PY'
import re, sys
path = sys.argv[1]
overrides = {
    "hw.lcd.width": "1080", "hw.lcd.height": "2400", "hw.lcd.density": "480",
    "hw.ramSize": "3072", "hw.cpu.ncore": "4", "hw.gps": "yes", "hw.keyboard": "yes",
    "hw.audioInput": "no", "hw.audioOutput": "no", "showDeviceFrame": "no",
}
text = open(path, encoding="utf-8").read()
for key, val in overrides.items():
    pattern = rf"(?m)^{re.escape(key)}=.*$"
    if re.search(pattern, text):
        text = re.sub(pattern, f"{key}={val}", text)
    else:
        text = text.rstrip() + f"\n{key}={val}\n"
open(path, "w", encoding="utf-8").write(text)
PY
fi

echo "[OK] 포터블 Android Emulator + AVD($AVD_NAME) 준비 완료!"
echo "  실행 예시: python probe.py os-e2e --target adb --auto-emulator --cleanup-adb"
