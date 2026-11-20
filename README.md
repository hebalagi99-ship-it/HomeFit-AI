# HomeFit AI

SSAFY AI 코어 프로젝트 3회차 개인 과제입니다. 집에서 운동하거나 동네에서 달리는 사용자가 채팅으로 운동과 식단을 계획하고, 주간 플래너에서 일정을 관리할 수 있습니다. Agent는 보유 장비, 운동 시간, 코스, 예보 등을 확인하고 조건을 충족하기 어려우면 가능한 대안을 제안합니다.

**개발 환경** Python 3.11, FastAPI, LangGraph, LangChain, SQLite, HTML·CSS·JavaScript

## 실행 방법

Windows Git Bash에서 프로젝트 루트로 이동합니다. Python 3.11로 가상환경을 만들고 의존성을 설치합니다. 이미 구성한 `.venv`가 있다면 설치 단계부터 진행합니다.

```bash
python -m venv .venv
./.venv/Scripts/python.exe -m pip install -r requirements.txt
```

프로젝트 루트에 `.env`를 만들고 [API 키 발급과 설정](#api-키-발급과-설정)에 따라 값을 입력합니다. 서버는 처음 실행할 때 `homefit.sqlite3`를 생성합니다.

```bash
./.venv/Scripts/python.exe -m uvicorn backend.main:app --reload
```

- [HomeFit AI 웹 화면](http://127.0.0.1:8000/)
- [FastAPI 문서](http://127.0.0.1:8000/docs)

## API 키 발급과 설정

```dotenv
GMS_API_KEY=
GMS_BASE_URL=https://gms.ssafy.io/gmsapi/api.openai.com/v1
GMS_MODEL=
KAKAO_REST_API_KEY=
KAKAO_JAVASCRIPT_KEY=
MFDS_SERVICE_KEY=
```

1. **SSAFY GMS**에서 프로젝트용 키를 발급받습니다. 제공된 OpenAI 호환 기본 주소와 사용 가능한 모델 ID를 확인해 설정합니다. 코드가 Responses API 경로를 추가하므로 기본 주소는 `/v1`까지 입력합니다. 할당된 크레딧과 모델 사용 가능 여부는 본인의 GMS 계정에서 확인합니다. [SSAFY GMS](https://gms.ssafy.io/)
2. **Kakao Developers**에서 앱을 생성하고 카카오맵 API를 활성화합니다. 장소·도보 경로 조회에는 REST API 키를, 지도 표시에 JavaScript 키를 사용합니다. 해당 JavaScript 키의 **JavaScript SDK 도메인**에 실제 접속할 주소인 `http://127.0.0.1:8000`을 등록합니다. [카카오맵 설정 안내](https://developers.kakao.com/docs/ko/kakaomap/common)
3. **공공데이터포털**에서 식품의약품안전처 식품영양성분DB정보 API의 **활용신청**을 완료한 뒤, 발급받은 일반 인증키를 `MFDS_SERVICE_KEY`에 입력합니다. [식품영양성분 DB 활용 신청](https://www.data.go.kr/data/15127578/openapi.do)

wger의 공개 운동 조회와 Open-Meteo의 무료 예보 조회에는 인증키가 필요하지 않습니다. GMS, Kakao REST, 식약처 키는 서버에서 사용합니다. Kakao JavaScript 키는 등록한 웹 주소에서 지도를 초기화하는 데 사용합니다.

### 제출 전 키 확인

`.gitignore`가 `.env`, `.env.*`와 로컬 SQLite 파일을 제외합니다. `.env.example`은 실제 값 없이 변수 이름만 담는 경우에 사용할 수 있습니다. Git 제출 저장소에서 다음 두 명령으로 적용 규칙과 추적 여부를 확인할 수 있습니다.

```bash
git check-ignore -v -- .env
git ls-files -- .env
```

첫 명령으로 제외 규칙을 확인하고, 둘째 명령의 출력이 비어 있는지 확인합니다. 이미 추적한 파일에는 제외 규칙이 소급 적용되지 않습니다. 폴더를 직접 압축할 때는 압축 파일 목록에서도 `.env`와 로컬 DB를 확인합니다. [Git ignore 공식 문서](https://git-scm.com/docs/gitignore)

## 기능

### 필수 기능 F3001~F3019

| 요구사항 | HomeFit AI 기능 |
| --- | --- |
| F3001~F3004 · Tool | wger 운동 검색과 상세 조회, Open-Meteo 날씨 조회, Kakao 장소 검색과 도보 경로, 식약처 영양성분 조회를 구조화된 Tool로 호출합니다. 조회 실패에는 오류 코드와 안내를 반환합니다. |
| F3005~F3011 · 메인 Agent | 복합·조건부 요청을 분류하고 목표 부위, 개인 설정, 보유 장비, 운동 시간 등을 적용합니다. 운동 후보의 장비와 설명을 검증해 세트·휴식 시간이 있는 홈트 체크리스트를 만듭니다. 러닝은 사용자가 정한 코스의 거리와 페이스로 예상 시간을 계산하고, 날씨 조건이 맞지 않으면 실내 대안을 탐색합니다. 재탐색은 최대 3회이며, 세션 Memory로 후속 요청의 변경 조건을 적용합니다. |
| F3012~F3014 · 로깅 | 단계, Tool 요청과 응답, 소요 시간, 판단, 재계획을 별도 로깅 Agent가 SQLite에 저장합니다. 실행 로그 화면에서 세션별 목록·상세를 조회하고 삭제할 수 있습니다. |
| F3015~F3016 · 플래너 | 주간 운동과 식단을 자동 저장합니다. 시각 미정 초안은 플래너에서 시간을 정합니다. 조회·수정·삭제, 일정 겹침 안내, 운동 체크리스트 완료 표시를 지원합니다. |
| F3017~F3019 · 서비스 화면 | FastAPI가 대화·계획·로그 API를 제공합니다. 웹 화면은 응답, 처리 상태, 주요 오류를 표시하며, 실행 상세를 펼치면 단계와 Tool 호출 및 재계획 지점을 볼 수 있습니다. |

식단은 식품의 영양성분 조회, 분량 환산, 하루 한 끼부터 세 끼까지의 추천과 메뉴 교체를 지원합니다. 추천 이력을 참고해 동일 메뉴와 주재료의 반복을 줄입니다. 운동 소모량과 영양성분은 참고용 추정치입니다.

### 심화 기능 F3020~F3023

심화 과제는 선택하지 않았습니다. 이상 징후 판단, Planner·Worker 분리, RAG 검색, Google Calendar 연동은 셀프체크리스트에서 해당없음으로 기록했습니다.

### 사용 예시

- “내일 오후 6시에 덤벨로 20분 하체 운동을 짜줘.”
- “내일 저녁 40분 러닝을 하고 싶어. 비가 오면 실내 운동으로 바꿔줘.”
- “내일 점심과 저녁을 추천해 줘. 저녁은 단백질 중심으로 짜줘.”

러닝을 시연할 때는 먼저 **동네 러닝 코스**에서 출발점과 반환점을 저장합니다. 운동과 식단은 **주간 플래너**, 요청 이력은 **실행 로그**에서 확인합니다.

## 외부 API 출처와 이용 조건

| 제공처 | 사용 범위와 이용 조건 | 공식 자료 |
| --- | --- | --- |
| wger | 공개 운동 후보와 운동 상세를 조회합니다. 공개 조회는 인증 없이 호출할 수 있으며, 운동 데이터의 출처와 항목별 Creative Commons 조건을 확인합니다. | [REST API](https://wger.readthedocs.io/en/latest/api/api.html) · [데이터 라이선스](https://github.com/wger-project/wger#license) |
| Open-Meteo | 시간대별 강수·기온·풍속 예보를 조회합니다. 무료 API는 비상업 이용 및 하루 10,000회 한도이며, 데이터는 CC BY 4.0에 따라 출처를 표시합니다. | [예보 문서](https://open-meteo.com/en/docs) · [이용 조건](https://open-meteo.com/en/terms) |
| Kakao Maps | 장소 검색, 왕복 거리 계산용 도보 경로, 지도를 사용합니다. 무료 쿼터 적용 앱의 일간 한도는 키워드 검색 100,000건, 도보 경로 1,000건, 지도 Web SDK 300,000건입니다. 계정의 첫 카카오맵 활성화 앱 조건과 등록 도메인을 확인합니다. | [카카오맵 이용 정책](https://developers.kakao.com/docs/ko/kakaomap/common) · [공식 쿼터](https://developers.kakao.com/docs/ko/getting-started/quota) |
| 식품의약품안전처 | 식품영양성분DB정보의 식품명, 기준량, 열량과 주요 영양성분을 사용합니다. 공공데이터포털에서 무료로 제공하며 개발계정 신청 가능 트래픽은 10,000건으로 안내합니다. 이용허락범위 제한이 없습니다. | [공공데이터포털 API 상세](https://www.data.go.kr/data/15127578/openapi.do) |

## 코드와 검증 자료

| 경로 | 역할 |
| --- | --- |
| `backend/main.py`, `backend/api/` | FastAPI 실행 진입점과 대화·플래너·설정·로그 API |
| `backend/agent/`, `backend/domain/` | LangGraph 흐름, 세션 조건, 추천·판단·재계획, 로깅과 계산 규칙 |
| `backend/tools/`, `backend/data/` | 외부 API 호출과 응답 정규화, 확인된 식품 기준 자료 |
| `backend/db.py` | 프로필, 코스, 일정, 추천 이력, 실행 로그 SQLite 저장 |
| `frontend/`, `tests/` | 브라우저 화면과 검증 코드 |

```bash
./.venv/Scripts/python.exe -m unittest discover -s tests -v
```

## 최종 제출 산출물

| 번호 | 산출물 | 확인 위치 |
| --- | --- | --- |
| 1 | 요구사항 정의서 | [기획안 10장 · 공식 요구사항 대응](HomeFit%20AI%20프로젝트%20기획안%20v2.0.md#10-공식-요구사항-대응), [3장 · 도메인 조건과 대표 요청](HomeFit%20AI%20프로젝트%20기획안%20v2.0.md#3-사용자-조건과-대표-요청), [4장 · 기획 검증](HomeFit%20AI%20프로젝트%20기획안%20v2.0.md#4-외부-api-tool-명세와-실제-검증-결과) |
| 2 | Agent 설계 문서 | [기획안 5장 · 실행 흐름, 재계획, Memory, 로깅](HomeFit%20AI%20프로젝트%20기획안%20v2.0.md#5-ai-agent-설계) |
| 3 | Tool 정의서 | [기획안 4장 · Tool별 입출력, 실패 처리, 등록 방법](HomeFit%20AI%20프로젝트%20기획안%20v2.0.md#4-외부-api-tool-명세와-실제-검증-결과) |
| 4 | API 명세서 | [기획안 7장 · 경로와 요청·응답 예](HomeFit%20AI%20프로젝트%20기획안%20v2.0.md#7-데이터와-fastapi), [FastAPI 전체 요청·응답 스키마](openapi.json) |
| 5 | 검증 결과 | [캡처, 대표 시나리오, 실행 로그와 처리 시간](스크린샷/캡처%20목록.md) |
| 6 | 셀프 체크리스트 | [점검 결과와 증빙 파일명](셀프체크리스트.xlsx) |
| 7 | 구현 소스코드 | [백엔드](backend/), [프론트엔드](frontend/), [Tool 코드](backend/tools/), [테스트](tests/) |
| 8 | README | [프로젝트 개요와 실행·설정 방법](README.md) |

[구현 계획](HomeFit%20AI%20구현%20계획.md)에는 개발 순서와 단계별 검증 항목을 정리했습니다.
