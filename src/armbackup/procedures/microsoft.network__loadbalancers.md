# Load Balancer 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/loadbalancers` (및 포함 하위 `backendaddresspools`)
- **종속 관계:** 포함 하위(`backendAddressPools`), 전용 동반(`publicIPAddresses`), 기반 인프라(`virtualNetworks`, `subnets`)
- **핵심 규칙:** NIC 역참조(`backendIPConfigurations`)는 NIC 소유이므로 제외하고, 복제 시 백엔드 풀은 원본 트래픽 간섭 방지를 위해 임시 사설 IP 또는 빈 풀로 안전하게 생성합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/loadbalancers",
  "resourceType": "microsoft.network/loadbalancers",
  "title": "Load Balancer 및 Backend Pool 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2024-05-01",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": ["2019-09-01", "2020-05-01"],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": ["microsoft.network/loadbalancers/backendaddresspools"],
    "exclusiveTypes": ["microsoft.network/publicipaddresses"],
    "shareableTypes": [],
    "sharedInfraTypes": [
      "microsoft.network/virtualnetworks",
      "microsoft.network/virtualnetworks/subnets"
    ]
  },
  "projection": {
    "stripPaths": [
      "properties.provisioningState",
      "properties.resourceGuid",
      "properties.inboundNatPools"
    ],
    "immutablePaths": [
      {
        "path": "sku.name",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Load Balancer SKU는 제자리에서 변경할 수 없습니다."
      },
      {
        "path": "sku.tier",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Load Balancer 계층(Regional/Global)은 제자리에서 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "lb-empty", "title": "빈 백엔드로 준비", "description": "원본 트래픽 대상과 분리하여 빈 백엔드 풀로 생성합니다.", "effects": {"backendPoolMode": "empty"}, "portalTodos": ["복제 Load Balancer의 백엔드 VM·NIC·IP를 등록하고 프로브 및 실제 트래픽을 검증하세요."]},
    {"id": "lb-backends", "title": "검토한 IP 백엔드 유지", "description": "IP 백엔드를 유지합니다. 원본 서버로 트래픽이 전달될 수 있으므로 주소와 VNet 매핑을 검토하세요. NIC 역참조는 복제하지 않습니다.", "effects": {"backendPoolMode": "keep"}}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 360,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "선행 Public IP 적용 후 Load Balancer 본체(프런트엔드·규칙·프로브)를 적용하고 이어서 포함 하위 Backend Pool을 구성합니다.",
    "preconditions": [
      "내부 프런트엔드 사용 시 서브넷 사설 IP 충돌 여부 점검",
      "선행 Public IP provisioningState=Succeeded 확인"
    ],
    "verification": "Load Balancer 규칙·프로브 및 하위 백엔드 풀 정합성 검증"
  },
  "knownRemediations": [
    {
      "id": "lb-reallocate-private-ip",
      "whenModes": ["clone"],
      "matchErrorCodes": [
        "PrivateIPAddressIsAllocated",
        "IPAddressAlreadyAllocated",
        "PrivateIPAddressInUse",
        "InvalidPrivateIPAddress"
      ],
      "action": "reallocate-subnet-ip",
      "description": "내부 Load Balancer 프런트엔드 사설 IP 점유 충돌 시 서브넷 내 가용 IP로 자동 교체하여 재시도"
    }
  ],
  "subresourceProcedures": {
    "microsoft.network/loadbalancers/backendaddresspools": {
      "title": "Load Balancer Backend Pool 하위 절차",
      "apiPolicy": {
        "preferredApiVersion": "2024-05-01"
      },
      "relations": {
        "exposure": "parent-blade",
        "sharedInfraTypes": ["microsoft.network/virtualnetworks"]
      },
      "projection": {
        "stripPaths": [
          "properties.backendIPConfigurations",
          "properties.loadBalancingRules",
          "properties.outboundRule",
          "properties.outboundRules",
          "properties.inboundNatRules",
          "properties.provisioningState"
        ]
      },
      "execution": {
        "rationale": "부모 Load Balancer 적용 직후 IP 기반 백엔드 풀 멤버를 반영합니다."
      }
    }
  }
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Load Balancer 및 하위 Backend Pool 복원·복제 절차 초기 작성.
