# Container Apps Managed Environment 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.app/managedenvironments`
- **종속 관계:** 기반 인프라(`virtualNetworks/subnets`)

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.app/managedenvironments",
  "resourceType": "microsoft.app/managedenvironments",
  "title": "Container Apps Environment 복원·복제 절차",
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
    "shareableTypes": [],
    "sharedInfraTypes": ["microsoft.network/virtualnetworks/subnets"]
  },
  "projection": {
    "stripPaths": [
      "properties.defaultDomain",
      "properties.staticIp",
      "properties.deploymentErrors",
      "properties.eventStreamEndpoint",
      "properties.provisioningState"
    ],
    "immutablePaths": [
      {
        "path": "properties.vnetConfiguration.infrastructureSubnetId",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Container Apps 환경의 인프라 서브넷은 생성 이후 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 480,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "Container App 배포 전에 기반 관리형 환경 및 워크로드 프로필을 준비합니다.",
    "preconditions": ["인프라 서브넷 위임 및 크기 요구사항 확인"],
    "verification": "workloadProfiles 및 zoneRedundant 설정 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Container Apps Managed Environment 기본 절차 정의.
