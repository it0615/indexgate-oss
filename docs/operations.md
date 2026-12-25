# 단일 호스트 운영

## 설치 전 확인

```sh
python3 -c "import sqlite3, sys; c=sqlite3.connect(':memory:'); c.execute('create virtual table v using fts5(t)'); print(sys.version.split()[0], sqlite3.sqlite_version)"
```

Python 3.11 이상과 FTS5가 필요하다. 로컬 디스크에 상태 디렉터리를 두고 전용 OS 계정으로 접근을 제한한다. 검색 데이터와 기록은 이 디렉터리 밖에 따로 전송하지 않는다. 설명서 본문이 민감하면 백업에도 동일한 접근 제한을 적용한다. NFS·공유 네트워크 파일시스템에는 이 릴리스의 잠금 보장을 적용하지 않는다.

소스 배포본은 압축 해제 후 저장소 루트에서 `python3 -m indexgate`로 실행할 수 있다. 미리 만든 wheel을 별도 환경에 설치할 때는 다음과 같이 다운로드를 차단한다. wheel만 설치한 경우 데모 데이터와 벤치마크 스크립트는 소스 번들에서 함께 반입한다.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --no-index --no-deps /path/to/indexgate-0.2.0.dev0-py3-none-any.whl
.venv/bin/python -m indexgate --help
```

## Docker로 격리하기

인터넷 연결이 가능한 스테이징 장비에서 대상 CPU 아키텍처에 맞는 이미지를 빌드한다. 폐쇄망으로 옮길 때는 이미지 아카이브와 SHA-256을 함께 전달해 전송 전후 값이 같은지 확인한다. 상태 디렉터리, 모델, 비밀키를 이미지에 넣지 않는다.

```sh
docker build -t indexgate:0.2.0.dev0 .
docker save indexgate:0.2.0.dev0 -o indexgate-0.2.0.dev0-image.tar
# 대상 장비에서 아카이브를 검증한 뒤
docker load -i indexgate-0.2.0.dev0-image.tar
docker compose run --rm indexgate init --suite /fixtures/queries.jsonl
docker compose up -d --no-build
docker compose run --rm indexgate status
```

초기화 다음에는 README의 기준 인덱스 build/evaluate/promote 순서를 같은 Compose 서비스의 CLI로 실행한다. `/readyz`가 성공할 때부터 검색 요청을 보낸다. 이미지를 가져오는 단계와 모델·외부 서비스 없이 실행하는 단계는 구분한다. 데모 컨테이너에서 공용망으로 관리자 경로를 제공하지 않는다.

## 버전 전환과 복구

1. `status`로 활성 ID와 세대를 기록한다. 새 문서로 `build`하고 후보 ID를 보관한다.
2. `evaluate` 결과에서 후보·기준 ID, 두 지표, 질의별 누락과 낮은 순위를 점검한다. 평균값이 허용 범위 안이어도 중요한 질문이 실패하면 운영자가 승격하지 않을 수 있다.
3. 확인한 보고서와 세대를 `promote`에 전달한다. 충돌이 있으면 `status`·`history`를 확인하고 최신 버전에 대해 다시 평가한다. 경쟁을 해결하려고 세대 번호만 바꿔 재제출하지 않는다.
4. 운영 중 결과가 나빠지면 현재 세대로 `rollback`을 요청한다. `history`에서 복구된 ID를 확인하고 문제 질의의 상위 ID를 다시 조회한다. 품질 거절과 무결성 오류는 기록을 유지한 채 실패한다.
5. 분석기를 바꿀 때도 같은 순서를 따른다. `build --analyzer hangul-bigram`으로 후보를 만들고 `compare`로 나빠진 질의를 먼저 본다. 같은 상태를 읽는 모든 프로그램을 새 버전으로 올린 뒤 승격한다. v0.1.0은 이 색인이 활성화되면 준비 확인에는 성공하지만 검색은 `integrity_error`로 거절한다.
6. DB와 인덱스를 백업할 때는 이 프로젝트의 쓰기 작업을 종료한 뒤 상태 디렉터리 전체를 동일 시점에 보관한다. 이전 인덱스 파일을 개별 삭제하면 원복이 불가능해질 수 있다. 이 버전에는 자동 정리 및 장비 간 일관된 온라인 백업이 없다.

## 장애를 구분하는 방법

| 현상 | 확인할 항목 |
| --- | --- |
| 생존 성공, 준비 실패 | 최초 기준 인덱스 미승격 또는 활성 파일 부재·손상 여부 |
| 후보 계산 성공, 승격 실패 | 보고서의 절대·상대 품질 판정, 기준 세대와 현재 세대, 파일 무결성 |
| 같은 문서를 다른 장비에서 빌드했는데 ID가 다름 | SQLite 버전과 토큰화·스키마 등 해시에 포함되는 조건 |
| 검색 지연이 문서 크기와 함께 늘어남 | 파일 무결성 읽기와 실제 FTS 질의의 합계. 현장 데이터 크기로 재측정 |
