param workspaceName string
param appPrincipalId string

var logAnalyticsReaderRoleId = '73c42c96-874c-492b-b04d-ab87d138a893'

resource workspace 'Microsoft.OperationalInsights/workspaces@2026-03-01' existing = {
  name: workspaceName
}

resource table 'Microsoft.OperationalInsights/workspaces/tables@2025-07-01' = {
  parent: workspace
  name: 'ArmBackup_CL'
  properties: {
    plan: 'Analytics'
    retentionInDays: 30
    totalRetentionInDays: 30
    schema: {
      name: 'ArmBackup_CL'
      columns: [
        { name: 'TimeGenerated', type: 'datetime' }
        { name: 'RunId', type: 'string' }
        { name: 'Level', type: 'string' }
        { name: 'Event', type: 'string' }
        { name: 'ResourceId', type: 'string' }
        { name: 'Status', type: 'string' }
        { name: 'ErrorCode', type: 'string' }
        { name: 'Details', type: 'dynamic' }
      ]
    }
  }
}

resource reader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(workspace.id, appPrincipalId, logAnalyticsReaderRoleId)
  scope: workspace
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', logAnalyticsReaderRoleId)
    principalId: appPrincipalId
    principalType: 'ServicePrincipal'
  }
}

output workspaceGuid string = workspace.properties.customerId
