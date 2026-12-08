# Windows Task Manager Clone







`taskmgr.py`는 **Python**, **Tkinter**, **`psutil`**, 그리고 **Win32 네이티브 API(`ctypes`)**를 기반으로 구현된 경량 Windows 작업 관리자 클론입니다.  
백그라운드 스레드 기반의 비동기 데이터 수집과 **차분(Diff) 기반 UI 부분 갱신**을 통해 렉을 최소화했으며, Windows 11의 **효율성 모드(EcoQoS)** 및 **PDH 카운터 기반 GPU 모니터링**을 지원합니다.

> [!NOTE]
> 이 프로젝트는 **Anthropic Claude**를 활용한 AI 페어 프로그래밍으로 설계 및 구현되었습니다.

---

## 핵심 아키텍처 및 최적화

- **비동기 수집 / UI 스레드 분리**: 데몬 스레드(`collect_loop`)에서 시스템 메트릭을 주기적으로 스냅샷으로 수집하고, 메인 스레드는 `400ms` 주기의 `poll()` 루프로 변경 여부(`snap_ver`)만 확인해 반영합니다.
- **Diff 기반 `Treeview` 부분 갱신**: 이전 프레임의 행 상태(`self.shown`)와 비교해 값이 바뀐 셀·태그만 `tree.item()`으로 갱신하고, 정렬 순서가 달라졌을 때만 `tree.set_children()`을 일괄 호출해 렌더링 부하를 줄였습니다.
- **메타데이터 조회 버짓 제한**: 사용자 계정, 실행 경로(`exe`), `EcoQoS` 상태 등 비용이 큰 조회는 한 사이클당 최대 `40`개 프로세스로 제한(`budget = 40`)해 초기 구동 스파이크를 방지합니다.
- **자동 절전 렌더링**: 창이 최소화(`iconic`)되거나 비활성 탭에 머무를 경우 데이터 수집 및 `Graph` 캔버스 그리기를 자동으로 일시 중단합니다.

## 주요 기능

### 1. 프로세스 관리 (`프로세스` 탭)
- **실시간 메트릭**: `이름`, `PID`, `상태`, `CPU` (논리 코어 수 기준 정규화), `메모리` (RSS), `디스크` (Read/Write `MB/s`), `GPU` (`%`), `사용자`
- **필터링 & 정렬**: 이름 또는 `PID` 기반 실시간 검색, 컬럼 헤더 클릭 정렬 지원
- **시각적 상태 하이라이트**:
  - CPU `> 10%`: 연한 노랑 (`#fff4ce`)
  - CPU `> 30%`: 주황 (`#ffd9b3`)
  - **효율성 모드 활성**: 초록 텍스트 (`#0a7d33`)
- **업데이트 주기 제어**: `빠르게 (1초)` / `보통 (2초)` / `느리게 (4초)` 및 **일시 정지/계속**

### 2. Win32 프로세스 제어 & 효율성 모드 (`EcoQoS`)
- **효율성 모드 (EcoQoS)**: `kernel32.dll`의 `SetProcessInformation` (`PROCESS_POWER_THROTTLING_STATE`, `ControlMask=1`, `StateMask=1`) 및 `IDLE_PRIORITY_CLASS` 우선순위 조정을 결합해 백그라운드 앱 전력을 제한합니다.
- **프로세스 종료**: 단일 프로세스 종료 (`Delete` 키) 및 하위 자식 프로세스를 포함한 **프로세스 트리 끝내기**
- **실행 상태 & 우선순위**: `suspend()` / `resume()`, 5단계 우선순위(`높음` ~ `낮음`) 설정
- **시스템 연동**: `explorer /select,`를 통한 실행 파일 위치 열기, `ShellExecuteW("runas")` 기반 **관리자 권한으로 다시 실행**

### 3. 실시간 성능 모니터링 (`성능` 탭)
- **60-샘플(`HIST = 60`) 시계열 그래프**: `CPU`, `메모리`, `디스크`, `네트워크`, `GPU` 사용 추이 시각화
- **GPU 엔진 집계**: Windows PDH(`pdh.dll`)의 `\GPU Engine(*)\Utilization Percentage` 카운터를 파싱해 PID별·어댑터(`luid`)별 최대 엔진 점유율을 계산합니다.
- **시스템 정보 패널**: 가동 시간, 물리/논리 코어 수, 실행 중인 프로세스 수, OS 빌드 버전, 관리자 권한 여부 표시

## 기술 스택 및 환경

| 구분 | 상세 사양 |
| :--- | :--- |
| **언어 / 런타임** | `Python 3.8+` (표준 라이브러리 `tkinter`, `ctypes`, `winreg`, `threading`) |
| **서드파티 패키지** | `psutil` |
| **네이티브 Win32 API** | `kernel32.dll` (EcoQoS), `shell32.dll` (UAC), `pdh.dll` (GPU 카운터), `Win32_VideoController` (CIM) |
| **대상 OS** | `Windows 10` / `Windows 11` (Linux / macOS 미지원) |
| **패키징 / CI** | `PyInstaller` (`--onefile --noconsole`), GitHub Actions (`windows-latest`) |

## 설치 및 실행

```bash
# 1. 저장소 클론
git clone https://github.com/hyedol2/taskmgr.git
cd taskmgr

# 2. 의존성 설치
pip install psutil

# 3. 실행
python taskmgr.py
```

## EXE 빌드 방법

### 로컬 Windows 환경에서 직접 빌드
```bash
pip install pyinstaller
pyinstaller --onefile --noconsole taskmgr.py
```
빌드가 완료되면 `dist/taskmgr.exe` 단일 실행 파일이 생성됩니다.

| PyInstaller 옵션 | 설명 |
| :--- | :--- |
| `--onefile` | Python 런타임과 `psutil`을 단일 `.exe` 파일로 번들링 |
| `--noconsole` | GUI 실행 시 백그라운드 콘솔 창 숨김 |
| `--uac-admin` | 실행 시 관리자 권한(UAC) 자동 요청 *(선택)* |

### GitHub Actions 자동 빌드
`.github/workflows/build.yml`이 포함되어 있어 `main` 브랜치 푸시 또는 **Actions** 탭의 `workflow_dispatch` 수동 실행 시 `windows-latest` 러너에서 자동으로 `taskmgr.exe`를 빌드해 **Artifacts**로 제공합니다. (`v*` 태그 푸시 시 **GitHub Release**에도 자동 첨부됩니다.)

## 참고 사항

- 보호된 시스템 프로세스나 타 사용자 프로세스에 대한 **작업 끝내기**, **일시 중단**, **효율성 모드** 제어에는 관리자 권한이 필요합니다.
- 일부 가상화 환경이나 드라이버 구성에 따라 PDH GPU 카운터가 노출되지 않는 경우 GPU 항목이 `N/A` 또는 `-`로 표시될 수 있습니다.

## 크레딧

- **Author**: `hyedol2`  
- **AI Pair Programmer**: **Claude (Anthropic)**