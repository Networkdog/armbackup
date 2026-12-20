targetScope = 'subscription'

param environmentName string = 'armbackup-krc-af0c'
param location string = 'koreacentral'
param sessionId string
param deployedBy string
param createdAt string = utcNow()
param subscriptionName string
param hostingResourceGroupName string = 'rg-copilot-hosting-krc'
param resourceGroupName string = 'rg-armbackup-krc-af0c'
param appServiceName string = 'app-armbackup-krc-af0c'
param appServicePlanName string = 'asp-copilot-hosting-krc'
param storageAccountName string = 'starmbackupkrcaf0c'
param deploymentIdentityName string = 'id-armbackup-actions-af0c'
param privateEndpointName string = 'pe-armbackup-blob-af0c'
param dcrName string = 'dcr-armbackup-af0c'
param sharedResourceGroupName string = 'rg-copilot-shared-krc'
param sharedVirtualNetworkName string = 'vnet-copilot-shared-krc'
param sharedWorkspaceName string = 'law-copilot-shared-krc'
param appServiceSubnetName string = 'snet-appservice-hosting'
param appServiceSubnetPrefix string = '10.240.2.0/24'
param privateEndpointSubnetName string = 'snet-private-endpoints'
param backupContainerName string = 'armbackup'
param githubSubject string = 'repo:Networkdog@35480494/armbackup@1440352226:ref:refs/heads/main'
param localAuthUsername string

@secure()
param localAuthPasswordHash string

var tags = {
  'app-onboard-skill': 'true'
  'app-onboard-session-id': sessionId
  'created-at': createdAt
  environment: environmentName
  'deployed-by': deployedBy
  'managed-by': 'copilot-local'
}
var hostingTags = union(tags, {
  'work-item': 'shared-hosting'
  lifecycle: 'shared'
  'deletion-policy': 'never'
})
var appTags = union(tags, {
  'work-item': 'armbackup'
  lifecycle: 'persistent'
  'deletion-policy': 'never'
})
var foundationTags = union(tags, {
  'work-item': 'shared-foundation'
  lifecycle: 'shared'
  'deletion-policy': 'never'
})
var sharedVirtualNetworkId = resourceId(subscription().subscriptionId, sharedResourceGroupName, 'Microsoft.Network/virtualNetworks', sharedVirtualNetworkName)
var privateEndpointSubnetId = '${sharedVirtualNetworkId}/subnets/${privateEndpointSubnetName}'
var workspaceResourceId = resourceId(subscription().subscriptionId, sharedResourceGroupName, 'Microsoft.OperationalInsights/workspaces', sharedWorkspaceName)

resource hostingRg 'Microsoft.Resources/resourceGroups@2023-07-01' = {
  name: hostingResourceGroupName
  location: location
  tags: hostingTags
}

resource rg 'Microsoft.Resources/resourceGroups@2023-07-01' = {
  name: resourceGroupName
  location: location
  tags: appTags
}

module sharedNetwork './modules/shared-network.bicep' = {
  name: 'armbackup-shared-network'
  scope: resourceGroup(sharedResourceGroupName)
  params: {
    location: location
    virtualNetworkName: sharedVirtualNetworkName
    subnetName: appServiceSubnetName
    subnetPrefix: appServiceSubnetPrefix
    tags: foundationTags
  }
}

module privateDns './modules/private-dns.bicep' = {
  name: 'hosting-private-dns'
  scope: hostingRg
  params: {
    virtualNetworkId: sharedVirtualNetworkId
    virtualNetworkName: sharedVirtualNetworkName
    tags: hostingTags
  }
}

module appServicePlan './modules/app-service-plan.bicep' = {
  name: 'shared-app-service-plan'
  scope: hostingRg
  params: {
    location: location
    appServicePlanName: appServicePlanName
    tags: hostingTags
  }
}

module storage './modules/hosting-storage.bicep' = {
  name: 'armbackup-storage'
  scope: rg
  params: {
    location: location
    storageAccountName: storageAccountName
    tags: appTags
  }
}

module appService './modules/app-service.bicep' = {
  name: 'armbackup-app-service'
  scope: rg
  params: {
    location: location
    appServiceName: appServiceName
    appServicePlanId: appServicePlan.outputs.appServicePlanId
    vnetIntegrationSubnetId: sharedNetwork.outputs.subnetId
    tenantId: subscription().tenantId
    operatorObjectId: ''
    authMode: 'password'
    localAuthUsername: localAuthUsername
    localAuthPasswordHash: localAuthPasswordHash
    tags: appTags
  }
}

module privateEndpoint './modules/private-endpoint.bicep' = {
  name: 'armbackup-blob-private-endpoint'
  scope: rg
  params: {
    location: location
    privateEndpointName: privateEndpointName
    privateEndpointSubnetId: privateEndpointSubnetId
    privateDnsZoneId: privateDns.outputs.privateDnsZoneId
    storageAccountName: storage.outputs.storageName
    storageResourceGroupName: resourceGroupName
    tags: appTags
  }
}

module storageAccess './appservice/storage-setup.bicep' = {
  name: 'armbackup-storage-access'
  scope: rg
  params: {
    storageAccountName: storage.outputs.storageName
    containerName: backupContainerName
    principalId: appService.outputs.principalId
    assignRbac: true
    resourceScopedRbac: true
  }
}

module roleAssignments './modules/role-assignments.bicep' = {
  name: 'armbackup-runtime-control-plane-access'
  scope: subscription()
  params: {
    appPrincipalId: appService.outputs.principalId
  }
}

module sharedMonitoring './modules/shared-monitoring.bicep' = {
  name: 'armbackup-shared-monitoring'
  scope: resourceGroup(sharedResourceGroupName)
  params: {
    workspaceName: sharedWorkspaceName
    appPrincipalId: appService.outputs.principalId
  }
}

module appMonitoring './modules/hosting-monitoring.bicep' = {
  name: 'armbackup-log-ingestion'
  scope: rg
  params: {
    location: location
    dcrName: dcrName
    workspaceResourceId: workspaceResourceId
    appPrincipalId: appService.outputs.principalId
    tags: appTags
  }
  dependsOn: [
    sharedMonitoring
  ]
}

module githubDeployment './modules/github-deployment.bicep' = {
  name: 'armbackup-github-deployment'
  scope: rg
  params: {
    location: location
    identityName: deploymentIdentityName
    appServiceName: appServiceName
    githubSubject: githubSubject
    tags: appTags
  }
  dependsOn: [
    appService
  ]
}

output appResourceGroupName string = rg.name
output sharedHostingResourceGroupName string = hostingRg.name
output webAppName string = appServiceName
output deploymentClientId string = githubDeployment.outputs.clientId
output deploymentPrincipalId string = githubDeployment.outputs.principalId
output runtimePrincipalId string = appService.outputs.principalId
output deployConfig object = {
  console: {
    workspace_name: 'Configuration Vault'
    subscription_name: subscriptionName
    workspace_guid: sharedMonitoring.outputs.workspaceGuid
    inventory_scope: 'subscription'
    archive_mode: 'blob'
    restore_enabled: true
    activity_days: 2
  }
  capture: {
    subscriptions: [
      subscription().subscriptionId
    ]
    resource_groups: [
      rg.name
    ]
    discovery_tables: [
      'Resources'
    ]
    exclude_types: []
    api_versions: {
      'microsoft.network/networksecuritygroups': '2024-05-01'
      'microsoft.network/routetables': '2024-05-01'
      'microsoft.network/virtualnetworks': '2024-05-01'
    }
    collections: {}
    workers: 3
    retries: 4
    timeout_seconds: 60
    credential: 'managed_identity'
    storage: {
      account_url: storage.outputs.accountUrl
      container: backupContainerName
      prefix: 'armbackup'
      require_private_endpoint: true
    }
    logging: {
      workspace_resource_id: workspaceResourceId
      dcr_resource_id: appMonitoring.outputs.dcrResourceId
      endpoint: appMonitoring.outputs.endpoint
      rule_id: appMonitoring.outputs.ruleId
      stream: 'Custom-ArmBackup'
    }
  }
}
