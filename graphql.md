# Run GraphQL test

```bash
# GH_TOKEN=
# ADO_PAT=
source .env
export GH_TOKEN
GH_ORG='kpn-tech'
GH_REPO='Scheduler-copy'
ADO_PROJECT=Nena
ADO_REPO=Scheduler
ADO_SOURCE_URL="$ADO_ORG_URL/$ADO_PROJECT/_git/$ADO_REPO"
```

```bash
gh api graphql \
-f query='query($login:String!){organization(login:$login){id}}' \
-f login="$GH_ORG"
```
OWNER_ID=

```bash
gh api graphql \
-f query='mutation($name:String!,$ownerId:ID!){createMigrationSource(input:{name:$name,url:"https://dev.azure.com"
,ownerId:$ownerId,type:AZURE_DEVOPS}){migrationSource{id}}}' \
-f name='ado-cap-debug' \
-f ownerId="$OWNER_ID"
```
SOURCE_ID=MS_kgDaACQ0YWU3NGFjNi04MTc0LTQyMjUtYjRlMC1mMjQ2NjBiZDE4MGQ

```bash
gh api graphql \
  -f query='mutation($sourceId:ID!,$ownerId:ID!,$sourceRepositoryUrl:URI!,$repositoryName:String!,$continueOnError:Boolean!,$accessToken:String!,$githubPat:String!,$targetRepoVisibility:String!){startRepositoryMigration(input:{sourceId:$sourceId,ownerId:$ownerId,sourceRepositoryUrl:$sourceRepositoryUrl,repositoryName:$repositoryName,continueOnError:$continueOnError,accessToken:$accessToken,githubPat:$githubPat,targetRepoVisibility:$targetRepoVisibility}){repositoryMigration{id}}}' \
  -f sourceId="$SOURCE_ID" \
  -f ownerId="$OWNER_ID" \
  -f sourceRepositoryUrl="$ADO_SOURCE_URL" \
  -f repositoryName="$GH_REPO" \
  -F continueOnError=true \
  -f accessToken="$ADO_PAT" \
  -f githubPat="$GH_TOKEN" \
  -f targetRepoVisibility='private'
```
ID=RM_kgDaACQ4NjljODIyOC1lZmQ1LTQ0YmItOWM1YS1jNGIwY2I3NjJiYzU

```bash
gh api graphql
  -f query='query($id:ID!){node(id:$id){... on Migration{id state failureReason migrationLogUrl}}}'
  -f id="$ID" 
```
