# shim 모델 해석, provider 중간 교체, tiered model preset 설계

상태: 단계 1·2 구현 완료 (f4d9f6e1, f3899576). 단계 3(improv-worker-v2 연결)은 후속. 이슈 `claunch-cvife`.

## 1. 배경

세 가지 요청을 다룬다.

1. profile의 provider를 세션 실행 중에 교체 (예: fireworks ds4 → deepseek official).
2. harness는 `small`/`default`/`large` 같은 역할 이름(과 claude 별칭 `haiku`/`opus`/`sonnet`/`fable`)을 그대로 쓰고, shim proxy가 요청 시점에 실제 모델로 변환.
3. improv-worker-v2의 모델 라우팅에 쓸 tiered preset 개념. 설정 페이지에서 관리. 사용처 연결은 후속 작업으로 다루고, 이 문서는 개념과 기반만 정의한다.

현재 구조에서 이미 확인된 사실:

| 항목 | 내용 | 근거 |
| --- | --- | --- |
| provider·profile·모델 정의 위치 | `~/.claude-launcher/.claunch.yaml`의 `providers:`/`profiles:` 섹션 | `store.py` 스키마, `providers.py:66-74` |
| 모델 역할 어휘 | `MODEL_ROLES = (default, small, medium, large, xlarge, subagent)`, 폴백 규칙 `ROLE_FALLBACKS = {xlarge: large, subagent: small, medium: default, default: medium}`(default와 medium은 서로를 폴백으로 쓴다, `role_chain`) | `provider_spec.py:118-120` |
| role → 백엔드 모델 표 | `providers.<name>.models`와 프로파일 오버레이 `profiles.<name>.models` | `provider_spec.py:152-158`, `254-260` |
| claude 하네스의 모델 결정 시점 | 런칭 시점에 `ANTHROPIC_*_MODEL` env로 구워짐. 이후 변경 경로 없음 | `translators.py:111-167`, `runner.py:189-304` |
| claude 별칭 → env 대응 | `CLAUDE_ALIAS_VARS`(haiku/sonnet/opus/fable → `ANTHROPIC_DEFAULT_*_MODEL`) | `provider_spec.py:178-215` |
| shim 구조 | (upstream, spec)지문당 하나의 루프백 프록시. upstream은 스폰 시 고정. body 수정은 `provider:` 핀 병합만 | `routing.py:207-238`, `routing_shim.py:143-178` |
| shim 핫 리로드 선례 | `session_affinity`를 shim이 요청마다 `store.load`(100ms TTL)로 읽음 | `routing_shim.py:105-129`, `store.py:103` |
| 세션 식별 헤더 | `X-Claunch-Session` 헤더가 metering 귀속용으로 이미 실림 | `metering.py:59`, `121-134` |
| improv-worker-v2 라우팅 변수 | 이 설계 당시 `daemon.delegate_profile` + `daemon.delegate_model`(MODEL_ROLES 단어 허용), 위임 시점에 라이브 읽기. claunch-cvife.1에서 라우팅 slot `improv-worker-v2/delegate`로 옮겨지고 없어졌다(5.7) | `daemon/routing_slots.py` |
| provider 핀 기록 명령 | `claunch set-provider PROFILE NAME`이 `profiles.<name>.provider`를 기록 | `cli.py:739-776`, `providers.py:391-403` |

## 2. 공통 설계: shim을 해석 지점으로

세 요청의 공통 분모는 하나다. 지금은 런칭 시점에 env와 shim upstream으로 구워지는 값들(provider, 모델)을, 요청 시점에 live config로 읽는 값으로 옮기는 것. `session_affinity`가 이미 이 방식으로 동작하므로 선례는 저장소 안에 있다.

구현에서 정해진 것:

- provider 설정의 `dynamic: true`가 이 메커니즘의 스위치다. 커스텀 provider가 이 플래그를 켜면 그 프로파일으로 런칭되는 세션의 shim은 동적 라우트가 된다.
- route 토큰은 둘이다. `profile:<이름>`은 프로파일의 *현재* provider를 따라간다 — `claunch set-provider <프로파일> <provider>`가 살아있는 세션에 store TTL(100ms) 안에 적용되는 경로다. `provider:<이름>`은 프로바이더 하나의 설정에 고정된다(pi 경로처럼 프로파일 맥락이 없는 호출자).
- 지문(fingerprint) 입력이 route 토큰이 되어 provider 교체 전후 shim 프로세스가 하나로 유지된다.

### 2.1 route 키와 지문 기준의 변경

- shim은 스폰 시 해석된 upstream 대신 route 토큰을 입력받고, 요청 시점에 `store.load`로 설정을 읽는다.
- metering 기록은 지문 단위로 묶이므로 route 단위로 묶인다. 기록의 `model` 필드는 upstream 응답의 model 값이므로 해석 후 id가 남는다.

### 2.2 자격증명 주입

- 기존 shim은 인증 헤더를 그대로 통과시켰다. 동적 라우트는 대상의 현재 키를 주입한다. 루프백 전용 리스너라 도달 가능한 프로세스는 이 머신 안의 세션 뿐이다.
- 선행순위: 프로파일의 set-token 비밀(러너와 같은 규칙) → provider의 `api_key`. 둘 다 없으면 호출자의 자격을 그대로 넘긴다 — 새 upstream에서 실패하는 형태로 드러난다.
- 헤더 형식은 도착한 헤더를 유지한다(Authorization이면 scheme 포함 값 교체, x-api-key면 값 교체). 헤더가 없으면 Bearer를 추가한다.

### 2.3 모델 alias 해석

- shim이 body의 `model` 필드를 검사해 alias 어휘에 속하면 `models:` 표로 해석한다. 해석 단계는 `merge_body` 옆의 `merge_body_model` 하나에서 spec 병합과 같이 처리한다.
- alias 어휘는 둘이다.
  - 역할 이름: `MODEL_ROLES` 5단어.
  - claude 별칭: `CLAUDE_ALIAS_VARS`에서 파생되는 `haiku`/`sonnet`/`opus`/`fable`.
- 표 키로 역할 이름만 허용하던 `models:`에 claude 별칭도 키로 허용한다(`provider_spec.MODEL_KEYS` 검증). 예:

  ```yaml
  providers:
    ds4:
      dynamic: true
      models: {default: ds4, small: glm-flash, large: ds4, opus: ds4, haiku: glm-flash}
  ```

- 해석 순서(구현 기준): 표 정확 일치 → `claude-<별칭>` id를 별칭 단어로 정규화 후 표 조회 → 역할 단어는 `ROLE_FALLBACKS`를 따라 default까지 폰백 → 그래도 없으면 원래 값 통과. 표에 없는 일반 값은 처음부터 통과한다.

### 2.4 하네스 쪽 변경 (dynamic 모드)

- dynamic provider로 런칭되면 러너가 provider 번역이 실은 `ANTHROPIC_*_MODEL` env를 빼고, wire가 claude 어휘(별칭 단어나 `claude-*` id)를 그대로 싣도록 한다. shim이 이를 표로 해석한다.
- 설계 초안의 `ANTHROPIC_DEFAULT_OPUS_MODEL=opus` 같은 env 재배치 방안은 버렸다. 이유: Claude Code가 env 값을 wire에 그대로 실어 본다는 전제가 필요했고, 그 전제 없이도 wire에 claude의 기본 id가 실리는 경로(env 미설정)가 이미 있어서다. 설계 문서의 미검증 항목 하나가 핵심 경로에서 빠졌다.
- 프로파일의 명시적 env 핀은 그대로 살아남는다(명시 선택 우선).
- 프로파일 오버레이 `profiles.<name>.models`는 `profile:` 라우트에서 라이브로 적용된다.

### 2.5 지원 범위

- 이 설계가 다루는 것은 커스텀 provider(fireworks, deepseek official 등) 경유 세션이다. OAuth 경로(`default`/`claude` provider)는 shim을 거치지 않으므로 대상에서 제외된다. 제약으로 유지한다.

## 3. 기능 1 상세: provider 중간 교체

- 사용자 조작은 기존 명령을 그대로 쓴다: `claunch set-provider <profile> <provider>`(`cli.py:739-776`). 지금은 이후 실행에만 적용되고, 이 설계가 적용되면 dynamic route를 쓰는 살아있는 세션에도 TTL 안에 적용된다.
- `profiles.<name>.models` 핀이 다른 백엔드로 옮겨갈 때의 문제("fireworks에 deepseek 모델 id를 묻는 형태")는 기존 `overlay_models=False` 기계(`providers.py:164-183`)가 런칭 시점에 막는다. shim 해석에서는 이 문제가 자연 해소된다. role과 claude 별칭은 route에 묶이고, 매 요청 그 시점의 route 표로 풀리기 때문이다.
- 적용 여부 표시: 세션이 dynamic route를 쓰는지는 세션 정의의 env(`ANTHROPIC_BASE_URL`이 shim인지)로 판별 가능하다. UI 표시 여부는 구현 단계 결정.

## 4. 기능 2 상세: alias 변환

- 변환 표는 새 파일을 만들지 않고 기존 `providers.<name>.models`를 확장한다(2.3절). 사용자 예시(`small→glm-flash`, `large→ds4`, `haiku→glm-flash`, `opus→ds4`)는 이 표로 표현된다.
- 기본값 규칙: 표에 없는 역할은 `ROLE_FALLBACKS`를 따라 `default`로 풀린다. claude 별칭이 표에 없으면 claude 하네스의 기본 id(`claude-haiku-4-5-20251001` 등)로 푼다. 이 경우 사실상 변환은 일어나지 않는다.
- harness 쪽 어휘는 그대로 유지된다. `harnesses.yaml`의 claude 모델 목록(`haiku, sonnet, opus, fable`)과 `--model=<alias>` 경로(`daemon/harness.py:1164-1167`)에 손을 대지 않고, 변환 지점은 shim 하나로 모인다.
- spawn 프리셋(`spawn.py:_resolve_model_preset`)과의 관계: spawn 경로는 런칭 시점에 alias 단어를 `--model`에 붙이는 데서 끝난다. 이후 결정이 shim으로 옮겨오므로, 프리셋 해석의 후반부(프로파일 표 조회)는 dynamic 모드에서 생략되거나 shim과 동일한 표를 읽게 된다. 어느 쪽이든 사용자에게 보이는 어휘는 같다.

## 5. 기능 3 상세: tiered model preset (개념 정의)

### 5.1 스키마

`~/.claude-launcher/.claunch.yaml` 최상위 키로 둔다. `daemon:` 블록에 넣지 않는 이유: 이 값은 세션 라우팅 정의로 데몬 설정보다 상위에 있고, shim과 워크플로 양쪽이 라이브로 읽어야 하기 때문이다. `relays:` 블록(`store.py:775-817`)과 같은 위상이다.

```yaml
model_tiers:
  version: 1
  tiers:
    - id: economy            # 티어 id. 사용자 지정, 고유. 소문자 영숫자와 하이픈
      entries:               # (profile, model, harness) 튜플 목록. 순서가 우선순위
        - profile: glm-flash # 필수. 존재하는 프로파일
          model: small       # 선택. MODEL_ROLES 단어 또는 모델명
          harness: claude    # 선택. 생략 시 프로파일 기본 하네스
    - id: standard
      entries:
        - profile: ds4
          model: large
    - id: heavy
      entries:
        - profile: ds4-1m
  active:                    # 티어별 활성 entry. 사용처 연결은 후속 작업
    standard: 0              # 티어 id -> entries 인덱스
```

- 티어 수는 사용자가 정한다(요청 기준 3개 정도). 편집기 복잡도를 이유로 상한 5 정도를 권고하며, 확정은 구현 단계.
- entry 수 제한은 두지 않는다. n개를 관리한다는 요청이 그대로이고, 조합의 유효성은 검증 규칙으로 검사한다.

### 5.2 validation (가능한 경우의 수)

| 필드 | 규칙 | 구현 근거 |
| --- | --- | --- |
| `profile` | 존재하는 프로파일이어야 함 | `profile_mod.require` — 거절 메시지에 entry 위치와 사유 |
| `harness` | 프로파일이 허용하는 하네스여야 함 | `harness_policy.allowed_names` |
| `model` | 그 하네스가 프로파일에 대해 받는 모델 집합 | spawn 게이트와 같은 규칙(`input_options._MODEL_RULES`): claude는 모든 프리셋 + 하네스 선택지, 그 밖은 `default` + 선언 모델 + 선택지(`default`는 id가 없어도 실행 가능 — 5.3) |
| entry 전체 | 동일 티어 안 (profile, harness, model) 조합의 중복 금지 | 하네스·모델은 폰백 적용 후 값으로 비교 |
| `id` | 소문자 영숫자와 하이픈, 고유 | `TIER_ID_RE` |
| 티어 수 | 1~5개 | `MAX_TIERS` |

검증을 통과하지 못하는 조합은 400으로 거절하고, 어느 필드가 무엇 때문에 거절되는지 메시지에 적는다. 조용히 버리는 방식은 쓰지 않는다.

### 5.3 기본값 규칙

- `model` 생략 → `default` 역할 → 그 프로파일의 default 모델.
  - 프로파일(provider)이 `default` 역할의 id를 선언했으면 그 id로 실행한다.
  - 선언하지 않았으면(예: `codex` 하네스) 하네스 자체의 기본 모델로 실행한다 — 모델 인자를 싣지 않는다. 그래서 설정 페이지에서 model을 비운 tier 항목은 모든 프로파일에서 저장되고 해석된다(claunch-61vj3).
- `harness` 생략 → 프로파일의 기본 하네스(`lineage.effective_harness`).

### 5.4 저장과 편집

- 저장은 `~/.claude.yaml`의 최상위 `model_tiers:` 블록. `store.update(mutator)`로 원자적 갱신.
- 정제(sanitize)는 읽기와 쓰기 양쪽에서 같은 정제 함수(`_clean`)를 지나게 하는 `daemon/status_checks.py` `_clean_presets` 패턴을 따른다.
- API: `GET /api/model-tiers`(정제 후 상태 + 편집기 select용 카탈로그), `PUT /api/model-tiers`(전체 교체, 검증 후 저장, 저장된 상태 반환). 행 단위 엔드포인트는 없다.
  - GET은 `diagnostics`(티어별·엔트리별 `valid`·`error`·실제 `harness`·`model`·`resolved` = 실행 시 모델 id와 출처 `provider`/`alias`/`named`/`harness-default`), `references`(티어 id별 사용처 목록, 행은 `{kind, name, where, label}` — 지금은 `kind: fleet-preset`, 라우팅 slot이 `kind: slot`을 더한다, 5.7), `yaml`(내보내기용 블록)을 함께 싣는다(claunch-jih5f.1).
  - `save()`는 이미 저장된 엔트리를 그대로 둔 경우 무효여도 통과시킨다(`validate(tolerate=...)`). 프로필 삭제 등으로 무효가 된 엔트리 하나 때문에 블록 전체 PUT이 400이 되어 카드 편집이 막히던 상태를 없앤다. 새로 넣거나 고친 엔트리는 그대로 검사한다.
  - `PUT /api/model-tiers/yaml`(`{"yaml": <text>}`): `model_tiers:` 블록(또는 블록 자체)을 가져온다. `save()`를 그대로 지나므로 거절 사유가 편집 PUT과 같다.
- 설정 페이지: General 탭에 카드 하나(`modelTiersCard`). delegate 카드의 즉시 저장 + status-checks 카드의 행 편집 패턴 조합. 티어 이름 변경(active 키 이전)·삭제(마지막 티어는 막음)·복제·순서 변경, 엔트리 순서 변경(active가 엔트리를 따라감), 무효 엔트리와 사유 표시, 모델 목록이 빈 경우 Model select 비활성과 사유 표시, 엔트리별 실제 모델 표시, 사용처 표시와 이름 변경·삭제 경고, YAML 내보내기·가져오기를 제공한다.

### 5.5 해석 함수

```python
def resolve(tier_id: str) -> Optional[Tuple[str, str, str]]:
    """티어 id -> 활성 entry -> 기본값 규칙 적용 -> (profile, harness, model)."""
```

- 입력은 `store.load()`의 결과만 쓴다. 호출할 때마다 최신값이므로, 3.2의 "같은 티어 안 실시간 변경" 기반은 이 함수를 shim의 요청 처리와 워크플로의 위임 단계에서 부르는 데서 나온다.
- 사용처 연결(improv-worker-v2의 `route-delegate` 단계, spawn 인자)은 단계 3의 라우팅 slot이 맡는다(5.7).

### 5.6 MODEL_ROLES와의 관계와 명칭

- `MODEL_ROLES`는 단일 프로파일 안의 역할 어휘다. `model_tiers`는 여러 프로파일을 묶는 상위 개념이고, tier entry의 `model` 필드는 `MODEL_ROLES` 단어를 값으로 쓸 수 있다.
- `spawn.py`에서 "model preset"은 이미 `MODEL_ROLES`를 가리킨다(`spawn.py:576-629`). 혼선을 막기 위해 새 개념의 명칭은 "model tier"로 하고 설정 키는 `model_tiers`로 한다.

### 5.7 라우팅 slot (단계 3, claunch-cvife.1)

티어를 쓰는 자리는 워크플로가 선언하는 라우팅 slot이다. 규격 정본은 `docs/cflow-v2.md` 10f이고, 여기에는 티어 쪽에서 보이는 것만 적는다.

- slot 설정의 모드는 넷이다: `profile`(엔트리 하나), `session`(claunch-zys4q: 세우는 세션의 profile을 그대로 쓰고 모델 역할 단어 하나만 고정한다 — `{mode: session, model: large}`, 워크플로 선언의 `default: {model}`(claunch-diyqv)과 같은 형태), `tier`(slot 자신의 엔트리 목록·active·전략), `inherit`(전역 티어 id와 전략만 저장하고 엔트리·active는 `model_tiers:`에서 읽는다).
- `session` 모드는 profile을 이름하지 않으므로 그 profile이 받는 모델 id를 저장 시점에 검사할 수 없다. 검사하는 것은 단어가 모델 역할(`provider_spec.MODEL_ROLES`)인지뿐이고, 실제 id 해석은 자식 스폰이 자식의 profile 표로 한다(`spawn._resolve_model_preset`). 그래서 codex처럼 선언된 역할이 좁은 profile에서는 저장은 되고 스폰 때 거절될 수 있다(claunch-61vj3의 기존 규칙). 저장된 단어가 역할이 아니면 해석이 사유와 함께 실패하고 선언 기본값으로 되돌아가지 않는다.
- 전략은 `manual`·`rotation`·`random`이다. usage-min·usage-max는 범위 밖이다.
- 모든 전략이 먼저 쓸 수 없는 엔트리를 뺀다: `_check_entry` 오류, 또는 `profile_usage.peek`(캐시만, provider 호출 없음)의 마지막 측정에 소진 창이 있는 엔트리. quota를 읽을 수 없으면 쓸 수 있는 것으로 본다. 남는 엔트리가 없으면 해석이 실패하고 엔트리별 사유를 남긴다. `manual`은 active 엔트리가 쓸 수 없으면 실패한다.
- inherit `manual`은 전역 티어의 active 포인터를 쓴다. rotation 커서는 slot 블록의 `cursors`에 `<slot>|tier:<id>` 키로 저장하므로 전역 블록을 바꾸지 않는다.
- 티어 이름 변경: 카드의 PUT `renames: {old: new}`를 `model_tiers.save(renames=)`가 받아 같은 `store.update` 안에서 `routing_slots.rename_tiers`를 부른다. 새 id가 블록에 있고 옛 id가 없을 때만 옮긴다.
- `references()`의 `kind: slot` 행은 inherit slot마다 하나다(`name` = slot id, `where` = 전략). 수동 티어 모드의 slot은 전역 티어를 참조하지 않으므로 행이 없다.

## 6. 변경 지점 (구현 시)

| 파일 | 변경 내용 |
| --- | --- |
| `src/claude_launcher/routing.py` | 지문 입력을 route 키 기준으로. shim 스폰 인자에 upstream 대신 route 키 전달 |
| `src/claude_launcher/routing_shim.py` | 요청 시점 upstream·api key 해석, model alias 해석 단계, 자격 주입 |
| `src/claude_launcher/provider_spec.py` | `models:` 키에 claude 별칭 허용(검증 규칙 확장) |
| `src/claude_launcher/translators.py` | dynamic 모드: `ANTHROPIC_*_MODEL`에 alias 단어 배치 |
| `src/claude_launcher/runner.py` | dynamic 모드 선택과 env 조립 순서 조정 |
| `src/claude_launcher/daemon/model_tiers.py`(신규) | `model_tiers:` 정제·검증·해석 함수 |
| `src/claude_launcher/store.py` | 최상위 `model_tiers:` 블록 읽기/쓰기 헬퍼 |
| `src/claude_launcher/daemon/api.py` | `GET/PUT /api/model-tiers`, route 적용 상태 조회 |
| `src/claude_launcher/web/static/app.js` | 설정 페이지 tier 편집 카드 |
| `src/claude_launcher/workflows/v2/improv-worker-v2.yaml` | `routing_slots:` 선언(delegate·reviewer·design·hard·easy)과 시작 입력 `delegate_route`·`reviewer_route`. delegate·reviewer은 claunch-cvife.1, 하위 워커용 design·hard·easy(시작 입력 없음, 기본값 `{model: large\|medium\|small}`)는 claunch-day9l |
| `src/claude_launcher/daemon/routing_slots.py`(신규) | slot 설정 정제·검증·저장, 필터와 전략, 해석, 옛 `daemon.delegate_*` 이전(claunch-cvife.1) |

## 7. 미검증 항목

- shim 자격 주입이 provider별 인증 헤더 형식(x-api-key 환경 등)을 만나는 경우. Authorization scheme 보존으로 처리했으나 x-api-key 전용 백엔드와의 실층 조합은 라이브에서 확인이 필요하다.
- dynamic 모드와 routing 핀(`providers.<name>.routing`, OpenRouter 병합)의 조합. 구현은 spec 병합을 유지하지만 실 백엔드 조합 시험은 없다.
- `profile:` 라우트에서 프로파일의 provider가 dynamic이 아닌(static) provider로 옮겨졌을 때의 모델 동작(static provider의 표로 해석, wire의 claude id가 그 provider의 표에 없으면 통과).
- pi 하네스 경로(`provider:` 라우트)의 모델 해석 — pi의 wire 모델 id가 표에 없으면 통과한다.
- 수동 확인 7·8(라이브 데몬): 자동 시험의 throwaway upstream으로는 대체 검증했다(단위 시험의 라이브 교체 케이스).

## 8. 검증 방법 (구현 시)

단위 시험:

1. alias 해석: 표에 있는 역할 이름·claude 별칭이 표 값으로 교체되고, 표에 없는 값은 통과한다.
2. route 해석: config의 provider 교체가 store TTL 안에 shim의 upstream 결정에 반영된다(시간 의존 시험은 mock clock으로).
3. 지문: 동일 route 키에 대해 provider 교체 전후 shim 프로세스가 하나로 유지된다.
4. `resolve_tier_entry`: 활성 포인터·기본값 규칙·폴백 순서를 각각 확인한다.
5. tier 저장: 정제가 잘못된 조합을 거절하고, 중복 entry와 존재하지 않는 프로파일을 거절한다.
6. API: PUT 본문의 무효한 조합이 400으로 돌아오고 메시지에 필드와 사유가 있다.

수동 확인(사용자 재기동 자리 포함):

7. dynamic 모드 프로파일로 세션을 띄우고, `claunch set-provider`로 교체한 뒤 같은 세션의 다음 요청이 새 provider에서 답한다.
8. `models:` 표의 `small` 값을 바꾼 뒤 같은 세션의 다음 요청이 새 모델로 기록된다(metering 기록의 model 확인).

## 9. 작업 분할

| 단계 | 내용 | 상태 |
| --- | --- | --- |
| 1 | shim 동적 라우트 + alias 해석 (기능 1·2 코어) | 완료 (f4d9f6e1) |
| 2 | `model_tiers` 저장·검증·API·설정 카드 (기능 3 기반) | 백엔드 완료 (f3899576), 설정 카드 동반 커밋 예정 |
| 3 | 라우팅 slot: improv-worker-v2 delegate·reviewer, improv-leader-v2 sweep-watch 연결 (sweep-watch는 claunch-4s5l6에서 제거) | claunch-cvife.1 (5.7) |
| 4 | 하위 워커용 slot: improv-worker-v2 design·hard·easy — improv-child-spawn-v2를 `slot_owner`로 공용화하고 워커의 implement·wrapup이 그 절차를 부른다 (docs/cflow-v2.md 10g) | claunch-day9l |
