# 복원·복제 코어 엔진 및 사용자 인터페이스 설계 명세

> 범위: Azure 제어 평면(Control Plane) 형상 백업·복원·복제의 공통 의미 규칙, 리소스 종류별 고유 제약, Microsoft Foundry Agent 기반 적응형 실행·자가 진화 메모리 아키텍처, 오류 예방 중심 사용자 인터페이스 계약.
> 현재 공식 지원(루트 17종 + 동반·하위 리소스): **Application Gateway**, **Load Balancer**, **Azure Firewall**, **Firewall Policy**, **Virtual Network**, **Network Security Group**, **Route Table**, **NAT Gateway**, **Private DNS Zone**, **Front Door**, **Virtual Machine**, **Virtual Machine Scale Set**, **App Service**, **Container App**, **AKS Cluster**, **Key Vault**, **Storage Account** 및 동반·하위 리소스(`Public IP`, `Backend Pool`, `WAF Policy`, `Rule Collection Group`, `Virtual Network Link`, `Network Interface`, `Managed Disk`, `VM/VMSS Extension`, `App Service Plan`, `User-Assigned Identity`, `Container Apps Environment`, `Subnet`, `AFD Endpoint/OriginGroup/Origin/Route/RuleSet/Rule/SecurityPolicy`).

**한 줄 요약** — ARM 원본 응답(raw JSON)을 그대로 다시 `PUT`하지 않고, **① 코드와 완전히 분리된 Markdown + 구조화 블록(`armbackup-procedure`) 절차 Runbook(`src/armbackup/procedures/*.md` Seed + `console/procedures/` Storage 오버레이)**, **② 상시 API Version-Aware 범용 절차 인터프리터(평상시 LLM 호출 0회)**, **③ 전 구간 작업·ARM API 호출 트레이스를 기록하는 Flight Recorder(`console/feedback/`)**, **④ 미지의 실패·신규 API 비호환 발생 시에만 개입해 검증 후 절차 문서를 자동 진화시키는 AI 에이전트(Foundry Agent + Learn MCP)** 의 4계층 아키텍처로 리소스 상태와 향후 Azure API 업데이트에 코드 수정 없이 적응한다.

---

## 1. 왜 단순 ARM JSON 재전송(`PUT`)은 실패하는가

백업 시점에 `ARM GET`으로 수집한 원본 응답에는 읽기 전용 계산값, 다른 리소스가 소유한 역참조, 생성 시점에만 정할 수 있는 불변 속성, 리전·서브넷 전체에서 유일해야 하는 식별자, 특정 런타임 상태에서만 바꿀 수 있는 속성이 섞여 있다. 이를 구분하지 않고 복원·복제하면 다음 세 가지 범주에서 반복적인 오류가 발생한다.

1. **종속 관계와 노출 계층 불일치:** 부모 본문 안의 인라인 설정, 리소스 그룹(RG)에는 보이지 않지만 별도 하위 `PUT`이 필요한 자식 리소스, RG에 노출되지만 한 곳에만 연결할 수 있는 배타 리소스, 여러 리소스가 공유하는 정책·네트워크 인프라의 수명주기가 서로 다르다.
2. **생성 후 불변 속성 및 런타임 상태 제약:** 생성 이후 절대 바꿀 수 없는 속성(`location`, `zones`, `sku` 등)과 특정 상태(`Stopped`, `Stopped (deallocated)`, `Disassociated` 등)에서만 변경 가능한 속성이 존재하며, 반대로 중지된 리소스에 `PUT`을 보내면 의도치 않게 서비스가 시작되기도 한다.
3. **복제(Clone) 시 고유성·참조 경계 충돌:** 새 리소스 ID로 생성하더라도 리전 고유 DNS 레이블(`domainNameLabel`), 서브넷 내 정적 사설 IP, 1:1 결합 리소스(`Public IP`, `NIC`, `OS Disk`) 공유 불가, 구독·리전 경계를 넘는 `Subnet`/`VNet` 참조 불가, 복제할 수 없는 하위 멤버(NIC 역참조, 피어링) 때문에 그대로 생성할 수 없다.

본 문서는 이 세 가지 문제를 코어 엔진과 사용자 인터페이스에서 일관되게 다루기 위한 정본 설계다.

---

## 2. 리소스 종속 관계 및 노출 계층 6분류 체계

Azure 리소스 간 관계는 **(a) 사용자 노출 여부**, **(b) 리소스 그룹(RG) 상단 목록 노출 여부**, **(c) 수명주기 귀속과 공유 가능성**의 세 축에 따라 아래 6가지 분류(`RelationClass`)로 정의한다. 코어 엔진(`resource_bundles.py`, `azure_semantics.py`)과 UI(`bundle-panel.mjs`)는 모든 관계를 이 분류로 해석한다.

| 분류 코드 | RG 목록 노출 | 사용자 노출 위치 | 대표 예시 (현재 · 로드맵) | 백업 수집 동작 | 복원 (`Update` / `Create`) 동작 | 복제 (`Clone`) 동작 |
| --- | --- | --- | --- | --- | --- | --- |
| **`inline`**<br/>부모 내장 구성 | 미노출 | 부모 리소스 설정 화면 내부 | LB `frontendIPConfigurations`·`rules`·`probes`, AGW `listeners`·`routingRules`·`backendPools`·`probes`, VNet `subnets`, VM `dataDisks` 슬롯, VMSS `virtualMachineProfile` | 부모 단일 `GET`에 포함 | 부모 `PUT`으로 원자적 교체. 백업 이후 추가된 사용 중 항목의 암묵 삭제 여부 사전 검사 | 부모 복제본에 포함. 본문 내부 자기참조 ARM ID(`.../parent/child`)를 새 부모 ID로 자동 재작성 |
| **`contained`**<br/>부모 귀속 하위 리소스 | 미노출 | 부모 리소스 블레이드 내부 (독립 ARM 하위 경로 보유) | Storage `blobServices/default`(`Data Protection`·`Static Website`)·`fileServices/default`, LB `backendAddressPools`(명시적 IP 멤버 관리), Firewall Policy `ruleCollectionGroups`, Private DNS `virtualNetworkLinks`, Front Door `afdEndpoints`·`routes`·`origins`, VM/VMSS `extensions` | 부모 선택 시 하위 목록·싱글턴 엔드포인트를 자동 동시 수집 및 상위 달력/Diff에 롤업 | 부모 선택 시 항상 자동 포함(개별 체크 해제 불가). 부모 `PUT` 직후 하위 엔드포인트 후속 `PUT` | 부모와 항상 새 하위 ID로 동반 생성(단독 복제 금지). 복제 불가 멤버는 비운 상태로 초기화 |
| **`exclusive`**<br/>전용 결합 일반 리소스 | **노출** | RG 리소스 목록 및 부모 참조 필드 (1:1 배타 결합) | `Public IP` (`ipConfiguration` 단일 연결), 차후 VM `Network Interface`, 비공유 `Managed Disk` (`maxShares <= 1`) | 주 대상 참조 탐색으로 자동 동시 수집 | 기본은 주 대상만 복원(기존 리소스 연결 유지) 또는 선택 시 형상까지 함께 복원 | 원본과 동시 연결 불가 → **복제 모드에서 자동 동반 복제(필수 잠금)** 및 새 ARM ID로 참조 자동 교체 |
| **`shareable`**<br/>공유 가능 연관 리소스 | **노출** | RG 리소스 목록 (N:1 다중 참조 가능) | AGW `WAF Policy`, 차후 `NSG`, `Route Table`, `User-Assigned Identity`, `Proximity Placement Group` | 주 대상 참조 탐색으로 자동 동시 수집 | 선택 시 함께 복원, 해제 시 기존 공유 리소스를 읽기 전용 검증만 수행 | 동일 구독·동일 리전이면 **[함께 복제 / 기존 리소스 공유]** 선택 허용. **타 구독·타 리전 복제 시 자동 동반 복제(잠금)** |
| **`shared-infra`**<br/>기반 인프라 경계 | **노출** | RG 리소스 목록 (상위 네트워크·보안·이미지 기반) | `VNet / Subnet`, 차후 `Key Vault`, `Compute Gallery / Image`, `Availability Set`, `DiskEncryptionSet` | 주 대상 백업이 소유하지 않음 (참조 ID만 보존) | 절대 덮어쓰지 않음. 존재 여부·`Succeeded` 상태·지문 불변만 읽기 전용 검증 | 덮어쓰기·자동 복제 금지. 동일 구독·리전은 원본 공유 가능, 타 구독·타 리전·타 망은 **대상 인프라 바인딩(`referenceBindings`)** 으로 재연결 |
| **`excluded`**<br/>비소유 역참조·외부 대상 | 미노출 또는 외부 | 타 리소스 소유 속성 또는 비-ARM 주소 | LB 풀의 `backendIPConfigurations`(NIC 소유 역참조), VNet `peerings`, Subnet `ipConfigurations`, 순수 IP/FQDN 문자열 백엔드 | 원본(`raw`)에는 보존하되 복구 투영에서 분리 | `PUT` 본문에서 제거(`dropped`). NIC 연결은 NIC가 소유하므로 건드리지 않음; 주소 대상은 수동 검증 안내 | `PUT` 본문에서 제거(`dropped`). LB 복제 풀은 빈 풀로 생성하여 원본 NIC 연결을 보호 |

### 종속 순서(Topological Order) 원칙

1. **참조 대상 우선 생성·갱신:** `exclusive` 및 선택된 `shareable` 리소스(`Public IP`, `WAF Policy`, 차후 `Managed Disk` → `NIC`)를 주 리소스(`LB`, `AGW`, 차후 `VM`/`VMSS`)보다 먼저 `PUT`하고 `provisioningState == Succeeded`를 확인한다.
2. **부모 적용 후 `contained` 자식 적용:** `LB` 부모 `PUT`이 만든 빈 백엔드 풀 플레이스홀더의 지문을 확인한 뒤 `LB_POOL` 자식 `PUT`으로 IP 백엔드 멤버를 채운다(차후 `VM` 본체 `PUT` 완료 후 `VM Extension` 자식 `PUT`과 동일 패턴).
3. **교차 자식 준비 순서:** Front Door `Route`처럼 다른 형제 자식(`Origin`, `Rule`)의 활성 상태를 요구하는 경우 구성 의존 간선(`configuration`)에 따라 피참조 자식을 먼저 적용한다.

### 2.1 백업 API 버전 선정 기준 및 교차 API 정규화 비교

단순히 수집 시점의 임의 최신 API를 무작정 동적 조회해 호출하지 않고 다음 3원칙을 적용한다.

1. **검증된 최신 정식(GA) API 버전 핀 고정 (`-preview` 제외):**
   - 지원하는 모든 루트 17종 및 동반·하위 리소스 전체에 대해 읽기 전용·런타임 역참조 제외 규칙(`resource_profiles.py`)과 `PUT` 복원 호환성이 검증된 최신 날짜형 GA 버전을 카탈로그(`resource-support.json`)에 핀 고정한다(예: `Storage Account` 및 하위 서비스 `2025-08-01`, `AKS` `2025-05-01`, `Managed Disk` `2025-01-02`, `Container App` `2025-01-01`, `Managed Identity` `2024-11-30`, `VM`/`VMSS`/`App Service`/`Key Vault` `2024-11-01`, `Azure Firewall`/`Firewall Policy`/`NAT Gateway`/`NIC` `2024-07-01`, `Private DNS Zone` `2024-06-01`, OpenAPI 정밀 필드 계약이 결합된 `AGW`/`LB`/`VNet`/`NSG`/`Route Table`/`PIP`/`WAF` `2024-05-01` 및 `Front Door` `2024-02-01`).
2. **전체 지원 리소스의 하위(`contained`) 구성 리소스 동반 수집·롤업·변경자 추적:**
   - 상위 리소스 단일 `GET`에 포함되지 않거나 생략되는 제어·설정 평면 하위 리소스를 전 지원 리소스에 걸쳐 함께 수집하고, 변경 건수·Diff 경로·Activity Log 변경자를 상위 리소스 달력·이력 비교 카드에 자동 롤업한다:
     - `Storage Account`: `blobServices/default`(데이터 보호·정적 웹), `fileServices/default`(파일 공유 보호·프로토콜), `queueServices/default`·`tableServices/default`(CORS), `managementPolicies/default`(수명주기 관리 정책)
     - `App Service`: `config/web`(`Always On`, 런타임 스택, 최소 TLS, FTPS, 헬스 체크, CORS, IP/SCM 액세스 제한)
     - `Load Balancer`: `backendAddressPools` / `Firewall Policy`: `ruleCollectionGroups` / `Private DNS Zone`: `virtualNetworkLinks` / `VM`·`VMSS`: `extensions` / `Front Door`: `afdEndpoints`·`originGroups`·`origins`·`routes`·`ruleSets`·`rules`·`securityPolicies`
3. **전 리소스 공통 API 폐기 시 자동 GA 승격(자가 치유 메모리) 및 교차 API 버전 정규화 Diff·복원 호환:**
   - 어떤 지원 리소스든 핀 고정된 버전이 리전·구독에서 폐기·미지원(`InvalidApiVersionParameter`, `NoRegisteredProviderFound`, `UnsupportedApiVersion`)되면 백업·관측·복원 모든 경로에서 프로바이더 메타데이터를 조회해 최신 비중단 GA 버전(`-preview` 제외)으로 자동 폴백하고 `console/agent-memory/`에 영속 기록한다.
   - API 버전이 승격된 이후에도 과거 백업본(`2023-05-01` 등)과 현재 백업본(`2025-08-01` 등) 사이의 비교를 막지 않고 **정규화 투영(`normalized`) 기준 교차 API Diff 및 복원(`restore_document`)을 허용**하되, 신규 API 스키마에만 새로 등장한 기본값(`false`, 빈 객체/배열, `null`)은 거짓 변경(False Drift)으로 잡히지 않도록 억제한다.

---

## 3. 속성 변경 가능성 5등급 및 리소스 상태 제약 모델

복원(`Update`)과 복제(`Clone`) 시 속성을 무작정 보내지 않도록 모든 필드를 **변경 가능성 5등급(`M0`~`M4`)** 으로 분류하고, 대상 리소스의 **현재 상태(프로비저닝·운영·연결·전원 상태)** 와 교차 검증한다.

### 3.1 속성 변경 가능성 5등급

| 등급 | 명칭 | 의미 및 예시 | 복원 (`Update`) 처리 | 복제 (`Clone`) / 재생성 (`Create`) 처리 |
| --- | --- | --- | --- | --- |
| **`M0`** | 서버 관리·계산 전용<br/>(`Server-Assigned`) | `id`, `etag`, `type`, `systemData`, `provisioningState`, `resourceGuid`, PIP `ipAddress`·`fqdn`·`ipConfiguration`, AGW `operationalState`·하위 역참조 backlink, 동적 사설 IP의 현재 주소 | `PUT` 본문에서 항상 제거. 사용자 변경 불가 | `PUT` 본문에서 항상 제거. 새 리소스에서 Azure가 새로 배정 |
| **`M1`** | 구조·계열 불변<br/>(`Family Immutable`) | AGW `v1`(`Standard`/`WAF`) ↔ `v2`(`Standard_v2`/`WAF_v2`), 차후 VMSS `orchestrationMode`(`Uniform` ↔ `Flexible`), VM OS `osType`(`Windows` ↔ `Linux`) | 백업과 현재 계열이 다르면 **현재 값 유지(`keep-current`)로도 병합 불가** → 즉시 차단 및 복제/재생성 안내 | 백업 계열 그대로 새 리소스 생성 가능 (단, 단종·미지원 SKU는 프로필 정책 준수) |
| **`M2`** | 생성 후 불변<br/>(`Create-Only Immutable`) | 모든 리소스 `location`·`extendedLocation`, PIP `zones`·`sku.tier`·`publicIPAddressVersion`·`publicIPPrefix`·`ipTags`·불허 SKU 전환(`Standard`→`Basic`, `Standard`↔`Standardv2`), LB `sku.name`·`sku.tier`, AGW `zones`(요청해도 무시됨)·`enableFips`(바꿀 수 있으나 [15~60분 걸려](https://learn.microsoft.com/azure/application-gateway/fips) 현재 값 유지), 차후 VM `zones`·`availabilitySet`·`computerName`·`adminUsername`, VMSS `platformFaultDomainCount`·`singlePlacementGroup`(`false`→`true`) | 백업과 현재 값이 다르면 사전 감지. 기본(`keep-current`)은 **해당 불변 속성만 현재 값을 유지하고 나머지 복원 가능한 설정을 복원(`kept-current` 기록 및 알림 안내)** 하며, 필요 시 `block`으로 중단 선택 가능 | 제약 없이 백업 값(또는 복제 시 지정한 새 `location`/오버라이드 값)으로 생성 가능 |
| **`M3`** | 런타임·연결 상태 의존<br/>(`State-Dependent`) | 리소스의 운영 상태(`operationalState`), 연결 상태(`ipConfiguration`, NIC 풀 참조), 전원 할당 상태(`PowerState/deallocated`)에 따라 허용 여부가 달라지거나 상태 전이를 일으키는 속성 | 아래 **§3.2 상태 전이·상태 의존 규칙**으로 사전 판정하여 차단 또는 부작용 경고 표시 | 신규 생성이므로 기존 연결 제약 없음 (단, 대상 서브넷 제약 등은 §4 적용) |
| **`M4`** | 상시 온라인 가변<br/>(`Online Mutable`) | 부하분산 규칙, 프로브, 리스너, 경로 규칙, 백엔드 HTTP 설정, WAF 커스텀/관리형 규칙, 유휴 시간, 태그 등 | 정상 적용. 단, 전체 배열 교체(`PUT`)로 인해 사용 중인 하위 항목이 암묵 삭제되면 사전 차단(`destructive_changes`) | 정상 생성 및 필요 시 사용자 값 변경(`overrides`) 허용 |

### 3.2 제어 평면·런타임·연결 상태별 복원 규칙

1. **제어 평면 프로비저닝 상태 (`properties.provisioningState`)**
   - **전이 중 (`Updating`, `Deleting`, `Creating`):** 진행 중인 ARM 작업과 충돌하므로 백업 수집·복원·복제 대상 쓰기를 모두 즉시 차단하고 완료 후 재시도하도록 안내한다.
   - **실패 (`Failed`, `Canceled`):**
     - *백업 수집 시:* 불완전한 형상이므로 정상 백업 원본으로 채택하지 않는다(`verify_backup_source` 거부).
     - *Update 복원 시:* 최근 잘못된 설정 변경으로 `Failed` 상태에 빠진 리소스에 직전 검증된 백업 형상을 다시 `PUT`하여 목표 상태(Goal State)를 회복하는 것은 핵심 운영 복구 시나리오다([Application Gateway 502 복구 공식 가이드](https://learn.microsoft.com/troubleshoot/azure/application-gateway/troubleshoot-http-502-bad-gateway#resolution-g)). 따라서 전이 중 상태와 분리하여 **Update 복원을 허용**하되 계획에 `현재 Failed 상태 복구 시도` 경고를 명시한다.

2. **Application Gateway 운영 상태 (`properties.operationalState`)**
   - **`Starting` / `Stopping`:** 게이트웨이 시작·중지 전이 중이므로 모든 업데이트를 사전 차단한다.
   - **`Stopped` 상태에서의 `PUT` 자동 시작 부작용:** Azure Application Gateway는 `Stopped` 상태에서 태그·프로브·리스너 등 어떤 `PUT` 요청이든 수신하면 **자동으로 게이트웨이를 `Running` 상태로 시작**하며 과금과 트래픽 처리가 재개된다([Application Gateway FAQ](https://learn.microsoft.com/azure/application-gateway/application-gateway-faq#how-can-i-stop-and-start-application-gateway)). 코어 엔진은 현재 대상이 `Stopped`이면 계획 검토 단계에서 이를 감지해 명확한 경고를 남긴다.
   - **`gatewayIPConfigurations[].subnet.id` 변경 제약:**
     - 다른 VNet으로의 서브넷 변경, 또는 정적 사설 프런트엔드 IP가 설정된 v2 게이트웨이의 서브넷 변경은 상태와 관계없이 **불가(`M2`)** 하다.
     - 동일 VNet 내 다른 서브넷으로의 이동(공용 프런트엔드 전용 v2 등 허용 조건 충족 시)은 게이트웨이가 **`Stopped` 상태일 때만 허용**되며 `Running` 상태에서는 거부된다([Application Gateway 서브넷 변경 FAQ](https://learn.microsoft.com/azure/application-gateway/application-gateway-faq#can-i-change-the-virtual-network-or-subnet-for-an-existing-application-gateway)).

3. **Public IP 연결 상태 (`properties.ipConfiguration` 유무)**
   - 소비 리소스(LB 프런트엔드, AGW 프런트엔드, VM NIC)에 **연결된 상태(`Attached`)** 에서는 `publicIPAllocationMethod`(`Static` → `Dynamic`) 변경과 `Basic` → `Standard` SKU 업그레이드가 불가능하다([Public IP 설정 변경 제약](https://learn.microsoft.com/azure/virtual-network/ip-services/virtual-network-public-ip-address#view-modify-settings-for-or-delete-a-public-ip-address)). 코어 엔진은 `live.properties.ipConfiguration`이 존재할 때 해당 속성이 다르면 연결 해제가 필요함을 알리거나 `keep-current`로 현재 값을 유지한다.

4. **Load Balancer 및 VNet 하위 컬렉션 암묵 삭제 방지 (`destructive_changes`)**
   - ARM `PUT`은 하위 배열 전체를 교체한다.
   - **VNet:** 현재 VNet에 존재하지만 백업 시점에는 없던 서브넷이 삭제될 경우 연결 자원 장애를 막기 위해 사전 차단한다.
   - **Load Balancer:** 현재 LB에 존재하며 **실제 NIC(`backendIPConfigurations`)가 연결되어 사용 중인 백엔드 풀**이 백업본에 없어 삭제되려 할 경우, ARM `InUse` 오류 전에 사전 차단하고 사용 중인 풀 이름을 안내한다.

5. **로드맵 — Virtual Machine / VMSS 전원 및 할당 상태 (`PowerState`)**
   - OS 내부 종료(`PowerState/stopped`)와 Azure 컴퓨트 할당 해제(`PowerState/deallocated`)를 엄격히 구분한다.
   - 실행 중(`running`) 가능한 변경(태그, 확장, 동일 클러스터 내 지원 `vmSize` 변경 — 단 재부팅 발생 경고 필수)과 **`deallocated` 상태 필수 변경**(타 하드웨어 클러스터 `vmSize`, `host`/`hostGroup`/`proximityPlacementGroup`, OS 디스크 및 비온라인 데이터 디스크 크기 확장 — [디스크 크기 조정 오류 가이드](https://learn.microsoft.com/troubleshoot/azure/virtual-machines/windows/troubleshoot-disk-resize))을 분리해 사전 점검한다.

---

## 4. 복제(Clone) 고유 제약과 스마트 충돌 해소 규칙

복제는 원본을 변경하지 않고 다른 리소스 ID(같은 RG의 새 이름, 다른 RG, 다른 구독, 또는 다른 리전)에 새 리소스를 생성한다. 불변 속성 제약은 없으나 다음 **6가지 복제 제약(`C1`~`C6`)** 을 코어 엔진과 UI가 함께 처리한다.

### C1. ARM Resource ID 및 이름 고유성
- **동일 RG 복제:** 원본과 같은 타입·같은 이름을 쓸 수 없으므로 **4가지 새 이름 지정 방식(`접두사` · `접미사` · `일련 번호` · `직접 지정`)** 중 하나로 원본과 구분되는 새 이름을 부여한다. `일련 번호` 방식은 원본 이름 끝의 번호(`-01` 등)를 감지해 교체하거나 번호가 없으면 뒤에 붙이며, `직접 지정` 방식은 주 리소스 이름 변경에 맞춰 전용 동반 리소스(`Public IP` 등) 이름도 함께 제안·개별 편집할 수 있게 한다.
- **타 RG / 타 구독 복제:** 대상 RG가 원본 RG와 다르면 접두사·접미사 없이 **원본 이름을 그대로 유지**할 수도 있다.
- **사전 부재 검증:** 모든 복제 대상 ID(동반 복제 리소스 포함)에 대해 `ARM GET`으로 부재(`missing`)를 확인하며, 하나라도 이미 존재하면 쓰기 전에 어떤 이름이 겹치는지 안내하고 중단한다.

### C2. 전역·리전 고유 식별자 충돌 (`Globally / Regionally Unique`)
- **Public IP `dnsSettings.domainNameLabel`:** `<label>.<location>.cloudapp.azure.com` FQDN을 형성하므로 **같은 리전 안의 모든 테넌트·구독 전체에서 유일**해야 한다([Public IP DNS 레이블 규칙](https://learn.microsoft.com/azure/virtual-network/ip-services/virtual-network-public-ip-address#create-a-public-ip-address)).
  - 접두사가 있으면 `<prefix>-<label>`로 자동 변환한다(소문자·숫자·하이픈, 63자 이내 검증).
  - 다른 RG로 접두사 없이 복제할 때 DNS 레이블이 설정된 공용 IP가 있으면, UI가 `<대상RG>-<원본레이블>` 형태의 안전한 후보값을 자동 제안하고 전용 입력란에서 바로 수정할 수 있게 하여 오류를 예방한다. 서버는 접두사와 명시적 DNS 레이블 지정이 모두 없으면 실행 전 거부한다.
- **Public IP `dnsSettings.reverseFqdn`:** 원본 FQDN 소유권 검증에 묶여 있으므로 명시적으로 새 값을 지정하지 않으면 자동 제외(`dropped`)한다.

### C3. 서브넷·주소 공간 범위 고유성 충돌 (`Subnet-Scoped Unique`)
- **동일 서브넷을 공유하여 복제할 때:**
  - **Load Balancer 내부 프런트엔드:** 정적 사설 IP(`Static`)가 원본과 겹치므로 새 사설 IP를 지정하지 않으면 자동으로 `Dynamic` 배정으로 전환(`dynamic`)한다.
  - **Application Gateway v2 사설 프런트엔드:** AGW v2는 동적 사설 IP를 지원하지 않고 **정적 사설 IP만 허용**한다([Application Gateway 프런트엔드 IP 구성](https://learn.microsoft.com/azure/application-gateway/configuration-frontend-ip)). 원본과 같은 서브넷에 복제할 때는 충돌이 필연적이므로, UI가 해당 프런트엔드의 **새 정적 사설 IP 전용 입력란**을 즉시 노출하고(현재 원본 IP와 서브넷 대역 표시), 코어 엔진이 중복 여부·IP 형식·서브넷 CIDR 포함 여부를 검증한다.
- **대상 서브넷을 변경(`referenceBindings`)하거나 VNet을 함께 복제할 때:**
  - 복제된 새 서브넷이거나 다른 서브넷으로 바인딩한 경우에는 원본 IP와의 충돌이 없으므로 정적 IP를 유지하되, 대상 서브넷의 주소 대역(`addressPrefix` / `addressPrefixes`) 안에 포함되는지 사전 검증한다.

### C4. 배타 결합 종속 리소스 자동 동반 복제 (`Exclusive Dependency`)
- `Public IP`(및 차후 VM의 `NIC`, 비공유 `Managed Disk`)는 한 시점에 하나의 프런트엔드/VM에만 연결할 수 있다.
- 복제본이 원본의 `Public IP`를 그대로 가리키면 100% 실패하므로, **복제 모드에서는 `exclusive` 관계 리소스를 자동으로 선택에 포함하고 해제할 수 없게 잠근다.** 복제본 프런트엔드의 참조 ID는 새로 생성될 복제 `Public IP`의 ARM ID로 자동 매핑한다.

### C5. 구독·리전 경계 일관성 및 공유 인프라 바인딩 (`referenceBindings`)
- **리전 일관성 (`targetLocation`):** Azure 네트워크 리소스는 같은 리전의 `Public IP`·`WAF Policy`·`Subnet`만 연결할 수 있다. 복제 시 리전을 변경하면 선택된 묶음 내 모든 지역 리소스의 `location`을 **일괄 변경**하여 부분 변경으로 인한 리전 불일치 오류를 막는다(`global` 리소스 제외).
- **타 구독·타 리전·타 네트워크 공유 인프라 바인딩 (`referenceBindings`):**
  - Application Gateway의 `gatewayIPConfigurations[].subnet`, 내부 LB의 `subnet`, LB 풀의 `virtualNetwork`는 `shared-infra` 참조다.
  - 다른 구독이나 다른 리전으로 복제할 때는 원본 `Subnet`/`VNet`을 참조할 수 없다. 임의의 JSON 문자열 편집 대신 서버가 검증하는 구조화된 **`referenceBindings` (`원본 공유 참조 ID → 대상 환경 리소스 ID`)** 계약을 제공한다.
  - 서버 검증 조건: ① 원본·대상의 ARM 리소스 타입 일치(`.../subnets` ↔ `.../subnets`, `.../virtualnetworks` ↔ `.../virtualnetworks`), ② 대상 구독 일치, ③ `ARM GET`으로 확인한 대상 리소스의 `provisioningState == Succeeded`, ④ 복제본 `location`과 대상 VNet `location` 일치, ⑤ 정적 사설 IP가 있을 경우 대상 서브넷 CIDR 대역 포함 확인.
  - `GET /api/restore-targets?subscriptionId=...` 응답에 해당 구독의 사용 가능한 VNet·Subnet 목록(이름, RG, 리전, 주소 대역)을 함께 제공하여 UI에서 드롭다운으로 안전하게 선택할 수 있게 한다.

### C6. 복제 불가 하위 관계 및 데이터·비밀 경계 (`Non-Cloneable & Secret Boundary`)
- **LB 백엔드 풀 멤버 (`backendPoolMode: placeholder | empty | keep`):** NIC 기반 멤버(`backendIPConfigurations`)는 NIC 쪽 속성이라 원본 풀에 귀속되어 있고, IP 기반 멤버(`loadBalancerBackendAddresses`)도 원본 백엔드 서버를 가리킨다. 복제 전 사전 안내와 함께 세 가지 선택권을 제공한다:
  1. **`placeholder` (기본 권장):** 대상 가상 네트워크 서브넷 대역 안에서 원본 멤버 및 Azure 예약 주소를 피한 **임시 샘플 사설 IP 1개**(`placeholder-1`)로 백엔드 풀을 채워 복제가 실패하지 않도록 보장한다(사용자가 사전 입력란에서 원하는 IP로 수정 가능). 타 구독·타 리전 복제에서 VNet이 바인딩되지 않은 경우에만 자동으로 빈 풀로 전환한다.
  2. **`empty`:** 백엔드 멤버를 모두 비운 빈 풀로 생성하고, 미바인딩 타 구독·리전 `virtualNetwork` 참조는 자동 정리(`dropped`)한다.
  3. **`keep`:** 원본 `loadBalancerBackendAddresses` IP 목록을 그대로 유지하되 원본과의 중복 연결 주의 경고를 남긴다.
- **VNet 피어링 및 연결 역참조:** 양방향 합의와 비중복 주소 공간이 필요한 `virtualNetworkPeerings`와 서브넷 `ipConfigurations`/`privateEndpoints`는 복제하지 않는다.
- **비밀·인증서·데이터 평면:** TLS 개인키(`pfx`), Key Vault 비밀값, VM OS 내부 데이터·암호(`adminPassword`, SSH 개인키)는 `ARM GET` 응답에 포함되지 않는다. Application Gateway에 비밀값 없는 업로드형 PFX 인증서만 있는 경우, 복원(`Update`)에서는 현재 인증서를 유지(`kept-current`)하고, 재생성(`Create`)·복제(`Clone`)에서는 사용자가 사전에 Key Vault Secret ID를 지정할 수 있게 샘플 형식을 제공하며 미지정 시 리스너를 임시 `Http`로 전환(`placeholder`)해 생성 실패를 방지한다.

---

## 5. 리소스 종류별 특성 및 제약 종합 매트릭스 (현재 지원 및 차기 로드맵)

### 5.1 현재 공식 지원 리소스

| 리소스 종류 | 종속·연관 구조 | 생성 후 불변 (`M1`·`M2`) | 상태 의존 제약 (`M3`) | 복제(`Clone`) 핵심 처리 규칙 |
| --- | --- | --- | --- | --- |
| **Standard Load Balancer**<br/>(`Microsoft.Network/loadBalancers`) | • `inline`: Frontend, Rule, Probe, NAT/Outbound<br/>• `contained`: `backendAddressPools`<br/>• `exclusive`: `Public IP`<br/>• `shared-infra`: `VNet / Subnet`<br/>• `excluded`: 풀 NIC 멤버 | `location`, `extendedLocation`, `sku.name`, `sku.tier`, 프런트엔드 교차 구독 변경 | • `Updating`/`Deleting` 중 쓰기 차단 (`Failed`는 Update 복구 허용)<br/>• 현재 NIC가 연결된 백엔드 풀을 암묵 삭제하는 Update 차단 | • 자기참조 ID(`frontend`/`pool`/`probe`) 새 LB ID로 재작성<br/>• 공용 IP 자동 동반 복제<br/>• 공유 서브넷 내 정적 사설 IP는 기본 `Dynamic` 전환(또는 새 IP 지정)<br/>• 복제 풀은 멤버를 비워 생성(타 구독·리전 미바인딩 시 빈 풀 `virtualNetwork` 정리) |
| **LB Backend Pool**<br/>(`.../loadBalancers/backendAddressPools`) | 부모 LB에 `contained` 귀속 (RG 미노출) | 부모 LB 위치·이름에 종속 | 부모 LB `PUT` 직후 생성된 플레이스홀더 확인 후 자식 `PUT` | 단독 복제 금지. 부모 복제 시 새 이름으로 자동 포함·빈 풀 생성 |
| **Application Gateway**<br/>(`Microsoft.Network/applicationGateways`) | • `inline`: GatewayIPConfig, Frontend, Port, Pool, HTTPSettings, Listener, PathMap, Rule, Probe, Redirect, Rewrite<br/>• `exclusive`: `Public IP`<br/>• `shareable`: `WAF Policy`<br/>• `shared-infra`: 전용 `Subnet` | • `M1`(유지 불가): `v1` ↔ `v2` SKU 계열<br/>• `M2`(유지 가능): `location`, `zones`, `properties.enableFips`, 타 VNet 서브넷 변경, 정적 사설 IP 게이트웨이의 서브넷 변경 | • `Starting`/`Stopping`/`Updating` 중 쓰기 차단 (`Failed`는 Update 복구 허용)<br/>• **`Stopped` 상태에서 `PUT` 시 자동 시작(`Running`) 경고**<br/>• 허용 조건의 동일 VNet 서브넷 변경도 `Running` 중에는 불가(`Stopped` 필수) | • 모든 내부 자기참조 ID 재작성 및 응답 역참조 backlink 제거<br/>• 공용 IP 자동 동반 복제, WAF Policy는 구독·리전 경계에 따라 공유/동반 복제<br/>• **같은 서브넷 복제 시 사설 프런트엔드 새 정적 IP 필수 입력 유도**<br/>• 타 구독·리전·VNet 복제 시 대상 `Subnet` 바인딩(`referenceBindings`) 적용 |
| **Public IP Address**<br/>(`Microsoft.Network/publicIPAddresses`) | LB·AGW·NIC의 `exclusive` 참조 대상 (RG 노출) | `location`, `zones`, `sku.tier`, `publicIPAddressVersion`, `publicIPPrefix.id`, `ipTags`, `Standard`→`Basic` 역행, `Standard`↔`Standardv2` | **소비 리소스 연결 중(`ipConfiguration` 존재 시)** `Static`→`Dynamic` 할당 변경 및 `Basic`→`Standard` 업그레이드 불가 | • `ipAddress`·`fqdn`·연결 역참조 제거 후 신규 배정<br/>• `domainNameLabel` 리전 고유 충돌 방지(접두사 또는 새 레이블 지정)<br/>• `reverseFqdn` 자동 제거<br/>• Azure Policy `ipTags` append 환경 대비 오버라이드 지원 |
| **WAF Policy**<br/>(`.../ApplicationGatewayWebApplicationFirewallPolicies`) | AGW의 `shareable` 참조 대상 (RG 노출) | `location` | 연결된 AGW/리스너(`applicationGateways`, `httpListeners`) 존재 시 호환되지 않는 규칙셋 계열 변경 주의 | 같은 구독·리전은 원본 공유 또는 새 정책 동반 복제 선택 가능; 타 구독·타 리전은 자동 동반 복제 |

### 5.2 차기 확장 로드맵 리소스 설계 (VM · VMSS)

코어 레지스트리와 UI 구조는 향후 **Virtual Machine**과 **Virtual Machine Scale Set**을 파이프라인 재설계 없이 수용하도록 아래와 같이 설계한다.

| 로드맵 리소스 | 종속·연관 구조 (`RelationClass`) | 생성 후 불변 (`M1`·`M2`) | 상태 의존 제약 (`M3`) | 복제(`Clone`) 및 백업 경계 |
| --- | --- | --- | --- | --- |
| **Virtual Machine**<br/>(`Microsoft.Compute/virtualMachines`) | • `inline`: `hardwareProfile`, `storageProfile` 슬롯, `osProfile` 메타<br/>• `contained`: `extensions`<br/>• `exclusive`: `Network Interface`, `Managed Disk`(OS/Data, `maxShares<=1`)<br/>• `shareable`: `NSG`, `PPG`, `User-Assigned Identity`<br/>• `shared-infra`: `Subnet`, `Availability Set`, `Image`, `Key Vault` | • `M1`: OS `osType` (`Windows`↔`Linux`)<br/>• `M2`: `location`, `zones`, `availabilitySet.id`, `osProfile.computerName`, `osProfile.adminUsername`, `securityType` 역행 | • `PowerState/deallocated` 필수: 타 클러스터 `vmSize`, `host`/`ppg`, OS 디스크 및 비온라인 디스크 확장<br/>• `running` 중 지원 `vmSize` 변경은 재부팅 발생 경고 필수 | • 제어 평면 형상과 디스크 데이터 스냅샷을 분리 설계<br/>• 원본 OS/Data Disk 및 NIC는 1:1 결합이므로 그대로 공유 불가 → 새 NIC 동반 복제 + 이미지 또는 디스크 복제원 선택 필요<br/>• `adminPassword`/SSH 키(`x-ms-secret`)는 수집되지 않으므로 복제 시 외부 입력 또는 특화 디스크(Specialized Disk) 모드 사용 |
| **Virtual Machine Scale Set**<br/>(`Microsoft.Compute/virtualMachineScaleSets`) | • `inline`: `virtualMachineProfile`(네트워크·스토리지·OS·확장 프로필 내장, 인스턴스별 별도 PIP/NIC 리소스 미노출 가능)<br/>• `shared-infra`: `Subnet`, LB `Backend Pool` / AGW `Backend Pool`, `Image`, `PPG` | • `M1`: `orchestrationMode` (`Uniform` ↔ `Flexible`)<br/>• `M2`: `location`, `platformFaultDomainCount`, `singlePlacementGroup` (`false`→`true` 불가), `zones` 축소 | • 모델 업데이트 후 기존 인스턴스 반영 여부는 `upgradePolicy`(`Manual` vs `Automatic`/`Rolling`) 및 `latestModelApplied`에 따름<br/>• 하드웨어 클러스터 외 `sku.name` 변경은 전체 인스턴스 `deallocated` 필요 | • 인스턴스 데이터가 아닌 스케일셋 템플릿(`virtualMachineProfile` + `sku.capacity` 정책) 복제에 적합<br/>• 대상 환경의 `Subnet` 및 연결할 새 LB/AGW 백엔드 풀을 `referenceBindings`로 매핑<br/>• `computerNamePrefix` 및 인스턴스 공용 IP `domainNameLabel` 접두사 충돌 자동 조정 |

---

## 6. 확장 가능한 코어 아키텍처 설계

리소스 종류가 늘어나도 `if kind == ...` 분기가 여러 파일에 흩어지지 않도록, 코어 계층을 다음 4단계 파이프라인과 **선언형 리소스 명세 레지스트리(`ResourceTypeSpec`)** 로 구조화한다.

```mermaid
flowchart LR
  S["1. ResourceTypeSpec 레지스트리\n(종속 분류 · 불변 경로 · 상태 규칙 · 고유 식별자)"] --> P["2. 사전 점검 및 변환기\n(상태·불변성 검사 · 자동 동반 선택 · 바인딩·충돌 해소)"]
  P --> R["3. 일회성 검토 계획(Plan)\n(조정 내역 · 경고 · 의존 순서 · 승인 SHA-256)"]
  R --> E["4. 실행 및 검증기\n(전체 안전 백업 → 순서 적용 → 전체 사후 비교)"]
```

1. **선언형 리소스 명세 (`ResourceTypeSpec` in `azure_semantics.py` & `resource-support.json`):**
   - `resource_type`, `label`, `category` (`network` / `compute` 등), `selectable_root` 여부
   - `contained_types`, `exclusive_types`, `shareable_types`, `shared_infra_paths`
   - `family_check` (`M1` 계열 호환 함수), `immutable_paths` (`M2` 생성 후 불변 경로·사유), `state_inspector` (`M3` 현재 원본의 런타임·연결 상태 검사 및 경고/차단 생성)
   - `unique_fields` (복제 시 리전·서브넷 고유값 규칙: DNS 레이블, 정적 사설 IP 등)
2. **백업 수집 무결성 (`support.py` · `backup.py`):**
   - 주 대상 선택 시 레지스트리의 `contained_types`와 참조된 `exclusive_types`·`shareable_types`를 같은 run에서 함께 수집하고, 수집 도중 참조가 바뀌어 동반 리소스가 누락되면 `COMPLETE.json`을 발행하지 않는다.
   - 복원 프로필 밖 구성(예: AKS 아웃바운드 규칙 LB, TLS 인증서 AGW)도 **백업은 차단하지 않고 원본 그대로 보존**하되, 복원·복제 가능 여부(`restoreSupported`)만 사유와 함께 분리 판정한다.
3. **사전 점검·계획 수립 (`bundle_console.py` · `resource_bundles.py`):**
   - `prepare()` 단계에서 모든 ARM 쓰기 전에 **대상 존재 조건**, **런타임 상태(`provisioningState`, `operationalState`, 연결 상태)**, **불변 속성 충돌(`block` / `keep-current`)**, **파괴적 하위 삭제(`destructive_changes`)**, **배타 리소스 공유 차단**, **공유 인프라 바인딩(`referenceBindings`) 및 리전·서브넷 CIDR 정합성**을 모두 검증한다.
   - 변환된 필드(`renamed`, `overridden`, `rebound`, `dynamic`, `dropped`, `kept-current`)와 상태 경고(`warnings`)는 모두 계획(`actions[].adjustments`, `actions[].warnings`)과 `approvalSha256`에 포함된다.
4. **안전 백업·의존 순서 적용·사후 비교:**
   - 쓰기 직전 계획의 모든 대상 현재 형상(또는 확인된 부재 `ConfirmedAbsent`)을 안전 백업 run으로 저장하고 readback SHA·완료 표식·로그 전송을 검증한다.
   - 위상 정렬 순서로 `PUT` 후 `Succeeded`까지 폴링하고, 마지막에 모든 적용 대상을 승인된 계획 본문과 재비교해 일치할 때만 완료 처리한다(부분 실패나 정책 append 차이는 롤백으로 가장하지 않고 정확히 보고한다).
   - Azure가 바뀐 뒤 실패하거나 서버가 재시작되면 자동으로 되돌리지 않는다. `recovery.py`의 `ChangeLedger`가 리소스별로 맨 처음 상태와 멈춘 상태를 기록하고, `RecoveryDesk`가 이어서 진행·되돌리기·그대로 두기를 검토한다. 이어받은 작업은 첫 쓰기 때 이전 작업의 결정을 기록하므로 결정을 기다리는 작업은 한 흐름에 하나뿐이다. Azure 리소스 삭제는 제공하지 않는다([절차](restore.md#작업이-중간에-멈췄을-때)).

---

## 7. 스마트하고 간결한 사용자 인터페이스(UI) 설계 계약

사용자가 Azure의 내부 JSON 경로나 숨은 제약을 외우지 않아도 **실수 자체가 일어나지 않는(Pokayoke) 간결한 화면**을 제공한다.

### 7.1 핵심 UI 설계 원칙 (의사결정 중심 단순화)

1. **3단계 점진적 요약·접기(Progressive Collapse) 및 ‘계획 기반 맞춤 옵션·분기’ 통합 워크플로:**
   - `복원·복제` 화면은 사용자의 작업 순서와 인과관계에 맞춰 **`01 백업 대상 리소스` → `02 복원할 백업 지정` → `03 복원·복제 계획 및 옵션`** 의 3단계 섹션(`.restore-stepper`)으로 구성한다.
   - 각 단계가 완료되어 다음 단계로 넘어가면 완료된 단계 섹션은 **선택 결과를 한 줄로 요약(`.restore-step-summary`)한 채 자동으로 접혀(Collapse)** 현재 작업 중인 단계가 스크롤 없이 상단 시야에 오도록 한다:
     - 화면 진입 시 검증된 백업이 있는 주 리소스를 자동 선택하므로 `01 백업 대상 리소스`는 한 줄 요약(`리소스명 · 종류 · 구독 / RG · 백업 횟수 · 현재 상태`)으로 접히고, **`02 복원할 백업 지정`** 달력과 최신 백업 `Diff`(부모 리소스 및 `contained` 하위 서비스 변경 포함)·`[복원]`/`[복제]` 버튼이 바로 펼쳐진다.
     - `02`는 선택한 과거 백업 시점과 현재 시점을 단절된 2개 박스 대신 **시점 스텝 인디케이터 겸 시간 브리지(`.timepoint-bridge`)** 로 시각화한다. 당일 백업이 1개일 때는 좌측 시작 노드(`선택한 백업 시점`) → 경과 시간 배지 → 우측 현재 노드(`현재 시점`)를 연결하고, **하루에 2개 이상의 백업 항목이 있을 때는 해당 날짜의 모든 백업 시점을 시간순(`1회차` → `2회차` → … → `현재 시점`) 스텝으로 전부 펼쳐** 타임라인 위에서 바로 클릭 전환하고 선택 시점부터 현재까지의 활성 구간을 강조한다.
     - `02`에서 `[복원]` 또는 `[복제]`를 누르면 `02`가 백업 시점·의도·Diff 요약으로 접히고, **`03 복원·복제 계획 및 옵션` 섹션을 즉시 빈 화면으로 띄우지 않은 채 먼저 AI 에이전트 선행 분석(`POST /api/bundle/analyze`)을 수행**한다:
       - 분석이 진행되는 동안에는 `#restore-step-3`을 노출하지 않고 `#agent-preanalysis-wait` 대기 안내 패널(`"AI 에이전트가 복제/복원 대상 리소스를 분석하고 있습니다 … 완료되면 계획 및 옵션 섹션이 표시되니 잠시만 기다려 주세요."`, 3단계 분석 진행 표시)과 우측 상단 진행 알림(`notifications.mjs`)을 표시한다.
       - AI 에이전트 및 동적 스키마 스캐너가 대상 리소스의 백업·실시간 형상과 종속 관계를 분석해 **사용자 맞춤 입력 옵션(`discoveredOptions` 포함)과 초기 위상 실행 계획(`initialPlan`)을 도출·검증한 직후에 비로소 `03 복원·복제 계획 및 옵션` (`.restore-unified-pane`)** 섹션을 화면에 표시한다.
   - **`03 복원·복제 계획 및 옵션` 내부의 3구역 무중첩 원장 계층 (`h1 페이지 › h2 단계 › h3 소제목`):**
     - 기존의 `옵션 지정 → 계획 검토` 분리(및 계획표와 하단 입력 폼의 원거리 분리)를 해소하고, **"계획이 수립되어야 그에 맞는 옵션을 입력받고 계획을 분기할 수 있다"** 는 인과 순서를 따르도록 단일 통합 단계를 다음 3구역으로 체계화한다:
       1. **`계획 분기 및 대상 환경` / `복원 계획 분기 결정`:** 계획의 위상 단계 구성 자체를 갈라놓는 상위 분기 의사결정만 모은다 — 배포 경계(`동일 RG 복제 · 새 이름 필수` / `다른 RG 복제 · 원본 이름 허용` / `타 구독·리전 경계 · 연관 정책 동반 생성`), 이름 지정 규칙(`접두사`·`접미사`·`일련 번호`·`직접 지정`), 공유 가능 연관 정책(`WAF Policy` 등)의 **`[새 리소스로 함께 복제 (+1단계 추가)]` ↔ `[원본 그대로 공유 (생성 생략)]`** 분기, 복원 동반 포함 여부 및 불변·충돌 처리 분기, 그리고 주 대상 리소스와 그 직접 연관 리소스를 제외한 **같은 백업 시점의 다른 리소스 함께 실행 범위(`함께 실행할 백업 리소스 범위 (선택)`, 선택 가능한 다른 리소스가 있을 때만 노출)** 선택. 분기 전환 시 아래 원장의 단계 구성이 즉시 분기되고 서버·Foundry Agent 재검증이 자동 실행된다.
       2. **`단계별 실행 계획 및 맞춤 옵션` 통합 원장 (`<ol class="plan-step-ledger">`):** 위상 종속 순서(`전용 동반 → 연관 동반 → 주 리소스 → 부모 내부 하위 리소스`) 및 Foundry Agent 동적 계획을 단계 행(`.plan-ledger-main`)으로 표시하고, **각 단계 리소스가 요구하는 맞춤 옵션(`.plan-ledger-options`: 서브넷·Container Apps 환경 바인딩, `NIC`·`AGW`·`LB` 정적 사설 IP, 공용 IP DNS 레이블, 백엔드 풀 주소, SSL 인증서 Secret URI, `Storage`·`Key Vault`·`App Service` 전역 고유 이름 확인, `AKS` 노드 리소스 그룹)을 해당 단계 행 바로 아래에 중첩 박스 없이 인라인 결합**한다. 입력 중에도 포커스가 끊기지 않고 대상 이름(`[data-preview-for]`)과 전역 엔드포인트(`[data-fqdn-preview-for]`)가 실시간 갱신된다.
       3. **검증 요약 및 통합 확정·실행 바 (`#unified-adjustments-zone` + `#unified-footer-zone`):** 확정 계획의 `완료 후 Azure 포털 직접 설정 항목`(`portalTodos`)·`달라지는 값`(`adjustments`)을 평면 리스트·테이블로 표시하고, 미확정·옵션 변경 시 `[복제/복원 계획 확정]`, 확정 완료 시 `[복제 실행]` / `[안전 백업 후 복원]`을 단일 하단 바에서 수행한다.
   - 접힌 모든 완료 단계의 머리글(`button.restore-step-trigger`, `aria-expanded`)을 다시 클릭하면 **언제든 그 자리에서 다시 펼쳐져(Expand) 대상 리소스·백업 시점을 즉시 재선택**할 수 있다.
2. **자동 처리 항목의 비노출 · 선택 가능 항목만 컨트롤 제공:**
   - 해제 불가능한 비활성 체크박스(전용 `Public IP`, 부모 내부 `Backend Pool`, 타 경계 `WAF Policy`)와 중복 경고 배너는 화면에 그리지 않고 한 줄 요약으로 안내한다.
   - 실제로 사용자가 의사결정해야 하는 경우에만 전용 선택기를 노출한다:
     - **공유 가능 정책(`WAF Policy`, 동일 구독·리전 복제 시):** `새 리소스로 함께 복제` vs `원본 리소스 그대로 공유` 선택.
     - **기반 네트워크(`Subnet` / `VNet`):** 타 구독·타 리전 복제 시 필수 드롭다운 강조; 동일 환경은 원본 공유 기본 + 다른 서브넷 변경 가능.
     - **LB 백엔드 풀 방식:** `임시 사설 IP로 안전 생성(권장 · 대역 내 자동 배정)` / `빈 백엔드 풀로 생성` / `원본 백엔드 IP 유지` 선택.
3. **변경·신규 생성 항목의 체크박스 이원화 (`설정 중 직접 입력` vs `완료 후 Azure 포털 설정`) 및 백그라운드 단독 수행:**
   - 복원·복제 시 반드시 변경하거나 새로 만들어야 하는 속성·하위 요소(사설 프런트엔드 정적 IP, 공용 IP DNS 도메인 레이블, 업로드형 PFX SSL 인증서, Load Balancer 백엔드 풀 멤버, Application Gateway 백엔드 풀 대상, 공유 연관 정책, 게이트웨이 서브넷 충돌)는 항목별 **체크박스 카드**로 제공한다:
     - **체크됨 (`설정 중 입력`):** 설정 화면에서 새 값(추천 CIDR IP, DNS 레이블, 복수 백엔드 IP·FQDN, Key Vault Secret URI 등)을 즉시 입력해 한 번에 반영한다.
     - **체크 해제 (`완료 후 포털 설정`, `deferredPortal`):** 입력란을 닫고 ARM 생성이 실패하지 않는 안전한 초기 상태(DNS 레이블 생략, 빈 백엔드 풀, 충돌 없는 임시 정적 사설 IP/동적 배정, 호환/임시 HTTP 리스너, 현재 서브넷·멤버 유지)로 먼저 완료한 뒤, 계획과 완료 결과 화면에 **Azure 포털 직접 설정 체크리스트(`portalTodos`)** 와 리소스 바로가기 링크를 함께 안내한다.
   - **서버 백그라운드 단독 실행 보장:** `안전 백업 후 복원` / `복제 실행`은 `POST /api/bundle-restore`(`202 Accepted`) 제출 즉시 백엔드 워커가 전 과정(안전 백업 → 의존 순서 `PUT` → 사후 형상 검증 → 완료 기록 저장 → `StateView` 자동 재구축)을 단독 수행한다. 실행 중 좌측 메뉴 이동·로그/저장소 열람·브라우저 종료를 차단하지 않으며, 브라우저를 닫았다가 다시 열어도 `GET /api/jobs` 및 `activeOperations`로 진행 단계(`steps`)와 완료 결과를 즉시 이어받는다.
   - 개별 이름 변경, 불변 속성 중단 정책, 감사 티켓·메모(선택), Azure Policy `ipTags` 오버라이드는 단일 **`고급 설정`** 서랍 안에 두어 기본 화면을 간결하게 유지한다.
4. **통합 계층 모달 선택기(`resource-picker.mjs`)로 다중 콤보박스 전면 대체:**
   - 본문 공간을 많이 차지하던 다중 `<select>` 콤보박스(구독·리소스 그룹·리전·서브넷·정책 범위 등)는 모두 **1줄 요약 트리거 바(`.picker-trigger-bar`) + 재사용 가능한 계층 탐색 모달**로 통일한다:
     - **리소스 선택 모달 (`openResourcePicker`):** 좌측 `관리 그룹 › 구독 › 리소스 그룹` 트리 + 상단 즉시 검색·리소스 종류 필터 칩 + 우측 리소스 카드(단일 선택 및 함께 묶기 다중 선택 지원).
     - **대상 위치 선택 모달 (`openTargetLocationPicker`):** 좌측 `관리 그룹 › 구독` 트리(구독 클릭 시 해당 구독 리소스 그룹 비동기 조회) + 상단 배포 리전 선택 칩 + 우측 `원본 리소스 그룹 유지` 빠른 선택 및 리소스 그룹 카드.
     - **네트워크 바인딩 모달 (`openNetworkBindingPicker`):** 좌측 `리소스 그룹 › 가상 네트워크` 트리 + 대상 리전 일치 필터 + 우측 서브넷/VNet 카드(CIDR 대역 배지 포함) 및 직접 ARM ID 입력.
     - **리소스 체계 선택 모달 (`openPolicyScopePicker` / `openSubscriptionPicker` / `openManagementGroupPicker`):** `백업 대상 설정`의 `03 허용된 리소스 체계` 등에서 `관리 그룹 · 구독 · 리소스 그룹` 수준별 필터 탭, 트리 탐색, 상위 선택 시 하위 자동 포함(3-state), 예상 수집 리소스 수 실시간 표시를 제공한다.

### 7.2 데이터 영역 상태 표 (State Table)

| 상태 | 화면 표시 | 금지 동작 |
| --- | --- | --- |
| **백업 전무** | `검증된 백업이 있는 리소스가 없습니다` 안내 (`항목 변경` 비활성) | 빈 달력·빈 복원 폼 노출 |
| **기본 진입 (백업 존재)** | 기본 주 리소스 및 최신 백업 시점 자동 선택, Diff 및 `[복원]`/`[복제]` 즉시 표시 | 빈 선택 안내문만 띄우고 다단계 클릭 강요 |
| **AI 에이전트 선행 분석 대기 (`preAnalyzing`)** | `[복원]`/`[복제]` 클릭 직후 `#restore-step-3`을 숨긴 채 `#agent-preanalysis-wait` 대기 안내 패널(`잠시만 기다려 주세요`, 3단계 분석 절차 표시) 및 우측 상단 진행 알림 표시; `POST /api/bundle/analyze` 완료 후 `03` 섹션 표시 | 분석·계획 수립 전에 미완성 `03` 섹션을 먼저 노출하거나 무응답 빈 화면 방치 |
| **관계·대상 로딩** | 스피너와 조회 대상 표시 | 미확인 상태에서 실행 버튼 활성화 |
| **정상 구성·확정 (복원 `03`)** | 상단 `복원 계획 분기 결정`(런타임 주의, 살아 있는 동반 리소스 토글, 불변·충돌 처리 분기) + 중앙 `단계별 실행 계획 및 맞춤 옵션` 원장(`.plan-step-ledger`, 단계별 인라인 맞춤 옵션 결합) + 초기 자동 확정 및 안전 백업 동의 후 `[안전 백업 후 복원]` | 수동 모드 라디오·필수 티켓/사유 강제, 계획과 옵션의 원거리 분리, 중첩 카드 박스 |
| **정상 구성·확정 (복제 `03`)** | 상단 `계획 분기 및 대상 환경`(배포 경계 배지, 이름 규칙, 공유 연관 정책 `+1단계 추가 ↔ 생성 생략` 분기) + 중앙 `단계별 실행 계획 및 맞춤 옵션` 원장(`원본 → 대상` 매핑과 각 단계 인라인 맞춤 옵션 결합) + 초기 자동 확정 및 `[복제 실행]` | 해제 불가 비활성 체크박스, 분기 시 구 단계 잔류, 타이핑 중 포커스 유실 |
| **옵션 편집 후 재확정 대기 (`planStale`)** | 원장 내 입력 포커스를 그대로 유지한 채 상태 배지가 `옵션 변경됨 · 확정 전 미리보기`로 전환되고 하단 바가 `[변경 사항으로 복제/복원 계획 확정]`으로 전환 | 입력 변경 후 구 계획 실행 허용, 키 입력마다 DOM 재생성으로 포커스 유실 |
| **백그라운드 실행 진행 중 / 검증 실패** | 서버 단독 수행 배지 + 리소스별 단계 진행 바(`bundle-progress`) + 전 메뉴 우측 상단 진행 알림(`[복원·복제 진행 보기]`); 메뉴 이동 및 브라우저 종료 허용; 실패 시 안전 백업 ID·부분 적용 목록 보존 및 `롤백 아님` 명시 | 메뉴 이동 차단, `beforeunload` 종료 경고, 자동 롤백된 것처럼 표시하거나 결과 유실 |
| **중간에 멈춘 작업 (`#restore-recovery`)** | 3단계 위 카드 한 곳에 원인·리소스별 상태·처리 방법 라디오 3개(기본 선택 없음). 고르면 조회 중 → 바뀔 리소스와 값 → 동의 체크 → 실행. 조회 실패는 선택을 유지한 채 `다시 확인`, 다른 작업 중이면 잠그고 이유 표시. 다른 메뉴에서는 알림 `[처리 방법 선택]` | 자동 롤백·자동 재시도, 기본값 미리 선택, 삭제 버튼, 멈춘 뒤 바뀐 설정을 말없이 덮어쓰기, 새로고침하면 사라짐 |

### 7.3 상호작용 명세 (Interaction Spec)

| 영역 / 요소 | 트리거 | 결과 | 피드백 및 타이밍 | 오류 및 복구 | 키보드 접근성 |
| --- | --- | --- | --- | --- | --- |
| 백업 비교 카드 `[복원]` / `[복제]` | 버튼 클릭 | `POST /api/bundle/analyze` 호출 → 완료 전까지 `#agent-preanalysis-wait` 대기 안내 표시(`#restore-step-3` 비노출) → AI 에이전트 분석·맞춤 옵션·계획 수립 완료 후 `03 복원·복제 계획 및 옵션` 표시 및 스크롤 | 활성 버튼 `aria-pressed="true"`, 상단 진행 알림 → 완료 알림 자동 전환 | 분석 실패 시 우측 상단 오류 알림 및 `[다시 분석]` 복구 버튼 제공 | `Tab` 이동, `Enter`/`Space` 실행, `role="status" aria-live="polite"` 안내 |
| 복제 대상 위치 모달 (`[대상 위치 선택]`) | 모달 열기 → 구독·RG·리전 선택 | 좌측 `관리 그룹 › 구독` 트리 탐색 시 구독별 RG 비동기 조회; 타 구독·타 리전 전환 시 `shareable` 리소스 자동 동반 복제 잠금 및 공유 서브넷 바인딩 필수 표시 | 1줄 요약 바 즉시 갱신, 기존 계획 무효화, 트리거 버튼으로 포커스 복귀 | 대상 조회 실패 시 모달 내 `다시 시도` 버튼 제공 | 트리 방향키(`↑↓←→`), 검색창 `↓` 이동, `Esc` 닫기 |
| 연관 리소스 선택 (`exclusive` / `shareable`) | 세그먼트 버튼 / 체크박스 변경 | `exclusive`(PIP)는 복제 시 자동 포함; 동일 경계 `shareable`(WAF)은 세그먼트 버튼으로 `함께 복제 / 원본 공유` 전환 | 적용 대상 개수 즉시 반영, 기존 계획 무효화 | 차단 프로필 리소스는 사유 배지와 함께 선택 비활성 | 버튼·체크박스 포커스 복원 유지 |
| 공유 인프라(`Subnet`/`VNet`) 모달 (`[서브넷 선택]`) | 모달 열기 → 서브넷/VNet 카드 클릭 | 선택한 대상 서브넷/VNet으로 `referenceBindings` 설정; 대상 CIDR 대역 변경 시 AGW 정적 사설 IP 추천값 자동 갱신 | 요약 바에 `RG › VNet › 서브넷` 및 CIDR 배지 즉시 표시 | 타 구독·타 리전인데 바인딩 미선택 시 강조 테두리 및 검토 차단 | 트리·목록 방향키 이동, `Esc` 닫기, 포커스 복귀 |
| 변경·신규 항목 체크박스 (`[data-defer-toggle]`) | 체크박스 토글 | 체크 시 즉시 입력란(`설정 중 입력`) 노출(`overrides`/`placeholderIps`), 해제 시 안전한 선행 생성 방식 안내(`완료 후 포털 설정`, `deferredPortal`)로 전환 | 즉시 전환 및 기존 계획 무효화 | 체크 상태에서 필수값 누락 시 검토 게이트에 항목 안내; 해제 시 즉시 검토 가능 | 체크박스 네이티브 포커스 유지 |
| `현재 재확인 · 계획 검토` | 버튼 클릭 | `POST /api/bundle/review` 호출 → 서버 사전 검증 및 일회성 계획·승인 SHA·`portalTodos` 생성 | 실행 중 버튼 비활성, 완료 시 적용 순서·달라지는 값(`adjustments`·`warnings`·`portalTodos`) 렌더링 | ARM 상태 충돌·중복 이름·IP 충돌 시 한국어 사유 알림 및 입력값 보존 | `Enter`/`Space` 실행 |
| `안전 백업 후 복원` / `복제 실행` | 버튼 클릭 (복원은 구독 ID 일치 + 동의 체크 후) | `POST /api/bundle-restore`(`202 Accepted`) 제출 → 서버 백그라운드 워커가 안전 백업·순차 `PUT`·사후 검증·상태 캐시 갱신을 단독 수행 | 메뉴 이동·브라우저 재접속 시에도 `GET /api/jobs`로 단계 진행률(`steps`) 이어받기; 완료 시 **Azure 포털 새 탭 바로가기 링크** 및 **포털 직접 설정 체크리스트(`portalTodos`)** 제공 | 실패 시 안전 백업 ID·부분 적용 목록 보존, 재승인 전 재실행 차단. Azure가 바뀌었으면 3단계를 닫고 아래 카드로 넘긴다 | `Tab` 순서 준수 |
| 멈춘 작업의 처리 방법 (`[name="recovery-choice"]`) | 라디오 선택 | `POST /api/bundle/recovery/review`로 지금 상태를 읽어 바뀔 내용과 일회 계획 표시. `그대로 두기`는 조회 없이 확인만 받는다 | 조회 중 표시, 늦게 온 이전 응답은 버림. 실행하면 카드가 진행 상태로 바뀌고 끝나면 결과로 바뀜 | 실행이 또 멈추면 새 기록으로 카드를 다시 연다. 쓰기 전에 실패하면 이전 기록이 그대로 남는다 | 방향키로 선택, 다시 그려도 포커스 유지, 실행 버튼은 `aria-disabled`와 이유 표시 |

### 7.4 선언적 절차 Runbook 분리 · Zero-LLM 실행 · Flight Recorder · 자가 진화 아키텍처 (`procedure_store.py` · `feedback_store.py` · `foundry_agent.py`)

복원·복제 대상 리소스의 조합 복잡도, 실시간 Azure 상태 의존성, 장기 보관 백업의 API 버전 폐기(Deprecation) 문제를 코드 재배포 없이 해결하기 위해 **4계층 분리 아키텍처**를 적용한다:

1. **코드와 분리된 Markdown + 구조화 블록 절차 문서 (`src/armbackup/procedures/*.md` & `console/procedures/`):**
   - 개발 시점에 작성하는 초기 절차(Seed)는 리포지토리 내 `src/armbackup/procedures/<slug>.md`로 패키징되고, 운영 시점의 수정본 및 AI 진화본은 데이터베이스 없이 Azure Storage Blob `console/procedures/active/<slug>.md`(이전 개정본은 `console/procedures/history/<slug>/v000N-*.md`)에 영속 저장된다.
   - 각 절차 문서는 운영자가 읽고 편집하는 한국어 운영 가이드 섹션과 기계가 결정론적으로 해석하는 ```` ```json armbackup-procedure ```` 블록, 그리고 `## 진화 이력 (Evolution Changelog)`으로 구성된다.
   - **코드 변경 없이 절차 문서 수정만으로 제어되는 항목:**
     - `apiPolicy`: `preferredApiVersion`, `deprecatedApiVersions`, 버전 간 스키마 변환 규칙(`apiMigrations`: `dropPaths`, `renamePaths`, `defaultValues`)
     - `relations`: `exposure`, `containedTypes`, `exclusiveTypes`, `shareableTypes`, `sharedInfraTypes`, `subresourceProcedures`
     - `projection`: 서버 전용 제거 경로(`stripPaths`), 생성 후 불변 경로(`immutablePaths`: 등급 `M1`/`M2`, `keepCurrentOnUpdate`), 모드별 기본값·변환(`defaultValues`, `customOverrides`)
     - `options`: 조건부 사용자 맞춤 입력 및 포털 유예(`deferredStrategy`: `drop` / `keep-current` / `placeholder`, `portalGuide`) 정의
     - `execution` & `knownRemediations`: 안정화 대기(`stabilizationDelaySeconds`), 폴링 주기·횟수, 사후 검증 드리프트 재적용 여부, 기지 ARM 오류 코드별 결정론적 즉시 복구 액션(`upgrade-to-latest-ga-api`, `reallocate-subnet-ip`, `keep-live-or-drop-target`, `drop-paths`, `set-field-value`, `wait-and-retry`). `whenModes`로 적용할 작업을 제한하며, 사설 IP 재할당은 복제에만 쓴다
     - 목록 안의 값은 `items[*].x`로 적는다. `immutablePaths`에서는 이름이 같은 항목끼리 짝지어 각자의 현재 값을 유지하고, 이름으로 구분할 수 없는 목록이면 계획 단계에서 거부한다. 목록 전체를 유지하려면 `[*]` 없이 적는다
   - 운영자는 Storage Blob의 `.md` 파일을 직접 교체하거나 웹 콘솔 **`관리(#admin) › 복원·복제 절차 Runbook 관리`** 에서 문법·스키마 검증, 저장(즉시 반영), 버전 롤백, Seed 초기화를 수행할 수 있다.

2. **평상시 Zero-LLM 결정론적 실행 및 상시 API Version-Aware 인터프리터:**
   - 일반적인 복원·복제 분석(`POST /api/bundle/analyze`), 계획 확정(`POST /api/bundle/review`), 백그라운드 실행(`POST /api/bundle-restore`)은 **LLM을 일절 호출하지 않고(0 LLM Calls)** 활성 절차 Runbook과 실시간 프로바이더 API 메타데이터만으로 밀리초 단위에 수행한다(`engineMode: "procedure-runbook"`).
   - 백업 당시 `captureApiVersion`이 현재 폐기되었거나 `preferredApiVersion`보다 구버전인 경우 `apiMigrations` 규칙을 적용해 최신 정식(GA) API 스키마로 자동 변환한다.
   - 실행 중 기지(Known) 오류가 발생하면 절차 문서의 `knownRemediations` 매칭 규칙이 LLM 없이 즉시 복구한다.

3. **고해상도 피드백 시스템 및 ARM API Flight Recorder (`feedback_store.py` · `http.py` · `console/feedback/`):**
   - 복원·복제 실행 전 구간(안전 백업, 사전 상태 조회, `ARM PUT`, 비동기 LRO 폴링, 오류 시 실시간 상태 프로브, 사후 검증 `GET`)의 작업 원장(`executions/<YYYY>/<MM>/<jobId>/manifest.json`)과 모든 ARM HTTP 호출 트레이스(`api-calls.jsonl`: 메서드, 경로, `api-version`, 정제된 본문 키·변환 경로, HTTP 상태, 소요 시간, `x-ms-correlation-request-id`, ARM `error.code`/`target`/`message`/`details`)를 비밀값 마스킹 후 기록한다.
   - 오류 시그니처(`resourceType + mode + errorCode + target`)별 인시던트(`incidents/<key>.json`)에 과거 발생 횟수와 **성공한 패치뿐 아니라 실패했던 패치 시도 이력(`attemptedPatches`)** 까지 누적하여 AI 에이전트가 동일 오답을 반복하지 않도록 한다.

4. **예외 시에만 개입하는 절차 진화 AI 에이전트 (`foundry_agent.py` · `agent_harness.py` · `learn_mcp.py`):**
   - LLM(Foundry Agent + Microsoft Learn MCP)은 **① 절차 문서의 `knownRemediations`로 해결되지 않은 실행 오류 발생 시**, **② 절차 문서에 정의되지 않은 신규 ARM 스키마 특성·미정의 리소스 감지 시**, **③ 직전 실패 작업 컨텍스트(`failureContext`) 기반 재수립 또는 운영자의 명시적 절차 진화 요청 시**에만 호출된다.
   - 에이전트는 `FeedbackStore`의 상세 작업·ARM API 호출 로그, 실시간 Azure 상태(`_probe_live_situation`), 과거 인시던트 이력, Microsoft Learn 공식 문서를 종합해 당해 단계 복구 액션과 **재사용 가능한 절차 패치(`procedurePatch`)** 를 도출한다(유한 자가 보정 하네스 `run_agent_harness_loop` 검증 적용).
   - 도출된 패치로 재시도하여 **실제 Azure `PUT` 적용과 사후 `GET` 형상 검증까지 완전히 성공한 경우에만** `ProcedureStore.promote_evolved_patch()`가 활성 `.md` Runbook을 다음 개정본(`vN+1`)으로 자동 승격하고 이전 판본을 `history/`에 보존한다. 승격 직후부터 동일 유형의 작업은 다시 Zero-LLM 절차 실행으로 처리된다.

---

### 7.5 복제 시나리오 선택 · 사용자 정의 계획

복제의 Step 03 **복제 계획 및 옵션**에서 리소스별 라디오 버튼으로 시나리오를 선택한다. 선택지와 실행 효과는 활성 Runbook의 `cloneScenarios`에 있으므로 문서를 개정하면 코드 배포 없이 변경된다. 여러 유형을 함께 선택하면 공통 시나리오만 표시하며 복원에는 적용하지 않는다.

| 대상 | 초기 시나리오와 범위 |
| --- | --- |
| 공통 | 현재 옵션 유지, 구성 중심 복제, 지원 연관 리소스 동반 복제 |
| VNet | 독립 네트워크 구성, 새 주소 대역의 Spoke 구성, Hub 구성과 지원 종속 리소스 |
| Load Balancer | 빈 백엔드 풀, 백업 백엔드 구성 유지 |
| Application Gateway · Azure Firewall | 기존 WAF/Firewall Policy 재사용 또는 지원 정책 동반 복제 |
| Storage Account | 계정 구성, 공개 접근 차단 후 Private Endpoint 수동 구성 |
| NSG · Route Table · Firewall Policy · NAT Gateway | 미연결 구성과 연결 후속 작업 구분 |
| Private DNS · Front Door | Zone/link 또는 Origin 구성과 대상 매핑 검토 |
| VM · VMSS · AKS | 지원 인프라 구성 복제와 디스크·워크로드·볼륨 복구 구분 |
| App Service · Container Apps | 기존 Plan/Environment 재사용 또는 지원 기반 동반 복제 |
| Key Vault | Vault 구성 복제와 비밀·키·인증서·권한 후속 작업 구분 |

`effects`는 `includeRelated`, `backendPoolMode`, 안전한 `overrides`, VNet `readdressVnet`만 허용한다. 시나리오 제안보다 사용자의 명시적 속성 입력이 우선한다. 사용자가 연관 범위나 백엔드 분기를 직접 바꾸면 “현재 옵션 유지”로 전환해 이전 시나리오가 선택을 덮어쓰지 않도록 한다. 구성 중심 복제도 엔진이 요구하는 포함 자식·필수 종속 리소스를 제외하지 않는다.

VNet 역할은 백업의 피어링 속성에서 관측한 **후보**이며 실시간 토폴로지 판정이 아니다. 피어링 정보가 없으면 독립 네트워크로 단정하지 않는다. 자동 CIDR 변환은 원본 단일 주소 공간과 같은 IP 버전·prefix 길이만 지원하고 서브넷을 함께 이동한다. 다중 주소 공간·prefix 길이 변경은 거부한다. **피어링 생성, Hub의 역방향 변경, Gateway Transit·UDR·DNS의 자동 연결은 실행하지 않는다.** 양측 피어링·주소 비중복·라우팅·DNS 검증을 `portalTodos`로 남기고 자동 실행 범위와 구분한다.

“사용자 정의”는 10~4000자의 목적·범위·연결 조건을 입력한 뒤 사용자가 계획 수립을 요청할 때에만 Foundry Agent를 호출한다. 입력 중 자동 호출하지 않는다. 기존 하네스가 최대 3회 JSON 결과를 보정하며 서버는 선택된 원본 ID, 허용 속성 경로, 적용 가능한 override와 출력 크기를 검증한다. 에이전트는 임의 명령 실행이나 미선택 리소스 변경을 할 수 없다. Foundry 미설정, 잘못된 결과, `blockingReasons`가 있으면 계획 생성을 실패시키며 기본 계획으로 우회하지 않는다. 생성 후 직접 처리 가능한 일만 `portalTodos`에 기록한다.

| 상태 | 동작 |
| --- | --- |
| 초기 분석 | 기존 사전 분석 게이트 후 Runbook 선택지를 표시 |
| 정의된 시나리오 선택 | 범위·속성·후속 작업을 계획에 반영; 정상 경로 Zero-LLM |
| 주소·프롬프트·분기 수정 | 기존 계획과 실행 승인을 무효화; 사용자 정의 입력 중에는 API 호출 없음 |
| 사용자 정의 계획 수립 | 명시적 요청 후 에이전트 응답·서버 검증을 기다림 |
| 검증 오류 | 우측 상단 알림; 실행 가능한 계획으로 표시하지 않음 |
| 승인·실행 | 기존 백엔드 백그라운드 실행과 진행률 구독 유지 |

선택 ID·Runbook revision·입력·프롬프트·실행 효과·후속 작업은 `console/bundle-plans/`의 승인 대상 계획에 함께 저장한다. 계획 캐시와 실행 청사진은 시나리오별로 분리해 다른 목적의 학습 결과가 섞이지 않게 한다. 저장된 계획을 재사용할 때에도 기존 실시간 검증과 승인 절차를 생략하지 않는다. Blob 저장 경로를 유지하며 데이터베이스는 추가하지 않는다.

## 8. 공식 참고 문서 (Verified References)

- [Virtual Network 피어링 관리 (양측 구성·주소 비중복)](https://learn.microsoft.com/azure/virtual-network/virtual-network-manage-peering)
- [Virtual Network 피어링 개요 (비전이성·게이트웨이·DNS)](https://learn.microsoft.com/azure/virtual-network/virtual-network-peering-overview)

- [Azure Public IP 주소 생성·변경·삭제 및 제약 (SKU·가용성 영역·라우팅 선호도·연결 중 변경 제한)](https://learn.microsoft.com/azure/virtual-network/ip-services/virtual-network-public-ip-address)
- [Azure Load Balancer 백엔드 풀 관리 및 IP 기반 백엔드 제약](https://learn.microsoft.com/azure/load-balancer/backend-pool-management)
- [Azure Load Balancer 교차 구독 프런트엔드 및 제약](https://learn.microsoft.com/azure/load-balancer/cross-subscription-overview)
- [Azure Application Gateway v2 개요 및 v1→v2 차이점](https://learn.microsoft.com/azure/application-gateway/overview-v2)
- [Azure Application Gateway 자주 묻는 질문 (중지 상태에서 PUT 시 자동 시작, 서브넷 이동 조건)](https://learn.microsoft.com/azure/application-gateway/application-gateway-faq)
- [Azure Application Gateway 프런트엔드 IP 구성 (v2 정적 사설 IP 필수)](https://learn.microsoft.com/azure/application-gateway/configuration-frontend-ip)
- [Azure Application Gateway v2 안정성 및 가용성 영역 변경 불가(재배포 필요)](https://learn.microsoft.com/azure/reliability/migrate-app-gateway-v2)
- [Azure Application Gateway HTTP 502 및 Failed 프로비저닝 상태 복구](https://learn.microsoft.com/troubleshoot/azure/application-gateway/troubleshoot-http-502-bad-gateway)
- [Azure Virtual Machine 크기 변경 및 할당 해제(Deallocate) 요구 조건](https://learn.microsoft.com/azure/virtual-machines/sizes)
- [Azure VM 디스크 크기 조정 오류 및 온라인 크기 조정 제한](https://learn.microsoft.com/troubleshoot/azure/virtual-machines/windows/troubleshoot-disk-resize)
- [Azure Virtual Machine Scale Set 수정 제한 속성 (`singlePlacementGroup`, 생성 시 전용 속성, 할당 해제 필요 속성)](https://learn.microsoft.com/azure/virtual-machine-scale-sets/virtual-machine-scale-sets-upgrade-scale-set)
