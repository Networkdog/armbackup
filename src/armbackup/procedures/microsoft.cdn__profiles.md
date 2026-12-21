# Azure Front Door 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.cdn/profiles` (및 AFD 하위 엔드포인트·오리진·라우트·규칙·보안 정책)
- **위상 순서:** 부모 프로필 적용 후 `OriginGroup`/`RuleSet` → `Origin`/`Rule` → `AFDEndpoint` → `Route`/`SecurityPolicy` 순서로 적용합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.cdn/profiles",
  "resourceType": "microsoft.cdn/profiles",
  "title": "Azure Front Door 프로필 및 하위 구성 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2024-02-01",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": [],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": [
      "microsoft.cdn/profiles/afdendpoints",
      "microsoft.cdn/profiles/origingroups",
      "microsoft.cdn/profiles/origingroups/origins",
      "microsoft.cdn/profiles/afdendpoints/routes",
      "microsoft.cdn/profiles/rulesets",
      "microsoft.cdn/profiles/rulesets/rules",
      "microsoft.cdn/profiles/securitypolicies"
    ],
    "exclusiveTypes": [],
    "shareableTypes": [],
    "sharedInfraTypes": []
  },
  "projection": {
    "stripPaths": [
      "properties.frontDoorId",
      "properties.resourceState",
      "properties.provisioningState",
      "properties.deploymentStatus"
    ],
    "immutablePaths": [
      {
        "path": "sku.name",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Front Door SKU(Standard/Premium)는 제자리 다운그레이드가 불가합니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "afd-origin", "title": "Origin 매핑을 검토한 Front Door 복제", "description": "백업된 Endpoint·Origin·Route 구성을 복제합니다. 원본 Origin을 그대로 사용하면 원본 서버로 트래픽이 전달될 수 있습니다.", "effects": {"includeRelated": false}, "portalTodos": ["Origin 주소·도메인·인증서를 준비하고 HTTP 응답 및 라우팅을 검증하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 360,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "부모 프로필 생성 후 교차 의존 순서에 따라 오리진 그룹·규칙·엔드포인트·라우트를 순차 적용합니다.",
    "preconditions": ["피참조 오리진 및 규칙 세트 선행 준비"],
    "verification": "프로필 및 모든 AFD 하위 리소스 deploymentStatus/provisioningState 확인"
  },
  "knownRemediations": [],
  "subresourceProcedures": {
    "microsoft.cdn/profiles/afdendpoints": {
      "title": "Front Door Endpoint 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-02-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.hostName", "properties.deploymentStatus", "properties.provisioningState"] }
    },
    "microsoft.cdn/profiles/origingroups": {
      "title": "Front Door Origin Group 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-02-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.deploymentStatus", "properties.provisioningState"] }
    },
    "microsoft.cdn/profiles/origingroups/origins": {
      "title": "Front Door Origin 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-02-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.deploymentStatus", "properties.provisioningState"] }
    },
    "microsoft.cdn/profiles/afdendpoints/routes": {
      "title": "Front Door Route 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-02-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.deploymentStatus", "properties.provisioningState"] }
    },
    "microsoft.cdn/profiles/rulesets": {
      "title": "Front Door Rule Set 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-02-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.deploymentStatus", "properties.provisioningState"] }
    },
    "microsoft.cdn/profiles/rulesets/rules": {
      "title": "Front Door Rule 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-02-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.deploymentStatus", "properties.provisioningState"] }
    },
    "microsoft.cdn/profiles/securitypolicies": {
      "title": "Front Door Security Policy 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-02-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.deploymentStatus", "properties.provisioningState"] }
    }
  }
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Azure Front Door 프로필 및 하위 7종 리소스 절차 정의.
