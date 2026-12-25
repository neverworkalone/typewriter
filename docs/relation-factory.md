# Relation Factory v1

Typewriter 관계 제작은 **후보 발굴 → Stage 2 최종 편집·승인 → Stage 3 독립 감사·교정 → DB 빌드**로 분리한다. STDICT Canonical JSONL처럼 생성한 **Candidate JSONL을 영구 보관**하고, 이후 원본 문학·말뭉치 DB를 다시 검색하지 않고 Relations를 편집한다. 편집 기준은 [relation-editorial-policy.md](relation-editorial-policy.md)를 따른다.

**1회성 전체 초기화(#1154):** 영구 보관 원칙의 유일한 예외로 구형 Candidate·승인 Relation·Drop을 `candidate` 브랜치(2af4d21a)에 보관한 뒤 삭제하고 `001_01`부터 다시 생산했다. 그 이후 머지된 Candidate는 영구 보관한다.

```text
Stage 1 — Candidate Generation (완료, 856배치): A / B / C / D 독립 병렬 생산
    → data/relation-candidates/<shard>/<shard>_<batch>_<method>_<model>.jsonl
Stage 2 — Relation Admission: 후보 통합 → 채택/제외 → 타입/Tier/대상 확정
    → 승인 Relations / Drops JSONL (샤드 단위)
Stage 3 — Relation Editorial Refinement (#2455, 구현됨): 독립 감사 / Drop / Link Repair
    → 기존 Relation / Drop JSONL을 직접 수정 (추가 edit 파일 없음)
Polish (#8777, #8784): 단어별 승인 Relation 직접 Add/Drop/Set — Stage 진행과 독립
    → 같은 Relation / Drop JSONL을 관계 키 단위로 수정
pnpm run build: Canonical + 최종 Relations → Full / Lite SQLite
```

**A/B/C/D는 생성 방법의 이름이며 Stage 번호가 아니다.** Stage 1 후보에는 타입·Tier·승인 상태·대상 ID가 없고, Stage 2는 새로운 후보를 탐색하지 않는다.

## 1. 범위와 파일

기존 `data/canonical/stdict-0001.jsonl` ~ `stdict-0428.jsonl`의 **428개 샤드, 427,583레코드**를 그대로 사용한다. 샤드마다 Canonical **500레코드(행)씩** 배치로 분할한다. sense 500개 단위가 아니다. 동음이의어 record는 구분하고, 한 record의 모든 sense는 함께 처리한다.

**Canonical 샤드 이름(#13351):** 샤드 파일은 `data/canonical/<사전>-<NNNN>.jsonl`이다. 앞부분은 `config/canonical-dictionaries.json`에 등록한 사전(앞부분, `source` 값, 출처·라이선스, Record·Sense ID 규칙)이고, 번호는 사전 구분 없이 하나의 일련번호로 한 번만 쓴다. 같은 번호의 `relation-SSS.jsonl`·`selection-SSS.jsonl`이 그 샤드와 짝을 이룬다. Record·Sense ID는 모든 Canonical 파일을 통틀어 유일하다. 우리말샘은 `opendict-0429`·`opendict-0430`이다. `scripts/stdict/build-shard.mjs`는 표준국어대사전 최초 전체 적재 전용이며, 이후 어느 사전의 추가분이든 추가된 항목만 다음 빈 번호의 새 샤드로 붙인다. 우리말샘 편입(#13354)은 `node scripts/opendict/convert.mjs`가 `data/opendict/`의 후보와 확정 Policy에서 `opendict-0429`·`0430` 샤드, `selection-429`·`430`, `data/provenance/opendict-0429`·`0430.json`을 결정적으로 만들고, `--verify`로 커밋된 출력이 같은 입력에서 바이트 단위로 재생성되는지 확인한다. 이 문서의 Stage 1~3 기록과 War Room S/D 라인 범위는 표준국어대사전 001~428 그대로다. 반면 Relation 무결성 검증(`verify-cli`)과 오결속 교정(`relink-cli`)은 등록된 Canonical 샤드 파일이 있는 모든 번호를 받는다.

- 샤드 001~427: 각각 1,000레코드 → 배치 `01`(Canonical 1~500행), `02`(501~1000행).
- 샤드 428: 583레코드 → 배치 `01`(500레코드), `02`(마지막 83레코드).
- 총 **856개 배치**. 순서는 샤드 번호 → 샤드 내 Canonical 행 위치다. record ID가 연속된다는 가정은 하지 않는다.

```text
data/relation-candidates/
  001/
    001_01_a_codex.jsonl
    001_01_a_claude.jsonl
    001_01_b_codex.jsonl
    001_01_b_claude.jsonl
    001_01_c_codex.jsonl
    001_01_d_codex.jsonl
    001_01_a_deepseek.jsonl
    001_01_b_deepseek.jsonl
    001_02_a_codex.jsonl
    ...
  002/
    ...
  428/
    ...
```

경로 계약: `data/relation-candidates/<SSS>/<SSS>_<BB>_<method>_<model>.jsonl`. 샤드 3자리, 배치 2자리(`01`/`02`), method는 `a|b|c|d`, model은 실행한 모델 이름의 소문자 식별자. **A/B는 500레코드 배치·방식·모델당 하나의 파일**, **C/D는 모델을 가리지 않고 500레코드 배치·방식당 하나의 파일**을 허용한다. 실제 생산 모델은 파일명에 남긴다. 배치별 하위 폴더는 만들지 않는다. Stage 2는 `(shard, batch, part)`마다 PR 하나를 제출한다. Part 안의 primary 판정은 War Room Supervisor가 오너 설정(`stage2_chunk_candidates` 기본 250, `stage2_max_parallel` 기본 16) 범위에서 고정 task로 나누어 병렬 실행할 수 있으며(#3047), checkpoint 저장은 Supervisor의 단일 경로가 `save-chunk --task`로 맡는다. 판정 기준·검증·리뷰 게이트와 Part당 PR 계약은 바뀌지 않는다. 이는 기존 파일 형식이나 별도 수정 PR의 범위를 바꾸지 않는다.

## 2. Stage 1 — Candidate Generation (완료)

856개 배치의 Candidate가 모두 master에 머지되었다. A/B는 모델별(Codex·Claude·DeepSeek) 파일, C/D는 방식당 한 파일이다. 이 파일들은 Stage 2 입력으로 **영구 보관**하며, 오너의 새 결정 없이 생산·재생성·수정하지 않는다. 생산 절차(A/B Workbench, C [#1155](https://github.com/neverworkalone/typewriter/issues/1155), D [#1156](https://github.com/neverworkalone/typewriter/issues/1156), `#860` 다음 배치 선택, 후보 표현 단위 생산 계약)는 이 문서에서 제거했고 해당 이슈와 Git 이력에 남아 있다.

| 방식 | 후보 발굴 방법 |
| --- | --- |
| **A** | 정확한 Canonical sense/뜻풀이에서 직접 생성 |
| **B** | 출발 sense에 맞는 가상 장면을 구성하고 후보 추출 |
| **C** | 문학 SQLite의 실제 문맥 참조 |
| **D** | 문어 말뭉치 SQLite의 실제 문맥 참조 |

### 고유명사 양방향 제외 (#5745)

인물(본명·호·필명)·지명·기관·단체·작품/저작 제목처럼 **특정 대상을 지칭하는 고유명사 Sense**는 Typewriter-authored 말의 결·연상의 출발점에도 후보·대상에도 등장하지 않는다. 관계가 사실이라는 이유로 예외를 두지 않는다. 판정은 AI가 Canonical의 정확한 Sense/gloss로 하며 철자·품사·표면 패턴으로 일괄 제외하지 않는다. 예: `w265063-s1` 인촌¹(김성수의 호)은 고유명사, `w265064-s1` 인촌²(이웃 마을)는 일반 어휘; 사람·도시·학교·소설·영화·작가 같은 분류 개념은 허용한다. STDICT `direct/antonym`과 사전 검색은 바뀌지 않는다.

- **Stage 2:** 고유명사 출발 Sense의 모든 후보와 고유명사 뜻의 후보는 `D e`로 Drop한다. ID·text-only·역방향·다른 Sense/표기 relink로 승인하지 않는다. 동철 후보는 고유명사 Sense로의 결속만 차단한다. 이미 승인된 관계로 커버되어 신규 판정 대상이 아니면 Stage 3에 맡긴다.
- **Stage 3:** 출발 Sense나 대상(ID target Sense, text-only 지칭)이 고유명사인 Relation은 Keep·Link Repair 없이 `D`로 삭제한다. 고아 후보 `z`와 cross-shard reconcile은 기존 경로를 따른다. Stage 3 view는 모든 ID 대상의 POS·gloss를 표시한다(단일 Sense 표제어도 `인성론`처럼 작품명일 수 있음).
- Stage 1 후보는 고유명사 출발 Sense를 `candidates: []`로, 고유명사 후보는 넣지 않는 기준으로 생산되었다. 진행 중 checkpoint·완료 데이터는 소급 변경하지 않는다.

### Candidate JSONL v1

**레코드 하나 = JSONL 한 줄.** Canonical에 있는 모든 source record/sense를 보존하고, 의미별 관계 후보를 **문자열 배열**에 기록한다.

```jsonl
{"record_id":"w001","senses":[{"sense_id":"w001-s1","candidates":["농지","쟁기","흙냄새"]}]}
{"record_id":"w002","senses":[{"sense_id":"w002-s1","candidates":[]},{"sense_id":"w002-s2","candidates":["덧셈","합계"]}]}
```

*후보 문자열은 스키마 예시이며 관계 승인 결과가 아니다.*

| 필드 | 형식 | 의미 |
| --- | --- | --- |
| `record_id` | string | 출발 Canonical record ID |
| `senses` | array | 해당 record의 전체 source sense |
| `sense_id` | string | 출발 Canonical sense ID |
| `candidates` | string[] | 후보 표현 문자열. 빈 배열 허용 |

**Candidate에 포함하지 않음:** `type`, `tier`/`relevance`, 대상 ID, 채택 여부, 평가/확신도, 원본 인용. `lemma`/`gloss`는 Canonical에서 읽고, method/model은 파일명으로 구별한다.

**검증:** 공통 validator는 `scripts/relation/candidate-contract.mjs <canonical> <candidate>`다. JSONL 파싱·허용 필드, Canonical 배치의 record 행 수·순서·ID와 모든 sense의 정확한 일치, 비어 있지 않은 후보 문자열, 같은 source sense 안의 중복, source lemma와 후보의 양방향 정규화 포함을 확인한다. 후보가 없는 sense는 `candidates: []`이며, 행 누락이나 미완료 파일을 빈 후보로 취급하지 않는다. PR의 Normal 검사는 추가·수정된 Candidate 파일에 이 strict 계약을 적용한다. Stage 2가 이미 머지된 Candidate를 읽을 때는 과거 계약을 유지하고 새 포함 규칙을 소급 적용하지 않는다. 역사적 Candidate를 자동으로 수정하거나 재검증하지 않는다.

### 확정 Skip 전체 Drop 선제 적용 (#10265)

D1(#10171)이 S3 이후 어차피 삭제할 관계를 새 생산에서 승인·보존하지 않도록, **#10265 머지 후 새로 prepare하는 S2 Part와 정식 S3 샤드**에만 #10171 §3.2의 11개 전체 Drop 범주(§3.3 경계 포함)를 적용한다. 범주 정의와 경계의 모델용 요약은 `tools/warroom/prompts/whole_drop_card.md` 한 곳에 두고, S2 primary·optional-links·S3 정책 카드가 함께 읽는다. 원문 기준은 #10171이다.

- **판정 분담:** 코드는 #10174 확정 선별(`data/relation-selection/selection-SSS.jsonl`)의 `d:"s"` 여부만 view에 표시한다. 공통 `readSelection`/`checkRows`가 Sense 소유 샤드의 파일을 한 번씩 읽는다. 범주 해당 여부는 AI가 정확한 Sense의 표제어·품사·전체 gloss로 판단한다. `s` 단독, 분야 표시, 품사, 철자는 Drop 근거가 아니며 불명확하면 종전 기준을 따른다. 별도 판정 파일, 상태 머신, 정규식 분류는 없다.
- **선별 파일:** 없는 샤드의 Sense는 표시하지 않는다(종전 생산 유지, `s` 추측 금지). 존재하지만 구조가 잘못된 파일은 prepare 오류로 멈춘다.
- **Stage 2:** Part checkpoint의 선택 필드 `skip_sense_ids`(정렬된 Sense ID)에 source와 정확한 동철 target 중 `s`인 Sense를 기록한다. compact `S`·`T<k>` 줄, JSON view(`skip: true`), optional-links의 `S`·`T<k>` 줄 끝에 `s`를 붙인다.
  - 범주에 명확히 해당하는 source의 신규 후보는 전부 `D e`다.
  - 범주에 해당하는 정확한 target에는 결속하지 않는다. primary에서는 `D e`, optional-links에서는 그 target만 제외하고 다른 유효 target은 기존 `R` 형식을 쓰며 남는 것이 없으면 `skip`이다. source가 `p`여도 예외는 없다.
  - text-only나 다른 Sense로 우회하지 않는다. 이 `e`는 정책상 편집 Drop이며 `x`/`z`/`f`가 아니다.
  - 이미 승인·커버·저장된 후보와 필드가 없는 기존 checkpoint는 다시 판정하지 않는다. 회계, merge, verify는 그대로다.
- **Stage 3:** 정식 샤드 prepare가 checkpoint에 `view_policy:"skip-sense-v1"`을 기록하고, 해당 샤드 소유 Relation의 source Sense와 정확한 ID target Sense 중 `s`인 것을 `S`·`I` 행 끝의 `s`로 표시한다.
  - 범주에 해당하면 기존 `D`로 행 전체를 삭제한다. 상대가 `p`이거나 유용해 보여도 예외는 없다.
  - `refresh-pending`은 checkpoint의 `view_policy`에 따라 view를 만든다. 그래서 필드가 없는 기존 checkpoint에는 완료·미완료 청크 모두 마커가 들어가지 않는다.
  - scoped Link Repair, text-only `X`/`T<k>`, S4는 바뀌지 않는다.
  - `z` 고아 회계, cross-shard reconcile, apply, verify는 기존 경로다. 다른 샤드 소유 행은 D1에 남는다.
- **범위 밖:** 이미 생산된 샤드의 소급 정리, S3 전역 삭제, D1 착수 시점, S3 이후 Candidate·Drop 은퇴.

## 3. Stage 2 — Relation Admission

**입력:** 해당 샤드의 필수 Stage 1 후보 파일 전체(2배치 × 기본 생산자 6개)와 해당 배치에 오너가 지정한 선택적 파일, Canonical, 기존 승인 Relations. **새 후보 생성이나 문학·말뭉치 재검색을 하지 않는다.**

샤드 내부에서는 출발 source sense별로 작업할 수 있으나 승인/기록은 **샤드 단위로 직렬** 수행한다.

1. A/B/C/D의 후보를 모아 문자열·의미 중복을 검토한다.
2. **새 Stage 2 Part의 승인 기준은 (a) 출발 sense와의 실제 연결 및 (b) 작가에게 주는 독립적인 표현 가치** 두 가지다(#2544). 후보를 출발 sense 전체 gloss와 기존 승인·이번 Part 동료 관계에 비추어 판정한다. 명백히 무관한 후보뿐 아니라 단순 어미 변이·명사화·반복, 별도 표현 가치가 없는 유의어·직업인 파생, 우연한 문맥 사물·근거 없는 다단계 연상도 Drop한다. Stage 1(#2545)이 명백한 네 유형을 사전 차단하므로 Stage 2는 실제로 넘어온 잔여 후보만 판단하고 동일 필터를 새로 만들지 않는다. **낯선 연상·낮은 Tier 자체는 Drop 근거가 아니다**. `어정대다→낙타`처럼 애매한 경우는 자동 삭제하지 않고 원 Sense에 관한 실제 연상 가치를 판단하며, 유익한 저우선순위 관계는 보존한다. 승인 여부를 정한 뒤 Type/Tier를 부여한다. 신규 Relation이 0건인 Part도 중복·기승인·정당한 Drop 등으로 회계를 맞추어 `verify`에 성공하면 정상이다. 승인·Drop 수 할당량은 없고 Stage 1 원본을 수정하지 않는다.
3. 채택 후보만 말의 결(`near`, `mood`) 또는 연상(`scene`, `sensory`, `action`, `association`)으로 분류한다. 새 STDICT `direct/antonym`은 작성하지 않는다.
4. 동일 출발 sense/동일 UI 그룹의 기존·신규 관계를 비교해 **Tier = relevance 1~9**를 부여한다(1이 최우선, 동순위 허용). 연상 Tier 1은 비공식 유의어 후보급에 한정한다.
5. 정확한 Canonical target record/sense가 확인되면 ID 링크, 아니면 text-only로 확정한다. 같은 이름의 다른 의미에 연결하지 않는다.
6. Typewriter-authored ID↔ID는 양방향 탐색을 제공한다. **출발 sense의 Type/Tier를 한 번 판정하고 제품의 양방향 링크에 같은 값을 쓴다.** marker 없는 checkpoint는 종전 독립 역방향 판단을 읽을 수 있지만, 서로 다른 값이 남은 Part는 저장 경계에서 중단한다. 기존 승인 데이터의 비대칭 역방향 값은 #2446 전환에서 source 값으로 정규화하며 다른 후보 판정은 다시 하지 않는다. text-only는 역방향이 없다.

**출력:** 승인된 Relations JSONL(샤드당 한 파일). 재실행 때 중복 관계를 누적하거나 기존 결정을 임의로 삭제하지 않는다.

### Persisted Relations / Drops JSONL (Issue #2446)

한 줄 = 관계 하나. persisted field 매핑은 `scripts/relation/persisted-jsonl.mjs`가 한 번 정의하고, `scripts/relation/admission.mjs`는 descriptive in-memory 행을 검증한다.

```jsonl
# data/relations/relation-001.jsonl — ID 링크(양방향 한 행)
{"id":"w1","sid":"w1-s1","tid":"w9","tsid":"w9-s1","tp":"near","rv":2,"ver":1,"fm":["표적 표기"],"rfm":["출발 표기"]}
# text-only (reverse 없음, 클릭 불가)
{"id":"w1","sid":"w1-s1","tt":"새 말","tp":"scene","rv":4}
# data/relation-drops/drop-001.jsonl — 실제 Drop만 (없으면 빈 파일/부재 허용)
{"id":"w2","sid":"w2-s1","cd":"버릴말","by":"x"}
```

- Polish 직접 편집의 `by:"p"` Relation과 Drop 파일 안의 제외 문맥 `p` 행은 §5-A를 따른다.
- 파일에 저장하는 필드만 축약한다. Relation ID 행은 `id`/`sid`/`tid`/`tsid`/`tp`/`rv`와 선택적 `ver`/`fm`/`rfm`, text-only 행은 `id`/`sid`/`tt`/`tp`/`rv`, Drop 행은 `id`/`sid`/`cd`/`by`를 사용한다. JS 내부 객체와 checkpoint는 기존의 descriptive 필드명을 유지할 수 있다. 저장기는 compact 필드만 쓰고, 저장 파일을 읽는 Stage 2 및 제품 빌드 로더는 이전 verbose 키와 혼합된 키를 거부한다.
- `tp`와 `rv`는 ID 링크의 유일한 관계 타입과 relevance다. 제품 역방향 링크도 같은 `tp`/`rv`를 사용하며 역방향 필드를 JSONL에 저장하지 않는다. 새 ID 판단에서 source 방향 값을 한 번만 판단하고 양방향에 적용한다. 이전 형식의 checkpoint에 서로 다른 역방향 판단이 남아 있으면 저장 결과가 달라지므로 해당 Part의 `merge`는 거부하며, 최신 스키마로 Part 경계를 다시 시작해야 한다. 이전 형식의 premerge snapshot은 내용과 hash를 보존하고 자동 변환하거나 다시 캡처하지 않는다.
- `ver`/`fm`/`rfm`은 후보 귀속 근거이며 값과 의미를 보존한다. `ver`가 없는 legacy 행, `ver:0`, `ver:1`은 서로 다르다. 새로 선택한 ID 행은 `ver:1`과 두 배열을 저장한다. 여러 후보형이 같은 source/target sense 쌍으로 병합되면 각 방향에서 처리한 정확한 후보 표기를 합쳐 보존한다. 후보별 relevance가 다를 때는 가장 우선순위가 높은 값(숫자가 가장 작은 relevance)을 저장한다. type 판단이 다르면 임의 선택하지 않고 merge를 거부한다. spacing/hyphen 표기 변형은 별도 규칙으로, 판단이 다를 때 Canonical headword spelling의 판단을 우선한다. 기존 version-less 행에 새 반대 방향 후보 귀속을 합치면 `ver:0`으로 기록한다. 이때 `fm`은 기존 정방향 추론 표기, `rfm`은 새 반대 방향에서 처리된 정확한 후보 표기다. 이 정보는 accounting/restart용이며 제품 링크의 target을 바꾸지 않는다.
- ID 링크의 target은 후보 문자열과 철자가 정확히 같은 Canonical record의 실제 sense여야 한다. Stage 2 Part의 `read-chunk` 입력은 같은 표기의 모든 target record, lemma, sense ID, POS, 전체 gloss를 제공한다. 동철 이의어·다의어는 출발 sense와 각 target sense를 비교해 선택하며 첫 항목을 자동 선택하지 않는다. text-only로 남길 때도 제공된 target sense ID를 전부 검토하고 `no_exact_match`로 명시한다. 일치하는 target이 없으면 text-only이며 가짜 ID를 쓰지 않는다.
- 소유 샤드 = 출발(source) sense가 속한 샤드. 한 쌍(A↔B)은 한 행에만 저장하며, 다른 샤드에 이미 같은 쌍(정·역 모두)이나 같은 text-only가 있으면 거부한다. 새 Part의 각 방향은 source 기준으로 한 번 판단하고 동일한 반대 값을 저장한다. 양쪽 출발 sense의 Candidate가 같은 쌍을 동시에 만들면 기존 방향 충돌 검사가 두 source 판단의 일치 여부를 확인하며, 서로 다르면 한쪽을 임의 선택하지 않고 #2307 preflight/국소 재판정으로 해결한다. 빌드는 ID 행마다 같은 Type/Tier의 양방향 탐색 행 2개를 만든다.
- 모든 고유 후보는 **신규 관계 / Drop / 정확한 중복 병합 / 기존 승인 관계 제외**로 설명되어야 한다. 같은 후보 표기에 ID 관계가 여러 개 있으면 실제 target sense가 서로 다를 때 허용하며, 동일 source/target sense 쌍은 한 번만 저장한다. 여러 후보형이 같은 쌍을 공유하면 위의 type/relevance 병합 규칙을 적용한다. 같은 후보에 대한 text-only 관계나 Drop은 다른 처리와 중복할 수 없다.
- **Stage 2 editorial Drop**은 (1) 실제 출발 sense와 관계가 없는 후보 또는 (2) 의미가 연결되더라도 작가에게 독립적인 표현 가치를 주지 않는 후보에만 쓴다(#2544). `by:"x"`는 무관·오결속 후보, `by:"e"`는 연결은 되지만 독립적인 표현 가치가 없는 후보를 뜻한다. 모델의 일반 compact 입력은 `x/e`만 허용하며 자유형 설명, `editorial:`, `edit`, `z`, `f`를 거부한다. **뜻풀이에 직접 등장하는 후보에 대한 `findGlossNamedDrops` 반례 검사는 `x`에 적용하고, `e`는 면제**한다. `z`는 Stage 3 전용 회계 코드다. 같은 sense의 기존 승인 peer와 모순되는 Drop, 잘못된 후보 회계·중복·샤드 소유는 여전히 금지다.
- Canonical 밖의 STDICT 어근을 가리키는 `→` 참조는 원본 sense-code가 어근과 Canonical 파생어 sense를 모두 정확히 연결할 때만 `data/provenance/stage2-root-references.json`의 원문과 파생어 뜻을 판정 문맥으로 제공한다. 이는 어근과 파생어를 동일한 품사나 의미로 단정하지 않는다. 원본 인벤토리로 `node scripts/stdict/stage2-root-references.mjs <source-dir> --verify`를 실행해 투영을 재현하며, 연결이나 Canonical 뜻이 달라지면 기존 의미 없는 gloss 차단을 유지한다.
- **Stage 2 technical failure Drop (`f`, issue #2874):** Supervisor가 공식 `save-chunk`의 전체 진단을 현재 chunk의 단일 alias와 source record/sense/candidate에 결속하고, 기존 세션의 수정 1회가 끝난 뒤에도 그 후보가 같은 `save-chunk` 오류로 남았음을 확인한 경우에만 별도 restricted CLI 경로로 저장한다. `f`는 자동화 실패 표식이며 의미·표현 가치 판단을 뜻하지 않는다. 일반 모델 입력 `D f`와 다른 모든 누락·다중 후보·비국소 검증 오류의 자동 `f` 전환은 금지한다. **Repair 경로(#3055)**의 `f`는 (1) 결정적 정규화(예: 제공된 exact target 쌍에 대한 `target_resolution:"exact"` 완성)로 해결되지 않았고, (2) 그 문제 `(field_path, condition)`을 요청한 correction run이 완료됐음이 증명되며(요청 집합·종료·응답 hash), (3) 공식 CLI `repair --check` 재검증에서 그 문제가 잔존하거나 재발했을 때(요청한 행이 다시 누락된 경우 포함)만 ordinary 후보에 한해 저장한다. 증거가 하나라도 부족하면 fail-closed한다. `f`는 gloss-name 반례 검사에서 면제하고 editorial Drop 통계와 분리한다. Persisted Drop JSONL의 기존 `{id,sid,cd,by}` 축약 계약은 그대로이며 `by:"f"`는 향후 재심사를 위해 남긴다.

**상태: 완료·은퇴(#10357).** Stage 2 생산은 `(shard, batch, part)` 단위로 428개 샤드 전체가 머지되었다(#927, #1665). `admission-cli`, Part layout(`config/stage2-part-layout.json`), War Room Stage 2 실행·프롬프트·테스트는 제거되었다. 위 판정 기준과 persisted JSONL 계약(`persisted-jsonl.mjs`, `admission.mjs` 행 검증)은 정제 단계·제품 빌드가 그대로 쓴다. 과거 Part 절차와 명령은 git 이력에서 확인한다. **완료된 Part·샤드는 이후 정제로 파일이 바뀌어도 완료로 남는다**(§5 배치 완료 불변식).

## 4. Stage 3 — Relation Editorial Refinement (#2455)

> **상태: 완료·은퇴(#10357).** Stage 3는 428개 샤드 전체가 머지되어 `s3_ok_001..428`로 기록되었다. Stage 3 CLI(`scripts/relation/edit-cli.mjs`, 규칙 `refine/rules/s3.mjs`), War Room Stage 3 실행·프롬프트·테스트는 제거되었고 아래 편집 기준·파일 회계·cross-shard 규칙은 후속 정제 단계가 공유하는 계약으로 남긴다. 이 Factory 생산 단계는 REVIEW.md의 *PR review Stage 1/2*와는 별개다.

**목적:** Stage 3는 **Stage 2 최종 편집 품질을 독립적으로 감사**한다(#2544). Stage 2와 동일한 작가 관점의 표현 가치 기준으로 잘못 승인된 관계·Sense·Link Repair 필요성을 확인하고 필요한 교정을 수행하되, 대량 편집을 정상 운영의 전제로 삼지 않는다. 과거 preserve-first 기준으로 생산된 샤드를 소급 재편집하거나 당시 Stage 2를 지침 위반으로 평가하지 않는다. Stage 3의 삭제 비율은 원인 진단 지표일 뿐 목표/쿼터가 아니며, 독창적이고 유용한 연상은 보호한다. 기존 Drop·Link Repair 교정 능력은 유지한다.

**허용:** (1) 승인 Relation **한 행 전체를 삭제**하는 Drop, (2) 기존 **text-only 관계를 정확한 Canonical target record/sense의 ID 관계로 전환**하는 Link Repair. Repair는 기존 `tp/rv`를 보존한다. ID 행 삭제는 **해당 행이 만든 정·역방향 투영**을 제거한다. 다른 살아 있는 Relation이 같은 meaning-level 관계를 만들면 제품 화면의 링크는 남을 수 있다. 표제어·Sense·후보·새 관계 추가, 대상어 바꿔치기, Type/Tier 재판정, STDICT direct/antonym 편집은 금지한다.

**Refinement Engine (#6555):** 정제 단계(S3 이후) CLI는 공통 코어 `scripts/relation/refine/core.mjs`와 단계 규칙 `scripts/relation/refine/rules/<단계>.mjs`(현재 `s4`, `d1`, `d2`)로 이루어진다. 코어는 projection 문맥, Sense 그룹 chunk, prepared view와 digest, checkpoint, 원자적 두 파일 apply, 고아 후보 `z` 회계와 기존 검증기를 맡는다. 규칙은 chunk view, 결정 문법, 결정에 따른 행 변환, Git diff에서 결정을 역산하는 방법만 정한다. 다른 샤드 Relation은 **이 샤드 Sense를 출발·대상으로 갖는 행만** 읽는다. 정제 PR의 리뷰 수정은 같은 계산을 다시 쓴다.

- `decisions --shard SSS --base <sha>`: PR base..HEAD diff에서 PR의 결정을 복원한다. 별도 원장 없이 PR 자체가 상태다. base 이후 이 단계의 범위 밖 파일을 바꾼 PR은 거부한다.
- `amend --shard SSS --base <sha> --in <delta>`: 복원한 결정에 delta를 적용하고 apply와 같은 계산으로 base 파일에서 다시 만든다. 같은 입력이면 같은 bytes가 나오므로 중단 뒤에는 같은 요청을 다시 실행한다. 영수증의 `outputs`는 각 파일의 sha256이다.
- 입력 자체가 거부되면 exit 2와 `{"version":1,"ok":false,"family":"input","error":…}` 한 줄을 출력하고 아무것도 쓰지 않는다. 그 밖의 실패는 exit 1이다.

**정제 PR 리뷰 수정 (#6555):** War Room 정제 단계의 FIXING에서 AI는 판정만 제출한다. Supervisor의 Review FIXING Coordinator(`tools/warroom/warroom/fixcoord.py`)는 그 amend를 PR base에서 실행하고, amend가 바꾼 샤드 파일만 commit한 뒤 정확한 commit을 `verify`로 한 번 검증해 push하고 답글을 한 번만 게시한다. 입력 거부는 같은 세션에 사유와 함께 정해진 횟수까지 돌려보내고, 실행 실패는 같은 입력으로 한 번 다시 실행한 뒤 보존하고 멈춘다.

**정제 단계 추가 절차 (#6555):** S3 이후 정제 단계(S4~S10)는 War Room의 같은 정제 라인(`s3` method)에서 차례로 실행한다. 한 단계는 앞 단계의 전체 샤드가 끝난 뒤 시작한다. 각 샤드는 앞 단계의 그 샤드 완료(`<앞 단계 id>_ok_SSS`)에 묶인다. 단, 첫 정제 단계(S4)는 Stage 3 전체 완료를 **새 샤드 001에서만** `s3_ok_001..428` 428개로 한 번 확인하며 002부터는 Stage 3 키를 읽지 않는다(#10357). 병렬 chunk, finalize, merge 후 verify, Review FIXING Coordinator, Maintainer 처리는 모든 단계가 공유하고, batch의 `batch` 값(`spec.tag`: S4 `s4`, D1 `d1`)으로 단계를 구분한다. 새 단계를 추가할 때 필요한 것은 다음이다.

1. **JS 규칙:** `scripts/relation/refine/rules/sN.mjs`에 허용 결정, chunk view, 결정 문법, 행 변환, diff 역산, amend delta를 정하고, `createRefineCli`로 그 단계의 CLI 진입점을 만든다.
2. **프롬프트:** `tools/warroom/prompts/`에 chunk, fix, 정책 카드 프롬프트를 둔다(placeholder는 기존 정제 단계와 같다).
3. **War Room spec:** 단계의 답변 규칙(`decision_text`, `decision_context`, `validate_prompt_view`, `normalize_decisions`)과 `refine.register(refine.RefineSpec(...))` 항목 하나를 둔다. 항목에는 id/tag/label/PR 제목/이슈/CLI/scratch/프롬프트 이름/앞 단계 게이트/`fixcoord.FixSpec`이 들어간다. 편집 범위는 `RefineSpec.scope()`가 정의하고, 다른 샤드 관계를 편집하는 단계는 `cross_shard`, PR 없는 무변경 완료는 `no_change_complete`로 선언한다(Stage 4 §4-E). 규칙이 키 기반이면 JS 규칙에 `keyed`/`crossShard`를 둔다.
4. **테스트:** 규칙 전용 테스트를 둔다.

### 4-A. 파일·후보 회계

- **기존 파일만 사용:** `data/relations/relation-SSS.jsonl`에서 Drop 관계를 삭제하고 text-only를 ID 관계로 고친다. `data/relation-drops/drop-SSS.jsonl`에는 **삭제 후 어떤 Relation/역방향 커버도 처리하지 않는 후보 키**만 기존 `{id,sid,cd,by:"z"}`로 추가한다. 같은 후보에 다른 유효 target Sense 관계가 남았다면 Drop하지 않는다. 여러 `fm`, legacy/`ver:0` 추론, `rfm`은 Stage 2의 동일한 후보 귀속 규칙으로 계산한다.
- **Drop 소유:** `drop-SSS`의 `sid`는 항상 SSS의 Canonical source sense에 속한다. 다른 샤드 sense를 넣는 foreign tombstone이나 별도 `edit-SSS.jsonl` 원장은 금지한다. 다른 샤드의 역방향 고아 후보는 **그 샤드 자체 Stage 2 흐름에서** 원인에 따라 처리한다.
- **Stage 3 Drop은 출발 의미와 무관해야 한다는 뜻이 아니다.** 후보가 의미상 유효해도 단순 활용형, 어미 변이, 명사화, 반복·중복, 효용 없는 유의어, 가치 없는 연상 또는 잘못 결속된 Sense면 Relation 삭제 후 고아 후보 Drop이 될 수 있다. 이는 **Stage 2가 먼저 걸러야 할 유형을 감사하며 놓친 사례를 교정**하는 것이지 Stage 3 전용으로 분리된 느슨한 승인 기준이 아니다. Stage 3는 고아 후보의 회계 코드로 `by:"z"`를 만들며, 이 값은 Stage 2 `x`와 달리 출발 sense와 무관하다는 뜻이 아니므로 gloss-name 반례 검사에서 면제한다. Stage 2 편집자는 `x/e`만 판단하며, Supervisor 기술 실패는 위 #2874 계약을 충족할 때만 `f`를 사용한다.
- **Link Repair:** 동일 표기 Canonical의 **모든 target Sense 및 전체 뜻풀이**를 비교해 정확한 하나를 선택한 경우에만 `{id,sid,tid,tsid,tp,rv,ver:1,fm:[tt],rfm:[…]}`로 교체한다. Stage 2 신규 ID 링크와 Stage 3 Link Repair는 **이미 처리된 target Sense 후보형을 `rfm`에서 제외하는 공유 필터**를 사용한다. target 소유 샤드의 기존 Relation/Drop(`by:"z"` 포함)·역방향 커버로 이미 결정된 형태는 `rfm`에서 제외한다. 아직 판정 전인 실제 후보형은 기존 계약대로 유지한다. 불명확하면 text-only 유지. 중복 ID 쌍·역방향 중복은 금지한다.
- 최종 빌드는 계속 **`pnpm run build`**. 빌더나 persisted JSONL 스키마를 변경하지 않는다. SQLite의 meaning-level 병합/중복 출처가 있을 수 있으므로 관계 삭제의 최종 표시 효과는 실제 provenance를 고려한다.

### 4-B. 실행·토큰·PR 경계

1. **Stage 2 샤드 전체 완료 후 시작.** 최근 master에 머지된 Stage 3 생산 PR의 바로 다음 샤드를 선택하고, 해당 샤드의 Stage 2 완료 기록이 없으면 실행을 종료한다. Stage 2 Part 완료만으로 Stage 3를 시작하지 않는다. 같은 샤드 Relation/Drop을 수정하는 열린 Stage 2/3 PR이나 활성 작업이 있으면 대기한다. 정식 Polish 데이터 PR은 대기 사유가 아니다(§5).
2. **AI 청크: 관계 350~500행 목표**, 출발 Sense의 관계 목록은 **분할하지 않는다**. 한 청크에 여러 Sense를 묶을 수 있다. Source Sense별 전체 gloss를 한 번 제공하고, target 의미 구분에 필요한 경우 ID Sense 뜻풀이를 제공한다. Link Repair 대상은 동일 표기 전체 Sense·전체 gloss를 제공한다.
3. **최소 출력:** `chunk NN` 뒤에 `D 1 5 9`, `L 4 T1`, 또는 `none`만 출력. Keep은 별도 출력하지 않고 기존 Relation을 유지한다. 청크마다 새 AI 세션을 사용하고 이미 검토한 청크 전체를 반복해서 읽지 않는다. 재개용 로컬 checkpoint는 청크 완료 여부와 결정만 저장한다.
4. **Shard당 Stage 3 데이터 PR 한 개.** 모든 청크 완료 후 Relation/Drop에 한꺼번에 반영하고 기존 `validateRelationRows`/`verifyAccounting` 및 실제 DB 결과를 확인한다. 생산 PR은 **해당 샤드의 Relation/Drop 두 파일만** 변경한다. Stage 2와 Stage 3의 같은 샤드 작업 경합은 금지한다.
   - **청크 병렬 판정(#3149):** War Room Supervisor는 새로 시작하는 정제 샤드의 단계 CLI 청크를 오너 설정 `refine_max_parallel`(기본 16, 이전 이름 `stage3_max_parallel`) 범위에서 독립 answer-only 세션으로 동시에 판정할 수 있다. checkpoint 저장은 Supervisor의 단일 경로가 `save-chunk --chunk NNN --expect-view-sha256`(view digest 결속, 동일 입력 재저장은 `already_saved`, `decisions[]`는 행 순서 정렬)로 맡으며 완료 순서는 결과에 영향을 주지 않는다. worker는 다른 AI/CLI를 시작할 수 없고, 모델·effort·정책 카드·청크 크기·`apply → verify → PR` 흐름과 샤드당 PR 하나는 그대로다. 진행 중인 직렬 샤드와 `--batch/--part` 국소 Link Repair는 바뀌지 않는다. 공식 저장이 응답 내용 자체(D1의 누락·중복·미지 Sense·문법, S4의 유효 판정 없음)를 거부하면(#11365): D1은 읽기 전용 `salvage-chunk`가 같은 view의 정상 판정과 동일 중복을 보존하고, 판정이 없거나 충돌한 Sense만 같은 세션 resume 우선(불가하면 새 세션)으로 다시 판정해 합친 뒤 strict save한다. 정리만으로 미해결이 0개면(동일 중복·미지 번호) AI 호출 없이 바로 strict save한다. 남은 미해결 집합이 줄어드는 동안만 계속하며, 진전이 없거나 view가 바뀌면 응답을 보존하고 정지한다. S4는 해당 청크만 새 세션에서 1회 교정한다. 빠진 판정은 채우지 않는다.
5. **리뷰:** Repair는 전건 정확한 source/target Sense 및 gloss 확인, Drop은 실제 PR diff에서 위험도 기준 표본 검토. 4만여 관계를 리뷰 AI가 다시 전수 편집하지 않는다. 잘못된 ID·고아 후보 회계·유익한 연상의 체계적 부당 삭제는 blocker; 취향 차이는 blocker가 아니다. 문서·지침 변경은 **별도 `no-review` PR**로 분리한다.

### 4-C. Cross-shard와 기존 Stage 2 보호

- 샤드 S의 Stage 3 ID Relation 삭제로 다른 샤드 T의 역방향 후보 커버가 사라질 수 있다. **모든 `missing`을 자동 Drop하는 것은 금지.** 이미 준비되었거나 완료한 T의 실제 Stage 1 후보이고, **실제 머지된 Stage 3 데이터 PR의 변경 파일/삭제 ID 행을 확인하고 삭제 전후 후보 커버리지를 비교해 그 관계로 인해 커버가 사라졌음이 입증**되고, 현재 다른 처리 관계/Drop도 없을 때만 T 자신의 `drop-TTT`에 `by:"z"`를 추가하는 결정적 reconcile을 허용한다.
- **삭제 근거의 범위:** 실제 머지된 Stage 3 데이터 PR과 그 삭제 행을 기준으로 한 번에 계산한다. 정방향 `by:"z"` Drop이 있으면 보조 근거로 사용할 수 있지만 **필수 조건으로 삼지 않는다**. 정방향 후보가 다른 Relation에 계속 커버되어 Drop이 없더라도 삭제된 행 때문에 **역방향** 후보는 고아가 될 수 있기 때문이다. 일반 Stage 2 `amend`의 삭제는 Stage 3 PR 삭제가 아니므로 자동 reconcile에 포함하지 않는다. 후보마다 반복해 GitHub를 검색하거나 별도 영수증을 쌓지 않는다.
- **C-3 / 역방향 후보 충돌 방지:** 기존 Stage 2 신규 ID 행의 `rfm` 전체 자동 채움은 금지한다. 신규 Stage 2 ID 링크와 Stage 3 Link Repair 모두 **target 소유 Sense에서 이미 Relation/Drop/역방향 커버로 결정된 후보형을 제외**하는 동일 공유 함수를 사용한다. 특히 Stage 3가 S에 기록한 `by:"z"` Drop을 다른 샤드 T가 신규 링크의 `rfm`으로 다시 claim해 S의 verify를 깨뜨리지 않아야 한다. 다만 동일 ID 쌍을 T가 나중에 재승인할 수 있는 것은 별개 문제이며 T의 Stage 3에서 편집한다.
- 아직 Stage 2 준비 전인 T의 후보는 **미리 Drop하지 않는다**. T가 동철 다른 Sense와 연결할 가능성을 기존 Stage 2 판정에 남긴다. 같은 ID 쌍이 나중에 다시 승인되면 그 소유 샤드의 Stage 3에서 판단한다.
- 진행 중인 Stage 2 Part가 오래된 Relations를 기준으로 최종화하지 않게 **AI 판정이 끝난 후, materialize/premerge 전에 최신 master를 안전하게 반영**한다. 기존 AI 판단과 checkpoint를 보존하며 안전한 병합 불가 시 작업을 보존하고 명시적으로 정지한다. Stage 3 변경만으로 AI를 전수 재실행하지 않는다.
- 영향 샤드 확인은 실제 변경된 Relation의 **양 끝 Sense 소유 샤드** 중심으로 하고, 자기 Drop/Candidate·공유 검증 코드·Canonical 등 기존 입력 변화는 계속 감지한다. 불명확한 경우 안전하게 verify한다. 재검증을 위한 새 SHA 영수증, 정책 digest, 전체 Sense 감사 원장, 범용 stale 시스템은 만들지 않는다.
- Stage 3 순차 위치는 최근 머지된 생산 PR을 확인해 정하며, Store에서는 진행 중인 작업만 기존 절차로 복구한다. 실제 머지 후 해당 샤드의 검증과 완료 처리는 유지한다.

### 4-D. 편집 판단

- **Drop:** 활용형/같은 어근의 단순 어미 변이 (`깜빡대다→깜빡이다`, `어정대다→어정거리다`), 형식만 바뀐 명사화 (`조퇴하다→조퇴`), 반복 (`팔딱하다→팔딱팔딱`), 가치 없는 같은 뜻 되풀이, 잘못 결속된 Sense 및 **작가가 활용할 수 있는 연상 경로가 없는** 관계. `팔딱하다 s1→심장`, `어정대다→낙타`는 정확한 출발 Sense와 표현 가치를 개별 검토하며, 단지 멀거나 낯설다는 이유로 자동 Drop하지 않는다.
- **Keep:** 실제 문장/장면/감각의 새로운 선택지를 여는 `깜빡대다→가물가물`(기억 Sense), `→점멸/명멸`(빛 Sense) 등. 낯설거나 Tier가 높다는 이유만으로 일괄 삭제하지 않는다.
- **판정 시야:** 출발 Sense의 해당 샤드 소유 Relation 전체를 함께 보고 중복과 선택지를 비교한다. ID 삭제가 역방향에도 미치는 영향을 감안한다. 형태 패턴을 정규식으로 자동 Drop하지 않는다.

**프롬프트(은퇴, #10357):** Stage 3 생산이 끝나 `s3_chunk`·`s3_fix`·`s3_policy_card` 템플릿과 War Room Stage 3 spec은 제거되었다. 정제 라인은 S4·D1 템플릿만 등록한다.

**구현 이력·파일럿:** [#2450](https://github.com/neverworkalone/typewriter/issues/2450)은 정책·Stage 2 회계/최신 master/reconcile·Stage 3 CLI·War Room 연계의 구현 계획이었다. 파일럿 및 각 샤드의 실제 완료 여부는 [#2455](https://github.com/neverworkalone/typewriter/issues/2455)의 실행 결과와 **머지된 Stage 3 데이터 PR·검증 상태**로 판단하며, 계획 이슈의 종료만으로 완료 처리하지 않는다. 삭제율 목표는 없다.

### 4-E. Stage 4 — 확정 선별 기반 Polish (#9928, #9929, #10174)

**목적:** Stage 3 전체 완료 뒤 해당 샤드의 확정 `data/relation-selection/selection-SSS.jsonl`을 읽고, `d:"p"` Sense만 #8777과 같은 기준으로 Add/Drop/Set/재결속한다. AI가 P/S/E를 다시 선별하지 않는다. 편집 기준은 [relation-editorial-policy.md](relation-editorial-policy.md)의 *Polish and Stage 4* 절, 생산 지시는 [#9929](https://github.com/neverworkalone/typewriter/issues/9929)다.

- **CLI:** `scripts/relation/s4-cli.mjs`(`pnpm run relation:s4`). Refinement 코어(`createRefineCli`)와 keyed 규칙 `scripts/relation/refine/rules/s4.mjs`로 이루어진다. 결정은 base 행 번호가 아니라 **관계 키**에 묶인다. 데이터 변경은 모두 Polish 쓰기 경로(§5, `polish-cli.mjs apply`)의 **Relation 전용 모드**를 거친다.
- **Relation 전용 (#9929):** Candidate·Drop 회계는 Stage 3까지이고, S4부터는 Relation만 다룬다. S3 전체 완료가 S4의 착수 조건이므로 별도 전환 설정은 없다.
  - 읽는 것: Canonical, 확정 선별, 현재 승인 Relation.
  - 쓰는 것: Relation 파일뿐이다. 새 행의 출처는 `by:"p"`다(선별값 `d:"p"`, Drop 파일의 `p`와 다르다).
  - 하지 않는 것: Stage 1 Candidate·Drop 파일 읽기, 고아 후보 계산, `p`·`z` 추가, Add가 cover하는 기존 Drop 삭제, Candidate 회계(`verifyAccounting`) 비교. 과거 Drop에 같은 연결이 있어도 Add는 Drop 파일을 그대로 둔다.
  - 유지하는 것: 공통 `validateRelationRows`(정확한 Sense 결속, 중복·역중복, 필드·타입, action POS — Add·Set이 있는 파일, drop만 있는 파일은 제외, §5-B), `assertScope` 편집 범위, 관계 키 충돌 해결.
  - prepare·refresh·apply·amend·decisions·verify·replay가 같은 계약을 쓴다. Drop 파일을 바꾼 S4 PR은 범위 오류다. S2/S3와 단건 Polish(#8777, `show`의 `p` 문맥 포함)는 기존 회계를 그대로 쓴다.
- **입력:** §5-D의 정확한 전체 Sense ID·전수·순서·필드/값 검사를 재사용한다. 해당 샤드 파일이 없거나 잘못되면 입력 오류로 종료하며 자체 선별 또는 기본값으로 대체하지 않는다. 전체 428개 선별 완료를 추가 선행 조건으로 삼지 않는다.
- **청크:** 확정 `p` Sense만 record별로 묶어 보여 준다. 관계 없는 `p`도 포함하며, `s/e`는 독립 판단 대상으로 전달하지 않는다. 각 Sense 아래에는 자기 정방향·text 관계와, 어느 샤드에 저장되었든 그 Sense를 target으로 갖는 역방향 ID 관계를 둔다. record는 나누지 않고, 관계 수(빈 Sense는 1) 350~500 기준으로 청크를 만든다. 같은 샤드의 두 `p` Sense 사이 관계는 양쪽에 모두 보인다. 상대 `s`의 뜻과 관계도 `p`의 편집 문맥으로 유지하며, `e`는 기존 authoring 제외 규칙을 따른다.
- **판정 문법:** `D <n...>`, `C <n> <type> <tier>`, `A <j> <sense_id|"text"> <type> <tier>`, `B <n> <sense_id|"text"> [<type> <tier>]`(상대 끝 재결속), `M <n> <j|sense_id>`(같은 표제어의 다른 Sense로 이동; 표시되지 않은 sibling은 `lookup`의 정확한 ID 사용), 또는 `none`. 정확한 Canonical 대상은 청크당 한 번 묶어 실행하는 `lookup --text a,b`로 찾는다. Add/재결속에 새 Canonical 조회가 필요하지 않은 청크에는 실행하지 않는다. AI의 `skip` 재선별 문법은 사용하지 않는다.
- **save-chunk:** 문법은 맞지만 적용할 수 없는 줄은 그 줄만 폐기하고 보고한다. 해당하는 경우는 모르는 번호·Sense ID, 이미 있는 관계, 자기 record 대상, action 대상 POS, 선별된 `p`의 독립 편집 범위를 벗어난 판단, `e` Sense로의 Add·재결속·이동이다. `e` 여부는 **상대 Sense가 속한 샤드의 확정 선별 파일**로 판정하며(생산 샤드 선별표만 보지 않는다), apply·amend도 같은 기준으로 거부한다. 참조한 상대 샤드의 선별 파일이 없거나 잘못되면 그 줄만 폐기하지 않고 입력 전체를 입력 오류로 중단한다. 유효한 판단이 하나도 남지 않은 응답은 저장을 거부한다(`none`을 대신 만들지 않는다).
- **apply:** 모든 청크의 결정을 키 단위로 해결한 뒤 HEAD 기준으로 Polish 계획을 한 번 세우고 바뀐 파일을 원자적으로 쓴다.
  - 같은 편집은 한 번만 적용한다.
  - 같은 키(기존 키와 재결속·Add가 새로 만드는 키 포함)를 다투는 결정은, 저장 source Sense를 검토한 청크의 결정 → 낮은 청크 번호 → 고정 내용 순으로 하나만 남긴다.
  - 재결속(Drop+Add)은 통째로 이기거나 진다. 저장·AI 종료 순서는 결과에 영향을 주지 않는다.
  - 같은 checkpoint로 다시 실행하면 `already-applied`다. 바뀐 것이 없으면 `no-change`다.
- **띄어쓰기 (#12401, §5-E):** 편집 범위 안의 띄어쓰기 text-only 행은 apply가 강제 DROP으로 계획에 넣고(결과 `forced_text_drops`), 그 키를 건드리는 결정과 금지된 Add를 가진 결정은 통째로 `discarded`가 된다. save는 띄어쓰기 Add·재결속과 그 행의 C/B/M을 줄 단위로 폐기하고, amend는 그 키를 되살리거나 바꾸는 줄을 거부하며, verify는 금지된 Add와 남은 띄어쓰기 text-only 행을 `s4-spacing`(S5는 `s5-spacing`)으로 보고한다. 청크 view와 checkpoint 형식은 바뀌지 않는다.
- **편집 범위:** 모든 편집은 생산 샤드의 확정 `p` Sense에 직접 연결된 관계와, 그 관계의 정당한 Sense 재결속뿐이다. 다른 `s/e` Sense의 독립 편집으로 확대하지 않는다. 이 검사는 apply/amend 공통 함수 하나(`assertScope`)가 맡는다. 역방향만 고쳐 생산 샤드 파일이 바뀌지 않는 PR도 정상이다. 바뀌는 파일은 어느 샤드든 `data/relations/` 아래 Relation 파일뿐이다.
- **리뷰 경계:** Stage 1은 독립 Git checkout에서 허용된 Relation 파일 변경과 구체적인 기술적 결함만 확인한다. 의미 재판정·표본 검사·CLI 검증 중복·생산 자료 및 verify 증거 요구·verify 재실행은 금지한다. 접근 불가능한 생산 자료는 차단 사유가 아니다. 공식 apply/amend/replay/verify 및 기존 CI는 유지한다.
- **PR·리뷰 수정:** PR 제목 `[S4/<Model>] SSS`, 본문 `Refs #9929`. `decisions --base`는 base..HEAD의 관계 키 차이에서 PR의 Add/Drop/Set을 복원한다(원장 없음). `amend`는 `A|C <source> <target|"text"> <type> <tier>`, `D|K <source> <target|"text">` delta를 적용해 PR base에서 같은 Relation 전용 Polish 계산을 다시 한다. 관계 조회, 계획, 검증은 모두 같은 Git base에 결속된다. 같은 논리 편집이면 apply와 같은 bytes가 나온다.
- **검증:** `verify --shard SSS --base <merge-base>`는 PR 편집이 닿는 샤드(편집된 Sense의 소유 샤드와 생산 샤드)를 `shards`로 계산한다. 그중 구조 검증 대상 `validated`의 Relation 무결성(`verifyRelationIntegrity`, 공통 `validateRelationRows`)을 한 번의 실행으로 검사한다(Canonical 1회 로드, Candidate·Drop 미로드). 결과의 `counts`는 `shards`와 `validated` 전체를 담으며, 검증하지 않은 샤드는 줄 수만 센다.
  - `validated`는 두 가지다. ① 변경 파일 중 **순수 삭제로 증명되지 않은** 파일의 샤드: 남은 줄이 원본 줄과 같고, 순서와 개수도 원본을 넘지 않아야 순수 삭제다. ② 모든 Add/Set의 source·target 소유 샤드.
  - 줄만 빠진 파일은 다시 검사하지 않는다(§5-B와 같은 계약). 같은 줄의 중복 추가, 같은 키의 필드 변경, 줄 이동은 관계 키 diff가 없어도 검증 대상이다.
  - 다른 샤드 문맥은 Relation 파일을 한 번씩만 읽어 각 검증 샤드에 나눠 준다. 결과는 샤드별 `loadShardTouchingRelations`와 같다(#10331: 샤드 001 실데이터에서 영향 샤드 240개를 다시 검사하는 데 955.8초가 걸렸다). 구조 검사 대상이 80개 샤드 이상이면 샤드별 검사 대신 빌드의 전체 코퍼스 검증기(#9922, 코퍼스 전체에 중복 인덱스 하나)로 모든 Relation 파일을 한 번에 검사한다. 행 검사는 같고 나머지 파일까지 포함한다(샤드 017 실데이터: 387개 샤드 검사가 200초·3.6GB에서 75초·1.7GB로). 행 오류는 파일 이름을 붙인 같은 `rows` 오류로 보고한다. War Room은 최종화·리뷰 수정·replay 뒤 이 명령을 쓴다. 충돌 replay는 `replay-cli --relations-only`다(§5-C). 최종화는 첫 push 전에 작업 기준 이후 머지된 master가 이 commit과 같은 shard 데이터 파일을 바꿨으면 같은 관계 키 replay로 먼저 반영하고, 그 HEAD를 한 번 verify해 제출한다(리뷰 뒤 replay·재검증·재리뷰를 줄인다; replay가 불가하면 기존처럼 리뷰 중 replay로 넘긴다). 머지 후 완료 표식 `s4_ok_SSS`는 생산 샤드에만 남기며, 값은 머지 변경의 `merge_sha`다(#10338). 마지막 샤드(428)만 머지 변경을 verify한 뒤 기록하고, 그 밖의 샤드는 머지 후 verify 없이 기록한다(오너 결정, PR #11494). 머지 후 verify는 되돌리지 못하는 사후 경보일 뿐이고, 머지된 데이터의 결함은 발행 전 어느 때든 관계 키로 고칠 수 있으며, 다음 샤드 최종화 verify(영향 샤드 거의 전부)와 Deep CI가 이를 찾는다. 결함이 있는 샤드 파일을 바꾸는 이후 S4 PR은 verify를 통과하지 못하므로 결함 위에 편집이 쌓이지 않는다. 이후 master가 움직여도 정리 Retry는 다시 verify하지 않는다.
- **무변경 완료:** `p=0`이면 청크와 AI 호출 없이 apply까지 진행한다. `p`가 있으면 모든 대상 청크가 정상 판정·저장되어야 한다. apply가 `no-change`이면, War Room은 그 HEAD를 위 verify로 확인한다. 그다음 `s4_nochange_SSS`를 기록하고 commit·PR 없이 worktree를 정리한다. 다음 샤드 선택은 마지막 머지 PR 뒤의 연속된 무변경 완료를 이어서 건너뛴다.
- **실패와 Skip은 다르다:** 정책 거부는 Keep-all로 저장하지 않는다(`refusal_keep_all=False`). 판단이 없는 응답은 응답 누락 경로로 보낸다.
- **record 단위 Policy Skip (#10047, `refusal_records`):** provider의 공식 구조화 거부는 실행 view(launch digest로 증명)의 Canonical record에만 결속한다.
  - record가 하나인 청크는 그 record로 확정된다.
  - 여러 record인 청크는 거부된 청크에 한해 record마다 독립 task를 **1회** 실행한다. `read-chunk --chunk NNN --record <id>`가 청크 번호와 청크 전체 digest를 그대로 쓰는 하위 view를 준다. 다시 거부된 record만 확정한다. 더 분할·재시도하거나 모델·프롬프트를 바꾸지 않는다.
  - Supervisor는 정상 record 판정과 `P <record_id...>`를 합성해 기존 `save-chunk --chunk`로 한 번 저장한다. 모두 `none`이면 `none`을 저장한다.
  - `P`는 제공된 record의 대상 `p` Sense를 `policy` 결정으로 남긴다. 선별 파일의 `s/e`를 변경하지 않으며, 그 `p` Sense에서 나온 편집은 없다. 기존 Relation은 그대로 두며, 다른 정상 Sense의 정·역방향 편집은 공통 계약을 따른다.
  - 없는 record, 중복, 같은 record의 대상 Sense 편집과 함께 쓴 `P`는 저장 전체를 거부한다. AI 답변 문법에는 `P`가 없다.
  - apply·PR 본문·무변경 로그는 입력 `selection: {p,s,e}`와 실제 처리 `polished`·`policy_skipped`를 구분한다. `skipped`는 입력 `s`, `excluded`는 입력 `e`이며, AI가 새로 판단한 Skip 수가 아니다. 확정 record는 기존 수동 Issue 경로(`[Policy Skip][S4/…]`)에 record ID·표제어·Sense·청크·사유를 남긴다. 별도 blacklist·원장은 없다.
  - 결속할 수 없는 거부, 판정이나 공식 거부를 얻지 못한 record 실행(실패·누락·중단)은 그 청크를 `HELD`로 미완료 유지한다. 다른 청크는 계속한다. 나머지가 끝나면 `[Policy Hold]` 보고와 함께 최종화하지 않고 멈춘다.
- **실행:** Stage 3 전체 완료 뒤 War Room 정제 라인이 샤드 001부터 차례로 실행한다(운영 설정은 `tools/warroom/README.md`의 *Stage 4 운영 설정*). 완료한 샤드는 이후 단건 Polish나 다른 샤드의 역방향 편집으로 파일이 바뀌어도 다시 열지 않는다. 첫 샤드 파일럿의 확정 `p/s/e` 수와 실제 처리 `p` 수, Add/Drop/Set 수, 처리 시간, 토큰은 PR 본문·무변경 완료 로그의 기존 집계로 확인한다.

### 4-F. D1 — 생산 PR 검증·리뷰 경계 (#10171, #10274)

D1([#10171](https://github.com/neverworkalone/typewriter/issues/10171))은 확정 `d:"s"` Sense 중 #10171 §3.2의 11개 전체 Drop 범주에 명확히 해당하는 Sense에 닿는 Typewriter-authored Relation 중 **그 샤드가 소유한 `data/relations/relation-SSS.jsonl`에 저장된 행**을 삭제하는 Relation 전용 정제다(#10330). 이 절은 생산 PR의 검증·리뷰 경계만 정한다. 범주와 의미 경계(#10171 §3)는 바꾸지 않으며, #10171 §4·§5에 남은 생산 단계의 광범위한 Relation 검증·의미 리뷰 요구를 이 범위에서 대체한다.

- **책임:** P/S/E는 #10174 결과를 그대로 소비하고, D1 입력을 정확한 `s` Sense로 한정하는 것은 공통 입력 코드가 맡는다. 범주 적용은 D1 작성 모델이 맡는다(명확하면 D, 해당하지 않거나 불명확하면 정상 비대상/보류). 판정에 따른 정확한 삭제 및 공식 apply/verify는 Supervisor·CLI, Stage 1 `+1/-1`은 Git에서 확인 가능한 변경 경로·삭제 전용 형식·구체적 기술 결함만 보는 리뷰어, 전체 사전의 구조·무결성은 기존 빌드·Deep CI가 맡는다. 삭제량·비율 목표는 없고, 거부·실행 실패·파싱 실패를 D나 정상 비대상/보류로 메우지 않는다.
- **D1 verify = 삭제 정확성만:** 확정 D 집합과 실제 변경을 대조한다. ① base 시점 자기 파일(`relation-SSS.jsonl`)에서 D Sense에 직접 연결된 authored Relation의 삭제 누락이 없다(최신 승인 키는 그대로 남아야 한다, §4-G·#10517). ② D와 무관한 행을 삭제하거나 행을 추가·수정하지 않았다. ③ 남은 행과 공식 보호 대상(Canonical·`direct/antonym`·승인된 참조 투영)은 그대로이며 `data/relations/relation-SSS.jsonl` 하나만 바뀌었다. 다른 샤드 파일에 저장된 `T → SSS의 D Sense` 원본이 남는 것은 실패가 아니다(그 샤드의 후속 D 단계·S4가 자기 기준으로 다룬다). 정확한 Sense ID·관계 키·정/역방향·text-only는 이 범위를 집행하는 데 필요한 만큼 쓴다. 다른 끝점이 `p`나 비대상/보류라는 이유로 D에 연결된 관계를 보존하지 않는다. 생산 verify에 영향 샤드 전체 Relation 무결성, Canonical 전수, Candidate·Drop 회계, 빌드·Deep CI를 다시 넣지 않는다. 전역 검증 함수와 기존 빌드·Deep CI는 그대로 유지한다.
- **리뷰 경계:** 독립 checkout에서 해당 샤드 Relation 파일 하나의 수정 및 기존 행 삭제만 확인한다. 의미 판정·표본·삭제량 평가, 생산 로그·checkpoint·prepared view 접근, verify 증거 요구 및 재실행은 금지한다. 접근 불가능한 생산 자료는 차단 사유가 아니다. 기존 생산 apply/verify 및 CI는 유지한다.
- **승인 순서:** 삭제 verify 통과 → 생산 PR(`[D1/<Model>] SSS`, `Refs #10171`) → Stage 1 경량 기술 리뷰 `+1`(`docs/review/prompts/d1.md`) → Stage 2 같은 HEAD 필수 CI·머지(`REVIEW.md`). verify 실패·미완료는 승인 상태가 아니다. 코드·프롬프트·판정 기준 변경이나 혼합 PR은 정상 코드 리뷰를 받는다. D1 생산 데이터 PR은 `no-review`가 아니다.
- **비용:** PR 보고는 기존 apply·판정·verify 결과(대상 샤드, 판정 집계, 실제 삭제한 고유 관계 수, 변경 파일 수, 검증 결과, 미처리 사항)를 재사용하며 전체 Relation diff를 다시 해석하지 않는다. 모든 판정의 상세 `decisions` 목록은 정상 생산·리뷰의 필수 경로가 아니다. 실제 이의 제기·수정 때 해당 Sense만 조회한다. checkpoint/view의 정확한 결속과 amend 보존 계약은 유지한다. 리뷰용 검증 재실행, 원장·해시·영수증은 만들지 않는다.
- **수정·재실행:** 확인된 오류는 해당 Sense의 뜻풀이·범주·판정만 조회해 기존 amend/FIXING으로 고친다. 다른 D 끝점의 삭제 효력과 동시 변경은 공통 관계 키 계약대로 보존한다. amend/replay로 실제 변경이 달라지면 삭제 verify만 다시 하고 새 HEAD를 좁게 재리뷰한다. 완료한 배치는 후속 정상 편집 때문에 다시 열지 않는다. 같은 오류가 반복되면 공통 프롬프트·규칙·코드 작업에서 고친다.
- **남는 위험:** 범주 밖 Sense를 D로 잘못 분류하는 의미 오류는 verify나 빌드가 잡지 않는다. 명확한 범주만 D로 고르고 애매한 것은 남기는 작성 원칙으로 줄이며, 매 PR 의미 재심사로 보완하지 않는다.

### 4-G. D1 — CLI와 실행 계약 (#10171)

**목적:** 확정 선별의 `d:"s"` Sense가 [#10171](https://github.com/neverworkalone/typewriter/issues/10171) §3.2의 11개 전체 Drop 범주에 명확히 해당하는지만 판정하고, 해당 Sense에 직접 닿는 승인 Relation 중 **자기 샤드 파일 `relation-SSS.jsonl`에 저장된 행**을 모두 지운다(#10330). 다른 샤드 파일은 정제용으로 읽지도 쓰지도 않는다. ID 관계 원본 한 행은 제품에서 양방향으로 투영되므로, 그 행을 지우면 양방향 표시가 함께 사라진다. 관계별 일부 Drop은 하지 않는다. **S3 전체 완료** 뒤 시작하며, S4 완료는 기다리지 않는다(#10517). S3 전체 완료(`s3_ok_001`~`s3_ok_428`)는 최초 신규 D1 001에서만 확인하고, 미완료면 `unready`로 끝난다. 002 이후는 기존 `RefineOps.choose`대로 최신 D1 생산 PR + 연속 공식 no-change의 다음 샤드이며 S3·S4 완료를 조회하지 않는다. S4도 D1을 기다리지 않는다. 각 라인은 001→428 순차이고 라인별 DB/PR 점유만 자기 라인을 막는다. 이후 D 단계도 같은 샤드의 직전 D 단계 완료를 바탕으로 자기 파일을 정제하는 것이 원칙이며, 각 단계의 기준·구현은 따로 확정한다.

- **CLI:** `scripts/relation/d1-cli.mjs`(`pnpm run relation:d1`). Refinement 코어와 keyed 규칙 `scripts/relation/refine/rules/d1.mjs`로 이루어진다. 쓰기·검증·replay는 S4와 같은 Relation 전용 경로(§4-E, §5)다. Candidate·Drop은 읽지도 쓰지도 않는다.
- **청크:** 확정 `s` Sense 중 자기 파일의 승인 Relation이 하나라도 닿는(source·ID target·text source) Sense만 record별로 묶는다. 자기 파일에 닿는 Relation이 없는 `s`(다른 샤드 파일에만 연결된 Sense 포함)는 이 샤드가 지울 것이 없어 판정하지 않고 보고에 `no_relations`로 남긴다. 청크는 약 100 Sense(90~100, record는 나누지 않음)다. 모델에는 표제어·동형어 번호·품사·뜻풀이만 보인다(`W <표제어> <동형어 번호|->`, `S<n> <품사> <뜻풀이>`). 관계 목록은 보이지 않는다.
- **판정 문법:** `chunk NNN` 다음에 보인 모든 Sense마다 정확히 한 판정을 쓴다. `D <n> <1-11>`(전체 Drop과 범주 번호), `N <n...>`(비대상), `H <n...>`(판단 보류 — 현재 관계를 바꾸지 않는다).
- **save-chunk는 엄격하다:** 빠진 Sense, 중복·상충 판정, 없는 번호·범주·줄은 응답 전체를 거부하고 checkpoint를 바꾸지 않는다. 빠진 판정을 `N`·`H`·`P`로 채우지 않는다. 제공자 거부는 S4와 같은 record 단위 Policy Skip `P <record_id...>`(#10047)이며 그 Sense의 관계는 그대로 둔다.
- **apply:** 실행 시점의 자기 파일에서 `D` Sense가 source 또는 ID target인 키를 모아 한 번씩 Relation 전용 Polish drop으로 지운다(그 파일만 읽고 쓴다). 양 끝이 모두 `D`인 관계도 한 번이다. text-only 행은 source 기준이다. 지울 것이 없으면 `no-change`이고 기존 무변경 완료를 쓴다.
- **판정 보존:** D1 PR은 Sense 판정이 내용이다. Relation diff만으로는 어느 Sense가 어떤 범주로 `D`였는지, `N`·`H`·`P` 구분을 복원할 수 없다. 그래서 apply 뒤에도 checkpoint와 그 판정이 결속된 prepared view(`.warroom-scratch/relation-d1-SSS*`, 커밋하지 않음)를 지우지 않는다(`keepDecisions`). 각 판정은 자기 청크 view의 digest를 가진다. report·decisions·amend는 이 자료를 읽고, view가 digest와 다르거나 판정과 맞지 않으면 fail closed한다. 새 worktree로 옮길 때는 최신 checkpoint와 원래 view를 함께 옮긴다. 현재 Relation으로 view를 다시 만들어 옛 번호를 붙이지 않는다. 배치 정리가 이 scratch를 지운다. 별도 원장·커밋되는 판정 파일은 없다.
- **PR·리뷰 수정:** PR 제목 `[D1/<Model>] SSS`, 본문 `Refs #10171`. `report`와 `decisions --base`는 Sense별 판정·범주, 집계(검토 Sense, D/N/H/P, 범주별 D, `no_relations`), 지운 고유 관계 수, 변경 파일·diff 줄 수·바이트를 준다. `--senses`는 그 Sense의 자기 파일 base 관계와 이 PR의 drop/keep을 붙인다. `amend`는 `D <sense_id> <1-11>`, `N <sense_id>`, `H <sense_id>`로 보존된 판정을 고친다(`P`는 고치지 않는다). 새 판정은 메모리에서 먼저 계산하고, 그 전체 `D` 집합으로 PR base에서 결과를 다시 만든다. 한 끝의 `D`를 철회해도 다른 끝이 `D`이면 그 관계는 계속 지워지고, 되살아나는 관계는 base 행 그대로 돌아온다. Relation 파일과 checkpoint는 한 번의 설치·복원 단위로 함께 쓰여, 실패하면 둘 다 이전 상태다.
- **검증 (§4-F의 삭제 verify):** `verify --shard SSS --base <merge-base> [--judgments <worktree>]`는 보존된 판정과 base..HEAD의 관계 키 diff만 비교한다. (1) base 시점 자기 파일에서 `D` Sense에 닿던 승인 Relation이 모두 삭제됐는가, (2) 그 밖의 변경이 없는가(`relation-SSS.jsonl` 하나만, drop만, 삭제된 키는 모두 `D` Sense에 닿음)를 보고, 위반을 한 번에 `d1-scope`로 보고한다. (1)의 예외는 **최신 승인 키**뿐이다: ① 이 PR의 관계 키 replay가 최신 값으로 남긴 키(#10338) — `base..HEAD`(머지 후에는 `--judgments` worktree의 PR HEAD까지) 안의 merge commit 중 자기 파일이 두 부모의 공식 3-way merge(`mergeJsonl`) 결과와 정확히 같은 것의 충돌 키, ② D1 작업 기준 이후 승인된 master 쪽에서만 새로 생긴 키(#10517) — 작업 기준은 PR HEAD의 first-parent 체인 중 `base`에 없는 가장 오래된 커밋의 첫 부모(replay 이전 준비 기준; squash 후에는 `--judgments`의 PR HEAD로 계산)이고, 그 시점 자기 파일에 없고 `base`에 있는 키다. replay 없이 깨끗이 squash merge된 경우에도 같다. 이 키들은 최종 HEAD에 `base` 값 그대로 남아야 하며, D1이 지우거나 바꾸면 실패한다. 원래 작업 기준에 있었고 최신 측 변경도 없는 D 행의 누락, 무관한 삭제, Add/Set, 다른 파일 변경, 판정/view 결속 오류는 그대로 실패한다. Git 조회 실패는 예외를 넓히지 않고 실패한다. `amend`도 같은 키 집합을 다시 지우지 않는다. 별도 기록은 남기지 않는다. 샤드마다 전체 Relation 무결성을 다시 검사하지 않는다. 사전 전체의 구조적 무결성은 빌드와 Deep CI가 맡는다. 판정은 배치 worktree에 있으므로, 깨끗한 검증 checkout에서는 `--judgments`로 그 worktree를 가리킨다. S4와 공통 Relation 검증기는 바꾸지 않는다.
- **실행:** S3 전체 완료 뒤(최초 001에서만 확인, S4 완료와 무관) War Room의 **Drop 라인**(정제 엔진의 두 번째 라인, Board의 Refinement 아래 `Drop` 칸)이 샤드 001부터 차례로 돌린다. Refinement 라인(S4)과 병행하며, 다른 라인의 Relation 전용 PR은 점유로 보지 않고 키 충돌은 `replay-cli --relations-only --drops-only`가 처리한다(#10338: 같은 관계 키 3-way merge, base→ours가 기존 행 삭제뿐인지 확인하고 자기 파일만 검증하며 다른 샤드 Relation 파일은 읽지 않는다). War Room의 verify(최종화·리뷰 수정·replay·머지 후)는 판정이 남아 있는 배치 worktree를 `--judgments`로 넘기며, 머지 후에는 머지된 변경(`merge_sha^1..merge_sha`)만 검증한다. 완료(`d1_ok_SSS`, 값은 검증한 `merge_sha`)는 그 시점 자기 파일 정제의 완료 사실이며, 후속 S4·Polish의 정상 변경이나 다른 샤드에 남은 관계 때문에 취소·재실행하지 않는다. **독립 실행(#10517):** `p`(S4)와 `s`(D1)는 판정 대상의 구분일 뿐 Relation 쓰기 범위는 겹칠 수 있다. 새로 준비하는 배치는 당시 승인 데이터를 읽으므로, S4가 먼저 만든 관계를 이후 D1이 지울 수도, D1 이후 S4가 관계를 추가할 수도 있다. 실행 순서와 무관한 최종 관계 집합을 보장하지 않으며, 과거 D 판정을 영구 삭제 규칙으로 적용하거나 `s` target을 금지하지 않는다. 동시 PR은 최신 승인 키 우선으로 합친다: 오래된 S4 Set이 최신 D1 삭제와 겹치면 replay가 삭제를 보존하고 나머지 S4 편집을 적용한다(S4 verify는 완화하지 않는다). 운영 설정은 `tools/warroom/README.md`의 *Drop 라인 — D1 운영 설정*이다.

### 4-H. D2 — Skip Sense 추가 전체 Drop (#11941, #11943)

D2([#11941](https://github.com/neverworkalone/typewriter/issues/11941))는 D1 다음의 Drop 라인 단계다. 범주와 판단 경계의 권위는 #11941이고(모델 카드 `tools/warroom/prompts/d2_policy_card.md`), 실행 구조는 §4-G의 D1과 같다. 아래는 D1과 다른 점만 적는다.

- **CLI:** `scripts/relation/d2-cli.mjs`(`pnpm run relation:d2`). D1의 규칙 `rules/d1.mjs`(`createDropRule`)에 D2 프로필 `rules/d2.mjs`를 준 것이다.
- **Mechanical Drop:** 확정 `s` 중 자기 파일의 Relation이 닿고 Canonical lemma에 띄어쓰기가 있는 Sense는 `prepare`가 D로 정해 checkpoint의 `mechanical`에 AI 판정과 구분해 기록한다. `search_forms`·뜻풀이는 보지 않고, p/e에는 적용하지 않는다. AI 입력에서 제외되며 `amend`로 바꾸지 않는다. `report`·`decisions`에는 판정 `M`으로 보인다.
- **AI 판정:** 남은 Sense만 보인다. `D <n> <1-11|A1-A8>`, `N <n...>`, `H <n...>`. AI 대상이 0개면 청크가 없고 AI 세션 없이 apply로 간다.
- **품사별 허용 범주(#11963, #11941 §3.3):** Canonical 품사가 `verb`·`adjective`(보조 용언 포함)인 Sense는 범주 9·11만 D이고 1~8·10·A1~A8은 금지다. 기타 품사는 19개 범주를 모두 쓰며, Mechanical Drop은 모든 품사에 우선한다. 다른 끝점의 D로 인한 관계 삭제는 그대로다. `save-chunk`와 `amend`는 금지 D를 거부하고(N/H로 바꾸지 않는다) `salvage-chunk`는 미해결로 남긴다. `apply`와 `verify`는 보존된 금지 D를 실패 처리한다. 따라서 구 정책 checkpoint는 그대로 적용되지 않는다. 열린 PR은 `amend`로 교정하고, 미적용 checkpoint는 `apply`가 Sense를 명시해 중단하므로 오너에게 보고한다.
- **apply·verify:** 삭제 대상은 Mechanical D와 AI D의 합집합이다. `verify`는 Mechanical 조건을 Canonical에서 다시 계산해 AI 판정과 합친 집합과 실제 삭제 diff를 대조한다(`d2-scope`). 최신 승인 키 예외, amend, replay, 머지 후 verify는 D1과 같다.
- **집계:** 확정 s, `no_relations`, Mechanical D, AI D/N/H, Policy Skip, 범주별 AI D, 삭제한 고유 관계 수. 무변경 완료도 같은 집계를 남긴다.
- **착수:** Drop 라인의 기존 Start가 첫 미완료 단계를 고른다. D1 최종 완료(`d1_ok_428`, 무변경 완료 포함)는 D2 001에서만 확인하고, 이후는 D2 자체의 최신 생산 PR과 연속 무변경 완료로 001→428 진행한다. S4는 기다리지 않는다.
- **PR·리뷰:** `[D2/<Model>] SSS`, `Refs #11941`, 자기 `relation-SSS.jsonl` 하나. 리뷰 범위는 D1(§4-F)과 같다(`docs/review/prompts/d2.md`).
- **운영 설정:** `assignments.d2`가 없으면 `assignments.d1` 설정을 쓴다(`RefineSpec.profile_fallback`). 지정하면 그 값이 우선한다(`tools/warroom/README.md`).

### 4-I. D3 — Policy Sense 기계적 Drop (#12313, #12318, #12401)

D3([#12313](https://github.com/neverworkalone/typewriter/issues/12313))는 D2 다음의 Drop 라인 단계다. **AI를 호출하지 않는다.** 모든 삭제를 Canonical·확정 선별·자기 `relation-SSS.jsonl`로부터 결정적으로 계산한다. Policy는 보존 우선이므로 데이터로 결정할 수 없는 것은 보존한다. D2의 판정 규칙과는 분리되어 있고(`rules/d3.mjs`), D1·D2의 동작은 바뀌지 않는다.

- **대상:** 확정 `p` 중 자기 Relation 파일의 승인 Relation이 닿는(source 또는 ID target) Sense. 닿는 것이 없으면 `no_relations`. `s/e`는 판정하지도 재선별하지도 않는다.
- **① 띄어쓰기 text-only 개별 DROP:** source가 `p`이고 `tt`에 내부 띄어쓰기가 있는 text-only 행은 하나씩 삭제한다. 그 Sense의 다른 정상 행은 남는다. ID Link는 source/target Canonical lemma의 띄어쓰기만으로 삭제하지 않는다(D2의 lemma 띄어쓰기 Mechanical Drop은 D3에 적용하지 않는다). 판정 대상은 정확한 lemma와 `tt`뿐이고 `search_forms`·뜻풀이·후보 문자열은 보지 않는다.
- **② 결정적 범주의 Sense 전체 Drop:** 범주가 데이터로 증명되는 `p` Sense는 자기 파일에서 그 Sense가 닿는 모든 행을 삭제한다. 현재 Canonical(Sense 필드 `id/pos/gloss/relations`)에서 결정 가능한 것은 **범주 11(참조 전용)**뿐이다: 뜻풀이 전체가 빌드 파서 `parseArrowReference`(`scripts/build/gloss-arrow-reference.mjs`)로 읽히는 `→ <표제어>` 참조 하나이고 그 뒤에 마침표 외 텍스트가 없을 때다. 설명문이 붙거나(`→ 가락덜이. ‘가락덜이’를 …`), 분야 표지 뒤에 오거나, malformed인 참조는 보존한다. 범주 8(속담·관용구)·9(순수 문법)·10(순수 수량·단위)은 공식 구조화 데이터가 없으므로(`expression` 품사만으로 추론하지 않는다) **비활성**이다. D2 품사 제한(동사·형용사는 9·11만)은 그대로 적용된다. 공식 참조 투영(빌드의 `→` direct)은 Relation 파일이 아니므로 건드리지 않는다.
- **CLI·실행:** `scripts/relation/d3-cli.mjs`(`pnpm run relation:d3`)는 공용 Drop CLI·Refinement 코어를 그대로 쓴다. `prepare`는 청크 0개의 checkpoint를 만들고(AI 세션 없음, War Room의 0청크 경로), `apply`는 HEAD 데이터로 계획한 삭제를 Relation 전용 Polish 쓰기 경로(`only` 자기 파일)로 반영한다. 바뀐 것이 없으면 공식 무변경 완료다. `report`·`decisions`는 같은 계획과 삭제 근거(`text`/`category`)를 보여 준다. 판정이 없으므로 `amend`는 입력을 거부한다. 기술 결함은 shared-defect 경로로 보낸다.
- **verify:** checkpoint 없이 PR base의 데이터로 같은 계획을 다시 계산해, 자기 파일 하나만·삭제만·계획된 키만 바뀌었고 계획된 키가 모두 삭제되었는지 확인한다(ID Link의 띄어쓰기만을 근거로 한 삭제는 계획 밖 삭제로 실패). 최신 승인 키(replay가 남긴 충돌 키, 작업 기준 이후 master가 추가한 키, D1 `latestKeys`)는 base 값으로 남아야 한다. 오류 family는 `d3-scope`. `--judgments`는 War Room 호환을 위해 받지만 읽지 않는다.
- **집계:** apply 결과 `senses`의 `policy_senses`(확정 p), `touched`, `no_relations`, `forced_text_drops`, `whole_drop_senses`, `by_category`, `removed_relations`(중복 없는 고유 삭제), `ai_tokens: 0`을 PR 본문·무변경 로그가 그대로 쓴다.
- **착수:** D2 최종 완료(`d2_ok_428`)는 D3 001에서만 확인한다. S4 완료는 기다리지 않는다. 이후는 D3 자체의 최신 생산 PR과 연속 무변경 완료로 001→428 진행한다. 진행 중이던 AI 판정용 D3 checkpoint는 새 계약과 맞지 않으므로 fail-closed이며, 새 `prepare`로 다시 시작한다.
- **PR·리뷰:** `[D3/<Model>] SSS`, `Refs #12313`(닫지 않는다), 자기 `relation-SSS.jsonl` 하나. 리뷰 범위는 D2와 같은 삭제 전용 기술 리뷰다(`docs/review/prompts/d3.md`). 제목의 `<Model>`은 War Room 식별 계약상 유지하며 모델은 실행되지 않는다.

### 4-J. S5 — 확정 Skip Sense 최종 Polish와 가치 판정 (#12314, #12318)

S5([#12314](https://github.com/neverworkalone/typewriter/issues/12314))는 D1·D2 뒤에 살아남은 확정 `d:"s"` Sense를 S4(§4-E)와 같은 Relation 전용 Polish 경로로 고급 모델이 최종 정제하는 Refinement 라인 단계다. 새 엔진은 없다. S4 규칙 `rules/s4.mjs`를 `createPolishRule({ label, slug, decision, values })`로 일반화했고, S4는 `decision: 'p'`, S5(`rules/s5.mjs`)는 `decision: 's', values: true`다. CLI 진입점은 `scripts/relation/refine/polish-stage-cli.mjs`(`createPolishStageCli`)를 공유하는 `s4-cli.mjs`·`s5-cli.mjs`(`pnpm run relation:s5`)다.

- **대상:** prepare 시점에 확정 `s` 중 현재 정·역방향 authored Relation(자기 파일 정방향·text, 모든 샤드의 역방향)이 하나 이상인 Sense만 청크에 보인다. Relation이 0개인 `s`는 AI 입력·가치 판정·편집 대상이 아니며 `no_relations`로 따로 집계한다(제공자 Policy Skip·AI 가치 없음과 별개). 대상이 0이면 AI 호출 없이 S4와 같은 공식 무변경 완료다. S4와 달리 Relation 0개 Sense를 Add 목적으로 재발굴하지 않으며, 과거 D 판정 원장은 읽지 않는다. apply는 "보인 Sense가 확정 `s`이고 중복이 없는지"만 검사한다(후속 D 라인 머지로 관계 수가 달라져도 prepare 결과가 권위다). `p/e` 독립 편집 금지, `e` 제외, 정확한 결속, 공식 `direct/antonym` 보호, 정·역방향 직접 관계만 편집하는 범위는 S4와 같다.
- **가치 판정:** 같은 Sense 처리 안에서 (1) 가치 판정 (2) Relation 편집을 연속 수행한다. 별도 AI 작업·영구 가치 분류 원장은 없다. 답변 문법은 S4의 `D/C/A/B/M/none`에 **보인 Sense마다 정확히 한 줄 `V <n> Y|N`**(`Y`: 가치 있음, `N`: 없음·불명확)을 더한다. 누락·중복·모르는 번호·모르는 값은 답 전체를 거부하고(`save-chunk`는 줄 단위 폐기 없이 거부, 채워 넣지 않는다), `P <record_id>`(Policy Skip) record의 Sense에는 `V`가 없어야 한다. `none`은 편집 없음이며 `V`와 함께 쓴다. 판정은 checkpoint의 결정 `action: "value_yes" | "value_no"`(`ops: []`)로 저장되고, apply 뒤에도 checkpoint와 view를 남긴다(`keepDecisions`, D1과 같은 이유: PR만으로는 판정을 복원할 수 없다).
- **편집 강도:** `Y` — Add 소극적, Drop 적극, Set/재결속 허용. `N` — **Add 금지**, Drop 적극, Set/재결속 허용. `N`은 전체 삭제 명령이 아니다. 띄어쓰기 규칙(§5-E)은 가치 판정보다 우선하며 S4와 같은 코드로 처리된다.
- **Add 권한(결정적 검사 하나):** `addAuthorityErrors`(`rules/s4.mjs`)가 save(`parseDecisionText`: 줄 단위 폐기와 사유), apply(해결된 ops 전체 재검사, 위반은 입력 오류), amend(수정 delta 결과 ops), verify(PR의 관계 키 diff + `--judgments` checkpoint)에서 같은 규칙을 적용한다.
  - 신규 Add는 source Sense가 이 샤드의 S5 대상이고 `Y`일 때만 허용한다. A 문법은 항상 표시된 Sense에서 출발하므로 source가 실제 판단 주체다. 상대 끝이 `N`이거나 다른 Sense라는 이유로는 막지 않는다(적법한 다른 Sense의 Add 보존).
  - Set(`C`)과 Drop은 가치와 무관하다. 재결속(`B`/`M` = drop + add)은 Relation을 새로 만들지 않으므로 허용하되, 같은 변경 안의 drop 하나와 짝지어지고 바뀐 끝의 **표면형**(ID는 Canonical 표제어, text는 정규화 text)이 같아야 한다(`samePointing`: 같은 표제어의 다른 Sense로 `M` 이동, 같은 표기의 다른 Sense나 ID↔text 교정 `B`). 다른 표기로 바꾸는 재결속은 Set/재결속을 이용한 신규 Add로 보고 거부한다. 저장 시에는 `Y`가 아닌 Sense의 재결속에만 이 검사를 적용한다. 최신 승인 충돌 키는 base 값으로 유지되어 diff에 나타나지 않으므로 별도 예외 원장은 없다.
- **verify:** S4 구조 검증(`verifyPlan`·관계 무결성) 뒤 PR diff에 Add가 있으면 `--judgments <worktree>`(없으면 현재 checkout)의 checkpoint 판정으로 위 검사를 한다. 위반은 `s5-judgments`로 보고한다. Add가 없는 PR은 판정을 읽지 않는다.
- **결과·집계:** apply 결과의 `selection {p,s,e}`, `senses {total, targets(생존 대상), no_relations, policy_skipped, value {yes,no}}`, `decisions {add,drop,set,rebind}`, `edits`, `conflicts`, `replay_conflicts`, `changed_files`, `affected_shards`를 PR 본문·무변경 로그가 그대로 쓴다.
- **착수:** S4와 D2 최종 완료(`s4_ok_428`, `d2_ok_428`)는 S5 001에서만 확인하고 D3는 기다리지 않는다. 이후는 S5 자체의 최신 생산 PR과 연속 무변경 완료로 001→428 진행한다. S/D 라인은 독립 생산이며 키 충돌은 공용 계약으로 처리한다.
- **PR·리뷰:** `[S5/<Model>] SSS`, `Refs #12314`(닫지 않는다), S4와 같은 형식·기술 리뷰(`docs/review/prompts/s5.md`; 가치 판정 재심사 금지). 리뷰 수정(FIXING)은 PR 문맥에 판정 집계와 지명 Sense의 `V`를 함께 받으며 가치 판정 자체는 바꾸지 않는다.
- **운영 설정:** `assignments.stage5`가 없으면 `assignments.stage4` 설정을 쓴다(`RefineSpec.profile_fallback`). 구체 모델·effort는 오너가 지정한다(`tools/warroom/README.md`).

### 4-K. D4 — Text-only Link Repair (#13329, #13330)

D4([#13329](https://github.com/neverworkalone/typewriter/issues/13329))는 D3 다음의 Drop 라인 단계다. 샤드 자기 `relation-SSS.jsonl`의 승인 Typewriter-authored text-only를 줄이고 정확한 Canonical Sense에 결속한다. 판단 순서와 원형 복원·어휘적 정체성·Sense 결속 기준의 권위는 #13329다(모델 카드 `tools/warroom/prompts/d4_policy_card.md`). 새 엔진은 없다. 공용 Drop CLI·Refinement 코어(keyed, Relation 전용, `keepDecisions`)에 규칙 `rules/d4.mjs`를 더했다. 아래는 D1~D3과 다른 점만 적는다.

- **대상·쓰기 범위:** 자기 파일의 text-only 전체(selection p/s/e와 무관). 허용 변경은 대상 text-only의 DROP 또는 ID Link 전환(같은 Type·Tier)뿐이고, 쓰기는 Relation 전용 Polish 경로(`only` 자기 파일)다. 다른 샤드 Relation과 Canonical은 조회·중복 검사에만 읽는다. 기존 ID Link·공식 STDICT 관계·Candidate·Drop·selection은 바꾸지 않는다.
- **결정적 단계(`prepare`):** ① 내부 띄어쓰기 text는 CLI가 DROP한다(§5-E, AI에 보이지 않음). ②③ 나머지 행마다 후보를 계산한다. 직접 조회는 S4/S5 `lookup`과 같은 `sameSpellingTargets`(정확한 표기의 모든 동형어·Sense), 검색형 조회는 제품 빌드와 같은 manifest로 만든 `generated_surface_forms` 투영(`buildSurfaceFormProjection`)이다. 후보는 Sense ID·품사·전체 뜻풀이로 보이며 검색 순위로 자동 결속하지 않는다. 출발 record를 나누지 않고 행+후보 수 200~300 단위로 청크를 만든다. 대상이 0이면 청크 0개로 공식 무변경 완료다.
- **AI 입력과 답:** `W`(출발 표제어)·`S`(출발 Sense 품사·뜻풀이)·`T<n>`(text, Type, Tier)·`C`(후보 `d|s`, Sense ID, 표제어, 품사, 뜻풀이)만 보인다. 전체 Relation 목록은 주지 않는다. 답은 보인 행마다 정확히 하나: `L <n> <sense_id>`(보인 후보), `L <n> <sense_id> <원형>`(worker가 `node scripts/relation/d4-cli.mjs lookup --text <원형,...>`로 조회한 공식 결과의 Sense), `X <n...>`(잘못 붙여 쓴 구절 DROP), `K <n...>`(유지), `P <record>`(Policy Skip). 저장은 엄격하다. 누락·중복·모르는 번호, 그리고 공식 조회 결과에 없는 Sense의 `L`은 답 전체를 거부하고, `salvage-chunk`로 미해결 행만 다시 판정한다. 판정은 view digest와 함께 checkpoint에 남는다(`keepDecisions`).
- **결정적 정산(`apply`, HEAD 기준):** `L` 하나씩 순서대로 — 대상이 출발과 같은 record면 **자기 참조 DROP**, 같은 Sense 쌍(정·역)이 자기 파일·대상 샤드 파일·공식 STDICT 관계에 이미 있거나 앞선 전환이 같은 쌍을 차지했으면 **중복 DROP**(기존 Link 보존, Type·Tier 무관), 공용 규칙이 거부하면(§5-E 띄어쓰기, `e` 끝점, `action` 대상 품사) **KEEP**(정책 완화 없음), 그 밖에는 **전환**(text drop + ID add 한 묶음). prepare 이후 그 행의 Type·Tier가 바뀌었으면 최신 값을 보존하고 판정을 적용하지 않는다(미완료로 집계).
- **verify(`d4-scope`):** 보존 판정으로 PR base의 자기 파일에 같은 계획을 다시 계산해, `relation-SSS.jsonl` 하나만·Set 없음·모든 drop/add가 계획에 있고(add는 짝 text의 Type·Tier 그대로)·계획이 빠짐없이 반영됐는지 본다. 최신 승인 키(D1 `latestKeys`)는 base 값이어야 하고, 그 키가 걸린 전환은 drop과 add 모두 빠져야 한다(반쪽 전환 금지).
- **집계:** apply 결과 `senses`는 상호 배타적인 최종 처리 수다: `text_only`(전체), `spaced`, `joined`, `linked_direct`·`linked_search`·`linked_restored`, `self`, `duplicate`, `kept`, `blocked_spacing`·`blocked_excluded`·`blocked_action`(KEEP), `policy_skipped`, `withdrawn`·`unjudged`(미완료). PR 본문은 여기에 Input/Cached/Output/Reasoning 토큰과 시간을 더한다(`RefineSpec.cost_report`).
- **착수 순서(2026-12-15 오너 결정):** S5 전체 완료 → Canonical 샤드 준비(#13351) → 우리말샘 편입과 그 Relation 작업 → D4. 그래서 D4의 Canonical 조회(`lookup`·후보 계산)는 편입된 우리말샘 샤드를 포함한 모든 등록 샤드를 본다. 같은 샤드의 S5 완료(`s5_ok_SSS`) 게이트(`RefineSpec.gate_waits`)는 안전장치로 남는다. S5와 겹쳐 생긴 키 충돌은 §5-C의 공용 replay가 맡는다: 전환은 원자적이고, S5가 먼저 지우거나 Type·Tier를 바꾼 text는 복원·이중 생성하지 않으며, 최신 쪽(다른 샤드 포함)에 같은 쌍이 생겼으면 text만 DROP한다. 반대로 D4가 먼저 전환한 text에 대한 S5 편집은 유일하게 식별될 때 새 ID Link로 이월된다.
- **착수·운영:** D 라인에서 D3 최종 완료 뒤 001→428 순차. `assignments.d4`가 없으면 `assignments.d1`(모델·effort·permission_profile·fast)을 쓴다(`profile_fallback`). 하드코딩 모델은 없고 D1 설정은 바뀌지 않는다. 실생산은 오너 지시로 시작한다.
- **PR·리뷰:** `[D4/<Model>] SSS`, `Refs #13329`(닫지 않는다), 자기 `relation-SSS.jsonl` 하나. 리뷰는 S4/S5와 같은 형식·기술 리뷰다(`docs/review/prompts/d4.md`). 리뷰 수정(FIXING)은 `amend` 문법 `L <source_sense_id> "<text>" <sense_id> [<원형>]`·`X …`·`K …`로 보존 판정을 고치고, base에서 전체 계획을 다시 계산해 checkpoint와 함께 설치한다.

### 4-L. D5 — 동일 어근 관계어 제거 (#13994, #13998)

D5([#13994](https://github.com/neverworkalone/typewriter/issues/13994), 구현 [#13998](https://github.com/neverworkalone/typewriter/issues/13998))는 D4 다음의 Drop 라인 단계다. 검색 Sense의 말의 결·연상 목록에서 명백한 어근 중복만 지운다. 판단 기준의 권위는 #13994(모델 카드 `tools/warroom/prompts/d5_policy_card.md`)다. 새 엔진은 없고 공용 Drop CLI·Refinement 코어(keyed, Cross-shard, Relation 전용, `keepDecisions`)에 규칙 `rules/d5.mjs`를 더했다.

- **방향별 저장:** ID 행은 선택 필드 `hd`를 가질 수 있다(항상 마지막 필드). `"f"`는 `sid` 검색에서, `"r"`은 `tsid` 검색에서 이 관계를 숨긴다. 없으면 현행 양방향이다. 양방향이 모두 숨으면 행을 지우고, text-only 행에는 쓰지 않는다. 기존 행은 마이그레이션하지 않아 바이트가 바뀌지 않는다. Full·Lite는 보이는 방향만 투영한다.
- **방향별 병합(§5-C):** `hd`는 방향별 3-way로, `tp`/`rv`는 기존 키 규칙으로 따로 합친다. 같은 pair의 `f`와 `r`이 동시에 생기면 행이 지워진다. 행 삭제는 상대가 더한 `hd`를 이기고, 최신 쪽이 지운 행은 되살리지 않는다. `relation:polish`의 `set`은 `hd`를 보존하고, `add`는 숨긴 방향이 있는 pair를 거부하며, `relink`는 `hd` 행을 거부한다. 방향 숨김은 Relation 전용 Polish의 `hide` op이다.
- **대상:** selection p/s/e와 무관하게, 승인 관계가 실제로 노출되는 샤드의 모든 Sense. 자기 파일의 정방향·text와 모든 파일의 역방향을 보이고, 이미 숨긴 방향은 빼며, 공식 STDICT `direct/antonym`은 넣지 않는다. record를 나누지 않고 관계 350~500개 단위 청크를 만든다(Sense 하나의 목록은 나뉘지 않는다). 샤드는 우리말샘 429·430을 포함한 001~430이다(D1~D4·S4·S5의 001~428은 그대로).
- **답:** `D <관계 번호> <D5-01|D5-02>`, `N <Sense 번호...>`, `P <record>`(Policy Skip). 보인 Sense마다 D 줄이 있거나 N에 정확히 한 번 있어야 한다. 누락·중복·모르는 번호·D와 N 동시, D5-02가 있는데 남는 관계가 없는 Sense는 답 전체를 거부한다. 암묵적 KEEP은 없다. D 줄은 순서가 자유라, 답은 마지막 줄 `END`로 판정의 끝을 표시하며 D 줄이 있는데 `END`가 없으면 저장을 거부한다(record 단위 응답은 합치기 전에 War Room이 확인한다). 부분 복구(첫 답과 재판정 응답 모두)는 `END`로 끝난 답의 D 목록만 보존하고, 없으면 `N` Sense만 보존해 D Sense를 다시 판정한다. 판정에 보인 표제어·품사·뜻풀이(대상 Sense 포함)가 현재 Canonical과 다르면 apply·amend·verify를 중단한다.
- **적용:** D5-01은 ID 행 삭제(양방향), D5-02는 판정한 Sense에서 나가는 방향만 숨긴다. text-only는 둘 다 행 삭제다. 판정은 관계 키와 방향을 지목하므로 통합 replay(`apply --base`)도 최신 HEAD에 같은 계획을 적용한다: 지워진 행은 되살리지 않고 숨긴 방향은 유지하며, 판정 뒤 Type·Tier가 바뀐 행은 삭제하지 않고 최신 값을 보존해 충돌로 보고한다.
- **verify(`d5-scope`):** 판정한 모든 키가 base 행에서 계획대로만 바뀌었고, 다른 키·Type·Tier·파일 변경이 없어야 한다. 최신 승인 키(replay 충돌, work base 뒤 master가 더한 키)는 base 값이어야 한다.
- **집계·보고:** 대상 Sense, 방향별 관계 수, D5-01/D5-02, KEEP, Policy Skip, 삭제 행·숨긴 방향·이미 반영된 수, 보호한 충돌 키, 미완료 청크, 토큰·시간. D5-01로 지운 링크의 반대편 Sense가 D5-02를 가졌거나 이미 숨긴 방향이 있으면 "대표어 소실 의심"으로 센다(복원·차단하지 않는다).
- **운영:** `d4_ok_428` 뒤 001→430 순차. 대상이 없으면 공식 무변경 완료다. `assignments.d5`가 없으면 `assignments.d1`을 쓴다. 001~429의 머지 후 verify 생략·최종 샤드 verify는 Cross-shard Stage의 기존 규칙과 같다. 실생산은 오너 지시로 시작한다.
- **PR·리뷰:** `[D5/<Model>] SSS`, `Refs #13994`(닫지 않는다). 리뷰는 형식·기술 리뷰다(`docs/review/prompts/d5.md`). 리뷰 수정은 `amend` 문법 `N <sense_id>`·`D <sense_id> <D5-0x> <target sense_id | text>`로 Sense의 판정을 통째로 바꾸고 base에서 다시 계산한다.

## 5. Polish — 직접 Relation 편집과 동시 변경 (#8784, #8777)

**Polish**는 오너가 지정한 단어의 현재 승인 Relation을 직접 Add/Drop/Set하는 상시 작업이다([#8777](https://github.com/neverworkalone/typewriter/issues/8777), `#8777 <단어> 진행해`). 새 Candidate를 만들거나 Stage 1/2를 다시 실행하지 않는다. 해당 단어·샤드의 Stage/배치가 미시작이든 진행 중이든 완료든 관계없이 실행한다. 편집 기준은 [relation-editorial-policy.md](relation-editorial-policy.md)와 같다. 공식 `direct/antonym`, Canonical, 생성 SQLite는 수정하지 않는다.

### 5-A. 저장 형식

```jsonl
# data/relations/relation-SSS.jsonl — Polish Relation (ID / text-only)
{"id":"wA","sid":"wA-s1","tid":"wB","tsid":"wB-s1","tp":"near","rv":3,"by":"p"}
{"id":"wA","sid":"wA-s1","tt":"짧은 표현","tp":"scene","rv":5,"by":"p"}
# data/relation-drops/drop-SSS.jsonl — Polish 제외 문맥 p (ID 쌍 / source Sense + text)
{"id":"wA","sid":"wA-s1","tid":"wB","tsid":"wB-s1","by":"p"}
{"id":"wA","sid":"wA-s1","tt":"제외한 표현","by":"p"}
```

- **Polish Relation `by:"p"`**는 출처 표식이다. Candidate 할당 버전 `ver`/`fm`/`rfm`과 함께 쓸 수 없다. Polish가 존재하지 않는 Candidate 귀속을 주장하지 않는다는 뜻이다. 빌드는 미표식 행과 같은 제품 관계로 투영한다. ID 행은 한 행에서 정·역방향에 같은 `tp/rv`를 쓰고, text-only는 역방향이 없다. 기존 legacy·`ver:0`·`ver:1` 행의 해석과 바이트는 바뀌지 않는다.
- **후보 회계:** `by:"p"` 행은 Stage 1 claim을 만들지 않는다. source Sense의 Stage 1 후보와 대상 표기(정서법·큐레이션 검색형)가 **정확히 같을 때만** 그 후보를 기존 승인 관계처럼 cover한다. 같은 샤드, 다른 샤드, 역방향 모두 같다. cover되지 않은 후보의 `missing`, 이미 cover된 후보에 대한 별도 Drop 같은 이중 처리, 중복·역중복 ID 쌍은 계속 차단한다.
- **`z`와 `p`는 Stage 3까지와 단건 Polish의 회계다.** S4 Relation 전용 모드(§4-E)는 둘 다 쓰지 않는다. `p`를 읽는 곳은 Stage 2 `prepare`/compact 뷰와 단건 Polish `show`다.
- **`z`와 `p`는 다르다.** Polish Drop이 실제 Stage 1 후보의 마지막 cover를 지우면, 그 후보의 소유 샤드(다른 샤드 `drop-TTT` 포함)에 기존 형식 `by:"z"`를 추가한다. 다른 Relation·역방향 cover·Drop이 남아 있으면 추가하지 않는다. 이와 별도로 `p`는 "Polish가 이 정확한 Sense 쌍/text 연결을 제외했다"는 편집 이력이다. 후보가 아직 없는 범위에도 기록하고, Candidate 회계에는 들어가지 않는다. Stage 2 `prepare`/compact 뷰는 해당 후보 아래 `X` 행으로 이 문맥을 보여 주지만 승인을 하드 거부하지 않는다. 같은 쌍·text를 다시 승인하면 공통 쓰기 경로가 그 `p`를 지운다. 새 관계가 실제로 cover하는 후보의 기존 Drop(`z` 포함)도 함께 지운다. 영구 블랙리스트는 없다.

### 5-B. 공식 도구 — `pnpm run relation:polish`

```sh
node scripts/relation/polish-cli.mjs show --word 고요하다 [--json]      # 또는 --record <id> / --sense <id>
node scripts/relation/polish-cli.mjs apply --word 고요하다 --input edits.json [--dry-run]   # 또는 --record / --sense (필수)
```

- `show`는 Sense마다 다음을 양방향으로 한 번에 보여 준다.
  - 승인 관계와 상대 Sense의 POS·뜻풀이
  - Type/Tier, 저장 파일:줄, relation key, 출처(`p`/`ver:N`/`legacy`)
  - STDICT `direct/antonym`(정·역), 이전 `p`
  - 행 번호는 조회 보조 정보이고, 편집은 relation key로 식별한다.
- `apply` 입력은 `{"edits":[{op, source_sense_id, target_sense_id|text, type, relevance, reason}]}`이다(`drop`은 `type/relevance` 없음).
  - 병합된 역방향 중복의 명시적 정정은 `op:"deduplicate"`, 삭제할 행 방향의 `source_sense_id`/`target_sense_id`, `drop_sha256`/`keep_sha256`, `reason`을 지정한다. 두 해시는 `show --json`의 `row_sha256`이다. 정확히 두 역방향 `ver:1` 행과 두 해시가 일치할 때만 처리한다. 유지 행의 Type/Tier를 보존하고 두 행의 Candidate 귀속을 방향에 맞춰 합친다. 삭제된 중복은 관계 전체의 삭제가 아니므로 `p`/`z`를 만들지 않는다. 기존 공통 Relation 및 Candidate 회계 검사를 통과해야 저장되며, 대상·유지 행의 선택은 별도의 명시적 판정이다.
  - `add`는 source 소유 샤드에 `by:"p"`로 쓴다.
  - `set`은 Type/Tier만 바꾸고 기존 출처를 보존한다.
  - `drop`은 저장된 방향 그대로 `p`를 남긴다.
  - 저장 전 확인 사항
    - 영향받는 모든 샤드에 공통 `validateRelationRows`
    - 편집 전후 Candidate 회계 비교: **새 문제가 하나도 없어야** 한다. 원래 있던 미완성 shard의 `missing`은 막지 않는다.
    - action 대상 POS
  - 변경 파일은 한꺼번에 원자적으로 저장한다. 같은 입력의 재실행은 no-op이다.
  - **Relation 전용 모드(S4·D1)의 메모리 (#10171):** 편집된 관계 키의 행만 문맥으로 읽는다. 편집은 키로 행을 찾고, 바뀐 파일이 새로 얻을 수 있는 중복은 추가된 키뿐이기 때문이다. 바뀐 파일은 한 개씩 읽어 만들고, Add·Set이 있는 파일은 `validateRelationRows`로 검사한 뒤 임시 파일로 스테이징하고 해제한다. drop만 있는 파일은 다시 검사하지 않는다. 줄을 지우는 것으로는 남은(바뀌지 않은) 행에 새 문제가 생기지 않으며, 사전 전체의 구조적 무결성은 빌드·Deep CI가 맡는다. 설치는 해시로 기대 상태를 확인한 뒤 원본을 백업하고, 도중 실패 시 모두 복원한다(`writeFilesAtomically`). 파일 전체 원문·결과를 한꺼번에 들고 있지 않는다.
- `apply`는 Polish 범위(`--word|--record|--sense`, `show`와 같은 선택)를 반드시 받는다. 그 Sense가 source인 띄어쓰기 text-only 행은 CLI가 drop 편집으로 자동 추가한다(§5-E, 결과 `forced_text_drops`). 같은 키를 set/add하는 입력은 거부하고, 범위만 있고 편집이 없는 입력(`{"edits":[]}`)도 허용한다.
- AI는 Drop/Add/Set과 이유만 판단한다. 조회·회계·다른 샤드 영향·저장·검증은 CLI가 맡는다. 원격 파일 반복 다운로드, 다중 모델 탐색, 과거 batch 전체 재검사는 하지 않는다. 정본은 현재 JSONL이다.
- **지원 없는 JSONL 손편집이나 `verify --relations-only`만 통과한 변경은 정식 성공이 아니다.**

### 5-C. 관계 키 단위 동시 변경

배치(Stage 2 Part, Stage 3/정제 PR)와 Polish는 같은 shard 파일을 동시에 바꿀 수 있다. 반영은 행 번호나 파일 전체가 아니라 **관계 키**로 한다(`scripts/relation/relation-delta.mjs`).

- **키**
  - Relation: ID 링크는 방향 무관 정확한 Sense 쌍, text-only는 source Sense + 정규화 `tt`
  - Candidate Drop: source Sense + 정규화 후보
  - Polish 제외 `p`: 자기 쌍/text
  - Type/Tier는 키가 아니라 편집 가능한 값이다.
- **3-way 규칙:** 한 PR의 delta는 자기 기준선(merge base, Stage 2 premerge snapshot)에서 PR 결과까지의 키별 변경이다. 적용 시점의 최신 승인 데이터와 **그 키만** 비교한다.
  - 최신 값이 기준선과 같으면 PR 변경을 적용한다.
  - 기준선 이후 최신 쪽이 같은 키를 추가·수정·삭제했으면 **최신 값을 유지**하고, 그 키를 충돌로 간결하게 보고한다.
  - 무관한 키의 변경은 양쪽 모두 보존한다.
  - 밀려난 변경에서 파생된 기록도 함께 빠진다. PR이 지운 관계를 최신 쪽이 유지했으면 그 `p`가 빠지고, 최신 데이터가 이미 답한 후보의 PR 측 Candidate Drop(다른 샤드 역방향 `z` 포함)도 빠진다.
  - 결정적으로 풀 수 없는 경우(관계끼리의 claim 충돌, PR 소유 밖 데이터 파일 충돌)는 그 관계만 보고하고 아무것도 쓰지 않는다.
- **Git 텍스트 충돌(JSONL append/EOF 등)의 정식 해법은 최신 master 위 replay다.** 과거 기준 파일 전체 교체, 의미 판단 재생산, 광범위 재검증은 하지 않는다.
  - **배치 PR:** `pnpm run relation:replay -- --base <merge-base> --ours <PR HEAD> --theirs <최신 master>`
    - PR이 바꾼 모든 shard 데이터 파일을 다시 만든다.
    - 영향 shard의 공통 검증과 "새 Candidate 회계 문제 없음"을 확인한 뒤에만 쓴다.
    - 정제 단계 PR(S4·D1)은 이후 `decisions/amend --base <새 master>`로 같은 행 기반 결정을 계속 다룬다.
    - **Relation 전용 Stage PR(S4, #9929):** 같은 명령에 `--relations-only`를 붙인다. Relation 파일만 다시 만들고 공통 Relation 검증만 한다. Candidate·Drop은 읽지 않는다. PR 쪽(`base → ours`)에서 Drop 파일이 바뀌었거나 `--path`로 Drop 파일을 지정하면, 쓰기 전에 범위 오류로 거부한다. 최신 쪽에만 있는 Drop 변경은 PR이 바꾸지 않은 파일이므로 Git에 맡긴다. 검사 범위는 S4 `verify`와 같고 최신(theirs)→replay 결과의 실제 변경으로 정한다(#10345): 최신 파일의 줄만 지운 순수 삭제 파일은 구조 재검사를 생략하고(Canonical·다른 Relation 파일도 읽지 않는다), 그 밖의 재구성 파일 샤드와 모든 Add/Set 양끝 소유 샤드만 검사한다. 재구성하지 않은 파일은 merge checkout에서 읽는다. War Room은 spec의 `relations_only`를 보고 이 플래그를 넘긴다.
  - **Polish PR:** Polish 결정은 명시적이므로, 최신 master에서 **같은 Polish 입력으로 `relation:polish apply`를 다시 실행**한다. 이미 반영된 편집은 no-op이다. 최신 데이터와 맞지 않는 편집이 있으면 입력 전체가 쓰기 전에 거부되므로, 그 관계만 다시 판단해 입력을 고친다.
  - **Text→ID 전환의 원자성(#13330):** 한 쪽 변경에서 같은 source Sense·Type·Tier로 지워진 text 행과 추가된 ID 행은 한 전환 묶음이다(D4 Link Repair, S4/S5 재결속). 최신 쪽이 그 text를 지우거나 바꿨으면 묶음 전체를 적용하지 않고 충돌로 보고한다(삭제 복원·이중 생성 없음). 추가할 ID 쌍이 최신 쪽에 이미 있으면(Relation 전용 replay는 다른 끝 샤드 파일도 확인) 기존 Link를 두고 text만 지운다. 반대로 최신 쪽이 전환한 text를 PR이 지우거나 Type·Tier를 바꿨고 그 전환이 유일하게 식별되면 그 편집을 새 ID Link로 옮기고(`carried`), 아니면 충돌로 남겨 공식 복구 경로로 보낸다. 일반 Add의 역중복은 지금처럼 검증 오류다.
  - 이 규칙은 동시 실행 중인 낡은 배치 판정이 Polish를 덮어쓰지 않게 하는 것이다. 미래의 새 Stage가 새 근거로 같은 관계를 다시 편집하는 것을 금지하지 않는다.
- **정식 Polish 데이터 PR**은 제목 `[Polish] <단어> 관계 정제`, 본문 `Refs #8777`이며 shard Relation/Drop 파일만 바꾼다. `Closes/Fixes/Resolves #8777`은 쓰지 않는다.
  - War Room의 shard 점유 판단(`batches.pr_stage2_shards`)은 이 모양의 PR만 점유에서 제외한다.
  - 본문·변경 파일 조건을 하나라도 벗어나면 제목만으로 예외가 되지 않는다.
  - Stage 2↔Stage 2, Stage 2↔Stage 3 점유는 그대로 유지한다.
- War Room은 리뷰 대기 중인 자기 Stage 2/3 PR이 기준과 텍스트 충돌(`mergeable:false`)하면 다음 순서로 처리한다.
  - 조건: AI 실행이 없고 처리할 리뷰 이벤트도 없을 것. (PR HEAD, base)당 한 번 실행한다.
  - 순서: `git merge --no-commit` → 충돌이 PR 소유 shard 데이터뿐인지 확인 → 위 공식 replay → merge commit → verify → 일반 push
  - 실패하면 merge를 중단하고 worktree·PR을 보존한 채 멈춘다.
  - Git이 깨끗하게 합친 변경은 PR CI와 리뷰가 확인하고, 문제가 있으면 같은 replay를 쓴다.
- **배치 완료 불변식:** War Room은 Stage와 배치/샤드의 완료 사실을 완료 기록과 마지막 머지된 생산 PR로 유지한다.
  - Polish 이후 파일의 SHA·mtime·바이트·snapshot이 바뀌었다는 이유로 완료를 무효화하거나 재실행·차단하지 않는다.
  - 완료 파일을 감시하거나 원래 내용으로 되돌리지 않는다.
  - 지금 반영할 변경의 키별 3-way 확인은 필수다. 그러나 이것은 과거 완료의 재검사와 다르다.
  - 다음 Stage는 Polish가 반영된 **현재 승인 Relations**를 입력으로 읽는다.

### 5-D. 공통 사전 선별 (#10174)

S4(`p`)와 D1(`s`, #10171)이 함께 읽는 Sense별 판정 한 벌. 기준은 #10174 §2, 모델 카드는 `scripts/relation/selection-card.md`.

- **저장:** `data/relation-selection/selection-SSS.jsonl`(001~428). 한 줄 = compact `{"id":"w001-s1","d":"s"}`, `d` ∈ `p`(Polish)·`s`(Skip)·`e`(Exclude). Canonical record/Sense 순서, 모든 Sense 전수. 다른 필드·통계·모델명 없음.
- **입력/출력 계약:** `pnpm run relation:select view --shard SSS --chunk N`은 샤드 파일 하나만 읽어 record를 나누지 않고(인접 동형어 함께) 뜻풀이 약 12k자 단위로 자른다. 모델 입력은 `<샤드 내 record 번호> <표제어><동형어 번호>`(Sense가 여럿이면 ` [Sense 수]`)와 Sense별 ` <순번> <품사 약어> <전체 뜻풀이>`이고, Sense ID는 넣지 않는다. 출력은 record마다 `<번호> <p|s|e 문자열>` 한 줄(글자 수 = Sense 수).
- **결합:** `save --shard SSS --dir <답변>`은 같은 샤드 파일·같은 청크 함수로 얻은 **동일한 record 배열**에서 record 번호 n, 글자 k를 `records[n-1].senses[k-1].id`에 결합한다. 순서 재구성·ID 추정·해시·원장 없음. 모든 청크가 유효할 때만 1회 쓴다.
- **확인:** `check --shard SSS[-SSS]`는 정확한 Sense ID·중복·누락·필드 `id`,`d`·값·Canonical 순서만 보고 `p/s/e` 수를 낸다.
- **실행:** `node scripts/relation/selection-run.mjs --shards A-B --effort <오너 프로필> [--jobs N] [--model opus]`. 청크마다 답변 전용 `claude -p` 1회(`--tools ""`, 지원 시 `--strict-mcp-config`·`--disable-slash-commands`, API 키가 이미 있을 때만 `--bare`, 카드는 `--system-prompt`). 정상 답변은 보존되어 재실행 시 미완료 청크만 돈다. 번호·글자 수 오류가 있는 실제 판정만 같은 세션에서 1회 형식 교정하며, 오류 record만 다시 받아 이전 답의 정상 줄과 합친다. 거부·기술 실패·판정 없는 자유문은 각각 기록하고 그 샤드를 저장하지 않는다(`s`/`e`로 채우지 않음). usage는 최종 `result`만, `tools/warroom/warroom/usage.py`와 같은 의미로 기록한다.

### 5-E. 공통 띄어쓰기 규칙 (#12401; #9929, #12314, #12313, #13329, #8777)

S4·S5·Polish·D3·D4가 같은 정의(`hasInternalSpace`, `spacedTextOnly`, `addSpacingProblem` — `scripts/relation/polish-cli.mjs`)를 쓴다. AI가 아니라 공용 CLI가 결정적으로 처리·검증한다.

- **기존 text-only:** 편집 범위 안의 Typewriter-authored text-only 행의 `tt`에 내부 띄어쓰기가 있으면 의미 가치와 관계없이 DROP한다(S4·S5 apply, Polish `apply --word`, D3, D4).
- **기존 ID Link:** source/target Canonical lemma의 띄어쓰기만으로 DROP하지 않는다. 유지·DROP은 일반 편집 기준(S4·S5·Polish의 판단)으로 정한다. 같은 키의 Type/Tier 교정(Set)은 신규 Add가 아니다.
- **신규 ADD 금지:** source lemma, ID target lemma, text-only `tt` 중 하나라도 내부 띄어쓰기가 있으면 신규·복구 Add를 금지한다. 공통 Polish 쓰기 경로(`apply`의 새 행 생성)가 거부하므로 S4·S5 apply/amend·재결속(drop+add)·D4 전환·단건 Polish가 모두 같은 규칙을 받는다(D4는 거부될 결속을 KEEP으로 정산한다). 재결속으로 금지 키를 새로 만들 수 없다.
- **판정 대상:** 정확한 Canonical lemma와 `tt`뿐이다. `search_forms`·뜻풀이·후보 귀속 문자열은 보지 않는다. Canonical·공식 STDICT `direct/antonym`·승인 참조 투영은 Relation 파일 밖이므로 영향받지 않는다.
- 기존 데이터 전체를 훑는 전역 정제나 과거 배치 재실행은 하지 않는다. 다음 Stage·Polish가 자기 편집 범위에서 처리한다.

## 6. Build와 검증 경계

`pnpm run build`는 **Canonical JSONL + 승인된 Relations JSONL**을 읽어 Full/Lite SQLite를 결정적으로 생성한다. **Candidate 파일을 직접 읽어 DB를 만들지 않는다.** STDICT 원본 및 공식 `direct/antonym`은 보존하고, text-only/양방향 관계/방향별 Tier/UI 그룹·정렬을 공통 검증한다.

**현재 상태 (Issue #928):** 승인 Relations JSONL(`data/relations/relation-<SSS>.jsonl`)은 공식 Canonical 빌드에서 자동으로 읽힌다(고정 입력 디렉터리, 픽스처는 `relationsDirectory` 옵션). Candidate와 Drop은 빌드 입력이 아니다.

- ID 행 하나 → `meaning_relations` 두 행: 정방향과 역방향 모두 같은 저장 `tp`/`rv`를 사용한다. 둘 다 기존 `source_meaning_id` 조회·정렬 경로와 `idx_meaning_relations_target`를 그대로 쓰며, 같은 한 쌍은 한 행에서만 만들어져 중복 투영되지 않는다. 같은 두 meaning·같은 type에 여러 sense가 닿으면 가장 앞선 Tier 하나만 남긴다.
- text-only 행 → `meaning_text_relations`(Full/Lite 공통). 결과에는 텍스트로만 나오고 target이 없어 클릭·역방향이 생기지 않는다.
- authored 행은 STDICT `note` 대신 빈 note를 가지며 `direct/antonym`을 쓸 수 없다. 기존 STDICT 관계와 같은 쌍·type이면 조용히 병합하지 않고 빌드가 실패한다.
- Full에는 승인 파일 샤드·행 번호와 Canonical sense를 묶는 `meaning_relation_authored_sources`가 있고 Lite에는 싣지 않는다. 숨긴 방향(`hd`, §4-L)은 투영하지 않는다. Direct Lite 빌드가 행마다 보여야 할 방향만 투영됐는지 확인하고, 제품 DB 검증은 출처 존재와 sense→meaning 결속을 확인한다(authored 역방향 쌍은 요구하지 않는다). SQLite 스키마 버전 11.

**PR CI (#5807):** 순수 Stage 1 Candidate PR과 Stage 2/3 Relation/Drop PR은 변경 경로와 허용된 변경 범위만 검사하고 데이터 내용은 읽지 않는다([development.md](development.md#continuous-integration) 참고). 정확한 Sense 결속, 교차 샤드 충돌, 후보 accounting은 생산 CLI가 저장 전에 지킨다. 누적 데이터의 저장 계약과 구조적 무결성은 Deep CI가 전수 확인한다(Relation: `approved-relations`. Drop·Candidate 전수 검사는 #13995에서 제거했다). 후보 accounting은 Deep CI 대상이 아니다.

은퇴한 Lexical Factory와 별도의 Meaning 편집 계층을 되살리지 않는다.
