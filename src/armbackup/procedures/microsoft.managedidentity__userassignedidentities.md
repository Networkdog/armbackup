# User-Assigned Managed Identity 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.managedidentity/userassignedidentities`
- **역할:** VM·VMSS·App Service·Container App·AKS 등이 공유(`shareable`)하는 관리 ID입니다. `principalId`·`clientId`·`tenantId`는 Entra에서 자동 배정되는 읽기 전용 값입니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.managedidentity/userassignedidentities",
  "resourceType": "microsoft.managedidentity/userassignedidentities",
  "title": "User-Assigned Managed Identity 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2024-11-30",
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
      "properties.tenantId",
      "properties.principalId",
      "properties.clientId"
    ],
    "immutablePaths": [],
    "customOverrides": []
  },
  "options": [],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 120,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "주 워크로드 리소스가 참조하기 전에 사용자 할당 관리 ID를 생성·갱신합니다.",
    "preconditions": ["복제 후 새 principalId에 대한 외부 RBAC 역할 부여 필요 여부 안내"],
    "verification": "리소스 존재 및 태그·격리 설정 일치 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): User-Assigned Managed Identity 기본 복원·복제 절차 정의.
