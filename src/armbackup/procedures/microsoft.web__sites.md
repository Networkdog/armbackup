# App Service 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.web/sites` (및 포함 하위 `config`)
- **종속 관계:** 포함 하위(`config/web`: 런타임·TLS·FTPS·접근 제한), 공유 가능(`serverfarms`, `userAssignedIdentities`), 기반 인프라(`subnets`)
- **주의사항:** 전역 고유 호스트명(`*.azurewebsites.net`)을 가지므로 복제 시 고유 앱 이름이 필수이며, 비밀값이 포함될 수 있는 `appSettings`·`connectionStrings`는 데이터 유출 방지를 위해 별도 관리합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.web/sites",
  "resourceType": "microsoft.web/sites",
  "title": "App Service 및 Site Config 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2024-11-01",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": [],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": ["microsoft.web/sites/config"],
    "exclusiveTypes": [],
    "shareableTypes": [
      "microsoft.web/serverfarms",
      "microsoft.managedidentity/userassignedidentities"
    ],
    "sharedInfraTypes": ["microsoft.network/virtualnetworks/subnets"]
  },
  "projection": {
    "stripPaths": [
      "properties.defaultHostName",
      "properties.outboundIpAddresses",
      "properties.possibleOutboundIpAddresses",
      "properties.repositorySiteName",
      "properties.usageState",
      "properties.availabilityState",
      "properties.state",
      "properties.hostNames",
      "properties.enabledHostNames",
      "properties.slotSwapStatus",
      "properties.suspendedTill",
      "properties.maxNumberOfWorkers",
      "properties.inProgressOperationId",
      "properties.inboundIpAddress",
      "properties.customDomainVerificationId"
    ],
    "immutablePaths": [
      {
        "path": "kind",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "App Service 종류(kind)는 생성 이후 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "web-shared-plan", "title": "기존 App Service Plan 재사용", "description": "지원되는 경계에서 기존 Plan을 사용하고 웹 앱·백업된 설정을 생성합니다. 앱 코드는 별도 배포합니다.", "effects": {"includeRelated": false}, "portalTodos": ["앱 코드·비밀값·Identity 권한·도메인·네트워크 및 HTTP 건강 상태를 검증하세요."]},
    {"id": "web-new-plan", "title": "App Service Plan과 동반 복제", "description": "새 Plan과 웹 앱을 생성합니다. 새 Plan의 비용과 용량을 검토하세요.", "effects": {"includeRelated": true}, "portalTodos": ["앱 코드·비밀값·권한·도메인을 배포하고 서비스 상태를 검증하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 360,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "선행 App Service Plan 준비 후 웹 앱 본체를 적용하고 이어서 config/web 상세 보안·런타임 설정을 반영합니다.",
    "preconditions": [
      "전역 고유 웹 앱 이름 중복 여부 확인",
      "선행 App Service Plan(serverFarmId) 존재 확인"
    ],
    "verification": "httpsOnly, virtualNetworkSubnetId 및 하위 config/web 일치 확인"
  },
  "knownRemediations": [],
  "subresourceProcedures": {
    "microsoft.web/sites/config": {
      "title": "App Service Site Config 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-11-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": {
        "stripPaths": [
          "properties.publishingUsername",
          "properties.machineKey",
          "properties.appSettings",
          "properties.connectionStrings",
          "properties.azureStorageAccounts"
        ]
      },
      "execution": { "rationale": "부모 웹 앱 적용 직후 Always On, 최소 TLS, IP 접근 제한 구성을 적용합니다." }
    }
  }
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): App Service 및 Site Config 기본 복원·복제 절차 정의.
