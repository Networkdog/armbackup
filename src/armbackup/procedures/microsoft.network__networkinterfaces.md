# Network Interface 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/networkinterfaces`
- **핵심 규칙:** 연결 VM 역참조(`virtualMachine`) 및 런타임 MAC 주소(`macAddress`)를 제외하고, 복제 시 서브넷 정적 사설 IP 충돌을 회피합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/networkinterfaces",
  "resourceType": "microsoft.network/networkinterfaces",
  "title": "Network Interface 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2024-07-01",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": [],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": [],
    "exclusiveTypes": ["microsoft.network/publicipaddresses"],
    "shareableTypes": ["microsoft.network/networksecuritygroups"],
    "sharedInfraTypes": [
      "microsoft.network/virtualnetworks/subnets",
      "microsoft.network/loadbalancers/backendaddresspools"
    ]
  },
  "projection": {
    "stripPaths": [
      "properties.macAddress",
      "properties.virtualMachine",
      "properties.hostedWorkloads",
      "properties.tapConfigurations",
      "properties.primary",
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
    "rationale": "가상 머신이 참조하기 전에 IP 구성·서브넷·보안 그룹 연결을 갖춘 NIC를 준비합니다.",
    "preconditions": ["서브넷 사설 IP 충돌 여부 확인"],
    "verification": "ipConfigurations 및 networkSecurityGroup 일치 확인"
  },
  "knownRemediations": [
    {
      "id": "nic-reallocate-private-ip",
      "whenModes": ["clone"],
      "matchErrorCodes": [
        "PrivateIPAddressIsAllocated",
        "IPAddressAlreadyAllocated",
        "PrivateIPAddressInUse",
        "InvalidPrivateIPAddress"
      ],
      "action": "reallocate-subnet-ip",
      "description": "NIC 사설 IP 점유 충돌 시 서브넷 내 미사용 사설 IP로 재할당하여 재시도"
    }
  ]
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Network Interface 기본 복원·복제 절차 정의.
