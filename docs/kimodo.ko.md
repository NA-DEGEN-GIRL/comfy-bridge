# Kimodo 1.2로 모션 만들기

[처음 설치하거나 PC 옮기기](rebuild.ko.md) · [입력 규격과 판정식](protocol.md#kimodo-motion) · [CLI 전체 안내](../README.md)

기본은 **영문으로 동작 하나를 설명하고 3초로 생성**하는 방식이다. 결과의 자세나
타이밍을 더 구체적으로 정해야 할 때만 참조를 추가한다. 생성과 Kimodo 전환은 모두
SOMA-RP v1.2를 사용한다. 새 작업에 모델 버전을 지정하는 옵션은 없다.

| 원하는 결과 | CLI에서 추가할 값 | ComfyUI에서 설정할 값 |
| --- | --- | --- |
| 새 동작 | 없음 | `02 Text to Motion`에서 `prompt`만 변경 |
| 원본의 시작·중간·끝 자세를 참고 | `--reference MOTION_ID` | `reference`에 완료된 ID 입력 |
| 한 자세를 특정 시점에 배치 | 위 ID와 `--reference-frame 49 --at 1.9` | `reference_frame=49`, `at=1.9` |
| 준비 자세와 복귀 자세도 지정 | 위 설정에 `--prepare 0 --recover 89` 중 필요한 것만 추가 | `prepare`, `recover`에 원본 프레임 번호 입력 |
| 두 모션 연결 | `transition`과 `--engine` | `09 Join Motions`에서 두 ID와 엔진 선택 |

## 1. 첫 동작을 만들고 보관하기

```sh
comfy-bridge doctor --json
comfy-bridge kimodo "A person lifts the right knee, kicks forward once, then returns to guard." --seconds 3 --steps 30 --seed 42 --submit-only
```

응답의 `data.id`를 저장한다. 다음 예시의 `MOTION_ID`를 그 **32자리 소문자 16진 ID**로
바꾼다. `fetch`는 완료될 때까지 기다리고 파일별 크기와 SHA-256을 검증한다.

```sh
comfy-bridge status MOTION_ID --wait 60
comfy-bridge fetch MOTION_ID --out ./motions
comfy-bridge gallery --root ./motions
```

갤러리 렌더러를 처음 설치할 때는 [갤러리 설정](../README.md#compare-results-locally)을
따른다. `gallery`는 실행한 창을 점유한다. 표시된 로컬 주소를 열고 원본을 한 프레임씩
넘겨 원하는 자세 번호를 찾는다. 결과는 `motions/MOTION_ID/`에 있다.

ComfyUI에서는 **워크플로 → Comfy3D → 02 Text to Motion**을 연다. 새 작업이면
`request_id`와 `reference`는 빈칸, 사용하지 않는 자세 숫자는 `-1`로 둔다.
실행 후 **Download results**의 작업 ID를 기록한다. CLI에서는 미사용 옵션을 생략한다.
기본은 3초, 30단계, 시드 42다. 생성 범위는 1~10초, 1~100단계, 시드 0~2147483647이다.

## 2. 참조하는 방식을 하나만 고르기

같은 게이트웨이에서 완료한 Kimodo, GEM-X, 전환 작업을 쓸 수 있다.
이전 버전에서 생성한 결과도 서버의 작업 기록과 원본 `motion.npz`가 남아 있고
검증을 통과하면 재사용할 수 있다. 로컬 BVH 경로를 받는 칸은 없다.

**전체 동작의 구성을 따라갈 때**는 ID만 준다. 원본에서 처음, 가운데, 마지막
세 자세를 가져오므로 원본이 세 프레임 이상이어야 한다. 사이 동작과 속도는 달라질 수 있다.

```sh
comfy-bridge kimodo "Make the same single kick more controlled." --reference MOTION_ID --submit-only
```

**특정 자세의 시점이 중요할 때**는 원본 프레임과 새 모션의 시간을 함께 준다.
다음 예시는 원본 49번에 원하는 자세가 있고 89번까지 있는 경우다.
목표 근처의 짧은 움직임은 워커가 자동으로 골라 준다.

```sh
comfy-bridge kimodo "One right front kick, then return to guard." --reference MOTION_ID --reference-frame 49 --at 1.9 --prepare 0 --recover 89 --submit-only
```

| 값 | 읽는 법 |
| --- | --- |
| `49`, `0`, `89` | 원본에서 0부터 센 번호다. GEM-X라면 원본 FPS를 따른다. 준비와 복귀는 각각 생략할 수 있다. |
| `1.9` | 새 모션의 초 단위 시간이다. 30fps에서 57번 프레임에 해당한다. |
| `3초` | 출력이 90프레임으로 0~89번이다. `--at 3`은 범위를 벗어난다. 반올림한 프레임이 범위 안에 있어야 한다. |

`--prepare`는 목표 앞, `--recover`는 뒤에 각각 최소 9프레임의 여유가 필요하다.
출력에서 준비와 복귀가 이뤄지는 시점은 자동으로 정해진다. 자세 유도가 강해
동작이 두 번 보이면 원본의 실제 준비 자세를 확인하고 준비 프레임 하나부터 추가한다.
원본에 없는 프레임 번호를 예시 그대로 쓰지 않는다.

## 3. 두 클립 연결하기

별도 클립 두 개는 `align`으로 두고 길이를 자동으로 정하는 MotionBricks부터 쓴다.
길이나 행동을 직접 지시할 때 Kimodo를 선택한다. CLI에서는 두 엔진 모두 `--engine`이 필요하다.

```sh
comfy-bridge transition WALK_ID GUARD_ID --engine motionbricks --submit-only
comfy-bridge transition WALK_ID GUARD_ID --engine kimodo --seconds 1 --prompt "Slow down and raise both hands into guard." --submit-only
comfy-bridge transition MOTION_ID MOTION_ID --engine kimodo --end-frame 14 --start-frame 45 --placement world --seconds 1 --submit-only
```

- `--end-frame`은 앞 클립에서 남길 마지막 프레임, `--start-frame`은 뒤 클립에서 남길 첫 프레임이다. 양쪽 경계가 모두 포함된다. 마지막 예시는 14번까지와 45번부터 보존한다.
- `align`은 뒤 클립의 방향과 수평 위치를 맞춘다. 한 원본의 빈 구간을 채우며 두 위치를 유지할 때 `world`를 쓴다.
- 30fps로 환산해 각 쪽에 4프레임 이상, 양쪽 합계 8,820프레임 이하를 남긴다.
- MotionBricks에서는 CLI의 길이·프롬프트·시드를 생략한다. UI는 `seconds=0`, 빈 프롬프트, `seed=42`로 둔다. Kimodo는 0.4~6초를 지원하고 생략하면 1초다. UI의 0도 기본값을 뜻한다.

## 4. 결과를 확인하고 넘기기

1. 새 ID로 `fetch`한 뒤 갤러리에서 원본과 나란히 비교한다. 목표 프레임 앞뒤의 손발 위치, 발 미끄러짐, 지면 관통, 반복 동작과 두 이음새를 본다.
2. `receipt.json`의 `info.engine`에서 생성 모델을 확인한다. Kimodo 전환은 `info.engine=kimodo`, `info.model`에 모델명이 있다. `info.model_revision`과 `info.model_sha256`으로 사용한 체크포인트를 구별한다.
3. 참조 작업은 `info.guidance.source`와 `info.guidance.keys`에서 실제 원본 번호와 출력 번호를 대조한다. `info.motion_review.pose.target_mean_error_cm`은 목표 시점의 자세 오차다. `similar_frames`는 비슷한 자세가 다시 나타난 후보이므로 직접 확인한다.
4. `motion-data.json`의 `low_feet`는 왼발·오른발 순으로 바닥에 가까웠던 구간이다. `info.motion_review.ground.mean_toe_speed_cm_s`가 `null`이면 비교 가능한 연속 프레임이 부족하다. `below_floor_mm`는 지면 아래 깊이다. 전환은 `transition-report.json`도 확인한다.
5. BVH는 cm, NPZ와 JSON 위치는 m다. m 기준 작업에서 BVH 길이에 0.01을 곱하고, 가져오기 도구가 이미 환산했는지 확인한다. 캐릭터 리타기팅, 접지 보정, 타격 판정과 게임 이벤트는 대상 리그에서 결정한다.

제출 직후 연결이 끊기면 `recent`와 `status ID`로 확인한다. 같은 요청을 자동으로 다시 제출하지 않는다.
[복구 규약](protocol.md)과 [자세 지정 API 예제](../workflows/3d/kimodo-pose.json)도 참고한다.
