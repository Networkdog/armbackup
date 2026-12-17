# App Service Plan 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.web/serverfarms`
- **역할:** 하나 이상의 App Service가 공유(`shareable`)하는 컴퓨팅 플랜입니다. OS 계열(`kind`, `properties.reserved`)은 생성 이후 불변입니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.web/serverfarms",
  "resourceType": "microsoft.web/serverfarms",
  "title": "App Service Plan 복원·복제 절차",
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
    "containedTypes": [],
    "exclusiveTypes": [],
    "shareableTypes": [],
    "sharedInfraTypes": []
  },
  "projection": {
    "stripPaths": [
      "properties.status",
      "properties.numberOfSites",
      "properties.resourceGroup",
      "properties.geoRegion",
      "properties.subscription",
      "properties.maximumNumberOfWorkers",
      "properties.provisioningState"
    ],
    "immutablePaths": [
      {
        "path": "kind",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "App Service Plan OS/종류(kind)는 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "properties.reserved",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Linux 예약 플랜 여부(reserved)는 생성 이후 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 240,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "하위 웹 앱이 배포되기 전에 컴퓨팅 플랜 SKU 및 스케일 설정을 준비합니다.",
    "preconditions": ["대상 리전 SKU 쿼터 확인"],
    "verification": "sku 및 zoneRedundant/perSiteScaling 설정 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): App Service Plan 기본 복원·복제 절차 정의.
