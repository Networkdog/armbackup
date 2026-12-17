# Private DNS Zone 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/privatednszones` (및 포함 하위 `virtualnetworklinks`)
- **종속 관계:** 포함 하위(`virtualNetworkLinks`), 기반 인프라(`virtualNetworks`)

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/privatednszones",
  "resourceType": "microsoft.network/privatednszones",
  "title": "Private DNS Zone 및 VNet Link 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2024-06-01",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": [],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": ["microsoft.network/privatednszones/virtualnetworklinks"],
    "exclusiveTypes": [],
    "shareableTypes": [],
    "sharedInfraTypes": ["microsoft.network/virtualnetworks"]
  },
  "projection": {
    "stripPaths": [
      "properties.maxNumberOfRecordSets",
      "properties.numberOfRecordSets",
      "properties.maxNumberOfVirtualNetworkLinks",
      "properties.numberOfVirtualNetworkLinks",
      "properties.maxNumberOfVirtualNetworkLinksWithRegistration",
      "properties.numberOfVirtualNetworkLinksWithRegistration",
      "properties.internalId",
      "properties.provisioningState"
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
    "rationale": "전역 Private DNS 영역 생성 후 대상 VNet 연결(Virtual Network Link)을 구성합니다.",
    "preconditions": ["연결 대상 Virtual Network 존재 확인"],
    "verification": "Private DNS 영역 및 하위 VNet Link 상태 확인"
  },
  "knownRemediations": [],
  "subresourceProcedures": {
    "microsoft.network/privatednszones/virtualnetworklinks": {
      "title": "Private DNS Virtual Network Link 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-06-01" },
      "relations": { "exposure": "parent-blade", "sharedInfraTypes": ["microsoft.network/virtualnetworks"] },
      "projection": { "stripPaths": ["properties.virtualNetworkLinkState", "properties.provisioningState"] },
      "execution": { "rationale": "부모 DNS 영역 정착 후 가상 네트워크 연결을 구성합니다." }
    }
  }
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Private DNS Zone 및 VNet Link 기본 절차 정의.
