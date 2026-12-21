# ON동네 PWA Probe (`pwa-probe`) — CAKE + Nebula 아키텍처

토스 TMC25 **『케이크(CAKE)』**와 토스 디바이스 팜 **『네뷸라(Nebula)』**의 핵심 메커니즘 3가지를 **ON동네 Vue PWA**에 맞게 구현한 하이브리드 검증 엔진입니다.

1. **CSS 셀렉터 0% 순수 접근성 트리 엔진 ([ax_engine.py](ond_probe/ax_engine.py))**
   - `.card`, `.pin`, `data-testid` 같은 CSS/속성 셀렉터를 단 한 줄도 쓰지 않고 오직 **CDP `Accessibility.getFullAXTree`의 `(role, name, states, within landmark)`** 와 `backendDOMNodeId` 기반 `DOM.getContentQuads` · `DOM.getNodeForLocation`(순수 CDP 가려짐 히트 테스트) · `Input.dispatchMouseEvent` · `Page.captureScreenshot(clip)` 조합으로만 조작·검증·캡처합니다.
2. **선언형 JSON 상태 머신 MBT 러너 ([mbt_runner.py](ond_probe/mbt_runner.py) + [models/](models/))**
   - 시나리오를 파이썬 절차 코드로 하드코딩하지 않고, XState 스타일의 JSON 상태 그래프([001-citizen-alert.json](models/001-citizen-alert.json), [002-search-lifecycle.json](models/002-search-lifecycle.json))로 선언하면 **BFS 엣지 커버리지 플래너**가 모든 상태 전이 경로를 자동 계획·순회하고 `stateDiagram-v2` 다이어그램을 생성합니다.
3. **Appium 없는 Stateless ADB + Android OS `uiautomator` 네이티브 제어 ([adb_bridge.py](ond_probe/adb_bridge.py), [android_uiauto.py](ond_probe/android_uiauto.py))**
   - `adb reverse`(HTTPS 배포 전 실기기 `localhost` Secure Context 개통) + `adb forward`(모바일 Chrome CDP 직결)뿐 아니라, 브라우저 밖의 **안드로이드 시스템 위치 권한 팝업·PWA 홈 화면 설치 시트**까지 `adb uiautomator dump` + `input tap`으로 지연 없이 제어합니다.

---

## 1. 핵심 명령어

```powershell
cd C:\Users\SSAFY\Dev\SSAFY\finalproject\pwa-probe

# 환경 및 포터블 ADB 상태 점검
python probe.py doctor

# [CAKE 1] 현재 화면의 순수 CDP 접근성 트리(role, name, states, within, 터치 크기) 덤프 -> 모델 작성용
python probe.py ax-dump --url https://ondongne.site --route /alerts/1 --no-auto-server

# [CAKE 2] CSS 셀렉터 0% 선언형 상태 머신(MBT) 실행 (별칭: 001, 002 또는 models/*.json)
python probe.py model 001 --url https://ondongne.site --no-auto-server
python probe.py model 002

# [Stage 0] 노이즈 0건 빠른 생존성·360px 잘림/가려짐 스모크 체크
python probe.py smoke

# [Stage 1] 360px UI·접근성 전수 스캔 & 모바일 4x CPU 감속 / Three.js 유휴 루프·메모리 / PWA 감사
python probe.py ui
python probe.py perf --preview
```

---

## 2. 안드로이드 실기기 직결 (`--target adb`, Nebula 모드)

```powershell
# 1) 포터블 Google Android Platform-Tools 설치 (.tools/platform-tools/adb.exe)
powershell -ExecutionPolicy Bypass -File .\scripts\install-adb.ps1

# 2) USB 디버깅 연결 후 Secure Context(5173/4173/8080) + Chrome CDP(9222) 개통
python probe.py adb-setup --url http://localhost:5173

# 3) 실기기 OS 네이티브 화면(uiautomator) 조회 및 시스템 위치 권한 팝업 자동 허용
python probe.py adb-ui
python probe.py adb-ui --allow-perm

# 4) 동일한 선언형 상태 머신(MBT)을 실제 안드로이드 휴대폰 Chrome 위에서 그대로 실행
python probe.py model 001 --target adb
python probe.py model 002 --target adb
```

---

## 3. 모델 실행 결과 읽는 법 (`model`, `mr-001`)

전이마다 판정 하나가 붙습니다. 실패 하나가 뒤 전이를 통째로 가리지 않도록, 러너는 매번 "아직 안 본 전이 중 지금 위치에서 가장 가까운 것"을 다시 고르고, 조작이 안 된 전이는 이후 경로 계산에서 뺍니다.

| 판정 | 뜻 |
| --- | --- |
| `PASS` | 조작 성공, 도착 상태 검증 통과 |
| `FAIL` | 도착은 했지만 필수·금지 노드, 헤더, 런타임 검사가 어긋남 (그 상태에서 계속 진행) |
| `PENDING` | FAIL·ERROR지만 `pending_until`에 적은 작업이 tasks.md에서 아직 `[ ]` |
| `ERROR` | 조작이 안 됐거나 엉뚱한 화면에 도착함 |
| `FLAKY` | 앞서 통과한 전이가 다시 지날 때 다른 화면으로 감 |
| `BLOCKED` | 앞선 ERROR를 거치지 않고는 닿을 수 없어 못 봄 |

`pending_until`은 `["001:T047", "002:T040"]`처럼 적습니다. 러너가 `artifact/specs/<번호>-*/tasks.md`의 체크 표시를 직접 읽으므로, 작업이 `[X]`가 되는 순간부터 같은 실패가 진짜 FAIL·ERROR로 바뀝니다. 표시를 손으로 떼지 않아도 됩니다. 붙이는 자리에 따라 덮는 범위가 다릅니다.

| 자리 | 덮는 범위 |
| --- | --- |
| 전이(`on.<이벤트>`) | 전이 전체. 누를 버튼이 아직 없어 조작이 실패해도 PENDING |
| 상태 | 조작이 된 뒤의 결과만. 버튼을 못 찾은 실패는 그대로 ERROR (다른 실패를 '구현 전'으로 가리지 않기 위해) |
| `required_ax` 항목 하나 | 그 항목만. 나머지 검사는 그대로 판정 |

모델을 쓸 때는 추측하지 말고 `ax-dump`로 실제 역할·이름을 보고 적습니다. Chrome은 `<img>`를 `image`로 내보냅니다(`img`로 적어도 엔진이 맞춰 줌). 트리에 없는 역할 이름은 실행 전에 `MBT-MODEL-ROLE-*`로 막습니다. 금지 검사(`forbidden_ax`)가 아무것과도 안 맞아 늘 통과하는 일을 막기 위해서입니다.

## 4. 로컬 전체 스택에서 돌리기 (2026-12-21 검증)

```bash
# 1) DB — Docker는 WSL 안에 있음
wsl -e sh -c 'cd /mnt/c/Users/SSAFY/Dev/SSAFY/finalproject/backend && docker compose up -d db'

# 2) 백엔드 — 기본 java가 1.8이라 JDK 21을 지정 (local 프로필은 시험용 로그인 켜짐)
cd ../backend && JAVA_HOME="C:/Users/SSAFY/.jdks/ms-21.0.12.1" ./gradlew.bat bootRun

# 3) 프론트 — 여러 번 돌릴 땐 직접 띄워 두고 --no-auto-server
cd ../frontend && cmd //c "npx vite --port 5173 --strictPort"

# 4) 모델 실행 — Git Bash에서는 MSYS_NO_PATHCONV=1 필수
#    (없으면 --route /alerts/1 이 C:/Program Files/Git/alerts/1 로 바뀌어 홈이 덤프됨)
MSYS_NO_PATHCONV=1 python probe.py model 001 --url http://localhost:5173 --no-auto-server
MSYS_NO_PATHCONV=1 python probe.py model 002 --url http://localhost:5173 --no-auto-server
```

- vite dev에 붙는 Vue DevTools 패널은 하단 가운데에 떠서 하단 탭과 고정 버튼의 클릭을 먹습니다. 세션이 자동으로 숨깁니다 (`vite-error-overlay`는 진짜 빌드 오류라 숨기지 않음).
- 002는 서버에 수색 세션을 남깁니다. 다음 실행에서 버튼이 "수색 이어하기"가 되어도 모델이 받도록 되어 있습니다.
- 콘솔 원좌표 검사 중 `[Vue warn]` 컴포넌트 추적에 찍힌 값은 개발 빌드 전용이라 LOW로 내립니다.

## 5. CSS 셀렉터 0%의 범위

`model`, `mr-001`, `ax-dump`(= `ax_engine.py` + `mbt_runner.py`)만 접근성 트리로 동작합니다. `ui`, `track`, `perf`, `smoke`, `explore`는 예전 Playwright 스크립트라 아직 DOM 셀렉터를 씁니다.
