# Firewall Policy 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/firewallpolicies` (및 포함 하위 `rulecollectiongroups`)
- **핵심 규칙:** 부모 정책 본체 적용 직후 포함 하위 `Rule Collection Group`을 우선순위에 따라 순차 적용하며, 연결 방화벽 역참조(`firewalls`, `childPolicies`)는 제외합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/firewallpolicies",
  "resourceType": "microsoft.network/firewallpolicies",
  "title": "Firewall Policy 및 Rule Collection Group 복원·복제 절차",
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
    "containedTypes": ["microsoft.network/firewallpolicies/rulecollectiongroups"],
    "exclusiveTypes": [],
    "shareableTypes": [],
    "sharedInfraTypes": []
  },
  "projection": {
    "stripPaths": [
      "properties.firewalls",
      "properties.childPolicies",
      "properties.ruleCollectionGroups",
      "properties.size",
      "properties.provisioningState"
    ],
    "immutablePaths": [
      {
        "path": "properties.sku.tier",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Firewall Policy 계층은 다운그레이드할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "policy-template", "title": "규칙 템플릿만 복제", "description": "정책과 백업된 규칙 컬렉션 그룹을 복제합니다. Firewall 연결은 변경하지 않습니다.", "effects": {"includeRelated": false}, "portalTodos": ["규칙의 IP·FQDN·IP Group 및 대상 Firewall 연결을 검토하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 360,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "부모 방화벽 정책 정착 직후 하위 규칙 컬렉션 그룹을 순차 배포합니다.",
    "preconditions": ["연결 역참조(firewalls) 제거 확인"],
    "verification": "위협 인텔리전스·DNS·IDPS 및 하위 규칙 그룹 일치 확인"
  },
  "knownRemediations": [],
  "subresourceProcedures": {
    "microsoft.network/firewallpolicies/rulecollectiongroups": {
      "title": "Firewall Policy Rule Collection Group 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-07-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.size", "properties.provisioningState"] },
      "execution": { "rationale": "부모 정책 준비 직후 규칙 컬렉션 그룹을 우선순위별로 적용합니다." }
    }
  }
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Firewall Policy 및 하위 Rule Collection Group 절차 정의.
