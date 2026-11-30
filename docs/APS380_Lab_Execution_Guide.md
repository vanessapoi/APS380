# APS380 실험실 실행 가이드 (이 PC 기준)

이 문서는 **지금 VS Code와 Claude Code가 실행 중인 바로 이 Windows PC**에서 실험을 진행하는 절차입니다.
다른 PC로 옮기거나 다시 빌드하는 절차는 없습니다. 모든 명령은 2026-11-30 기준 코드
(`feature/unified-soc` 브랜치, `8883e5f` + 커밋 안 된 작업)에서 인자를 확인했습니다. 하드웨어 명령은 실제
장비로 실행해 보지 않았고, 인자 검증만 했습니다.

> **전제:** 소프트웨어는 보호 장치가 아닙니다. 셀 경로 퓨즈, 그리고 PSU와 e-load를 손으로 바로 끄는
> 운영자가 항상 있어야 합니다. 팀이 승인한 수동 차단 절차가 이 문서보다 우선합니다.

---

## 0. 터미널 구성 (VS Code)

VS Code에서 PowerShell 터미널을 3개 엽니다 (`Terminal > New Terminal`, 이름 바꾸기 권장).

| 터미널 | 용도 | 계속 열어 둘지 |
|---|---|---|
| **T1 BENCH** | `battery_bench.py` (콘솔 `BATTERY>` 입력) | 실험 내내 |
| **T2 GUI** | 3페이지 대시보드 | 실험 내내 |
| **T3 CHECK** | 포트 확인, ESP32 확인, 오프라인 분석 | 필요할 때 |

**모든 터미널에서 먼저 한 번 실행** (값은 A-4에서 확인한 실제 포트로 바꿉니다):

```powershell
Set-Location "$env:USERPROFILE\Desktop\APS380-main\APS380"
$PY = '.\.venv-bench\Scripts\python.exe'
$ESP = 'COM11'
$LOAD = 'COM10'
```

- `$ESP`, `$LOAD`는 **반드시 A-4에서 확인한 실제 포트로 교체**하세요. 장비를 다시 꽂으면 번호가 바뀔 수
  있습니다.
- 가상환경을 활성화할 필요는 없습니다. 모든 명령이 `& $PY ...`로 `.venv-bench`의 Python을 직접 씁니다.
  (원하면 `.\.venv-bench\Scripts\Activate.ps1`도 이 PC에서 동작합니다.)

---

## A. 시작 전 확인

### A-1. 소프트웨어와 코드 버전 (T3)

```powershell
git branch --show-current
git log -1 --oneline
git status --short
& $PY --version
& $PY -c "import serial, numpy, matplotlib; print('pyserial', serial.VERSION)"
```

- 기대 결과: `feature/unified-soc`, `8883e5f Add cell-based unified battery SOC ...`, 수정/추가 파일 목록
  (커밋 안 된 작업이 있는 것이 정상), `Python 3.12.x`, `pyserial 3.5`.
- 실험 중에는 코드를 수정하지 마세요. `git status` 출력을 실험 노트에 기록합니다.

### A-2. TORCS DLL이 최신인지 확인 (T3)

```powershell
Get-FileHash .\external\torcs-1.3.10\runtime\modules\simu\simuv2.dll, .\external\torcs-1.3.10\src\modules\simu\simuv2\Release\simuv2.dll -Algorithm SHA256 | Format-Table Hash, Path -AutoSize
Get-Item .\external\torcs-1.3.10\runtime\modules\simu\simuv2.dll, .\external\torcs-1.3.10\src\modules\simu\simuv2\aps380_ev.h, .\external\torcs-1.3.10\src\modules\simu\simuv2\aps380_power_limit.h, .\external\torcs-1.3.10\src\modules\simu\simuv2\aps380_live.h, .\external\torcs-1.3.10\src\modules\simu\simuv2\simu.cpp, .\external\torcs-1.3.10\src\modules\simu\simuv2\engine.cpp | Select-Object Name, LastWriteTime
Get-FileHash .\external\torcs-1.3.10\runtime\drivers\aps380_ai\aps380_ai.dll -Algorithm SHA256
```

정상 (2026-11-30 확인값):
- 두 `simuv2.dll`의 해시가 **같고** `93726F57646A7BF94EDACD4694B05BF380F8059A37978A65D4CAF9B314FF36A9`.
- `simuv2.dll`의 시간(11/30 10:54)이 소스 5개(11/30 10:39–10:40)보다 **늦음**.
- `aps380_ai.dll` = `020E153772B7F1B282D4A48A6E7FFFE94B7C9C73AB84E6A564CA6555CE9DD7D5`
  (원래 AI 드라이버. 시험용 드라이버가 남아 있지 않다는 뜻).

해시가 다르거나 소스가 DLL보다 새로우면 실험을 시작하지 말고 원인을 먼저 확인하세요.
(G29용 `runtime\drivers\human\human.dll`(10/29)과 HUD `runtime\client.dll`(11/29)도 각 소스보다 새것임을
11/30에 확인했습니다.)

### A-3. 하드웨어 연결과 설정 (사람이 확인)

- [ ] ESP32에 APS380 펌웨어(10 Hz, 셀 전류 + = 충전)가 올라가 있음. USB 연결.
- [ ] BK8500: USB-TTL 어댑터 연결, **전면 패널 통신 속도 38400 baud**, 주소 0.
- [ ] PSU: **1 A CC**, 전압 한도 **4.18 V 이하**, 출력 OFF로 시작. 소프트웨어는 PSU를 제어하지 않습니다.
- [ ] PSU 전압 설정 방법(셀 전압에 맞출지, 4.18 V로 둘지)을 팀이 하나로 정함. 셀 전압에 맞추면 충전
      (회생) 전류가 PSU의 CV 동작으로 줄어들 수 있습니다.
- [ ] 셀 경로 퓨즈, 셀 연결/분리 스위치(또는 커넥터), PSU/e-load를 끌 운영자 배치.
- [ ] **셀은 분리된 상태**로 시작.
- [ ] G29 USB 연결 (Logitech 소프트웨어 실행 여부는 평소와 동일하게).
- [ ] 다른 TORCS 창이 열려 있지 않음 (bench가 TORCS를 직접 띄웁니다).

### A-4. COM 포트 찾기 (T3) — 번호를 가정하지 마세요

```powershell
& $PY -m serial.tools.list_ports -v
```

- 각 포트의 `COMx`, 설명(desc), 하드웨어 ID가 나옵니다. 설명 문자열은 어댑터마다 다릅니다.
- **확실히 구분하는 방법:** ESP32 USB만 뽑고 다시 실행 → 사라진 포트가 ESP32. 다시 꽂고, BK8500 어댑터로
  같은 방법을 반복.
- 확인한 번호로 **모든 터미널**에서 `$ESP`, `$LOAD`를 다시 설정합니다.
- **주의:** ESP32 모니터와 bench는 ESP32 포트로 `COM10`을 거부합니다(BK8500용으로 예약). ESP32가 COM10으로
  잡히면 장치 관리자에서 그 포트 번호를 바꿔야 합니다(팀 결정).

### A-5. GUI 설정

- 3페이지 대시보드: `--layout 3page --from-start` (아래 B-6).
- 모니터 해상도에 맞게 `--geometry 1920x1080` 또는 기본 `1600x900`.
- 두 번째 모니터에 Page 2/3을 따로 띄우려면 `--page2-window --geometry2 1920x1080+1920+0`.

---

## B. 시작 절차

### B-1. 프로젝트 폴더 열기
VS Code: `File > Open Folder` → `%USERPROFILE%\Desktop\APS380-main\APS380`. 그다음 0장의 터미널 3개와
공통 변수 설정.

### B-2. Python 환경
0장의 `$PY` 설정으로 끝입니다. A-1의 `import serial, numpy, matplotlib`이 성공하면 됩니다.

### B-3. ESP32 통신 확인 (T3, 장비 출력 OFF 상태에서)

```powershell
& $PY -B bench/esp32/esp32_monitor.py --port $ESP --duration 15
```

- **정상:** 1초마다
  `[   3.0s] HW OK   t_ms=... T=nanC I=[0.0000,0.0000,0.0000]A V=[...]V DATA=30 EVENT=0 BAD=0 alarms=-`
  처럼 `HW`, `DATA`가 약 10개/초씩 증가, `BAD=0`. `T=nanC`는 정상입니다(RTD 비활성).
  마지막에 JSON 요약(`t_ms_gap_count: 0` 기대)과 `Saved raw.log, data.csv, events.csv and summary.json in ...\.local\esp32-sessions\<시각>`.
- **실패:** `waiting for DATA`만 반복(보드 멈춤 → EN/RST 버튼 또는 USB 재연결), `Serial error`(포트 번호/사용 중),
  `COM10 is reserved`(A-4 주의), `SIM`이 보이면 시뮬레이션 모드(펌웨어 확인), `CRIT`(펌웨어 알람 확인).
- 15초 후 자동 종료되어 포트가 풀립니다. **bench를 시작하기 전에 반드시 끝나 있어야 합니다.**

### B-4. BK8500 통신·readback 확인 (T1, 셀 분리, e-load 입력 OFF 상태)

BK8500 전용 점검 도구 `bench/bk8500/off_preflight.py`는 5 V 시험대용(4.5–5.5 V)이라 이 배터리 bench에는
맞지 않습니다. 대신 **bench 자체를 저전류 수동 모드로 시작**해 BK8500 확인을 겸합니다. 이 명령은 B-5와
같습니다.

```powershell
& $PY -B bench/battery/battery_bench.py --device hardware `
  --esp32-port $ESP --eload-port $LOAD --eload-baud 38400 --command-hz 20 `
  --demand manual --eload-readback-hz 5 `
  --confirm-psu-1A-vlimit --confirm-fuse-and-operator
```

- **정상 시작 출력:**
  - `ESP32 streaming on COMx (N lines in the first seconds).`
  - `Battery bench (HARDWARE, demand=manual, 20 Hz commands, slew 5 A/s). Output: ...\.local\battery-bench\<YYYYMMDD_HHMMSS>`
  - `Stage limits: charge <= 0.5 A, discharge <= 0.5 A, e-load <= 2.0 A, cell 3.0-4.18 V`
  - `E-load input is OFF. ...` 그리고 `BATTERY>` 프롬프트.
- BK8500은 시작할 때 모델 확인(identify), REMOTE, CC 모드, 0 A, 입력 OFF가 설정됩니다. 응답이 없거나
  속도가 맞지 않으면 여기서 Python 오류(예: `ProtocolError`, `Unexpected load model`)로 끝납니다 → F장.
- **readback 확인:** `BATTERY>`에서 `STATUS`를 10초 간격으로 두 번 입력.
  - `DISARMED | cell ... | ESP32 OK` 다음 줄에
    `BK8500 readback 5 Hz: N ok, 0 errors, ... max query X s` → **N이 늘어나면 통신과 readback 정상**.
  - DISARMED에서는 e-load 입력이 OFF라 측정 전류는 약 0 A입니다.
  - `| STOPPED: <이유>`가 보이면 readback만 꺼진 것이고 제어는 그대로입니다. 이유와 `max query`를 기록하세요.
- 확인만 하고 끝내려면 `QUIT` (DISARMED에서는 바로 종료).

### B-5. 저전류 하드웨어 수동 시험 (T1)

B-4 명령으로 시작한 상태에서 이어서 진행합니다 (한도: 충전 0.5 A, 방전 0.5 A, e-load 2 A).

1. PSU 출력 ON (셀은 아직 분리).
2. `ARM BATTERY` → `E-load ON at 0.950 A, just below the 1.0 A PSU. Now connect the cell, then type CONNECTED.`
   - 거부되면(`node voltage ... is outside 3.0-4.18 V`) PSU 출력/전압 설정 확인.
3. 셀을 연결 → `CONNECTED` → `Balancing ...` → `RUNNING: PSU 1.0xx A, cell +0.00x A. Use SET <A> ...`
4. `STATUS` (셀 전압 V를 기록), `OCV CHECK` (결과가 `control.jsonl`에 기록됨).
5. `SET -0.25` → 몇 초 후 `STATUS`: cell 약 −0.25 A. `SET 0.25`: 약 +0.25 A. `SET 0`.
6. 종료는 D-1 정상 종료 순서.
- 이 단계의 휴지 상태 셀 전압(STATUS의 V, 전류 ≈ 0 A)과 휴지 시간을 B-8의 초기 SOC에 씁니다.

### B-6. 3페이지 대시보드 (T2)

```powershell
& $PY -B bench/battery/bench_dashboard.py --layout 3page --from-start
```

- `.local\battery-bench` 아래 **가장 최근 run**을 읽기 전용으로 따라갑니다. bench보다 먼저 켜도 새 run이
  생기면 자동으로 옮겨 갑니다.
- 정상: 머리말에 HARDWARE, 데이터 LIVE, Page 1에 셀 전압/전류. 온도는 `NOT AVAILABLE`(정상, RTD 비활성).
- 큰 모니터: `--geometry 1920x1080` 추가. 종료는 창 닫기(bench에는 영향 없음).
- 선택: ESP32 그래프 창 (T3) `& $PY -B bench/esp32/esp32_plot.py --follow-log` (포트를 열지 않음).

### B-7. TORCS + G29 (저전류, 피드백 없이) (T1)

TORCS 연결과 전류 추종만 먼저 확인합니다. 요청 전류는 ±0.5 A 단계 한도로 잘립니다.

```powershell
& $PY -B bench/battery/battery_bench.py --device hardware `
  --esp32-port $ESP --eload-port $LOAD --eload-baud 38400 --command-hz 20 `
  --demand torcs --torcs g29 --power-ratio 0.27 --eload-readback-hz 5 `
  --confirm-psu-1A-vlimit --confirm-fuse-and-operator
```

- 출력: `Power ratio r 0.27 (k_eff 6.899e-05 W/W, ...)`, `TORCS telemetry on UDP <port>`. bench가 저장된 G29
  프로필(`.local\tesla-profile`)로 **TORCS를 직접 실행**합니다.
- TORCS에서 `Race` → `Practice` → 시작(설정된 사람 운전자).
- bench 콘솔에서 B-5의 1–3(`PSU ON` → `ARM BATTERY` → 셀 연결 → `CONNECTED`)을 진행. **TORCS 요청은
  RUNNING에서만 따릅니다.** `RUNNING: ... Following TORCS demand.`
- 확인: 가속하면 Page 1의 요청/측정 셀 전류가 음수(방전)로 움직이고, TORCS HUD에 LIVE.
- **G29 후진:** 현재 G29 프로필에는 후진 버튼이 매핑되어 있지 않습니다(`docs/keyboard-driving.md`).
  매핑은 TORCS `Configure Players`에서 팀이 결정할 일이며(G29 프로필 변경), 이 실험에 필수가 아닙니다.
- 종료: 차를 세우고 D-1 순서. `QUIT`하면 bench가 TORCS도 종료하고 텔레메트리 보고서를 씁니다.

### B-8. Unified SOC + 방전 SOP 피드백 켜기 (T1)

**방전 1 A 초과(아래 5 A 한도)는 HW 담당과 팀의 장비 안전 승인 후에만** 사용하세요. 승인 전이면
`--discharge-max-A`를 낮게 주면 됩니다(SOP도 그 한도로 자동 제한되어 차가 그만큼 느려짐).

초기 SOC는 셋 중 하나:
- 휴지 전압으로: `--initial-ocv-V <V> --initial-rest-s <초>` (V는 3.163–4.182 V 범위여야 함. 범위를 벗어나면
  포트를 연 뒤 오류로 종료되니 미리 확인)
- 직접 지정: `--initial-soc <0~1>`
- 이전 run에서 이어서: `--continue-from <run 폴더>` (B-10)

첫 피드백 run 예 (B-5에서 기록한 값으로 `$OCV`, `$REST`를 바꿉니다):

```powershell
$OCV = '3.70'
$REST = '600'
& $PY -B bench/battery/battery_bench.py --device hardware `
  --esp32-port $ESP --eload-port $LOAD --eload-baud 38400 --command-hz 20 `
  --demand torcs --torcs g29 --power-ratio 0.27 `
  --discharge-max-A 5 --charge-max-A 1 --eload-max-A 6 `
  --propulsion-feedback --unified-soc --initial-ocv-V $OCV --initial-rest-s $REST `
  --eload-readback-hz 5 `
  --confirm-psu-1A-vlimit --confirm-fuse-and-operator
```

- 시작 출력:
  - `Initial SOC xx.x % (ocv_lookup_single_voltage, approximate; an estimate, not a measurement).`
  - `Propulsion feedback ON: initial SOC 0.xxx, gain 1, SOP max 5.0 A / floor 3.0 V / R0 0.1 ohm`
  - `Unified battery SOC ON: TORCS uses the measured cell SOC as the vehicle battery state.`
  - 단계 한도를 SOP보다 낮게 주었으면 `SOP limited to this run's bench limits: ...`도 나옵니다.
- **RUNNING 전에는 추진력이 0**입니다(리미터 WAITING). ARM → CONNECTED → RUNNING 후 주행.
- `STATUS`에 `SOC xx.xx% (gaps 0) | SOP xx.xx W | TORCS availability requested 1.000 applied 1.000 (ACTIVE)`.
  `applied`가 0이고 `FAULT_STALE`/`FAULT_INVALID`이면 `RESET POWER` (F장).

### B-9. 짧은 첫 시험 (약 60초)
B-8 명령으로 60초 정도 가볍게 주행 → 정상 종료(D-1). 종료 시 `Final CC-SOC xx.xxxx % (estimate). Next run: --continue-from "..."`
가 나오면 다음 run에서 SOC를 이어갈 수 있습니다.

### B-10. 본 실험 (2–5분, SOC 이어가기) (T1)

```powershell
$PREV = (Get-ChildItem .\.local\battery-bench -Directory | Sort-Object Name | Select-Object -Last 1).FullName
$PREV
& $PY -B bench/battery/battery_bench.py --device hardware `
  --esp32-port $ESP --eload-port $LOAD --eload-baud 38400 --command-hz 20 `
  --demand torcs --torcs g29 --power-ratio 0.27 `
  --discharge-max-A 5 --charge-max-A 1 --eload-max-A 6 `
  --propulsion-feedback --unified-soc --continue-from $PREV `
  --eload-readback-hz 5 `
  --confirm-psu-1A-vlimit --confirm-fuse-and-operator
```

- `$PREV`가 **직전의 정상 종료된 피드백 run**인지 확인하세요(맨 마지막 폴더가 실패한 시작일 수 있음).
- 정상: `Continuing from <폴더> (SOC_FINAL ...)`. 직전 run이 정상 종료가 아니거나 설정이 다르면
  `ERROR: cannot continue from ...: ... Nothing was started.`로 멈춥니다(포트를 열기 전). 그때는 휴지 후
  `--initial-ocv-V`로 새로 시작합니다.
- 2–5분 주행 → 정상 종료 → 같은 방법으로 다음 run.

---

## C. 실험 중 확인할 것

| 값 | 어디서 | 확인 포인트 |
|---|---|---|
| 셀 전압 | Page 1, `STATUS`의 `V` | 3.0 V 아래 / 4.18 V 위면 bench가 SAFE_HOLD |
| 셀 전류 (+ = 충전) | Page 1, `STATUS`의 `cell ... (target ...)` | 요청과 측정 차이(Page 2/3 추종 오차) |
| 셀 SOC | Page 1 `CELL SOC (CC ESTIMATE)`, `STATUS`의 `SOC` | 추정값(측정 아님). `gaps`가 늘면 데이터 끊김 |
| 방전 SOP | Page 1/2 `CELL SOP`, `STATUS`의 `SOP ... W` | SOC가 약 32 % 아래로 내려가면 줄기 시작 |
| 추진 비율 | Page 1 `AVAILABLE PROPULSION`, `STATUS`의 `requested/applied (상태)` | `applied` < 1이면 토크 감쇠 중. `FAULT_*`면 0 |
| 온도 | Page 1 `CELL TEMPERATURE` | 실제 bench는 항상 `NOT AVAILABLE`(정상). 온도 보호 없음 → 카메라/손으로 감시 |
| BK8500 vs CH1 | Page 3 readback 행/그래프, `STATUS`의 `BK8500 readback ...` | ok 증가, errors 0, STOPPED 여부 |
| TORCS 텔레메트리 | 대시보드 `TORCS` 상태, HUD `LIVE`, `telemetry\received.jsonl` 증가 | `NO TELEMETRY`/`STALE`이면 F장 |
| GUI 상태 | 머리말 `HARDWARE`, `LIVE` / `STALE` / `NO FRESH DATA` | STALE이면 bench 콘솔부터 확인 |

**최종 보고서용으로 기록할 것 (run마다):** run 폴더 이름과 시각, COM 포트, BK8500 baud, PSU 설정(전류,
전압 한도와 설정 방법), DLL 해시(A-2), 초기 SOC 방법과 값, 휴지 전압/시간, 종료 시 `Final CC-SOC`, 사용한
단계 한도, 발생한 fault와 `RESET POWER` 횟수, readback 통계(`STATUS`), 주행 내용(가속/정지/회생 시도),
운영자가 본 셀 온도(카메라 등), 특이사항.

---

## D. 종료와 데이터

### D-1. 정상 종료 (소프트웨어 절차)
1. 차를 세움(TORCS).
2. `STOP` → `e-load now follows the PSU so the cell goes to ~0 A. >>> DISCONNECT THE CELL ...`
3. 셀을 물리적으로 분리 → `DISCONNECTED` → `Checking that the cell is really disconnected ...` →
   `Cell disconnect confirmed; e-load input OFF. Bench is safe - switch the PSU output off now. Type QUIT to exit.`
   - 다른 방법: `STOP` 후 PSU 출력 OFF → `PSU is off; e-load input OFF. Bench is safe. Type QUIT to exit.`
4. PSU 출력 OFF.
5. `QUIT` → (피드백 run이면) `Final CC-SOC ... Next run: --continue-from "..."` → `Saved control.jsonl in ...`
- `QUIT`은 DISARMED/OFF에서만 받습니다. 정상 종료(OFF)된 run만 `--continue-from`으로 이어갈 수 있습니다.

### D-2. 이상 시 수동 차단 (팀 승인 절차가 우선)
- **소프트웨어만으로 셀을 안전하게 분리할 수 없습니다.** 이상하면 팀이 승인한 수동 절차로 장비를 끕니다.
- 알려진 위험: ESP32 데이터가 끊기면(`ESP32_STALE`) 또는 프로그램이 비정상 종료하면 **e-load가 마지막 설정
  전류를 유지**합니다. 이때 PSU만 끄면 방전이 멈추지 않습니다. 문서(`docs/esp32-battery-bench.md` 한계 3)의
  권장은 **e-load 입력을 전면 패널에서 먼저 OFF**(필요하면 Local 먼저), 그다음 PSU OFF입니다.
- 장비를 끈 뒤 콘솔: SAFE_HOLD에서 `QUIT`이 안 되면 Ctrl+C 두 번으로 강제 종료합니다(경고 출력,
  `control.jsonl`은 저장됨). 이 run은 정상 종료가 아니므로 이어가기 대상이 아닙니다.
- 첫 Ctrl+C는 `STOP`과 같고, 두 번째가 강제 종료입니다.

### D-3. 저장 위치
- run 폴더: `.local\battery-bench\<YYYYMMDD_HHMMSS>\` (저장소 폴더 기준)
  - `config.json` (모든 설정, 초기 SOC, SOP 파라미터와 단계 한도 적용 결과)
  - `control.jsonl` (bench 사이클, 명령, 이벤트, readback, `SOC_FINAL`)
  - `esp32\raw.log`, `esp32\data.csv`, `esp32\events.csv`, `esp32\summary.json`
  - `telemetry\received.jsonl`, `telemetry\live_profile.csv`, `telemetry\live_profile.png`,
    `telemetry\timing_report.md/.json`, `telemetry\scaling_config.json`, `telemetry\vehicle_profile.json`
  - `torcs.log`
- 가장 최근 run 찾기 (T3):

```powershell
$RUN = (Get-ChildItem .\.local\battery-bench -Directory | Sort-Object Name | Select-Object -Last 1).FullName
$RUN
Get-ChildItem $RUN -Recurse | Select-Object FullName, Length
```

### D-4. 오프라인 분석 (T3, bench 종료 후)

```powershell
& $PY -B bench/battery/analyze_bench_run.py $RUN --output-dir .\.local\battery-analysis
```

- 출력: `.local\battery-analysis\<run 이름>\` 에 `report.md`(첫 줄 `DEVICE: HARDWARE`), `summary.json`,
  `timeline.csv`, `commands.csv`, `tracking_metrics.csv`, `rest_points.csv`, `events.csv`,
  `readback_pairs.csv`(readback이 있을 때), 그림 `power_profile.png`, `current_tracking.png`,
  `sensing_current_balance.png`, `soc_sop.png`, `vehicle.png`, `readback_vs_ch1.png`.
  출력 폴더에 `runs_overview.csv`, `runs_overview.json`.
- 콘솔: `<run>: OK; RMSE x.xxx A; outputs in ...`, `Overview: ...\runs_overview.csv`.

### D-5. 여러 SOC run 비교 (T3)

```powershell
$RUNS = Get-ChildItem .\.local\battery-bench -Directory | Sort-Object Name | Select-Object -Last 4 | ForEach-Object { $_.FullName }
$RUNS
& $PY -B bench/battery/analyze_bench_run.py @RUNS --output-dir .\.local\battery-analysis\lab_compare
```

- `lab_compare\runs_overview.csv`: run별 초기/최종 SOC, 이어짐 여부(`continuity`), 설정 그룹, RMSE 등.
- `-Last 4`는 비교할 run 수에 맞게 바꿉니다. 각 run의 `soc_sop.png`로 SOC와 SOP/추진 비율 변화를 비교합니다.

### D-6. 보고서용 보존 (T3)

```powershell
$DEST = "$env:USERPROFILE\Desktop\APS380-main\artifacts\$(Get-Date -Format yyyy-MM-dd)_lab"
New-Item -ItemType Directory -Path $DEST
Copy-Item -Recurse $RUN $DEST
Copy-Item -Recurse .\.local\battery-analysis\lab_compare $DEST
```

- 원본 `.local`은 그대로 두고 복사본을 보존합니다. 보존할 것: run 폴더 전체(특히 `config.json`,
  `control.jsonl`, `esp32\raw.log`, `telemetry\received.jsonl`), 분석 폴더(`report.md`, `summary.json`, PNG,
  `runs_overview.csv`), 실험 노트, A-2 해시.
- `New-Item`이 "이미 존재"로 실패하면 다른 이름을 쓰세요(덮어쓰지 않기).

---

## E. 실물 하드웨어에서 쓰면 안 되는 것 (Mock 전용)

| 옵션/명령 | 이유 | 하드웨어에서 |
|---|---|---|
| `--temperature-sop-candidate`, `--candidate-cell-resistance-ohm` | 문헌 기반 후보, EVE 미검증 | 거부됨 |
| `--mock-temperature-C`, 콘솔 `MOCK TEMP ...` | 주입 온도(시뮬레이션) | 거부됨 / `Unknown` |
| `--charge-sop`, `--charge-sop-config` | 충전 쪽 SOP 후보, 검토 전 | 거부됨 |
| `--device mock`, 콘솔 `PSU ON/OFF`, `CELL ON/OFF` | MockBench 전용 | 하드웨어에서는 `Unknown` |
| `--torcs ai`, `--torcs-profile-dir`, 시험용 드라이버 DLL 교체 | AI/시험 주행용 | 사용하지 말 것 (A-2로 원래 DLL 확인) |
| `bench/battery/replay_run.py` | 기록 재생(측정 아님) | 실험 데이터와 섞지 말 것 |

**충전 SOP 없이 하드웨어에서 회생은 이렇게 동작합니다:**
- 가속 페달을 떼거나 브레이크를 밟으면 TORCS가 회생 출력을 만들고, bench는 그만큼 충전 전류를 요청합니다
  (r = 0.27에서 최대 약 +0.96 A). 요청은 `--charge-max-A`(위 명령은 1 A, 기본값 0.5 A)로 잘립니다.
- TORCS는 이 잘림을 모릅니다(충전 쪽 피드백 없음). SOC 0.90–0.98에서는 회생이 SOC 감소 구간으로 줄어듭니다
  (Unified SOC면 셀 SOC 기준).
- SOC가 높으면(약 0.8 이상) 회생 중 셀 전압이 4.18 V를 넘어 `CELL_OVERVOLTAGE`로 SAFE_HOLD가 되거나 PSU
  전압 한도에 막힐 수 있습니다. **회생을 많이 쓰는 시험은 SOC 약 75 % 이하에서 시작**하세요.

---

## F. 문제 해결

| 증상 | 확인할 것 |
|---|---|
| 잘못된 COM 포트 / `Serial error` / `could not open port` | A-4로 다시 확인, `$ESP`/`$LOAD` 재설정. 다른 프로그램(ESP32 모니터, 시리얼 터미널)이 포트를 잡고 있지 않은지 |
| ESP32 데이터 없음 (`WARNING: no ESP32 DATA on COMx within 3 s`, `waiting for DATA`) | USB 재연결 또는 보드 EN/RST, B-3으로 단독 확인. 데이터가 올 때까지 `ARM`이 거부됨 |
| ESP32 포트가 COM10 | 모니터/bench가 거부. 장치 관리자에서 포트 번호 변경(팀 결정) |
| BK8500 응답 없음 (시작 시 Python 오류) | 전원, 어댑터, 포트, 전면 패널 baud = `--eload-baud`(38400), 주소 0 |
| baud 불일치 / readback 거부 | `--eload-readback-hz`는 `--command-hz 20`이면 38400 baud가 필요(9600이면 시작 전에 거부). BK8500 패널 설정과 일치시킴 |
| readback `STOPPED` | 제어에는 영향 없음. 이유(`query timed out` 등)와 `max query`를 기록. 필요하면 다음 run에서 `--eload-readback-hz` 생략 |
| TORCS 연결 안 됨 (`NO TELEMETRY`, HUD에 LIVE 없음) | Practice 레이스를 시작했는지, 다른 TORCS 창이 없는지, `torcs.log` 확인 |
| 피드백 오류 `Native mock power feedback unavailable` (`STATUS` 끝) | 런타임 `simuv2.dll` 확인(A-2) |
| 오래된 `simuv2.dll` 의심 | A-2의 해시와 시간 비교. 다르면 실험 중단 후 확인 |
| GUI 값이 비어 있음 / `NO RUN CONFIG` / `STALE` | bench가 실행 중이고 run 폴더가 생겼는지. 대시보드는 가장 최근 run을 봄. `--from-start`로 다시 실행 |
| 온도 `NOT AVAILABLE` | 정상(RTD 비활성). 문제 아님 |
| `SAFE_HOLD` | 콘솔의 `FAULT ...` 코드 확인(예: `CELL_UNDERVOLTAGE`, `ESP32_STALE`, `KCL_MISMATCH`). ESP32가 살아 있으면 D-1로 종료, 끊겼으면 D-2 |
| `FAULT_STALE` / `FAULT_INVALID` (추진력 0) | 원인 확인 후 `RESET POWER`. TORCS 일시정지나 창 끌기로도 생김 → 주행 중 일시정지 금지 |
| 초기 SOC가 이상함 | `config.json`의 `feedback.soc_init` 확인. `OCV CHECK`로 비교. 휴지 후 `--initial-ocv-V`로 새로 시작(자동 보정 없음) |
| `--continue-from` 거부 | 직전 run이 정상 종료(OFF)가 아니었거나 설정이 다름. 메시지에 이유가 나옴 |
| 로그 파일이 없음 | `Output:` 줄의 폴더 확인. `telemetry\live_profile.csv` 등 보고서는 종료 시 작성 → 강제 종료면 없을 수 있음(`received.jsonl`은 있음) |
