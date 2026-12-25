# War Room — 운영 명령어

모든 명령은 Typewriter 운영 메인 checkout의 저장소 루트에서 실행합니다.

## 실행 및 재시작

```sh
./war                  # TUI 열기/재연결, Supervisor 및 watchdog 기동
./kwar                 # Supervisor 재시작 후 TUI 열기
./kwar --no-attach     # Supervisor 재시작만 수행
```

`./kwar`는 진행 중인 AI·배치·checkpoint를 보존합니다. 종료 코드: `0` 교체 성공, `1` 실패/거부, `2` 미확인.

특정 머지 커밋의 코드 반영 요청:

```sh
SHA="머지된_전체_SHA"
TYPEWRITER_WARROOM_ROOT="$PWD" PYTHONPATH="$PWD/tools/warroom" \
  tools/warroom/.local/venv/bin/python -m warroom.restart_controller --request-code-sha "$SHA"
```

`SHA`에는 원격 master에 머지된 전체 SHA를 넣습니다. `./recovery status`에서 실제 로드된 SHA를 확인합니다.

## Recovery

상태 확인 (Supervisor와 watchdog 상태 JSON):

```sh
./recovery status
```

Watchdog 화면 보기 (`Ctrl-b d`로 빠져나오기):

```sh
tmux attach -t warroom-recovery
```

| 명령 | 용도 |
| --- | --- |
| `./recovery stop` | 감시 루프 중지 |
| `./recovery start` | 감시 루프 시작 (`./war`도 자동 시작) |
| `./recovery pause` | watchdog의 재시작만 일시정지 |
| `./recovery unpause` | 재시작 일시정지 해제 |
| `./recovery once` | 포그라운드에서 한 번 점검 |
| `./recovery resume <case-id>` | 도구 거부로 오너 응답을 기다리는 case 재개 |

Recovery 카드에서 `Enter`로 case 상세·로그·대기 사유를 확인합니다. `pause` 중에도 `status`는 동작합니다.

## 설정

- 운영 설정: `tools/warroom/.local/config.json` ([설정 예제](config.example.json))
- 모델 배정: `model_profiles`, `assignments.stage4`, `assignments.d1`, `maintainer`, `recovery`. `stage5`·`d2`·`d3`·`d4`·`d5`는 선택입니다.
- Drop 라인은 하나입니다. 기존 Drop Start가 D1을 마치면 D2로 이어집니다. D2는 `assignments.d1` 설정을 그대로 사용합니다. D2만 다른 프로필로 돌릴 때만 `assignments.d2`를 지정합니다(지정하지 않은 모델 ID는 d1 설정 사용). D2 뒤에 D3(확정 p 기계적 Drop, #12313·#12401, AI 호출 없음)가 이어지며 `assignments.d3`가 없으면 마찬가지로 d1 설정을 씁니다. D3 뒤에는 D4(Link Repair, #13329·#13330)가 이어집니다. D4는 S5 전체 완료를 기다리지 않고 같은 샤드의 S5 완료(`s5_ok_SSS`)를 따라가며, 아직이면 Drop 라인을 멈추지 않고 대기·폴링합니다. `assignments.d4`가 없으면 d1 설정(모델·effort·permission_profile·fast)을 쓰고, 지정하면 그 설정이 우선합니다. D4 전체(`d4_ok_428`)가 끝나면 D5(동일 어근 관계어 제거, #13994·#13998)가 001→430을 순차 실행합니다. D5는 다른 샤드의 Relation 파일도 바꾸며, `assignments.d5`가 없으면 d1 설정을 씁니다.
- Refinement 라인은 S4 뒤에 S5(확정 s 가치 판정과 최종 Polish, #12314)가 이어집니다. S5는 S4와 D2가 모두 끝나야 시작하며 `assignments.stage5`가 없으면 stage4 설정을 씁니다. 구체 모델·effort는 오너가 지정합니다.
- 병렬 실행 수: `refine_max_parallel`, `recovery_max_parallel`, `supervisor_workers`.
- 설정 저장 후 TUI에서 `r`로 리로드합니다. 코드 반영은 `./kwar` 또는 위의 코드 반영 요청을 사용합니다.

## 실행 로그

**PR 번호로 모든 run의 로그 경로 복사** (`2046`을 실제 PR 번호로 변경):

```sh
sqlite3 -readonly -noheader tools/warroom/.local/warroom.db \
  "SELECT r.log_file FROM runs r JOIN batches b ON b.id=r.batch_id
   WHERE b.pr_number=2046 AND r.log_file IS NOT NULL
   ORDER BY r.started_at, r.id;" | paste -sd ' ' - | pbcopy
```

**샤드·배치로 조회** (S4 Codex `001` 예시):

```sh
sqlite3 -readonly -noheader tools/warroom/.local/warroom.db \
  "SELECT r.log_file FROM runs r JOIN batches b ON b.id=r.batch_id
   WHERE b.method='s3' AND b.shard='001' AND b.batch='s4'
     AND b.producer='codex' AND r.log_file IS NOT NULL
   ORDER BY r.started_at, r.id;" | paste -sd ' ' - | pbcopy
```

D1·D2는 `method='drop'`, `batch='d1'`·`'d2'`로 바꿉니다. S1–S3 기록은 V2 전환에서 정리됩니다(아래). 터미널에 출력하려면 `| paste -sd ' ' - | pbcopy`를 빼고, 로그는 `less` 또는 `tail -f`로 읽습니다.

미완료 배치·Recovery의 로그, `.exit`, `.exit.pid`, checkpoint는 보존합니다. 운영 DB를 수동 초기화하거나 Supervisor를 직접 종료하지 않습니다.

## V2 전환 (1회, #10357)

S1/S2/S3 운영 기록을 War Room DB에서 은퇴시키는 1회 절차입니다. `data/**`는 바꾸지 않고, `s3_ok_001..428`과 S4/D1/Maintainer 상태는 유지합니다. 머지된 코드를 운영 checkout에 반영한 뒤 오너가 실행합니다.

1. 정지: `./recovery stop` → TUI 종료(`q`) → `tmux kill-session -t '=warroom-supervisor'`. 실행 중인 AI run, 대기 중인 정리 요청, 미완료 S1/S2/S3 배치가 있으면 도구가 아무것도 지우지 않고 중단합니다.
2. 계획 확인(쓰기 없음):

   ```sh
   (cd tools/warroom && .local/venv/bin/python -m warroom.retire_v2 --dry-run)
   ```

3. 전환: 백업(`.local/backups/warroom-pre-v2-*.db`, integrity·행 수 확인) → 한 트랜잭션 삭제 → `VACUUM`. 운영 설정의 S2/S3 키만 빼고 원본은 `config.json.pre-v2`로 남깁니다. 출력에 전후 크기·행 수, 보류한 배치, 파일 목록(manifest) 경로가 나옵니다. 다시 실행해도 더 지울 것이 없으면 아무것도 바뀌지 않습니다.

   ```sh
   (cd tools/warroom && .local/venv/bin/python -m warroom.retire_v2)
   ```

4. V2 기동: `./war`. S4/D1 라인은 미완료 배치가 없으면 정지 상태로 뜨므로 TUI에서 직접 시작합니다. `./recovery start`.
5. 정상 기동을 확인한 뒤 은퇴 배치의 로그·worktree를 정리합니다(`.local`와 worktree 안의 파일만 지움):

   ```sh
   (cd tools/warroom && .local/venv/bin/python -m warroom.retire_v2 --clean-files .local/backups/warroom-v2-files-<stamp>.json)
   ```

미해결 결함이나 진행 중인 Maintainer가 참조하는 은퇴 배치는 지우지 않고 보류하며, 출력의 `held_batches`에 사유와 함께 남습니다.

## 정제 PR 머지 순서

여러 shard의 Relation 파일을 바꾸는 Stage PR(S4)이 리뷰·머지를 기다리는 동안, PR이 아직 없는 단일 shard 정제 배치(D1)는
최종화를 미룹니다. 대기는 기다리는 PR 하나당 최대 60분이며, 그 PR이 PAUSED·ERROR·머지 상태가 되면 바로 끝납니다.
