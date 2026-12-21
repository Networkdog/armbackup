# 공통 기본 복원·복제 절차 (Global Defaults Runbook)

## 1. 목적 및 적용 범위
- **대상:** 모든 Azure 리소스 복원(`update`/`create`) 및 복제(`clone`) 작업에 공통 상속되는 기저 규칙입니다.
- 개별 리소스 절차 문서(`microsoft.*__*.md`)가 존재하면 본 공통 규칙(`stripPaths`, `immutablePaths`, `knownRemediations`) 위에 병합됩니다.

## 2. 공통 원칙
1. 서버가 계산·할당하는 읽기 전용 메타데이터(`provisioningState`, `resourceGuid`, `etag`, `systemData`)는 `PUT` 본문에서 항상 제거합니다.
2. `location` 및 `extendedLocation.name`은 생성 이후 변경할 수 없으므로 `update` 시 현재 리소스 값을 유지합니다.
3. 백업 시점 API 버전이 폐기(`InvalidApiVersionParameter`, `UnsupportedApiVersion`)된 경우 프로바이더의 최신 비프리뷰 정식(GA) 버전으로 즉시 전환합니다.

## 3. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "_defaults",
  "resourceType": "_defaults",
  "title": "전 리소스 공통 기본 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": [],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": [],
    "exclusiveTypes": [],
    "shareableTypes": [],
    "sharedInfraTypes": []
  },
  "projection": {
    "stripPaths": [
      "properties.provisioningState",
      "properties.resourceGuid"
    ],
    "immutablePaths": [
      {
        "path": "location",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "리소스 위치(location)는 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "extendedLocation.name",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "엣지 영역(Extended Location)은 생성 이후 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {
      "id": "current-options",
      "title": "현재 옵션으로 구성 복제",
      "description": "기존 이름·대상 환경·연관 자원 선택을 유지합니다. 업무 데이터와 외부 연결은 복제 범위가 아닙니다.",
      "effects": {}
    },
    {
      "id": "configuration-only",
      "title": "주 리소스 구성만 복제",
      "description": "부모 귀속 하위 구성과 필수 전용 자원은 포함하고, 선택적 공유 정책은 기존 자원을 재사용합니다.",
      "effects": { "includeRelated": false }
    },
    {
      "id": "with-related",
      "title": "연관 자원을 함께 복제",
      "description": "백업에 포함된 지원 연관 자원을 함께 생성합니다. 외부 인프라·데이터는 자동 복제하지 않습니다.",
      "effects": { "includeRelated": true }
    }
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 480,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "안전 백업 완료 후 위상 의존 순서에 따라 ARM PUT 및 사후 형상 검증을 수행합니다.",
    "preconditions": [
      "대상 및 참조 리소스의 진행 중 프로비저닝 작업 없음 확인"
    ],
    "verification": "ARM GET 재조회 후 정규화 형상 일치 및 provisioningState=Succeeded 확인"
  },
  "knownRemediations": [
    {
      "id": "default-upgrade-deprecated-api",
      "matchErrorCodes": [
        "InvalidApiVersionParameter",
        "NoRegisteredProviderFound",
        "UnsupportedApiVersion",
        "DisallowedApiVersion"
      ],
      "action": "upgrade-to-latest-ga-api",
      "description": "폐기되거나 리전에서 미지원되는 API 버전 거부 시 프로바이더 최신 정식(GA) API 버전으로 전환하여 재시도"
    },
    {
      "id": "default-wait-in-progress-operation",
      "matchErrorCodes": [
        "AnotherOperationInProgress",
        "ResourceNotReady",
        "RetryableError",
        "ServerBusy"
      ],
      "action": "wait-and-retry",
      "waitSeconds": 5,
      "description": "선행 리소스 또는 대상 리소스의 비동기 작업 정착을 대기한 뒤 재시도"
    }
  ]
}
```

## 4. 진화 이력 (Evolution Changelog)
- `v1` (seed): 전 리소스 공통 불변 경로 및 폐기 API 자동 승격 규칙 초기 작성.
