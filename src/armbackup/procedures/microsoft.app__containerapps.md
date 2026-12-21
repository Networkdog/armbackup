# Container App 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.app/containerapps`
- **종속 관계:** 공유 가능(`userAssignedIdentities`), 기반 인프라(`managedEnvironments`)

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.app/containerapps",
  "resourceType": "microsoft.app/containerapps",
  "title": "Container App 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2025-01-01",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": [],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": [],
    "exclusiveTypes": [],
    "shareableTypes": ["microsoft.managedidentity/userassignedidentities"],
    "sharedInfraTypes": ["microsoft.app/managedenvironments"]
  },
  "projection": {
    "stripPaths": [
      "properties.latestRevisionName",
      "properties.latestReadyRevisionName",
      "properties.latestRevisionFqdn",
      "properties.customDomainVerificationId",
      "properties.outboundIpAddresses",
      "properties.eventStreamEndpoint",
      "properties.runningStatus",
      "properties.provisioningState"
    ],
    "immutablePaths": [
      {
        "path": "properties.environmentId",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Container App이 속한 관리형 환경(environmentId)은 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "properties.managedEnvironmentId",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Container App 관리형 환경(managedEnvironmentId)은 생성 이후 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "container-shared-env", "title": "기존 Environment 재사용", "description": "지원되는 경계에서 기존 Environment를 재사용합니다. 이미지와 비밀값의 실제 사용 가능 여부는 별도 검증합니다.", "effects": {"includeRelated": false}, "portalTodos": ["이미지 접근·비밀값·Identity 권한·ingress·서비스 상태를 검증하세요."]},
    {"id": "container-new-env", "title": "Environment와 동반 복제", "description": "백업된 지원 Environment와 앱을 함께 생성합니다. 대상 네트워크·로그 연결은 옵션에서 매핑합니다.", "effects": {"includeRelated": true}, "portalTodos": ["Environment 네트워크·로그·이미지 접근·비밀값 및 앱 상태를 검증하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 360,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "대상 Container Apps 관리형 환경 바인딩 및 인그레스·스케일 템플릿을 적용합니다.",
    "preconditions": ["대상 Managed Environment 존재 및 리전 일치 확인"],
    "verification": "configuration.ingress 및 template 구성 일치 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Container App 기본 복원·복제 절차 정의.
