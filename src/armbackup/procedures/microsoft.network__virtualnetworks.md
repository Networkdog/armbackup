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
  "cloneScenarios": [
    {
      "id": "vnet-standalone",
      "title": "독립 VNet 구성 복제",
      "description": "주소 공간·서브넷을 유지하고 피어링을 제외합니다. 격리된 네트워크는 원본과 같은 주소 공간을 사용할 수 있습니다. 공유 NSG·Route Table·DNS 참조는 별도 검토합니다.",
      "effects": { "includeRelated": false }
    },
    {
      "id": "vnet-spoke",
      "title": "Spoke 구성 복제 · Hub 연결 준비",
      "description": "새 CIDR로 주소 공간·서브넷을 변환합니다. Hub 연결은 자동 실행하지 않으며 양측 피어링·UDR·DNS·게이트웨이 정책을 포털 후속 작업으로 남깁니다.",
      "effects": { "includeRelated": true, "readdressVnet": true },
      "portalTodos": ["대상 Hub와 복제 Spoke의 주소 공간 중복을 확인하고 양측 피어링을 생성·검증하세요. UDR next hop, DNS, forwarded traffic 및 gateway transit을 검토하세요."]
    },
    {
      "id": "vnet-hub",
      "title": "Hub 구성과 연관 정책 복제",
      "description": "백업에 포함된 NSG·Route Table·NAT Gateway 등 지원 연관 자원을 함께 복제합니다. 기존 Spoke 연결·Gateway·NVA의 자동 복제나 연결 전환은 하지 않습니다.",
      "effects": { "includeRelated": true },
      "portalTodos": ["연결할 Spoke를 명시적으로 선택하고 양측 피어링·UDR·DNS를 검증하세요. Gateway·NVA·온프레미스 연결은 별도 준비가 필요합니다."]
    }
  ],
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
