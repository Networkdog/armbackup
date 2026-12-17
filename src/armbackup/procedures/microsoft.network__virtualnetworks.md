# Virtual Network 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/virtualnetworks`
- **핵심 규칙:** 서브넷 내 연결된 NIC·프라이빗 엔드포인트(`ipConfigurations`, `privateEndpoints`) 및 VNet 피어링(`virtualNetworkPeerings`)은 비소유 역참조이므로 복원·복제 본문에서 제외하며, 복원 업데이트 시 현재 사용 중인 서브넷이 암묵 삭제되지 않도록 보존합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/virtualnetworks",
  "resourceType": "microsoft.network/virtualnetworks",
  "title": "Virtual Network 복원·복제 절차",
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
    "shareableTypes": [
      "microsoft.network/networksecuritygroups",
      "microsoft.network/routetables",
      "microsoft.network/natgateways"
    ],
    "sharedInfraTypes": []
  },
  "projection": {
    "stripPaths": [
      "properties.virtualNetworkPeerings",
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
    "pollMaxAttempts": 240,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "공유 NSG·Route Table·NAT Gateway가 준비된 뒤 주소 공간 및 서브넷 구성을 적용합니다.",
    "preconditions": ["사용 중인 서브넷 암묵 삭제 방지 및 주소 대역 정합성 확인"],
    "verification": "주소 공간(addressSpace), DNS 설정, 서브넷 목록 일치 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Virtual Network 기본 복원·복제 절차 정의.
