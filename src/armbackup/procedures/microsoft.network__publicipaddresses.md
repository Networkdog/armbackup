# Public IP Address 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/publicipaddresses`
- **역할:** 게이트웨이·로드밸런서·방화벽·NIC·NAT 게이트웨이에 1:1 배타 결합(`exclusive`)되는 공용 IP입니다. 복제 시 원본과 공유할 수 없으므로 항상 새 리소스로 동반 생성되며, 리전 고유 `domainNameLabel` 중복을 사전 분리합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/publicipaddresses",
  "resourceType": "microsoft.network/publicipaddresses",
  "title": "Public IP Address 복원·복제 절차",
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
      "properties.ipAddress",
      "properties.ipConfiguration",
      "properties.natGateway",
      "properties.dnsSettings.fqdn",
      "properties.provisioningState",
      "properties.resourceGuid"
    ],
    "immutablePaths": [
      {
        "path": "zones",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "공용 IP의 가용성 영역은 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "properties.publicIPAddressVersion",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "공용 IP의 IPv4/IPv6 버전은 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "sku.tier",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "공용 IP 계층(Regional/Global)은 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "properties.publicIPPrefix.id",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "공용 IP 접두사 연결은 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "properties.ipTags",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "공용 IP 라우팅 선호도 및 ipTags는 생성 이후 변경할 수 없습니다."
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
    "rationale": "주 네트워크·컴퓨팅 리소스가 참조하기 전에 전용 공용 IP를 먼저 준비합니다.",
    "preconditions": ["연결 중(ipConfiguration 존재) 업데이트 시 SKU·할당 방식 제약 확인"],
    "verification": "공용 IP provisioningState=Succeeded 확인"
  },
  "knownRemediations": [
    {
      "id": "pip-regenerate-dns-label",
      "matchErrorCodes": [
        "DnsRecordInUse",
        "DomainNameLabelAlreadyInUse",
        "InvalidDnsNameLabel"
      ],
      "whenModes": ["clone"],
      "action": "regenerate-clone-dns-label",
      "description": "복제 시 리전 내 DNS 도메인 레이블 중복 충돌이 발생하면 고유 접미사를 부여해 재시도"
    }
  ]
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): 공용 IP 불변 경로 보호 및 복제 시 DNS 레이블 충돌 자동 해소 규칙 정의.
