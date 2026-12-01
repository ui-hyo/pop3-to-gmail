# pop3-to-gmail

POP3 메일함의 메일을 Gmail로 복사하고 Telegram으로 처리 건수와 상태를 알립니다. Python 패키지와 명령 이름은 `email2gmail`입니다. Gmail의 "다른 계정의 메일 확인" 기능이 [종료되는 것](https://support.google.com/mail/answer/16604719)을 대신하기 위해 직접 운영하는 도구입니다. Python 3.11 이상에서 Gmail REST API를 호출하며 Python 외부 패키지는 없습니다.

English: [README.md](README.md)

개인 프로젝트이며 작성자가 자기 메일함에 쓰고 있습니다. 있는 그대로 공개하며 지원을 보장하지 않습니다.

## 기본 동작

- 수집: 2분마다, 한 번에 신규 최대 25건 + 재시도 최대 25건
- Telegram: 처리 내역이 있으면 30분 간격 요약, 6시간 간격 heartbeat, 오류는 시간당 최대 1회
- 별도 watchdog: 5분마다 점검, 마지막 수집 성공이 15분 이상 지연되면 알림
- 처음에는 최근 30일분, 이후에는 새 UIDL을 날짜와 무관하게 수집
- 원본 서버의 메일 보존이 기본값입니다. 검증 후 서버 정리는 별도 옵션으로 활성화합니다.
- 첨부·본문·원본 헤더를 보존하고 추적용 헤더만 앞에 추가합니다. Message-ID가 없으면 결정적인 ID를 추가합니다. 스팸 판정은 Gmail에 맡기고 캘린더 초대 자동 등록은 비활성화합니다.
- Telegram에는 메일 제목·본문·첨부·자격 증명 없이 건수와 상태만 보냅니다.

## 필요한 것

- systemd 사용자 unit을 쓸 수 있는 Linux
- Python 3.11 이상
- Gmail API를 활성화한 Google Cloud 프로젝트와 Desktop OAuth 클라이언트
- TLS로 접속할 수 있는 POP3 서버(기본 포트 995)
- Telegram 봇 토큰과 알림을 받을 채팅의 숫자 ID

## 설치와 설정

1. 이 저장소를 `~/email2gmail`에 받습니다. 다른 경로를 쓰면 service unit 두 개의 `WorkingDirectory`를 고칩니다. 기존 설치는 [Gmail REST 전환 절차](docs/gmail-rest-cutover.md)를 따릅니다.
2. Google Cloud 프로젝트에서 Gmail API를 활성화하고 Desktop OAuth 클라이언트 JSON을 내려받습니다. 외부 앱은 게시 상태를 **In production**으로 바꾼 뒤 승인합니다. **Testing** 상태에서 Gmail 권한으로 발급한 refresh token은 7일 뒤 만료됩니다. 본인 계정 전용 Personal 모드 프로젝트는 앱 검증 없이 승인할 수 있습니다. [Google OAuth 토큰 만료](https://developers.google.com/identity/protocols/oauth2#expiration) · [Personal 모드 설정](https://support.google.com/cloud/answer/15544987)

   아래 명령이 표시하는 일회용 루프백 주소를 브라우저에서 열고 `gmail_account`로 설정할 계정에 `gmail.modify` 권한을 승인합니다.

   ```bash
   cd ~/email2gmail
   python3 -m email2gmail.oauth_login --client-secrets /path/to/desktop-client.json
   ```

   새 토큰으로 Gmail 프로필을 확인한 뒤 `~/.config/email2gmail/gmail-oauth.json`에 저장합니다. 설정에 `gmail_account`가 있으면 계정이 일치해야 합니다. 별도 설정 파일은 `--config PATH`로 지정하고, 인증 파일 경로를 바꾸려면 `--output PATH`와 `gmail_credentials_file`에 같은 경로를 지정합니다. 기존 인증 파일을 교체하려면 `--force`가 필요합니다. 로그인 중 목적 계정 또는 인증 파일이 바뀌면 게시를 중단하고 그 파일을 보존합니다. 원격 호스트에서 실행한다면 `--port PORT`를 지정하고 SSH로 해당 루프백 포트를 브라우저가 있는 머신에 전달합니다. [Google Desktop OAuth 설정](https://developers.google.com/identity/protocols/oauth2/native-app)

   이전 판에서 `gmail_credentials_file`을 생략하고 `~/.config/gws/credentials.json` 또는 `~/.config/google-oauth/credentials.json`을 사용했다면, 업그레이드할 때 기존 파일 경로를 설정에 명시하거나 파일을 새 기본 경로 `~/.config/email2gmail/gmail-oauth.json`으로 옮깁니다.
3. `config.example.toml`을 `~/.config/email2gmail/config.toml`에 복사해 계정, POP3 호스트, Telegram 채팅 ID, Gmail OAuth 파일 경로를 설정합니다. 실제 설정은 저장소 밖에 두고 파일 권한을 600으로 제한합니다.
4. 설정의 `credentials_file`(기본 `~/.config/email2gmail/secrets.env`)에 아래 세 값을 둡니다. 파일 권한은 600으로 제한합니다.

   ```
   EMAIL2GMAIL_POP_USER=you@example.com
   EMAIL2GMAIL_POP_PASSWORD=...
   EMAIL2GMAIL_TELEGRAM_TOKEN=...
   ```

   `EMAIL2GMAIL_POP_USER`는 설정의 `pop_account`와 같아야 합니다. `KEY=value`, `KEY: value` 형식을 모두 읽으며 셸을 실행하거나 변수 치환을 하지 않습니다. 같은 이름의 환경변수가 있으면 파일 값보다 우선합니다. Telegram 토큰을 다른 파일에 두려면 `telegram_file`을 따로 지정합니다.
5. Telegram 앱에서 봇과 대화를 열고 Start를 누릅니다. 알림은 설정의 `telegram_chat_id` 한 곳으로만 보냅니다.
6. 아래 명령으로 읽기 전용 점검 후 실행합니다.

```bash
cd ~/email2gmail
python3 -m email2gmail.cli probe
python3 -m email2gmail.cli once --max-messages 1
python3 -m email2gmail.cli once
python3 -m email2gmail.cli status
python3 -m email2gmail.cli health
```

`--config /absolute/path/config.toml`은 하위 명령 앞에 지정합니다. `initial_days=-1`은 초기 전체, `0`은 초기 목록을 건너뛰고 이후 수신분만 뜻합니다. 초기 범위는 첫 목록과 함께 DB에 고정하므로 나중에 이 값을 바꿔도 과거 제외 메일을 자동 재수집하지 않습니다.

자동 실행 설치:

```bash
mkdir -p ~/.config/systemd/user
cp systemd/email2gmail* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now email2gmail.timer email2gmail-watchdog.timer
loginctl enable-linger "$USER"
```

수집 unit은 Gmail OAuth 파일을 읽고 기본 `state_dir`에 씁니다. 다른 상태 디렉터리를 쓰면 `ReadWritePaths`를 수정합니다. `linger`를 켜면 로그아웃 후에도 사용자 서비스가 실행되고 재부팅 시 시작됩니다. 호스트 전원이 켜져 있고 네트워크가 연결되어 있어야 수집과 알림이 가능합니다. 호스트 전체 중단을 직접 통지하려면 별도 머신의 외부 감시가 필요합니다.

## 운영 명령

```bash
python3 -m email2gmail.cli status
python3 -m email2gmail.cli ignore <status에 표시된 ref>
systemctl --user list-timers 'email2gmail*'
journalctl --user -u email2gmail.service -n 30 --no-pager
python3 -m email2gmail.cli once --notify
systemctl --user stop email2gmail.timer email2gmail-watchdog.timer
```

타이머를 꺼도 이미 실행 중인 수집은 종료될 때까지 이어집니다. 서비스 강제 중단은 업로드 결과가 미확정인 상태를 만들 수 있으므로 정상 완료 후 중지하는 편이 좋습니다.

`status`에서 `blocked`로 표시된 메일을 운영자가 별도로 확인해 불필요한 메일로 판단했다면 `ignore`에 16자리 `ref`를 지정합니다. `blocked`는 원래 자동 재시도되지 않으며, 이 명령은 운영자 판단을 `ignored` 종료 상태로 기록해 해당 항목을 활성 오류 경고에서 제외합니다. 기존 오류 코드와 `ref`, 원본 서버의 메일, 로컬 spool은 감사·복구용으로 보존하며 Gmail 전송이나 외부 알림도 수행하지 않습니다. 전송 결과 재확인이 끝나지 않은 `gmail_search_limit`·`gmail_search_conflict`, `blocked`가 아닌 항목, 존재하지 않거나 잘못된 `ref`, 동시에 실행 중인 수집은 변경하지 않습니다.

검색 범위를 넘긴 `gmail_search_limit` 또는 사본을 특정할 수 없는 `gmail_search_conflict`로 보류된 메일은 운영자가 Gmail 실제 수신 여부를 확인한 뒤 `requeue`로 한 건씩 다시 처리할 수 있습니다. 먼저 읽기 전용 preview에서 건별 `ref`, 제안 동작과 `token`을 확인합니다.

```bash
python3 -m email2gmail.cli requeue
python3 -m email2gmail.cli requeue <ref> --token <token> --apply
```

검색으로 보류된 항목은 전송 0회이고 spool 해시·추적 정보가 확인되면 `prepared`로, 전송 이력이 있고 marker·fingerprint가 있으면 `importing`으로 돌아갑니다. 후자는 Gmail 조회만 재개합니다.

미도달이 의심되면 운영자가 대상 Gmail 계정의 전체 메일·스팸·휴지통에서 수신 여부를 확인합니다. `importing`에서 정확한 Message-ID 검색이 0건이고, 저장된 응답 ID가 있으면 직접 조회도 404인 상태가 6시간 이어져야 재전송 토큰이 나옵니다. 적용 시 수집 lock 안에서 계정·토큰·spool을 검증하고 같은 조회를 다시 합니다. 다음 수집도 응답 ID를 먼저 조회합니다. POST 직전 검색이 정확히 0건이어야 전송합니다. 첫 추적 헤더와 fingerprint가 맞으면 자기 사본을 `imported`로 복구합니다. 다른 사본의 내용까지 일치하면 `existing`, 양성 결과의 정체가 불분명하면 보류합니다.

정확 검색이 불가능한 `mid=NULL`이거나 저장된 응답 ID의 사본을 확인할 수 없는 전송 건은 운영자가 Gmail을 직접 확인한 후 다음 명령으로 추적을 종료할 수 있습니다. preview의 동작이 `ignored`인지 확인합니다. 원본과 spool은 보존되며 승인 내용은 `requeue_history`에 남습니다.

```bash
python3 -m email2gmail.cli requeue <ref> --gmail-reviewed
python3 -m email2gmail.cli requeue <ref> --gmail-reviewed --token <token> --apply
```

### 모니터링 연동

`health` 명령은 상태 DB를 읽기 전용으로 확인하고 두 사용자 타이머와 watchdog 실패 여부를 점검합니다. 전체 정상은 종료 코드 0, 이상은 1을 반환하며 JSON으로 `healthy`, `liveness_issues`, `queue_issues`, `scan_age_seconds`를 출력합니다. 메일 수집·삭제·Telegram 전송은 실행하지 않습니다.

- `liveness_issues`: 수집 성공이 `stale_seconds`(기본 15분) 이상 지연되거나, 타이머가 멈추거나, watchdog·수집·알림이 실패한 경우
- `queue_issues`: 미해결 개별 메일, 전송 결과 미확정, 서버 정리 오류

스팸/휴지통 또는 헤더 경계 불명확 때문에 원본을 정상 보존 중인 항목은 오류로 보지 않지만, Gmail 사본이 실제로 사라지면 확인이 필요한 상태로 표시합니다. 출력에는 고정 오류 코드와 건수만 있고 계정·메일 식별자·본문·API 오류 원문은 없습니다. 종료 코드나 두 목록을 쓰는 모니터에 연결하면 됩니다. 기존 메일 오류가 계속 남아 있어도 새 수집 중단을 놓치지 않으려면 두 목록을 서로 다른 감시 항목으로 두는 편이 좋습니다.

## 중복 방지와 복구

SQLite 상태는 `state_dir`(기본 `~/.local/state/email2gmail/runtime`)의 `state.sqlite3`에 있습니다. private `spool/`의 전송 파일은 Gmail 성공 후 삭제합니다. 운영자가 보존한 메일과 구버전 부분 수신의 증거 파일(`*.partial`)은 남습니다. 상태 DB는 삭제하거나 다른 계정과 공유하지 마세요. Gmail/POP 계정 identity가 달라지면 실행을 거부합니다. 계정 비밀번호나 Telegram 토큰 변경은 자격 증명 파일 갱신 후 다음 실행·알림에 반영됩니다. Gmail 인증을 갱신하려면 같은 대상 계정으로 위 로그인 명령을 `--force`와 함께 다시 실행합니다.

- `imported`: Gmail ID가 확인된 복사본
- `existing`: 같은 Message-ID와 내용이 이미 Gmail에 있어 라벨만 추가
- `new`: 아직 다운로드하지 않은 메일
- `prepared`: 로컬 보존 완료, 전송 대기 또는 명시적으로 거절된 요청의 재시도
- `importing`: 요청을 보낸 뒤 성공 여부가 미확정. 재시작 시에도 Gmail에서 먼저 확인
- `blocked`: 큰 메일, UIDL 변경/재등장, 다운로드 전 원본 삭제 등 수동 확인이 필요한 항목
- `ignored`: 운영자가 확인 후 처리를 종료한 메일. 원본과 로컬 spool을 보존하며 해당 오류를 활성 경고에서 제외
- `skipped`: 초기 범위 밖

Gmail import에는 문서화된 idempotency key가 없습니다. 응답 유실·timeout·5xx에서는 자동 재전송을 보류하고 Message-ID 검색, 추적 헤더와 본문/헤더 fingerprint로 확인합니다. 검색 결과가 없어도 실패로 단정하지 않습니다. 오래 남은 `importing`은 관리자 확인이 필요하며 프로그램은 다른 메일을 계속 처리합니다. DB를 지우거나 상태를 수동 초기화하면 중복 위험이 생깁니다.

성공 응답의 Gmail ID는 원문 조회 전에 `importing` 행에 후보로 기록합니다. 다음 실행은 그 ID를 먼저 조회하고, 첫 추적 헤더·fingerprint와 단독 소유를 확인해야 `imported`로 확정합니다. 신규 수집에는 보통 남은 Gmail 시간의 절반을 남깁니다. 30분 이상 기다린 복구 건 중 가장 오래된 한 건은 한 회차의 전체 예산을 먼저 쓰고, 다음 회차는 신규 수집 몫을 확보합니다.

수집한 바이트 수가 LIST와 세 번 어긋나면 `blocked`와 `pop_size_mismatch`를 기록합니다. 해당 원본을 확인한 운영자는 `ignore <ref>`를 쓸 수 있습니다. 전송 0회인 구버전의 짧은 spool은 동일 UID의 전체 RETR 길이와 기존 원문의 접두 바이트·marker를 확인해 복구하고, 이전 spool은 `*.partial`로 보존합니다. 전송을 시도한 구버전의 짧은 `prepared` spool은 그대로 두고 `blocked`로 표시하므로 운영자가 원본을 확인하고 `ignore`할 수 있습니다.

Gmail import 요청을 보내기 전 실패로 확인된 경우 `prepared`와 이전 시도 횟수를 복원합니다. `health`의 `invalid_gmail_ids`는 이전에 `imported`로 기록됐지만 Gmail ID가 없거나 잘못된 건수를 나타냅니다. 수집이 이 건들을 검색해 자체 추적 헤더와 fingerprint가 일치한 사본의 ID를 연결합니다.

POP UIDL의 지속성을 전제로 하되 크기가 달라지거나 삭제 후 재등장하면 source_issue 경보를 남깁니다. 아직 내려받지 않은 항목은 보류하지만, 이미 검증해 spool에 보존한 prepared/importing 사본은 전송·재확인을 계속합니다. 점검 사이에 같은 UIDL과 같은 크기의 내용이 교체되면 탐지하지 못할 수 있습니다. POP가 노출하지 않는 보낸편지함·다른 폴더 및 서버에서 이미 삭제된 과거 메일은 가져올 수 없습니다. Gmail에서 읽음/삭제 상태를 바꿔도 원본 서버에 역동기화하지 않습니다. 원본 주소를 발신자로 한 답장 설정(SMTP/send-as)은 이 수신 프로그램의 범위에 포함되지 않습니다.

## Gmail 확인 후 원본 서버 정리 (기본 비활성)

`source_cleanup_enabled=false`가 기본값입니다. 다음 명령은 최종 UIDL과 Gmail 라벨을 재확인한 뒤 삭제 후보 건수를 표시합니다.

```bash
python3 -m email2gmail.cli cleanup
```

설정 파일의 `source_cleanup_enabled=true`로 바꾸면 1시간마다 보관 기간이 지난 원본을 정리합니다 (`cleanup_interval_seconds=3600`). `source_retention_days=7`이면 **Gmail 복사 성공 시점부터 7일** 보관하며, `0`은 검증 후 즉시 정리합니다. `cleanup --apply`는 자동 실행 설정과 별개로 한 번의 실제 삭제를 명시 실행하는 운영자 명령입니다.

삭제 조건은 모두 만족해야 합니다: import 성공과 Gmail ID 보존, 보관 기간 경과, 같은 POP 세션의 LIST·UIDL 번호 유일성과 번호 집합 일치, 현재 UIDL과 LIST 크기·수신 바이트 수 일치, 현재 서버 원본·Gmail 본문/첨부·의미 있는 헤더 fingerprint 일치, 첫 번째 `X-Email2Gmail-Key`가 이 UID의 marker와 일치하고 Gmail ID를 소유하는 `imported` 행이 하나임, Gmail SPAM/TRASH 제외, 두 사본 모두 헤더 경계가 명확함(첫 빈 줄 앞에 파서가 거부하는 헤더 줄이나 단독 CR·제어 문자가 없음). Gmail의 스팸함/휴지통은 자동 삭제될 수 있으므로 원본을 계속 보관합니다. Gmail에서 정상 보관함으로 옮긴 뒤 다음 실행에 다시 판단합니다. 각 DELE 예약 직전에 Gmail 폴더를 재확인합니다. 실제 확정은 마지막 QUIT 시점이므로 그 사이 다른 사용자가 Gmail 사본을 변경하는 경쟁 상태까지 원자적으로 막을 수는 없습니다.

삭제 intent를 DB에 먼저 기록하고 POP `DELE`를 예약한 뒤 `QUIT`의 성공 응답으로 확정합니다. 중간 실패/중단은 QUIT 없이 연결을 닫습니다. QUIT 응답을 잃으면 성공을 단정하지 않고 다음 새 목록에서 원본 부재를 확인합니다. 같은 UIDL이 같은 크기로 여전히 있으면 삭제가 확정되지 않은 것이므로 그 시도를 기록하고 같은 검증 절차를 다시 거칩니다. 크기가 다르면 UIDL 재사용일 수 있어 삭제 결과 미확정 경보를 유지합니다. Telegram 요약에 서버 정리 누적 건수와 자동 삭제 설정이 표시됩니다.

신규 수집은 항상 `RETR`로 읽고 LIST 크기를 확인합니다. 수집 중 RETR한 세션은 QUIT 없이 닫고 정리가 도래했으면 다음 회차를 정리에 배정합니다. 각 `once`는 POP에 한 번 로그인하며, RETR를 하지 않은 수집 세션을 정리에 이어 쓸 수 있습니다. 미리보기와 실제 삭제 모두 원문을 다시 읽습니다. 전체 본문 `TOP`을 우선 쓰고 서버가 거절하면 `RETR`로 검증합니다. 미리보기는 QUIT 없이 닫습니다. 실제 삭제에서는 RETR한 모든 메일에 DELE를 예약한 경우에만 QUIT를 보냅니다. 보류 RETR와 함께 연기된 정상 UID는 `pop_commit_deferred`에 표시되고 다음 실행에서 목록·본문·라벨을 다시 확인합니다. 계정·네트워크 오류와 처리 한도를 넘긴 건은 이월 목록에 남습니다. `health`의 `shared_gmail_id_rows`는 같은 Gmail ID를 소유하는 imported 행 수입니다. [POP3 EXPIRE](https://www.rfc-editor.org/rfc/rfc2449.html#section-6.7)

Gmail 사본이 영구삭제되어 404가 나면 해당 원본을 보존합니다. 다른 메일은 POP 세션의 확정 조건을 충족할 때 정리합니다. 이 경우 하루 뒤 재확인하며 Telegram에 사본 없음 건수를 표시합니다. 일시 Gmail 오류·스팸/휴지통 보류는 1시간 뒤, 내용 불일치는 하루 뒤 재확인합니다. 헤더 경계가 불명확하면 헤더 일부가 fingerprint 비교에서 빠질 수 있으므로 `header_boundary_ambiguous`로 원본을 보존하고 하루 뒤 재확인합니다. 이 보류는 스팸/휴지통 보류처럼 오류로 보지 않으며 Telegram 요약에 건수를 표시합니다. 보류 메일도 한 번의 최대 점검 건수에 포함하고 스팸·휴지통은 본문을 받기 전에 라벨로 걸러냅니다. 초기 범위 밖 `skipped`와 원래 Gmail에 있던 `existing` 메일은 자동 정리 대상에 포함하지 않습니다.

정확 검색할 수 없는 Message-ID는 대상 라벨에서 최대 25건의 메타데이터와 추적 헤더로 자기 사본을 찾습니다. 첫 전송도 라벨 검색이 0건일 때만 진행합니다. 일치하지 않는 결과가 있거나 검색 한도를 넘기면 원본과 spool을 보존합니다. Gmail 호출은 실행 객체별 총 4분 예산 안에서 수행하며, 개별 요청 timeout도 남은 예산으로 제한됩니다. 예산이 모자라 확인을 끝내지 못한 메일은 보류하지 않고 `prepared`/`importing` 상태 그대로 다음 실행에서 다시 확인합니다. `gmail_search_limit` 보류 항목은 `status`의 비식별 `ref`를 기준으로 원인과 Gmail 실제 수신 여부를 확인해야 하며, DB 초기화나 무조건 재전송으로 우회하지 않고 `requeue`(운영 명령 참고)로 다시 처리합니다.

watchdog은 상태 DB를 읽기 전용으로 열고 알림을 먼저 보냅니다. DB가 손상되거나 읽을 수 없어도 Telegram으로 오류를 알리며, 알림 간격 기록과 lock은 메일 상태 디스크와 분리된 `/run/user/<uid>/email2gmail-watchdog`에 둡니다. 네트워크·Telegram 자체 장애 또는 호스트 전체 정지는 알림을 전달할 수 없으므로 외부 heartbeat로 확인해야 합니다.

## 알려진 한계

- 알림 문구는 한국어이고 시각은 KST로 표시합니다.
- Telegram 요약의 주기 안내 줄은 기본 타이머 기준의 고정 문구입니다.
- POP 로그인 이름이 `pop_account`와 같아야 합니다.
- 설정 하나가 POP 메일함 하나와 Gmail 계정 하나를 다룹니다.

## 다른 방법

- 메일 서비스가 **서버 자동 전달 + 서버 원본 보관**을 제공한다면 별도 수집 호스트가 필요 없어 운영 부담이 줄어듭니다.
- [fetch2gmail](https://github.com/threehappypenguins/fetch2gmail): IMAP에서 Gmail API로 가져오며 OAuth를 직접 설정합니다.
- [mailpopbox-router](https://github.com/rsesek/mailpopbox): mailpopbox 서버의 일부로 POP3에서 Gmail로 옮깁니다.

Gmail의 기존 외부 POP 수집 기능은 신규 이용이 종료되었고 기존 이용도 2027년 1월까지라고 안내되어 있어 새 시스템의 기반으로 사용하지 않았습니다.

## 검증

```bash
python3 -m unittest discover -s tests -v
systemd-analyze --user verify systemd/email2gmail.service systemd/email2gmail.timer systemd/email2gmail-watchdog.service systemd/email2gmail-watchdog.timer
```

테스트는 가짜 POP/Gmail/Telegram으로 응답 유실, 프로세스 중단, 중복 ID, MIME/첨부 보존, 초기 범위, 큐 공정성, API 거절, Telegram 실패를 재현하며 실제 메일을 보내지 않습니다.

참고: [Gmail POP 지원 변경](https://support.google.com/mail/answer/16604719), [Gmail import API](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/import), [미디어 업로드](https://developers.google.com/workspace/gmail/api/guides/uploads).

## 라이선스

[MIT](LICENSE)
