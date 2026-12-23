# ON동네 PWA Probe (`pwa-probe`) - 2-Tier CAKE + Nebula 아키텍처

토스 TMC25 **『케이크(CAKE)』**와 토스 디바이스 팜 **『네뷸라(Nebula)』**의 핵심 메커니즘을 **실기기 USB 연결 없이도 100% 자동화 가능한 2-Tier 구조**로 구현한 ON동네 PWA 검증 엔진입니다.

## 0. 왜 2-Tier(PC 에뮬레이션 + 헤드리스 Android ADB)인가?

| 구분 | Tier 1: Fast Gate (`--target emulate`, 기본값) | Tier 2: OS Gate (`--target adb --auto-emulator --cleanup-adb`) |
| --- | --- | --- |
| 구동 대상 | PC 헤드리스 Chrome CDP (`360x800`, DPR 3) | 포터블 헤드리스 Android Emulator (`emulator-5554`, API 34, `1080x2400 @ 480dpi`) + 실제 Android `com.android.chrome` APK |
| 기동 속도 | **약 0.4초** (`adb.exe` 미기동, 백그라운드 상주 0개) | 부팅 약 20~35초 -> 검증 완료 즉시 에뮬레이터와 `adb.exe` 자동 종료 (`Zero-Background`) |
| 담당 범위 | CSS 셀렉터 0% 순수 접근성 트리 상태 머신(`001`, `002`), 360px 넘침/가려짐 스모크, Three.js 3D 시점/메모리 감사 | PC Chrome이 흉내 낼 수 없는 **Android OS 네이티브 위치 권한 팝업(`uiautomator`)**, **하드웨어 전원 슬립/복귀(`KEYCODE_SLEEP`/`WAKEUP`)**, **OS Wi-Fi/터널 단절 복구(`svc wifi disable`)**, **실제 모바일 Chrome 100dvh 렌더링** |

---

## 1. 핵심 구성 요소

1. **CSS 셀렉터 0% 순수 접근성 트리 엔진 ([ax_engine.py](ond_probe/ax_engine.py))**
   - `.card`, `.pin`, `data-testid` 같은 CSS/속성 셀렉터를 단 한 줄도 쓰지 않고 오직 **CDP `Accessibility.getFullAXTree`의 `(role, name, states, within landmark)`** 와 `backendDOMNodeId` 기반 `DOM.getContentQuads`, `DOM.getNodeForLocation`(순수 CDP 가려짐 히트 테스트), `Input.dispatchMouseEvent`, `Page.captureScreenshot(clip)` 조합으로만 조작, 검증, 캡처합니다.
2. **선언형 JSON 상태 머신 MBT 러너 ([mbt_runner.py](ond_probe/mbt_runner.py) + [models/](models/))**
   - 시나리오를 파이썬 절차 코드로 하드코딩하지 않고, XState 스타일의 JSON 상태 그래프(`001` 시민 경보, `002` 시민 수색, `003` 공공 경보 정밀도/관제 가드, `004` 밀집도/제보/112 안전 안내, `005` 공식 해제/비식별 이력, `006` 5연령 41파츠 GLB 마네킹)로 선언하면 **BFS 엣지 커버리지 플래너**가 모든 상태 전이 경로를 자동 계획, 순회하고 `stateDiagram-v2` 다이어그램을 생성합니다.
3. **포터블 헤드리스 에뮬레이터 & Stateless ADB 제어 ([emulator_manager.py](ond_probe/emulator_manager.py), [adb_bridge.py](ond_probe/adb_bridge.py), [android_uiauto.py](ond_probe/android_uiauto.py), [os_adb_runner.py](ond_probe/os_adb_runner.py))**
   - Android Studio나 관리자 권한 없이 `.tools/android-sdk` 및 `.tools/avd`에 포터블 에뮬레이터를 구성합니다.
   - `adb reverse`(HTTPS 배포 전 `localhost` Secure Context 개통) + `adb forward`(모바일 Chrome CDP 직결) + `adb emu geo fix`(가상 GPS 위성 좌표 주입) + `adb uiautomator dump` / `input tap`(시스템 권한 팝업 제어)으로 실기기 없이도 OS 경계를 완결 검증합니다.

---

## 2. 실행 명령어

### 자연어로 경로를 만들고 재실행하기

로컬 테스트 DB와 앱을 4절에 따라 준비합니다. Python 환경에는 Playwright, Chrome, Pillow가 필요합니다.

```powershell
python probe.py nl "비로그인으로 112 시트 열어봐" --save-model reports/my-112.json
python probe.py model reports/my-112.json
python probe.py live --autostart none
```

- `nl`은 목표를 단계로 나누고 접근성 트리에서 역할과 이름이 맞는 요소를 찾습니다. 위 예시는 모의 경보 `/alerts/1`의 안전 안내가 열렸는지 확인합니다. 실제 전화는 걸지 않습니다.
- 목표를 달성하고 전이가 하나 이상이며 린트를 통과하면 새 모델을 저장합니다. 기본 경로는 `models/nl-날짜-시간-마이크로초.json`입니다. 기존 파일은 덮어쓰지 않습니다. 미완료 시 종료 코드 1과 리플레이를 남깁니다. 저장 후 `model`로 별도 재실행해 결과를 확인하세요.
- [대시보드](http://127.0.0.1:7700)에서 **목표 실행**을 누르면 모바일 Chrome 에뮬레이션으로 주행합니다. 자동 동작 후 최대 30초 동안 단말 화면에서 ‘닫기’ 같은 요소를 클릭해 추가 동작을 기록할 수 있습니다. 클릭 위치를 접근성 요소로 변환하므로 모호한 선택은 건너뜁니다. **주행 종료**로 대기를 끝냅니다.
- 기본 동작은 로컬 규칙 기반입니다. `OND_PROBE_LLM_API_KEY`와 `OND_PROBE_LLM_BASE_URL`을 모두 설정하면 목표와 접근성 후보 등 일부 텍스트가 지정한 서버에 전송될 수 있습니다. 테스트 데이터로만 실행하세요.

### 실패 화면과 수정 제안 확인하기

1. `model` 또는 `models-all`의 실패는 대시보드 **실패 리플레이 · 수정 제안**과 `reports/latest-report.md`에서 확인합니다. 최근 최대 16장의 단계별 화면, 탭 위치, 실패 시점의 접근성 트리와 로그가 `reports/replays/`에 저장됩니다. HTML 뷰어와 GIF를 열 수 있습니다.
2. 접근성 요소를 찾지 못하면 `reports/healing/`에서 후보와 변경 내역을 확인합니다. 적용 가능한 제안이 있으면 별도 `*-healed.json`이 생깁니다. 같은 버튼을 가리키는지 검토한 후 `python probe.py model reports/healing/<파일명>.json`으로 재실행합니다. 원본과 최초 실패 판정은 유지됩니다.
3. 텍스트 마스킹은 화면 픽셀을 가리지 않습니다. 캡처, 리플레이, 생성 모델을 공유하기 전에 개인정보를 확인하세요.

테스트는 `python -m unittest discover -s tests -v`로 실행합니다.

### A. Tier 1 — 상시 빠른 검증 (`--target emulate`, 백그라운드 ADB 없음)

```powershell
cd C:\Users\SSAFY\Dev\SSAFY\finalproject\pwa-probe

# 환경 점검
python probe.py doctor

# [Stage 0] 360px 잘림/가려짐/런타임 예외 5초 스모크 체크
python probe.py smoke

# [CAKE] CSS 셀렉터 0% 선언형 상태 머신(MBT) 001~006 개별 또는 전 명세 통합 실행
python probe.py model 001
python probe.py model 002
python probe.py model 003
python probe.py model 004
python probe.py model 005
python probe.py model 006
python probe.py models-all

# [CAKE] 현재 화면의 순수 CDP 접근성 트리 덤프
python probe.py ax-dump --route /alerts/1
```

### B. Tier 2 — 실기기 없는 헤드리스 Android Emulator + Stateless ADB 검증

```powershell
# 1) 최초 1회: 포터블 Android SDK + Emulator + AVD(ondongne_api34, 360x800) 자동 설치
powershell -ExecutionPolicy Bypass -File .\scripts\install-emulator.ps1

# 2) 헤드리스 에뮬레이터 자동 부팅 -> OS 4대 시나리오(권한/슬립/네트워크단절/모바일APK) 검증 -> 에뮬레이터 & adb.exe 완전 종료
python probe.py os-e2e --auto-emulator --cleanup-adb

# 3) 동일한 선언형 상태 머신(001, 002)을 실제 Android Chrome APK 위에서 그대로 실행 후 종료
python probe.py model 001 --auto-emulator --cleanup-adb
python probe.py model 002 --auto-emulator --cleanup-adb

# (선택) 여러 명령을 연속 실행할 때 수동으로 띄우고 내리기
python probe.py emulator-up
python probe.py os-e2e --target adb
python probe.py emulator-down
```

### C. 실시간 디바이스 팜 관제 웹 대시보드 (`live`, Nebula + CAKE 콘솔)

```powershell
# 브라우저(http://127.0.0.1:7700)를 자동으로 열고 실시간 단말 스트리밍 + 터치 파동 + 상태 머신 점등 주행 시작
python probe.py live

# 시작하자마자 헤드리스 Android 14 에뮬레이터 + ADB OS 4대 시나리오를 실시간 프레임버퍼 스트리밍으로 관전
python probe.py live --autostart os-e2e
```

---

## 3. 모델 실행 결과 읽는 법 (`model`, `mr-001`)

전이마다 판정 하나가 붙습니다. 실패 하나가 뒤 전이를 통째로 가리지 않도록, 러너는 매번 "아직 안 본 전이 중 지금 위치에서 가장 가까운 것"을 다시 고르고, 조작이 안 된 전이는 이후 경로 계산에서 뺍니다.

| 판정 | 뜻 |
| --- | --- |
| `PASS` | 조작 성공, 도착 상태 검증 통과 |
| `FAIL` | 도착은 했지만 필수/금지 노드, 헤더, 런타임 검사가 어긋남 (그 상태에서 계속 진행) |
| `PENDING` | FAIL 또는 ERROR지만 `pending_until`에 적은 작업이 tasks.md에서 아직 `[ ]` |
| `ERROR` | 조작이 안 됐거나 엉뚱한 화면에 도착함 |
| `FLAKY` | 앞서 통과한 전이가 다시 지날 때 다른 화면으로 감 |
| `BLOCKED` | 앞선 ERROR를 거치지 않고는 닿을 수 없어 못 봄 |

## 4. 로컬 전체 스택에서 돌리기

```bash
# 1) DB - Docker는 WSL 안에 있음
wsl -e sh -c 'cd /mnt/c/Users/SSAFY/Dev/SSAFY/finalproject/backend && docker compose up -d db'

# 2) 백엔드 - 기본 java가 1.8이라 JDK 21을 지정 (local 프로필은 시험용 로그인 켜짐)
cd ../backend && JAVA_HOME="C:/Users/SSAFY/.jdks/ms-21.0.12.1" ./gradlew.bat bootRun

# 3) 프론트 - 여러 번 돌릴 땐 직접 띄워 두고 --no-auto-server
cd ../frontend && cmd //c "npx vite --port 5173 --strictPort"

# 4) Tier 1 & Tier 2 실행 (Git Bash에서는 MSYS_NO_PATHCONV=1 필수)
MSYS_NO_PATHCONV=1 python probe.py model 001 --url http://localhost:5173 --no-auto-server
MSYS_NO_PATHCONV=1 python probe.py model 002 --url http://localhost:5173 --no-auto-server
MSYS_NO_PATHCONV=1 python probe.py os-e2e --url http://localhost:5173 --no-auto-server --auto-emulator --cleanup-adb
```

## 5. 맥에서 돌리기 (애플 실리콘)

실행 파일 이름, 프로세스 종료, 서버 자동 기동은 `ond_probe/platform_util.py`가 OS에 맞게 고릅니다. 윈도우 명령은 위 절과 같습니다.

```bash
# 1) DB, 백엔드, 프론트 (Docker는 OrbStack을 먼저 켭니다. gradlew는 실행 권한이 없어 bash로 부릅니다)
cd ../backend && docker compose up -d db
JAVA_HOME=$(/usr/libexec/java_home -v 21) bash ./gradlew bootRun
cd ../frontend && npx vite --port 5173 --strictPort

# 2) Python 환경 (Playwright, Pillow만 필요. 3.11 이상)
uv run --python 3.12 --with playwright --with pillow python probe.py doctor

# 3) Tier 1
uv run --python 3.12 --with playwright --with pillow python probe.py model 001 --url http://localhost:5173 --no-auto-server

# 4) Tier 2: 최초 1회 에뮬레이터 설치 (.tools 아래 약 6GB, arm64 이미지)
bash scripts/install-emulator.sh
uv run --python 3.12 --with playwright --with pillow python probe.py os-e2e --url http://localhost:5173 --no-auto-server --auto-emulator --cleanup-adb
```

- 맥에서는 에뮬레이터를 맥 GPU(`-gpu host`)로 띄웁니다. 소프트웨어 그래픽(`swiftshader_indirect`)에서는 three.js의 WebGL 화면이 끊겨 크롬이 WebGL을 막고, 상세 화면이 3D 대신 평면 그림으로 바뀌어 001의 보는 방향 검사가 실패합니다. 다른 방식으로 바꾸려면 `OND_PROBE_EMU_GPU`를 지정합니다.
- 프론트를 이미 띄워 두었다면 `--no-auto-server`를 붙입니다. 같은 프로젝트의 Vite 개발 서버는 하나만 뜰 수 있습니다.
