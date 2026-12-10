# B200 실황 모니터

여럿이 함께 쓰는 쿠버네티스 GPU 클러스터(NVIDIA B200)의 점유 현황을 **TV 편성표처럼** 보여 주는 웹 패널입니다.
누가 GPU를 몇 장, 언제까지 쓰는지 한눈에 볼 수 있고, Slack으로 종료 시각 입력을 안내하거나 빈 GPU를 알려 줍니다.

> A web dashboard that shows who is using the GPUs of a shared Kubernetes cluster as a TV-guide style timeline,
> built on Grafana/Prometheus (DCGM + kube-state-metrics), with optional Slack notifications. UI in Korean/English.

## 기능

- **GPU 편성표** — 지금 GPU를 쓰는 파드를 job 단위로 묶어 "지금부터 8시간" 타임라인으로 표시. 종료 예정 시각은 job 이름을 눌러 프리셋(+30m/+1h/…)으로 입력합니다. 입력하지 않은 job은 점선으로 표시됩니다.
  - job 이름 = 파드 이름에서 랜덤 접미사를 뗀 것. 인덱스(`-0`, `-1`…)만 다른 파드는 한 job으로 합칩니다.
  - 유저명 = job 이름의 첫 토큰 (`alice-train-3` → `alice`).
- **상단 바** — 사용자별 GPU 점유(사람마다 겹치지 않는 색)와 CPU 쿼터 사용량.
- **경고 표시** — GPU 사용률이 낮은 job(빨간 빗금), GPU 메모리를 적게 쓰는 job(노란 빗금), 업무 시간에 한 사람이 GPU를 너무 많이 쓰는 경우.
- **대기 목록** — Pending 파드, suspended 상태의 Job, CronJob을 오래 기다린 순서로 표시.
- **Notebook 종료 권고** — 노트북은 켜져 있지만 최근 N시간 동안 같은 유저의 GPU 작업이 없는 사용자.
- **사용량 랭킹** — 어제 / 지난 7일 / 역대(Prometheus에 남은 기간) 사용자별 GPU·시간, 비용 환산, 평균 사용률. 사용량을 과자·학식·전자제품 개수로 바꿔 보여 주는 전광판과 계산기도 있습니다.
- **채팅창**, 한/영 전환, 다크/라이트 테마, 기간별 사용 이력 맵(`/gpu/map`).
- **Slack (선택)**
  - `/userset <닉네임>` — 내 Slack 계정과 클러스터 유저명 연결 (여러 개는 공백 구분, `clear`로 삭제)
  - 종료 시각이 없는 새 job이 생기면 주인에게 DM (5·10·30·60분, 이후 1시간마다. 사용자별로 한 통에 모아서 보냄)
  - `/gpualert` — GPU가 몇 분 넘게 비어 있으면 DM (켜기/끄기 토글)
- **AI 에이전트용 API** — 페이지에 사람 눈에는 안 보이는 안내문이 있어, AI가 페이지를 읽으면 아래 API를 바로 찾아 쓸 수 있습니다.

## 필요한 것

- Python 3.10+
- Prometheus 데이터소스가 연결된 Grafana 계정 (Grafana의 datasource proxy로 PromQL을 실행합니다)
- 그 Prometheus에 들어 있어야 하는 메트릭
  - DCGM exporter: `DCGM_FI_DEV_FB_USED`, `DCGM_FI_PROF_GR_ENGINE_ACTIVE` (라벨 `namespace`, `pod`, `Hostname`)
  - kube-state-metrics: `kube_pod_start_time`, `kube_pod_created`, `kube_pod_status_phase`, `kube_pod_container_status_running`, `kube_pod_container_resource_requests/limits`, `kube_job_created`, `kube_job_status_suspended`, `kube_cronjob_next_schedule_time`
  - 플랫폼 전용 메트릭 (없으면 해당 기능만 비어 보임)
    - `k8s_gpu_memory_quota_limit` — namespace의 GPU 메모리 쿼터. B200 1장 = 180GiB로 나눠 전체 GPU 수를 구합니다.
    - `pod_meta{name, pod_type}` — 파드 종류(`TrainJob` / `KServe` / `Notebook` / `none`)

다른 클러스터에서 쓰려면 이 두 메트릭에 해당하는 쿼리를 `gpu_panel.py`의 `fetch_cluster`, `fetch_cpu`, `fetch_notebook_advice`에서 바꿔 주세요.

## 설치 및 실행

```bash
git clone <this repo> && cd b200-monitor
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 값 채우기
python app.py          # http://localhost:5000/gpu/
```

필수 설정은 `GRAFANA_BASE`, `GRAFANA_USER`, `GRAFANA_PASS`, `GPU_PROM_UID`, `GPU_PANEL_PASSWORD`입니다. 하나라도 비어 있으면 패널이 켜지지 않습니다(로그에 경고). 전체 항목과 기본값은 [.env.example](.env.example)에 있습니다.

운영할 때는 리버스 프록시(nginx 등) 뒤에 HTTPS로 두세요. 프록시가 `X-Forwarded-Proto: https`를 넘기면 로그인 쿠키에 `Secure`가 붙습니다.

### Slack 앱 설정 (선택)

1. Slack 앱을 만들고 Bot Token scope `chat:write`, `im:write`를 추가 → `SLACK_BOT_TOKEN`
2. Basic Information의 Signing Secret → `SLACK_SIGNING_SECRET` (없으면 `/slack/*` 요청은 모두 403)
3. 슬래시 커맨드 두 개 생성
   - `/userset` → `https://<호스트>/slack/userset`
   - `/gpualert` → `https://<호스트>/slack/gpualert`
4. `GPU_PANEL_URL`에 DM에 넣을 패널 주소 입력

## 로그인과 데이터

- 처음 한 번 `GPU_PANEL_PASSWORD`를 입력하면 쿠키(약 400일)로 로그인이 유지됩니다. 로그인 실패는 10분에 10회로 제한됩니다.
- 상태는 `data/`(또는 `GPU_DATA_DIR`)에 JSON으로 저장됩니다: 종료 시각 `gpu_state.json`, 메모 `gpu_memo.json`, 채팅 `gpu_chat.json`, Slack 매핑 `gpu_users.json`, 알림 설정 `gpu_alerts.json`, 쿠키 서명 키 `gpu_secret`.
  - 저장할 때마다 fsync하고 직전 본을 `.bak`으로 남깁니다. 파일이 깨지면 `.bak`에서 복구합니다.
  - 하루 한 번 `data/backups/YYYY-MM-DD/`에 복사합니다(14일 보관).
  - **테스트할 때는 `GPU_DATA_DIR`로 다른 폴더를 지정**해서 운영 데이터를 건드리지 마세요.

## AI용 종료 시각 API

```http
GET  /gpu/api/ai?auth=<패널 암호>                 # 현재 job 목록
POST /gpu/api/ai   Content-Type: application/json
{"auth": "<패널 암호>", "tasks": [{"alice-train": "2h"}, {"bob-eval": "2026-10-30 18:00"}]}
```

- 시간 형식: `2h`, `90m`, `1d12h`(지금부터), `YYYY-MM-DD HH:MM`(KST), 에포크 초, `null`(해제)
- 작업 이름은 다른 job과 구별되는 일부만 써도 됩니다. 여러 개가 일치하면 후보 목록을 돌려줍니다.
- 인증 실패는 10분에 10회로 제한됩니다.

## 다른 Flask 앱에 붙이기

```python
import gpu_panel          # load_dotenv() 이후에 import
gpu_panel.init_app(app)   # /gpu/ Blueprint 등록 + 폴링/랭킹 스레드 시작
```

## 파일 구조

```
app.py              단독 실행용 Flask 앱 (+ Slack 슬래시 커맨드)
gpu_panel.py        백엔드: Prometheus 조회, job 묶기, 랭킹, Slack DM, API
static/gpu.html     메인 화면 (ko/en)
static/gpu_login.html
static/gpu_map.html 기간별 사용 이력 맵
.env.example        설정 예시
```

## 만든 사람

- [r3coder](https://github.com/r3coder)
- 설계와 구현은 Anthropic의 [Claude Code](https://claude.com/claude-code)(Claude)와 함께 작업했습니다.

## 라이선스

[MIT](LICENSE)
