# Application Gateway 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/applicationgateways`
- **종속 관계:** 전용 동반(`publicIPAddresses`), 공유 가능(`applicationGatewayWebApplicationFirewallPolicies`), 기반 인프라(`virtualNetworks/subnets`)
- **상태 주의:** `Stopped` 상태에서 `PUT` 호출 시 게이트웨이가 자동 시작(`Running`)됩니다. 업로드형 PFX 개인키·암호는 원본 반환이 불가하므로 업데이트 시 기존 인증서를 유지하고 신규/복제 시 Key Vault Secret URI 입력 또는 임시 HTTP 변환 후 포털 설정을 안내합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/applicationgateways",
  "resourceType": "microsoft.network/applicationgateways",
  "title": "Application Gateway 복원·복제 절차",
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
    "containedTypes": [],
    "exclusiveTypes": ["microsoft.network/publicipaddresses"],
    "shareableTypes": ["microsoft.network/applicationgatewaywebapplicationfirewallpolicies"],
    "sharedInfraTypes": ["microsoft.network/virtualnetworks/subnets"]
  },
  "projection": {
    "stripPaths": [
      "properties.operationalState",
      "properties.provisioningState",
      "properties.resourceGuid"
    ],
    "immutablePaths": [
      {
        "path": "zones",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Application Gateway 가용성 영역 구성은 생성 후 변경할 수 없습니다."
      },
      {
        "path": "properties.enableFips",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "FIPS 모드를 바꾸면 모든 인스턴스를 15~60분 동안 다시 배포하므로 자동으로 바꾸지 않습니다. 필요하면 포털에서 직접 바꾸세요."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "agw-shared-policy", "title": "기존 WAF 정책 재사용", "description": "지원되는 동일 경계에서 WAF 정책을 재사용하고 새 게이트웨이·전용 IP를 생성합니다.", "effects": {"includeRelated": false}, "portalTodos": ["백엔드·인증서·DNS 및 실제 HTTP 응답을 검증하세요."]},
    {"id": "agw-new-policy", "title": "WAF 정책과 함께 복제", "description": "백업된 WAF 정책을 함께 생성하여 원본 정책 변경과 분리합니다.", "effects": {"includeRelated": true}, "portalTodos": ["대상 서브넷·백엔드·인증서·DNS를 검증하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 480,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "선행 공용 IP 및 WAF 정책 준비 후 프런트엔드 사설 IP·리스너·백엔드 풀 구성을 일괄 반영합니다.",
    "preconditions": [
      "전용 서브넷(ApplicationGatewayV2) 내 여유 사설 IP 확인",
      "선행 Public IP 및 WAF Policy provisioningState=Succeeded 확인"
    ],
    "verification": "게이트웨이 provisioningState=Succeeded 및 리스너·라우팅 규칙·백엔드 설정 일치 검증"
  },
  "knownRemediations": [
    {
      "id": "agw-reallocate-private-ip",
      "whenModes": ["clone"],
      "matchErrorCodes": [
        "PrivateIPAddressIsAllocated",
        "IPAddressAlreadyAllocated",
        "PrivateIPAddressInUse",
        "ApplicationGatewayPrivateIPAddressAlreadyInUse",
        "InvalidPrivateIPAddress"
      ],
      "action": "reallocate-subnet-ip",
      "description": "서브넷 내 점유 사설 IP 충돌 시 실시간 미사용 IP를 조회해 프런트엔드 사설 IP를 재할당 후 재시도"
    }
  ]
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Standard_v2 / WAF_v2 복원·복제 기본 절차 및 사설 IP 충돌 자동 재할당 규칙 정의.
