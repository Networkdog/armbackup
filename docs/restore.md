# 복원·복제: 지원 유형과 승인 절차

> 범위: 승인된 테스트 구독 전체 RG의 검토된 단일·묶음 복원과 이전 운영 설계 검토 기록. 범용 ARM JSON PUT·자동 전체 DR은 지원하지 않는다.
> 정본 설계 명세: 리소스 종속 관계 6분류, 상태 의존·생성 후 불변 속성 5등급, 복제 고유 충돌 해소·공유 인프라 바인딩 및 차기 로드맵(VM·VMSS) 설계는 [복원·복제 코어 및 UI 설계 명세](restore-clone-design.md)를 따른다.

**한 줄 요약** — LAB은 단일/포함/연관 자원을 하나의 계획으로 검토하고 전체 안전 백업 후 의존 순서로 적용·비교한다. 공유·주소 대상·비밀·업무 데이터와 일반 운영 복구는 별도다.

## 현재 테스트 구독 단일·묶음 계약

현재 콘솔은 `inventory_scope=subscription`을 기본으로 같은 구독의 모든 RG를 허용하며 LAB 소유 태그를 요구하지 않는다. Storage/Workspace/DCR이 있는 기존 RG는 저장 인프라 위치일 뿐 복원 경계가 아니다. 다른 구독의 원본은 복원·업데이트할 수 없다. 여러 RG의 자원을 함께 선택할 수 있고 복제본은 기본적으로 원본마다 같은 RG에 만든다. **복제**를 고르면 대상 구독과 리소스 그룹을 지정해 다른 RG·구독에 만들 수 있다([복제 위치](#복제-위치-다른-구독리소스-그룹)). UI에서 감사 티켓·메모는 선택 입력(미입력 시 자동 기록)이며, 복원 실행은 계획 검토 후 안전 백업·실제 변경 동의 1회 확인으로 실행한다(서버 API는 범위 확인값을 함께 검증). 복제는 새 자원만 만들고 원본을 바꾸지 않으므로 추가 확인 없이 계획 검토 뒤 바로 실행한다.

| 검토한 프로필 | 적용 범위·경계 |
| --- | --- |
| NSG / Route Table | 기존 검토 투영 유지. 단일 새 이름 복제와 원래 ID 묶음 복원 구분 |
| Application Gateway + WAF | `Standard_v2`/`WAF_v2` 등 listener(HTTP/HTTPS)/port/pool/settings/probe/path map/redirect/routing/SSL 프로필/Key Vault 인증서/관리 ID 및 WAF 규칙 복원. 업로드형 PFX 개인키는 업데이트 시 현재 인증서 유지(`kept-current`), 신규 생성·복제 시 제외(`dropped`) 안내 |
| Standard Load Balancer | 공용·사설 frontend, TCP/UDP/HA 규칙, 인바운드 NAT 규칙/풀, 아웃바운드 규칙 및 **독립 backendAddressPools PUT** 지원. 스키마 밖 비공개 속성은 제외(`dropped`) 안내 |
| Front Door Standard | profile와 endpoint/origin group/origin/route/rule set/rule. Private Link 수동 승인 필드는 제외(`dropped`) 안내 |
| Public IP / VNet | 선택한 의존 PIP, VNet 서브넷 구성 복원. 백업 이후 추가된 서브넷 및 NIC 연결 백엔드 풀은 기본 `keep-current`로 현재 값을 유지하고 안내 |

Network API **2024-05-01**, CDN API **2024-02-01**의 공식 필드 계약을 [생성기](../scripts/generate_resource_profiles.py)와 [투영기](../src/armbackup/resource_profiles.py)로 관리한다. NSG/RT는 기존 투영을 재사용한다. 미검토 필드·켜진 비공개 플래그·HTTP/3·업로드형 PFX 인증서 개인키·Private Link 수동 승인은 리소스 전체 복원을 막지 않고 **복원 가능한 속성은 적용하면서 복원 불가·현재 값 유지 항목을 계획(`adjustments`)과 우측 상단 알림으로 안내**한다.

복구 경로:

1. 같은 run의 완료 표식·원본 SHA·구독 경계·API를 검증하고 1~50개 자원을 선택한다. 포함 자원도 한도에 포함한다.
2. 포함 자원은 자동으로, 다른 검토 자원 참조는 선택한 경우에만 추가한다. 공유 ARM 참조는 존재·준비 상태·검토 후 fingerprint를 확인하며 덮어쓰지 않는다. IP/FQDN 대상은 자동 발견/복원된 것으로 취급하지 않는다.
3. **Create-only / Update-only / 독립 설정 복제**를 선택한다. 복제는 기본적으로 각 원본의 RG에 명시적인 접두사로 새 ID를 만들고, 대상 구독·RG를 지정하면 그 RG에 만든다. 선택한 ARM 참조와 own/포함 ID, PIP DNS label을 매핑하고 원본 ID와 겹치면 거부한다. 공유 Subnet·IP/FQDN 대상·인증서·업무 데이터는 유지/별도 검증 대상이다.
4. **60분 유효·일회 계획**에 따라 선택 전체의 현재 원본/확인된 부재를 안전 run에 저장한다. readback·SHA·완료 표식·로그 전송이 실패하면 ARM 쓰기를 하지 않는다.
5. 의존 순서로 적용한다. LB 부모가 만든 pool placeholder는 그 부모가 만든 확인된 fingerprint에 한해 후속 child PUT을 허용한다. 다른 실행자가 만든 target을 일반 upsert하지 않는다.
6. **모든 child 적용 후 모든 selected 형상**을 다시 비교한다. Runbook의 `stripPaths`로 요청에서 뺀 경로는 Azure가 가진 값을 그대로 두므로 비교하지 않는다. 부분 실패의 적용 ID·최종 대상·안전 run·작업 ID를 남기며 자동 롤백으로 표현하지 않는다.
7. Azure가 바뀐 뒤 실패하면 **멈추고 운영자의 결정을 기다린다**([작업이 중간에 멈췄을 때](#작업이-중간에-멈췄을-때)).

같은 계획의 부모/관련 참조 자원 PUT 이후 raw etag 등만 바뀐 경우는, 그 자원이 실제 적용 목록에 있고 target의 writable configuration hash가 검토값과 같을 때만 재검증한다. 실제 설정·태그가 바뀌거나 이미 적용한 관련 참조가 없으면 중단한다. 이 예외가 Portal 경합을 원자적으로 잠그는 것은 아니다.

AGW/LB의 같은 자원 내부 참조와 Front Door의 독립 child 참조를 구분한다. Front Door Route는 참조한 Origin Group의 enabled Origin과 Rule Set의 Rule 구성을 먼저 적용한다. 공유 백엔드·NIC/VM/ACI·NAT, 인증서/Key Vault 입력·RBAC·진단 설정·업무 데이터는 이 묶음이 자동 복구하지 않는다. Portal/다른 도구를 원자적으로 잠그지 못하므로 별도 변경 통제가 필요하다.

출처: [LB IP backend와 PaaS/ACI 제한](https://learn.microsoft.com/en-us/azure/load-balancer/backend-pool-management), [공식 Network 스키마](https://github.com/Azure/azure-rest-api-specs/tree/main/specification/network/resource-manager/Microsoft.Network/Network/stable/2024-05-01), [공식 CDN 스키마](https://github.com/Azure/azure-rest-api-specs/tree/main/specification/cdn/resource-manager/Microsoft.Cdn/Cdn/stable/2024-02-01).

### 작업이 중간에 멈췄을 때

복원·복제가 Azure를 일부 바꾼 뒤 실패하거나 실행 중에 서버가 재시작되면, 자동으로 되돌리지 않는다. 복원·복제 화면 맨 위에 멈춘 작업과 리소스별 상태를 보여 주고 운영자가 셋 중 하나를 고른다. 결정은 브라우저를 닫거나 서버를 다시 시작해도 남는다. Azure가 모든 쓰기를 거부해 작업 전과 같으면 결정을 요구하지 않는다.

| 선택 | 하는 일 |
| --- | --- |
| **이어서 진행** | 처음 승인한 계획을 그대로 쓴다. 이미 계획과 같은 리소스는 다시 쓰지 않고 검증만 한다. 설정을 바꿔야 하면 `계획 다시 세우기`로 3단계를 다시 연다. 복제 옵션은 그 옵션을 입력한 브라우저에만 남으므로, 새로고침한 뒤에는 복제 계획을 다시 세울 수 없다. |
| **되돌리기** | 이 작업이 바꾼 **기존** 리소스에 작업 전 안전 백업의 설정을 다시 쓴다. 이어서 진행한 작업이 또 멈춰도 맨 처음 작업을 시작하기 전 상태로 돌아간다. Load Balancer와 백엔드 풀은 함께 되돌린다. |
| **그대로 두기** | Azure를 바꾸지 않고 작업을 닫는다. 닫은 뒤에는 이어서 진행하거나 되돌릴 수 없다. |

- App Service를 재시작하면 이전 프로세스가 잠시 더 실행될 수 있다. 그 프로세스의 저장소 잠금이 풀릴 때까지(보통 1~2분) 처리 방법을 검토할 수 없으며, 화면이 잠시 뒤 다시 확인하라고 안내한다.
- 고르면 서버가 지금 Azure 상태를 다시 읽어 바뀔 리소스와 값을 보여 준다. 실행은 새 안전 백업·일회 계획·사후 비교를 똑같이 거친다. 기존 리소스를 바꾸는 선택은 동의 체크를 한 번 받는다.
- 멈춘 뒤 다른 곳에서 바뀐 리소스는 조용히 덮어쓰지 않는다. 이어서 진행은 계획을 다시 세우게 하고, 되돌리기는 리소스별로 덮어쓸지 묻는다.
- **이 도구는 Azure 리소스를 삭제하지 않는다.** 작업이 새로 만든 리소스는 목록과 포털 링크로 알려 주고 남겨 둔다. 새 리소스만 만드는 복제에는 되돌릴 설정이 없다. ARM 클라이언트도 `DELETE`를 거부하며(`ArmClient(allow_delete=False)`), `scripts/lab`의 시험 정리 도구만 예외다.
- 되돌리기는 이 도구가 쓰는 설정만 되돌린다. 업무 데이터, 인증서 개인키, Runbook이나 프로필이 요청에서 빼는 속성(예: Front Door Private Link)은 대상이 아니다. 중지되어 있던 Application Gateway는 복원하면 Azure가 켜고, 되돌려도 다시 중지되지 않는다. 요금이 나오므로 되돌리기 검토에서 알린다.

기록은 작업 폴더의 한 번만 쓰는 파일 세 개다. `console/jobs/<operationId>/started.json`(첫 쓰기 직전), `stopped.json`(멈춘 시점의 리소스별 상태), `decision.json`(결정과 이어받은 작업 ID). 결정하지 않은 작업의 기록과 안전 백업은 보존 정리에서 지우지 않는다. 화면 없이 확인할 때는 `GET /api/bundle/recovery`, `POST /api/bundle/recovery/review`·`keep`을 쓴다.

### 복제 위치: 다른 구독·리소스 그룹

복제 방식을 고르면 **대상 구독**과 **대상 리소스 그룹** 목록이 나타난다. 서버의 관리 ID가 읽을 수 있는 Enabled 구독과 그 구독의 안정 상태 RG만 보여 주며 `GET /api/restore-targets`(`?subscriptionId=`로 RG 조회)로 읽는다. 기본값(원본 위치)에서는 지금처럼 각 원본의 RG에 접두사로 구분해 만든다.

- 대상 RG를 고르면 선택한 모든 복제본이 그 RG 한 곳에 만들어진다. 이름 접두사는 선택 사항이며 비우면 원본 이름을 그대로 쓴다. 이름이 겹치는 대상이 이미 있으면 거부한다. DNS 이름이 있는 공개 IP는 지역 안에서 고유해야 하므로 접두사가 필요하다.
- 서버는 검토 시와 실행 직전에 대상 구독·RG를 다시 조회한다. 없거나 Enabled가 아니거나 안정 상태가 아니면 쓰기 전에 중단한다. 대상 위치는 승인 SHA에 포함되며, 실행 직전에 서버가 다시 확인한다. 복제에는 최종 확인값을 받지 않는다.
- 선택한 자원끼리의 ARM 참조는 대상 위치로 다시 매핑한다. 선택하지 않은 공유 참조는 원래 대상으로 유지하며 **다른 구독으로 복제할 때는 구독 경계를 넘는 공유 참조가 있으면 거부**한다. 참조 자원을 “연관 자원 추가”로 함께 복제한다.
- 관리 ID에 **대상 RG의 쓰기 권한**(예: Contributor)이 필요하다. 검토 단계에서 쓰기 권한을 미리 확인하지는 않으므로 권한이 없으면 안전 백업 뒤 첫 PUT에서 중단된다. 다른 구독에 역할을 부여하는 것은 배포자의 변경 통제 대상이다.
- LAB 범위(`inventory_scope=lab`) 콘솔은 구성한 RG 밖으로 복제하지 않으며 위치 선택기를 보이지 않는다. 복원·업데이트의 원본은 계속 설정한 구독으로 제한한다.

### Azure 리소스 의미 규칙: 무엇을 복원·복제하지 않는가

백업 원본(raw)은 ARM이 돌려준 값을 모두 담지만, 복원·복제는 그 값을 그대로 PUT하지 않는다. 규칙은 [azure_semantics.py](../src/armbackup/azure_semantics.py)에 있고 검토 단계(`bundle_review`)에서 적용한다. 계획의 각 자원에는 `adjustments`(바뀌거나 빠지는 값과 이유)와 `warnings`가 들어 있으며 승인 SHA에 포함된다.

| 구분 | 규칙 | 적용 |
| --- | --- | --- |
| 변경 불가 필드 | 모든 자원의 `location`, 공용 IP의 `zones`·`publicIPAddressVersion`, Load Balancer의 `sku`, Application Gateway의 v1/v2 계열 | 업데이트에서 백업과 현재 값이 다르면 쓰기 전에 거부한다. `immutableConflict=keep-current`를 고르면 해당 필드만 현재 값으로 두고 나머지를 복원하며 `kept-current`로 기록한다. Gateway v1/v2는 유지 선택도 거부한다. |
| 서버가 정하는 값 | 공용 IP `ipAddress`·`fqdn`, 서브넷의 `ipConfigurations`·`privateEndpoints`·`resourceNavigationLinks`, 동적 사설 IP의 현재 주소 | 보내지 않는다. 복제 변경 항목으로도 지정할 수 없다. |
| 중복되면 안 되는 값 | 공용 IP DNS 이름 레이블(지역 안 전체 고객에서 고유), 역방향 FQDN, 같은 서브넷 안의 정적 사설 IP | 복제에서 레이블에 접두사를 붙이거나 변경 항목으로 바꾼다. 역방향 FQDN은 제외한다. 원본과 서브넷을 공유하는 LB의 정적 사설 IP는 동적 배정으로 바꾸고, 정적 주소가 필수인 Application Gateway v2는 새 주소를 지정할 때까지 거부한다. 서브넷도 함께 복제하면 주소 범위가 같이 복제되므로 그대로 둔다. 실행할 때 지정한 IP를 이미 다른 리소스가 쓰고 있으면(`PrivateIPAddressIsAllocated`) 복제에서만 빈 주소로 바꿔 한 번 더 시도하고 결과에 남긴다. 복원에서는 바꾸지 않고 멈춘다. |
| Front Door 엔드포인트 주소 | 이름이 같은 엔드포인트는 테넌트 안에서 하나뿐 | 복제 엔드포인트에 `autoGeneratedDomainNameLabelScope=NoReuse`를 지정해 새 호스트 이름(`*.azurefd.net`)을 받는다. 업데이트·재생성에는 넣지 않으므로 기존 주소가 유지된다. |
| 사설 전용 Application Gateway | 배포 계층(Network Isolated)은 만든 뒤에 바꿀 수 없음 | 기존 게이트웨이의 복원·되돌리기는 배포 계층을 그대로 둔다. 공용 IP 없이 새로 만드는 복제는 대상 구독에 `EnableApplicationGatewayNetworkIsolation` 기능이 등록되어 있어야 하며, 없으면 Azure가 거부한다. 계획 화면에 미리 표시한다. |
| 다른 자원과 맺는 관계 | VNet 피어링 | 두 VNet을 양방향으로 잇는 관계이며 주소 공간이 겹치면 만들 수 없다. 복원·복제하지 않고 상대 VNet도 끌어오지 않는다. 백업 원본에는 남아 있고 그래프의 “피어링 · 제외”로 보인다. |
| 소유하지 않은 연결 | 서브넷에 붙은 NIC·프라이빗 엔드포인트 | VNet을 복원할 때 함께 복원하지 않는다(이전에는 연결이 있으면 VNet 복원을 막았다). 업데이트가 백업에 없는 서브넷을 삭제하게 되면 거부한다. |
| 한 곳에만 연결할 수 있는 참조 | 공용 IP | 복제본이 원본의 공용 IP를 계속 참조하면 거부한다. “연관 자원 추가”로 공용 IP를 함께 복제해야 한다. |
| 부모 안에서만 존재하는 하위 리소스 | Load Balancer의 백엔드 풀 | 풀은 자기 LB 안에서만 존재하고 다른 LB와 공유되지 않으므로 LB를 복제하면 풀도 항상 함께 복제하고(풀 이름 유지, 규칙의 풀 참조는 새 풀로 연결), 풀만 따로 복제하는 것은 거부한다. 복제 전 `backendPoolMode`로 **① 샘플 임시 사설 IP 채우기(`placeholder`, 기본 권장)**, **② 빈 백엔드 풀(`empty`)**, **③ 원본 백엔드 IP 유지(`keep`)** 중 선택할 수 있으며 풀별 임시 사설 IP도 직접 수정할 수 있다. 같은 LB를 업데이트·재생성할 때는 IP 주소 멤버를 복원하고 NIC 소유 멤버는 쓰지 않는다. |

**연관 자원 선택.** “연관 자원 추가”를 켜면 참조 자원이 함께 선택되며, 목록에서 항목별로 뺄 수 있다(`excludedRelated`). 뺀 자원은 공유 참조로 남아 읽기 전용으로 검증한다. 부모-자식(포함) 관계와 Front Door Route의 필수 구성은 뺄 수 없다. 백업(`bundle-backup`)도 같은 선택을 쓴다. 그래프의 참조 간선은 `relation`(`owned`·`required`·`optional`·`shared`)을 가진다.

**복원·복제 전 속성 값 바꾸기 · 완료 후 포털 직접 설정 선택 및 Foundry Agent 백그라운드 적응형 실행.** 복제(`clone`)뿐 아니라 재생성(`create`)·업데이트(`update`)에서도 변경·신규 생성이 필요한 항목(사설 프런트엔드 정적 IP, 공용 IP DNS 레이블, Application Gateway Key Vault 인증서 Secret ID 및 백엔드 풀 대상 주소, Load Balancer 백엔드 풀 사설 IP, 공유 연관 정책, 게이트웨이 서브넷 충돌 등)을 **체크박스**로 선택해 설정 중에 직접 입력(`overrides`, `placeholderIps`, `referenceBindings`)하거나, 체크를 해제해 안전한 초기 상태로 먼저 배포한 뒤 **완료 후 Azure 포털에서 직접 설정(`deferredPortal` → `portalTodos`)**할 수 있다. 계획 검토 시 `RestoreAgentOrchestrator`(`foundry_agent.py`)가 리소스별 특성·의존 순서·누적 진화 메모리(`console/agent-memory/`)를 바탕으로 단계별 작업 계획(`agentPlan`)을 수립하며, 실행이 제출되면(`202 Accepted`) 안전 백업·단계별 `PUT`·실시간 피드백 기반 계획 보정(API 버전 자동 업그레이드, 신규 읽기 전용/불변 속성 자동 제외·유지, 전이 대기 재시도)·사후 검증·자가 진화 메모리 영속화의 모든 절차를 서버 백그라운드 워커가 단독으로 수행한다. 실행 도중 다른 메뉴로 이동하거나 브라우저를 닫았다가 다시 열어도 작업 수행이 중단되지 않으며 `GET /api/jobs` 및 `GET /api/agent`로 실시간 단계(`steps`), 계획 수정 내역(`revisions`), 진화 메모리를 시각화한다. 단 `path`가 `name`인 리소스 이름 변경은 복제(`clone`) 전용이다. 거부하는 경우: 일반 필드에서의 임의 ARM 참조 교체, 서버가 정하는 값, 하위 리소스 이름, 검토된 API 계약에 없는 필드·형식이 다른 값, 형식이 틀린 DNS 레이블·CIDR·IP·FQDN·Key Vault Secret URI, 서브넷이 VNet 주소 공간 밖이거나 서로 겹치는 경우, 대상과 참조 자원의 위치가 다른 경우.

출처: [공용 IP 주소(DNS 이름 레이블·가용성 영역)](https://learn.microsoft.com/azure/virtual-network/ip-services/public-ip-addresses), [VNet 피어링 문제 해결(주소 공간 겹침)](https://learn.microsoft.com/azure/virtual-network/virtual-network-troubleshoot-peering-issues), [Application Gateway 프런트엔드 IP(v2 정적 사설 IP)](https://learn.microsoft.com/azure/application-gateway/configuration-frontend-ip), [Application Gateway v1에서 v2로 이전](https://learn.microsoft.com/azure/application-gateway/migrate-v1-v2), [사설 전용 Application Gateway](https://learn.microsoft.com/azure/application-gateway/application-gateway-private-deployment), [Front Door 엔드포인트](https://learn.microsoft.com/azure/frontdoor/endpoint).

### 생성은 성공했지만 Azure Policy 때문에 검증이 실패할 때

`bundle_resource_apply_completed: Succeeded` 다음에 `console_operation_failed`의 `phase=verification`이 나오면, ARM 적용은 끝났지만 승인 계획과 생성 후 조회 결과가 다르거나 비교를 확정하지 못한 것이다. 작업의 `Failed`가 생성 실패나 롤백을 뜻하지 않는다. 기존 복제본을 바로 삭제하거나 같은 create-only 계획을 재실행하지 말고, 현재 자원을 확인한 뒤 복원·복제 화면에서 [처리 방법을 고른다](#작업이-중간에-멈췄을-때).

2026-11-12 Public IP 사례에서는 실제 생성 요청의 `properties.ipTags`가 `[]`였고, 관리 그룹의 `PublicIPAddress_Tags_Append` 정책이 `{"ipTagType":"FirstPartyUsage","tag":"/Unprivileged"}`를 추가했다. Activity Log에는 같은 ARM correlationId로 정책의 `append` 성공과 Public IP 생성 성공이 남았다. 도구는 `properties.ipTags[0]`의 차이 때문에 최종 검증을 실패 처리했다. 이는 새 IP 주소 배정이나 읽기 전용 필드 문제가 아니라 **정책이 쓰기 요청을 바꾼 결과**다. [Azure Policy append 동작](https://learn.microsoft.com/azure/governance/policy/concepts/effect-append)은 Resource Provider가 요청을 처리하기 전에 배열에도 값을 추가할 수 있다.

이 정책을 사용하는 환경에서 새 복제를 검토할 때는 **일부 값 바꾸기 (선택)**에 다음처럼 입력해 정책 태그를 승인 계획에 포함한다. `pip-web`은 선택한 원본 Public IP 이름으로 바꾼다.

```text
pip-web properties.ipTags=[{"ipTagType":"FirstPartyUsage","tag":"/Unprivileged"}]
```

이 예시는 원본 `ipTags`가 비어 있을 때다. 기존에 다른 IP 태그가 있으면 배열에 함께 넣어 보존한다. 이 값은 모든 구독의 기본값이 아니므로 실제 대상 정책을 먼저 확인한다. 정책을 끄거나 모든 `ipTags` 차이를 검증에서 제외하지 않는다. 이미 만든 복제본의 현재 설정이 정책을 포함해 적절한지는 별도로 확인하며, 과거 실패 기록을 성공으로 덮어쓰지 않는다.

묶음 검증 실패는 실제 실패 자원을 `targetResourceId`로 기록하고 비교 상태·차이·이유를 작업 기록의 `verification`에 보존한다(`console/jobs/<operationId>/finished.json`). Log Analytics의 `console_operation_failed`에는 `Details.message`로 차이 경로 또는 비교 불가 이유를 남긴다. 변경 전후 속성 값은 로그 메시지에 넣지 않는다.

아래의 초기 **운영 설계 검토**와 기존 CLI 동작은 이 LAB 구현과 구분한다. LAB 생성/변경/삭제 시험 승인은 일반 고객 운영 복원 승인이나 인증을 뜻하지 않는다.

**고객의 우선 복원 목적:** 빈 자원 생성보다 **재구성이 복잡한 설정·정책·연결의 재현**에 가치를 둔다. Application Gateway + WAF, Load Balancer, Front Door, Route Table, NSG는 우선 후보이며 현재 LAB 지원 목록과 같지 않다. 단순 의존 자원도 재연결/재생성 범위를 확인한다. [대상 선정과 현재 지원의 구분](target-selection.md)을 따른다. 이 요구를 반영해 새 유형에 일반적인 JSON PUT을 허용하지 않는다.

## 핵심 요약 (3분)

- 사용자의 최신 제안은 **신규 생성과 업데이트를 분리**하는 것이다. 아래 내용은 설계 검토안이며 운영 채택·구현 승인이 아니다.
- Create-only는 target 부재, Update-only는 target 존재를 전제로 하고 반대 상태면 중단하는 방향을 검토한다.
- API 메서드가 모드를 보장하지는 않는다. NSG의 동일 PUT도 생성/수정을 함께 수행한다. ([공식 API][modes-nsg])
- Update에서 전체 원복과 선택 속성 복구 중 무엇을 기본으로 할지, 정상 변경을 어떻게 보존할지는 아직 미정이다.
- 현재 상태 확인과 승인만으로 경합을 없앨 수 없다. 유형별 조건부 쓰기·변경 검출·자동 실행 허용 범위를 검증해야 한다. (설계상 검증 필요)
- 기존 `--allow-existing`은 엄격한 Update-only가 아니다. 현재 코드의 범위와 앞으로 구현할 안전 정책을 구분한다.

## 설계 상태 — 복원 방식 미확정

사용자는 2026-10-31에 **“복원은 어떤 방식으로 할지 숙고가 필요하다.”**고 밝혔다. 백업 실행기·수집·저장·로그 아키텍처와 **복원 기술·절차의 선정은 분리**한다. 아래 구현 설명·명령은 현재 코드의 동작 기록이지 고객 운영 복원안이나 실행 승인서가 아니다. 코드는 여전히 PUT을 수행할 수 있으므로 실제 환경에서 가볍게 시험하지 않는다.

**UI 호스팅은 별도 확정:** 비교/복원 UI는 App Service를 사용하고 백업 실행기와 동일 App Service Plan을 이용한다. 10:24 KST 추가 요구에 따라 TreeGrid는 동일 Green, 차이는 Red/Orange/Yellow, 미확인은 중립 색으로 구분한다. [UI 요구·호스팅](comparison-ui.md)을 따른다.

**예시 프리뷰·실환경 LAB·일반 운영을 구분한다.** 예시 프리뷰의 복원은 브라우저 데이터만 바꾼다. 별도 `--live-config` LAB 콘솔은 실제 ARM에 연결하며 서버의 완료 표식·SHA 검증·계획·티켓·사유·대상명 확인을 사용한다. 현재/백업이 프로비저닝 중이거나 조회·무결성이 미확인이면 실행하지 않는다.

LAB 실행은 **소유 RG/비연결 실험 자원 → 10분 유효 계획과 현재 fingerprint → 일회 승인 → 현재 형상/부재의 안전 백업 → 원본 readback·완료 표식·로그 확인 → 적용 직전 상태/API/만료 재확인 → PUT → 전체 검토 프로파일 비교·영속 완료 기록** 순서다. 신규 대상이 없으면 원본 현재 형상과 대상 부재를, 원본도 없으면 부재 기록만 보관한다. 부재 기록을 존재하는 형상 백업으로 표현하지 않는다.

안전 백업 원천은 **설정과 화면에 명시**한다. 기본은 사설 Blob이며 PC 검증은 정책을 완화하지 않고 로컬 디스크 모드를 선택했다. 디스크 동작이 Blob 접속 검증을 대신하는 것은 아니다. 같은 RG의 사설 러너 검증과 결과는 [검증 기록](validation.md)에 분리한다.

실환경 콘솔은 기존 `build_plan`·`apply_plan`의 검토한 투영·검증을 재사용하되 서버 정책을 추가한다. **기존 CLI에는 자동 안전 백업·새 모드 옵션을 추가하지 않았다.** `--allow-existing`의 옛 동작을 콘솔 승인과 동일하다고 해석하지 않는다.

lease/file lock과 사전 GET은 Portal·외부 쓰기 실행자를 원자적으로 잠그지 못한다. 연결·RBAC·진단·참조 매핑·비밀·데이터 평면과 일반 운영 경합은 여전히 별도 검증 대상이다. 지원하지 않는 유형에는 범용 JSON PUT을 제공하지 않는다.

우선 다음 시나리오를 구분해 요구와 수용 기준을 정한다. 이 표는 검토 틀이며 구현 방식을 선정한 결과는 아니다.

| 시나리오 | 먼저 정할 사항 |
| --- | --- |
| 기존 자원의 설정 원복 | 백업 이후 정상 변경과 충돌할 때 무엇을 유지·되돌릴지 |
| 삭제된 자원 재생성 | 의존 자원·권한 주체·비밀값·재할당 식별자와 데이터 평면 복구의 경계 |
| 별도 환경으로 복제 | 이름·주소·참조·리전/구독·권한 매핑과 공유 자원 재사용 여부 |

그다음 REST 유형별 적용과 선언적 배포 등 후보를 비교하고, 의존 순서·변경 차이·승인·중간 실패와 재개·사후 검증을 설계한다. **현재 adapter 방식·hash 승인만으로 충분하다고 미리 확정하지 않는다.** NSG/Route Table에 대한 기존 코드도 이 검토 결과에 따라 유지·대체·확대할 수 있다.

백업은 원본·실제 수집 API·시각·범위·명세를 보존한다. 위 LAB의 구현·실험은 [검증 기록](validation.md)에 있으며, 일반 운영 복원 설계·적합성 검증은 아직 완료하지 않았다.

## 검토안 — 신규 생성과 업데이트를 명시적으로 분리

사용자는 2026-10-31 08:29 KST에 **“신규 생성과 업데이트를 구분하면 어떨까?”**라고 제안했다. **Create-only와 Update-only를 복원 계획의 안전 정책으로 나누는 방안**을 검토한다. 기존 자원을 실수로 덮어쓰거나, 변경만 의도했는데 없어진 자원을 새로 만드는 상황을 구분하려는 목적이다. 아직 코드에 적용하거나 운영 방식으로 확정한 것은 아니다.

≈ ARM What-if의 `Create`·`Modify`·`NoChange`를 미리 보고 승인하는 접근 — 단 이 모드는 미리보기 결과를 넘어 허용할 작업을 제한하려는 자체 설계다. AWS CloudFormation ChangeSet의 `CREATE`/`UPDATE` 구분과도 가깝지만, AWS의 이 구분은 스택 단위이고 여기서는 개별 target 자원을 기준으로 검토한다. (근거: [ARM What-if][modes-what-if], [AWS ChangeSet][modes-aws])

### 모드별 전제와 금지 동작

| 검토 모드 | 대상이 없을 때 | 대상이 있을 때 | 주요 검토 항목 |
| --- | --- | --- | --- |
| **Create-only** | 신규 생성 계획 검토 | 중단; Update로 자동 전환하지 않음 | 이름·구독/RG·참조·필수값·의존 자원·권한/비밀 재연결 |
| **Update-only** | 중단; Create로 자동 전환하지 않음 | 현재값과 복원 목표의 차이를 승인 후 적용 | 변경할 속성·보존할 설정·불변 속성·현재 운영과 충돌·중단 영향 |

위 표는 설계 제안이다. 기존 시나리오와의 관계는 다음과 같다.

- 삭제된 자원 재생성은 원래 ID를 target으로 하는 Create 후보.
- 별도 환경 복제는 새 target과 명시적 참조/주소 매핑을 가진 Create 후보.
- 기존 자원 설정 원복은 Update 후보.
- 불변 속성 변경이나 삭제 후 재생성이 필요하면 일반 Update에 숨기지 않고 별도 재생성 계획·승인으로 분리.
- 동일 설정이면 `NoChange`로 기록하고 쓰기 호출을 생략하는 방향을 검토.

### API 메서드와 실행 모드를 혼동하지 않는다

**Create=PUT, Update=PATCH라고 단순 대응시키지 않는다.** NSG의 공식 API도 동일한 PUT으로 생성 또는 수정을 수행한다. 따라서 호출할 메서드는 유형별 API 계약에 따라 선택하고, Create-only/Update-only는 솔루션의 계획·검사·승인 정책으로 별도 표현해야 한다. (근거: [NSG Create Or Update][modes-nsg])

“없으면 만들고 있으면 수정”하는 **암묵적 upsert를 복원의 기본값으로 삼지 않는 방향**을 권고한다. 다만 모드 이름이나 사전 GET만으로 서버 측 경합 방지를 보장하지는 못한다.

### 공통 계획·실행 경로

다음은 구현 전 검토할 자체 workflow다.

1. **사용자가 모드를 선택:** target의 존재 여부에 따라 실행기가 모드를 자동 전환하지 않는다.
2. **RP REST로 현재 상태 확인:** ARG만으로 존재를 판정하지 않는다. 401/403·연결 실패는 부재가 아니라 오류다. 404도 대상·권한·부모 RG와 provider 오류 의미를 확인하고 “생성 가능”으로 기계적으로 처리하지 않는다.
3. **복원 계획 생성:** 모드·source run/hash·target·API 버전·현재 상태·desired state·변경 목록·의존성·제외 항목·위험을 기록한다. 현재 계획 schema에 이 필드가 모두 구현돼 있다는 뜻은 아니다.
4. **Update의 범위 합의:** 백업 전체 상태로 원복할지, 선택한 속성만 되돌릴지 명시한다. 원하지 않은 정상 변경을 보존할 규칙과 배열/규칙 삭제의 의미도 유형별로 정한다.
5. **적용 직전 재확인:** 승인 이후 현재 상태가 변했거나 target의 존재/부재 전제가 달라지면 계획을 무효화하고 다시 검토한다.
6. **유형별 쓰기·사후 검증:** 허용된 작업만 수행하고 실제 설정·의존 관계·기능을 확인한다. 일부 실패와 재개·사전 상태 보관은 별도 설계한다.

**경합은 별도 문제다.** Create 확인 뒤 다른 실행자가 같은 target을 생성하거나, Update 확인 뒤 target이 삭제될 수 있다. RP가 해당 작업에서 조건부 쓰기·ETag 등을 지원하는지 유형별로 확인해 사용하고, 지원하지 않으면 클라이언트 사전 확인을 원자적 보장으로 과장하지 않는다. 앱 내부 lease는 같은 lock을 쓰는 작업만 조정하므로 Portal·다른 배포 도구의 변경까지 차단하지 않는다. 강한 안전 조건을 보장하지 못하는 유형의 자동 실행 허용 범위는 미결 사항이다. (설계상 위험 분석·검증 필요)

**Update도 “백업에서 몇 필드를 빼면 보존된다”는 뜻이 아니다.** ARM Incremental 재배포는 자원 속성의 부분 수정이 아니며 생략한 값이 기본값으로 재설정될 수 있다. REST도 해당 유형의 PUT/PATCH 계약을 대조해 payload를 만들어야 한다. NSG 규칙처럼 배열인 설정은 추가·변경·삭제 의도를 명시한다. (근거: [ARM 배포 모드][modes-deployment]; REST 세부 동작은 유형별 검증 필요)

### 현재 코드와의 차이

현재 `restore-apply`의 기본값은 기존 target을 거부하지만, `--allow-existing`을 주면 target이 **있어도 없어도** PUT할 수 있다. 이는 **엄격한 Update-only 모드가 아니다.** 계획의 명시적 mode·현재 상태 바인딩·속성 차이 승인·조건부 쓰기·Create/Update 각각의 회귀 시험은 아직 구현하지 않았다. 현재 코드의 제약을 이 설계안의 안전성 보장으로 대신하지 않는다. (근거: [현재 apply_plan](../src/armbackup/restore.py))

**다음 결정:** 두 모드를 복원 설계의 기본 축으로 삼을지, Update의 기본 복원 범위를 어떻게 둘지, 어떤 유형에서 자동 실행을 허용할지 검토한다. 이번 변경은 공식 공개 동작을 2026-10-31 확인해 문서에 반영한 것이며 코드·CLI·Azure 설정은 바꾸지 않았다.

[modes-what-if]: https://learn.microsoft.com/azure/azure-resource-manager/templates/deploy-what-if
[modes-aws]: https://docs.aws.amazon.com/AWSCloudFormation/latest/APIReference/API_CreateChangeSet.html
[modes-nsg]: https://learn.microsoft.com/rest/api/virtualnetwork/network-security-groups/create-or-update
[modes-deployment]: https://learn.microsoft.com/azure/azure-resource-manager/templates/deployment-modes

## 지원 범위

| 유형 | 복원 | 하지 않는 것 |
| --- | --- | --- |
| NSG | 사용자 securityRules·tags·location·수집된 flushConnection | 기본 규칙 재생성, NIC/subnet attachment, flow logs, RBAC·진단 설정 복원 |
| Route Table | routes·tags·location·수집된 disableBgpRoutePropagation | subnet 연결·효과적 라우트·BGP 상태·RBAC·진단 설정 복원 |
| 나머지 유형 | 원본 수집만 | 범용 변환·배포 |

보완 수집된 collection은 원본으로 남지만 이 버전의 복원기가 자동으로 적용하지 않는다. “NSG 규칙 복원”은 “해당 네트워크 전체 복구”와 다르다. (근거: [명시적 adapter](../src/armbackup/restore.py), [NSG API](https://learn.microsoft.com/rest/api/virtualnetwork/network-security-groups/create-or-update))

## 계획 생성

복원 전용 앱/개발 신원을 준비한다. `restore-plan`은 Blob 읽기와 DCR 사전 검사 외에 Azure 쓰기를 하지 않는다. `COMPLETE.json`과 manifest·snapshot hash를 모두 대조한다. 이 hash는 내용 무결성 확인이지 전자서명이나 변경 승인 시스템을 대체하지 않는다.

다음의 대문자 자리표시자를 실제 값으로 바꾼다. `RUN_ID`는 manifest의 run ID다.

```powershell
.\.venv\Scripts\python.exe -m armbackup --config restore.local.json restore-plan `
  --run-id RUN_ID `
  --resource-id "/subscriptions/SOURCE_SUB/resourceGroups/SOURCE_RG/providers/Microsoft.Network/networkSecurityGroups/SOURCE_NSG" `
  --target-resource-id "/subscriptions/TARGET_SUB/resourceGroups/TARGET_RG/providers/Microsoft.Network/networkSecurityGroups/TARGET_NSG" `
  --api-version "2024-05-01" `
  --output restore-plan.local.json
```

`restore.local.json`은 전체 Config 형식을 따르되 **복원 신원**과 target에 필요한 권한을 지정한다. 수집 managed identity에 write 권한을 더하지 않는다. 출력 계획은 자원 구성값을 포함하므로 안전하게 보관하며 기본적으로 기존 파일을 덮어쓰지 않는다.

복제 시 ASG 등 참조 resource ID가 있다면 모든 참조에 대한 명시적 map을 `--reference-map references.local.json`으로 제공한다. 원본 참조를 그대로 사용할 의도여도 identity map을 명시한다. 이 버전은 주소 대역·이름·리전·네트워크 주소를 자동 재설계하지 않는다. target RG·참조 자원·권한·용량은 먼저 준비한다.

## 승인·실행

계획의 target·API·사용자 규칙·라우트·외부 참조를 검토하고 실제 필요 범위와 비교한다. 콘솔이 출력한 `approvalSha256`을 승인 기록에 연결한다.

```powershell
.\.venv\Scripts\python.exe -m armbackup --config restore.local.json restore-apply `
  --plan restore-plan.local.json --confirm-sha256 APPROVED_HASH
```

기존 target이 있으면 기본적으로 거부한다. **기존 설정 덮어쓰기의 영향을 검토·승인한 경우만** `--allow-existing`을 추가한다. 리소스 DELETE는 수행하지 않는다. PUT 뒤 GET으로 provisioning 상태를 최대 약 15분 동안 확인하고 요청한 설정을 비교한다. timeout이면 실제 상태가 진행 중일 수 있으므로 즉시 재시도하지 말고 확인한다.

실제 API 호출·네트워크 연결·서비스 동작의 검증은 운영자가 수행한다. 로그 수신 장애가 배포 후 발생하면 명령은 실패해도 target 변경은 이미 일어났을 수 있다. **자동 rollback이나 “오류니까 변경되지 않았다”는 가정은 금지**한다.

## API 버전 변경

현재 구현은 snapshot의 `captureApiVersion`과 계획의 API가 **같을 때만** 복원을 허용한다. 다른 버전은 차단한다. unknown future property·미수집 규칙 배열도 조용히 버리지 않는다. 지원한 버전이라도 서비스 수명주기·SKU·quota·policy 제한으로 배포 실패가 가능하다.

필요한 전환은 다음 절차로 추가 구현한다.

1. 원본을 유지하고 source schema/API → target API별 migration adapter를 만든다.
2. 필드명·자료형·열거값·필수값·기본값·중요 의미를 명시적으로 변환한다.
3. 과거 백업에 없던 값을 최신 기본값이나 현재 리소스에서 읽어 과거 값으로 날조하지 않는다.
4. 격리 target의 create·기존 자원 복구·clone 시험을 통과한 후 adapter와 지원 버전을 릴리스한다.

단순 `api-version` 문자열 교체나 범용 PUT은 이 절차의 대안이 아니다. (근거: [API 버전 고정·속성 차이](https://learn.microsoft.com/azure/azure-resource-manager/templates/best-practices#api-version))

대량 복구/복제 오케스트레이터·의존성 그래프·전체 롤백은 이 버전에 없다. 승인한 계획을 자원별로 적용하는 CLI까지만 구현했다.
