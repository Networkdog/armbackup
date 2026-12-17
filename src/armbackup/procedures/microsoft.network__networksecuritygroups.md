# Network Security Group 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/networksecuritygroups`
- **핵심 규칙:** 연결된 서브넷·NIC 역참조(`subnets`, `networkInterfaces`) 및 기본 보안 규칙(`defaultSecurityRules`)은 읽기 전용이므로 제외하고 사용자 정의 `securityRules`만 복원·복제합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/networksecuritygroups",
  "resourceType": "microsoft.network/networksecuritygroups",
  "title": "Network Security Group 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2024-05-01",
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
      "properties.subnets",
      "properties.networkInterfaces",
      "properties.defaultSecurityRules",
      "properties.provisioningState",
      "properties.resourceGuid"
    ],
    "immutablePaths": [],
    "customOverrides": []
  },
  "options": [],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 180,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "연결된 NIC·서브넷 연결을 건드리지 않고 보안 규칙 집합만 원자적으로 적용합니다.",
    "preconditions": ["보안 규칙 우선순위(100~4096) 중복 없음 확인"],
    "verification": "securityRules 일치 및 provisioningState=Succeeded 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): NSG 기본 복원·복제 절차 정의.
