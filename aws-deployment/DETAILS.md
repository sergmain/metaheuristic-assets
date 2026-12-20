# aws-deployment

DAHF flows that prepare an AWS account for the MHDG-RG stacks and, next, shut those stacks down. One payload
(`payload/fn-aws`, Python + boto3) and one Function descriptor per flow, because a descriptor carries exactly one
Vault key.

The CloudFormation templates are not here: they live in doc-processing-angular `assemble/cloud-formation/` and reach
a flow as the text of an input Variable, or - `aws_deploy` deploy-stack - as the path of the template file on the
Processor's box (section C).

## Rules every Function here follows

- **State first.** Each step reads what is in the account and acts only on what is not yet done; a run that is
  repeated continues from where the account is. Errors are not used to find state, except CloudFormation's empty
  change set, which has no other marker.
- **`cache off`** on every process: a cached answer would describe the account as it was.
- **Production is explicit.** A run changes the account only when its `production` input is exactly `true`;
  otherwise it reads and reports.
- **Credentials stay in memory.** The Vault value comes over the Processor's loopback secret channel and becomes a
  boto3 session; it is never printed, written, or put in argv or env. The account's root user is refused.

## Region

The development account uses **`us-west-1`** (N. California), chosen 2026-12-04 for being closest to SF. Every
flow takes the region as an input; `mh-deploy-iam`, its template bucket and the `mhdg-rg-*` stacks must all be in
the same one. Moving to another region means deleting and recreating `mh-deploy-iam` and the template bucket.

Two consequences for the later stacks (not for `mh-deploy-iam`):

- **CloudFront VPC origins do not support AZ `usw1-az2`** in `us-west-1` (supported-regions table in
  https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/private-content-vpc-origins.html).
  `02-rg-network.yaml` picks its two AZs by position (`!Select [0|1, !GetAZs ""]`), and AZ names map to different
  AZ IDs in every account. If either subnet lands in `usw1-az2`, the private CloudFront -> internal ALB path of
  `05-rg-ui.yaml` fails. Before stack 02 is deployed: read the account's AZ IDs in `us-west-1`
  (`ec2 describe-availability-zones`, field `ZoneId`) and, if `usw1-az2` is among the two chosen, pin the subnets by
  AZ ID.
- **The CloudFront certificate stays in `us-east-1`.** `05-rg-ui.yaml` already requires `UiCertificateArn` to be an
  ACM certificate in `us-east-1` whatever the deployment region; the ALB's certificate is created in `us-west-1`.

## A. aws-prepare-env-1.0 (`source-codes/`)

Deploys `00-deploy-iam.yaml` as stack `mh-deploy-iam`, which creates:

| resource | name | purpose |
|---|---|---|
| IAM user | `mh-deployer` | no console, no access key; may only assume `mh-deploy` |
| IAM role | `mh-deploy` | runs CloudFormation on `mhdg-rg-*` stacks, only through `mh-cfn` |
| IAM role | `mh-cfn` | CloudFormation service role: the only principal that creates and deletes stack resources |
| S3 bucket | `mh-cfn-templates-<account>-<region>` | templates over the 51,200-byte TemplateBody limit |

**Vault entry `AWS_BOOTSTRAP_AUTH`** (management company's Vault): `AccessKeyId:SecretAccessKey` of an IAM user with
AdministratorAccess, or `AccessKeyId:SecretAccessKey:SessionToken` of temporary credentials. Temporary.

**Inputs:** `region`, `iamTemplate` (the file's text), `production?`. **Output:** `prepareReport` (JSON: caller,
stack state before and after, what the template declares, the change set's changes, the stack's outputs).

**Afterwards, by a person:**
1. Console: IAM - Users - `mh-deployer` - Security credentials - Create access key ("Application running outside
   AWS"). Put `AccessKeyId:SecretAccessKey` into the Vault as `AWS_DEPLOY_AUTH`.
2. Delete the bootstrap key in AWS (deactivate, then delete) and the `AWS_BOOTSTRAP_AUTH` Vault entry. Deleting
   only the Vault entry leaves the key valid. Temporary credentials expire on their own.

Deleting `mh-deploy-iam` later fails while `mh-deployer` has an access key the stack did not create: delete that key
first.

By hand, with a profile instead of the Vault:

    python payload/fn-aws/src/aws_prepare_env.py --profile <admin-profile> --region us-east-1 \
        --template <doc-processing-angular>/assemble/cloud-formation/00-deploy-iam.yaml [--execute]

## B. aws-shutdown-1.0 (`source-codes/`)

Shuts down deployment `<deployment>`: deletes `mhdg-rg-<deployment>-ui`, `-service`, `-database`, `-network`, in that
order, and checks what is left. `mhdg-rg-<deployment>-storage` (the evidence bucket under Object Lock) is never
deleted by this flow. One Function, `mh.asset.aws-shutdown-step_1.0` (Vault `AWS_DEPLOY_AUTH`), one Task per step,
chosen by meta `step`; the termination node `mh.asset.aws-shutdown-summary_1.0` (no Vault key) aggregates every
step's JSON report into the text Variable `shutdownSummary`.

| process | what it does when production | skips when |
|---|---|---|
| plan | reads every stack, what its deployed template leaves behind (Retain/Snapshot, with physical ids), the UI bucket, DeletionProtection | never - read-only |
| empty-ui-bucket | deletes every object version and delete marker of the UI bucket | ui stack absent, bucket empty |
| delete-ui, delete-service | delete the stack through `mh-cfn`, wait (55 min max) | stack absent |
| db-protection-off | stack update, previous template, DeletionProtection=false | stack absent, already false |
| delete-database, delete-network | as above; the cluster leaves its final snapshot | stack absent |
| verify | stacks gone; DELETE_SKIPPED only for the planned leftovers; leftovers checked by their service; tagged resources (Deployment=<name>, deployment region + us-east-1) classified kept/expected/unexpected | never - read-only |
| summary | one text: every step's result in run order, leftovers, anything unexpected, outcome | never |

**Inputs:** `region`, `deployment`, `deployRoleArn`, `cfnServiceRoleArn` (outputs of `mh-deploy-iam`),
`production?`. Each step assumes `deployRoleArn` for 3600 s and passes `cfnServiceRoleArn` as RoleARN on every stack
write - the deploy role allows stack writes only with it.

A stack in `DELETE_FAILED` is deleted once more; a stack busy with anything else (`*_IN_PROGRESS` other than a
deletion) stops the step. In 1.0 - 1.2 a failing step ends the run: every step after it is SKIPPED, the summary
included, and the failing step's own report is lost with it - MH keeps no output of a Task in ERROR (zero-spend EC
#16386, 2026-12-20: purge-leftovers wrote its report and exited 1, `purgeReport` stayed empty). aws-shutdown-1.3 runs
every step anyway - see B3.

## B2. aws-shutdown-zero-spend-1.0 (`source-codes/`) - zero spend (plan 073)

aws-shutdown-1.x stops a deployment and keeps paying for what the stacks' DeletionPolicy leaves (evidence bucket and
its KMS key, database KMS key, final cluster snapshot, dispatcher log group). This flow stops every charge: the same
Function with process meta `scope = "zero-spend"` deletes stack `storage` too and runs three more steps.

| process | what it does when production | skips when |
|---|---|---|
| plan | as in B, plus each left bucket's Object Lock mode, versions and delete markers | never - read-only |
| delete-single ... delete-network | as in B | stack absent |
| delete-storage | delete stack storage; its bucket and KMS key stay (Retain) | stack absent |
| purge-leftovers | for every resource the plan recorded and every tagged `Deployment=<name>` leftover of an earlier stopping run: bucket - delete every version and delete marker (BypassGovernanceRetention when Object Lock is on), then the bucket; log group - delete; cluster - delete its manual (final) snapshots; then KMS keys - schedule deletion, 7 days | absent, never created, key already PendingDeletion |
| billing-sweep | read-only: every billable kind in the region (EC2, EBS, EIPs, NAT, interface endpoints, load balancers, ECS with tasks, RDS, snapshots, ECR, secrets, customer KMS keys, log groups with data) and globally (CloudFront, Route 53, S3), split into the deployment's and the account's other ones; Cost Explorer's daily cost of the last 7 days | never |
| verify | as in B, and clean only when no stack, no unresolved leftover and nothing billable of the deployment is left | never - read-only |
| summary | as in B, plus purge results and "still charging" (the residual and every other billable resource) | never |

**What cannot reach zero:** an evidence bucket whose versions are under unexpired **COMPLIANCE** retention - no
principal, root included, deletes them before the retain-until date. It is reported as the residual with that date,
and the KMS keys of its stack are kept (they may encrypt it); everything else goes. A key scheduled for deletion is not
charged. Billable resources that are not the deployment's (the template bucket of `mh-deploy-iam`, ...) are reported,
never deleted.

**Permissions:** purge-leftovers and billing-sweep need what `00-deploy-iam.yaml` gained for plan 073 (statements
PurgeStackBuckets, PurgeDeploymentKeys, PurgeLogGroups, PurgeClusterSnapshots, ZeroSpendReads) - one aws-prepare-env
production run with `AWS_BOOTSTRAP_AUTH`. With an older `mh-deploy-iam` the flow still runs: a purge ends FAILED with
AccessDenied, and the sweep lists the kinds it may not read as unreadable, never as empty. Snapshot deletion and key
scheduling are limited to resources tagged `Application=MHDG-RG` - the clusters copy their tags to their final
snapshots (`CopyTagsToSnapshot: true`).

Cost Explorer bills each GetCostAndUsage request (one per run), and its numbers lag by about a day - a trend, not proof.

## B3. aws-shutdown-1.3 and aws-shutdown-zero-spend-1.1 (`source-codes/`) - a failed step doesn't stop the flow

The same steps as aws-shutdown-1.2 (B) and aws-shutdown-zero-spend-1.0 (B2). Every step process has meta
`on-failure = "collect"`: the step's failure - its own verdict, or an error raised while it runs (AWS refused, expired
credentials, a plan input that is a failed plan step's report) - goes into its report as `failed: true` and the
Function exits 0, so every later step still stops what it can and the summary is written. The summary names the
failed steps and the steps with no report at the top. The last process, `outcome`
(`mh.asset.aws-shutdown-summary_1.0` with meta `check = "failed"`, output `shutdownOutcome`), fails the ExecContext
(exit 1) only then, when any step failed or left no report; otherwise it writes one OK line. A SourceCode defect found
before a step starts (a missing meta, input, output or credential) still fails that step at once.

Both Functions are git `HEAD`-sourced, so `on-failure` and `check` are opt-in metas: the 1.0 - 1.2 flows keep their
behavior.

## C. aws-deploy-mh-single-1.2 (`source-codes/`)

Deploys `10-mh-single.yaml` as stack `mhdg-rg-<deployment>-single` - one MH dispatcher on Fargate with a public IP,
one Aurora PostgreSQL Serverless v2 writer, no load balancer - and checks it. One Function,
`mh.asset.aws-deploy-step_1.0` (Vault `AWS_DEPLOY_AUTH`), one Task per step, chosen by meta `step`; the summary node
is `mh.asset.aws-shutdown-summary_1.0`. Stopped with `aws-shutdown-1.2`, which deletes `-single` first.

| process | what it does when production | skips when |
|---|---|---|
| upload-jar | uploads the MH fat jar at `artifactPath` to the template bucket, `artifacts/<file name>`, sha256 as metadata | the object there has the same sha256 |
| deploy-single | change set through `mh-cfn`; parameters Deployment, JarBucket/JarKey from upload-jar's report, AllowedCidr = this box's public IP /32; a ROLLBACK_COMPLETE stack is deleted and created again | the change set is empty |
| check | GET `http://<task public IP>:8080/test-index` (IP of the in-use ENI carrying `TaskSecurityGroupId`) until 200, 900 s max | no stack output `CheckUrlTemplate` |
| summary | one text from the three reports | never |

**Inputs:** `region`, `deployment`, `deployRoleArn`, `cfnServiceRoleArn`, `templateBucket` (outputs of
`mh-deploy-iam`), `artifactPath` (path of the jar on the Processor's box), `production?`.

**The template is the Global Variable `aws_mh_single_template`, holding the PATH of `10-mh-single.yaml` on the
Processor's box** (one line), not its text. deploy-stack reads that file when its template input is one line naming
an existing file, and writes the path into its report as `templateFile`; a one-line value ending in
`.yaml`/`.yml`/`.json`/`.template` that names no file is refused. A template change therefore needs no new upload -
the next run reads the file as it is. Template text in the input still works as before.

**`10-mh-single.yaml` needs an account on the paid plan.** On a free-plan account RDS creates an Aurora cluster only
with express configuration; the first production run (2026-12-04, EC #16289) failed on `DbCluster` with "To use Aurora
clusters with free plan accounts you need to set WithExpressConfiguration. To remove all limitations, upgrade your
account plan." and the stack rolled back to ROLLBACK_COMPLETE (no cluster, no snapshot). The next run deletes such a
stack and creates it again by itself.

**On a free-plan account: `12-mh-single-rds.yaml`** (same stack name, same parameters, same outputs - the flow is
unchanged; since 2026-12-14 the Global Variable holds this path). It is `10-mh-single.yaml` with the database changed
from Aurora to one RDS for PostgreSQL instance - `db.t4g.micro`, 20 GB gp2, single-AZ, database `mh`, user `mh_admin`,
RDS-managed password - which the free plan covers. ⚠️ DeletionPolicy Delete: deleting the stack deletes the database and
its automated backups, no final snapshot (the deploy role can't delete DB snapshots, so one would stay and be billed).
To deploy another template, upload a Global Variable holding its path.

`11-mh-single-express.yaml` (Aurora express configuration, moved into the VPC by an init container) is not used: an
express cluster starts outside any VPC and takes only IAM tokens, CloudFormation can't create it in a VPC, and MH logs
in with a password.

**Why a create failed - deploy-stack's diagnostics.** A failed create rolls back, and the rollback deletes the ECS
cluster and the log group: the stopped-task reason and the MH log go with them. So deploy-stack polls the stack itself
(every 15 s, as the waiter did) and, while it is in progress, reads the STOPPED tasks of the stack's ECS services:
each one's stop code and reason, every container's exit code and reason, and the last 30 lines of its log streams. Up
to 5 tasks; they go into the report as `stoppedTasks` and onto the console. The failed stack events go onto the console
too, and a ROLLBACK_COMPLETE stack found before a run is reported (`previousFailures`) before it is deleted and created
again - a re-run of the Task resets its report, while the Dispatcher keeps the console of every attempt.

**Permissions:** the diagnostics need what `00-deploy-iam.yaml` gained on 2026-12-14 (statements
DeploymentDiagnosticsTasks: `ecs:ListTasks`, `ecs:DescribeTasks`; DeploymentDiagnosticsLogs: `logs:DescribeLogStreams`,
`logs:GetLogEvents` on `/mhdg-rg/*`) - one aws-prepare-env production run with `AWS_BOOTSTRAP_AUTH`. With an older
`mh-deploy-iam` the deployment runs as before and the console says once that stopped tasks are not readable.

The first production run of `12-mh-single-rds.yaml` (2026-12-14, EC #16362) failed on `Service`: "ECS Deployment Circuit
Breaker was triggered" - the MH task kept stopping; why was not readable then, which is what the diagnostics are for.

## D. People through IAM Identity Center (plan 079, Phase 19)

On AWS, people sign in to MH through IAM Identity Center as a SAML 2.0 identity provider; MH is the service provider
(module `mh-3a-sso`, unchanged for Identity Center). Nothing of this is a flow yet: the steps are a person's, in the
customer's account.

**1. The kind of Identity Center instance - check it first.** A customer managed SAML 2.0 application needs an
**organization instance**. AWS's comparison of the two kinds lists "SAML 2.0 customer managed applications": Yes for
an organization instance, No for an account instance
(https://docs.aws.amazon.com/singlesignon/latest/userguide/identity-center-instances.html; checked 2026-12-15). An
organization instance is the one enabled in the AWS Organizations management account. A check derived from that (not
an AWS-documented command for the purpose):

    aws sso-admin list-instances                  # OwnerAccountId of the instance
    aws organizations describe-organization       # MasterAccountId of the organization

Equal: an organization instance - go on. Different, or the account is in no organization: an account instance, which
cannot hold MH's application - the customer needs an organization instance (or another SAML 2.0 identity provider).

**2. The application, in the Identity Center console** (customer managed application, SAML 2.0 - AWS's steps:
https://docs.aws.amazon.com/singlesignon/latest/userguide/customermanagedapps-saml2-setup.html):

| setting | value |
|---|---|
| application ACS URL | `<MH base URL>/login/saml2/sso/<provider id>` |
| application SAML audience (entity ID) | `<MH base URL>/saml2/service-provider-metadata/<provider id>` |
| attribute mapping `Subject` | `${user:email}`, format `emailAddress` - MH keys accounts by e-mail |
| attribute mapping `groups` | `${user:groups}` - Identity Store group IDs, not the groups' names |
| assigned users / groups | the people who may sign in to MH |

`<provider id>` is MH's `MH_SSO_PROVIDER.ID` of this provider: on an empty MH database the bootstrap stores its
providers as 1, 2, ... in key order; otherwise read it from `GET /rest/v1/dispatcher/sso/providers` or the
`SSO_BOOTSTRAPPED` audit line (`provider=<id>`) and correct the application if it differs. Download the application's
Identity Center SAML metadata file - MH's input.

**3. The provider in MH.** Either at the first start, by the bootstrap - `SPRING_APPLICATION_JSON` of the Dispatcher's
task only:

    {"mh":{"3a":{"bootstrap":{"sso":{"providers":{"identity-center":{
      "metadata":"<base64 of the metadata file>","display-name":"<shown on MH's sign-in page>",
      "allowed-domains":"<the e-mail domains of the customer's people>",
      "groups":[{"value":"<Identity Store group ID>","company":"1","roles":"ROLE_MAIN_ADMIN"}]}}}}},
     "cors-allowed-origins":["<the UI's origin>"]}}

- or later on MH's management pages (Dispatcher - Single sign-on, the management company's admins): add the provider
  from the metadata file, then map groups. A group's ID: `aws identitystore list-groups --identity-store-id <id>`
  (field `GroupId`), or - easier - let a person of the group try to sign in: the refused sign-in puts the IDs of their
  groups on the mappings page, to pick from.

The group mapped to company 1 with `ROLE_MAIN_ADMIN` is the management company's admins - with SSO only, the people
who manage MH. Other groups map to customer companies (`ROLE_ADMIN`, `ROLE_MANAGER`, `ROLE_OPERATOR`, `ROLE_DATA`).

**Notes.**
- If the metadata says `WantAuthnRequestsSigned="true"`, MH still sends unsigned AuthnRequests and logs
  `01.792.030`: MH holds no signing key of a service provider; the assertions are signed by Identity Center.
- Unsigned AuthnRequests are the decision (2026-12-17), and Identity Center doesn't need more: AWS states that IAM
  Identity Center does not validate signatures of incoming SAML authentication requests
  (https://docs.aws.amazon.com/singlesignon/latest/userguide/customermanagedapps-saml2-oauth2.html; checked
  2026-12-17). Keycloak, which can demand signed requests, is for developing and testing the SPI locally only.
- `ROLE_MAIN_ADMIN` stays grantable to a group of company 1 (decision 2026-12-17): who is in that group is the
  customer's own configuration, run by its staff.
- ❓ Whether Identity Center accepts an `http://` ACS URL (the single stack serves plain HTTP on port 8080) is not
  stated on AWS's pages (checked 2026-12-17) - seen at the console step.
- ⚠️ Open (plan 079): a sign-in started on MH's page relies on a session cookie that the identity provider's POST back
  must carry; MH's cookie has no `SameSite` attribute, and a cross-site POST from Identity Center may arrive without it
  - then the sign-in is refused as not matching the sent request. A sign-in started from the AWS access portal has no
  sent request to match. To be settled at the first deployment (plan 079, Phase 24).

## E. MH with AWS-only 3A (plan 079, Phase 24): `13-mh-single-aws-3a.yaml`

`12-mh-single-rds.yaml` running the AWS jar (`apps/metaheuristic-aws`, `metaheuristic-aws-<version>.jar`): password
sign-in off, people through Identity Center (section D), machines with their IAM role, the 3A audit as one JSON line per
event in the stack's log group (filter `{ $.category = "mh.audit" }`). The jar holds no credential - its build checks
that (Phase 23). Same stack name, network, database and outputs as 12, plus `IamServerId`, `AuditLogFilter`,
`AcsUrlTemplate`.

**Deployed by `aws-deploy-mh-single-1.3`** (`source-codes/`): 1.2 with one optional input, `stackParameters` - a JSON
object of the stack's other parameters, passed to deploy-stack. Upload the Global Variable `aws_mh_single_template`
holding the path of `13-mh-single-aws-3a.yaml` on the Processor's box, and launch with `artifactPath` = the path of the
AWS jar and, for example:

    stackParameters = {"ProcessorRoleArn": "arn:aws:iam::<account>:role/<Processors' task role>",
                       "AdminRoleArn": "arn:aws:iam::<account>:role/<the admins' role>",
                       "SsoMetadataParameter": "/mhdg-rg/<deployment>/sso-metadata",
                       "SsoAllowedDomains": "<the e-mail domains of the people>",
                       "SsoAdminGroupId": "<Identity Store group ID of MH's admins>"}

Every one is optional; what is not given is not bootstrapped (the management pages, or the API signed with the admin
role, add it later). What they become in MH - environment variables of the task, Spring's relaxed binding of
`mh.3a.bootstrap.*` (checked by starting the AWS jar with exactly those variables, 2026-12-15):

| parameter | MH | value |
|---|---|---|
| `ProcessorRoleArn` | `mh.3a.bootstrap.iam.roles.processor` | company 1, `ROLE_SERVER_REST_ACCESS, ROLE_ASSET_REST_ACCESS` |
| `AdminRoleArn` | `mh.3a.bootstrap.iam.roles.admin` | company 1, `ROLE_MAIN_ADMIN` - break-glass, no password |
| `IamServerId` | `mh.3a.iam.server-id` | empty: `http://mhdg-rg-<deployment>-single` (stack output `IamServerId`) |
| `SsoMetadataParameter` | `mh.3a.bootstrap.sso.providers.identitycenter.metadata` | the SSM parameter's value |
| `SsoDisplayName`, `SsoAllowedDomains` | `...identitycenter.display-name`, `.allowed-domains` | |
| `SsoAdminGroupId` | `...identitycenter.groups.admins` | company 1, `ROLE_MAIN_ADMIN` |

**The Identity Center metadata goes into SSM first** - base64 of the metadata file is larger than a CloudFormation
parameter may be (4096 bytes); the task's execution role reads the SSM parameter into the container:

    aws ssm put-parameter --name /mhdg-rg/<deployment>/sso-metadata --type String --tier Advanced \
        --value "$(base64 -w0 <the application's metadata file>)"

(Advanced tier: up to 8 KB, billed monthly per parameter.) The application's ACS URL is the stack output
`AcsUrlTemplate` with MH's address and provider id 1 on an empty database (section D, step 2).

**The server ID.** A machine signs `X-MH-Server-ID` = the Dispatcher's URL as its lookup names it, and the Dispatcher
accepts only its own `mh.3a.iam.server-id`. The single stack's task gets a new public IP with every task, so the default
is a name, not an address: a client sets the stack output `IamServerId` whatever address it calls. A deployment behind
a fixed address sets `IamServerId` to that address and the Processors' lookups name it.

**Acceptance (plan 079, Phase 24) - on AWS, a person's:** a request signed with the mapped role gets 200 from a
protected endpoint, an unsigned one 401; a person assigned to the Identity Center application signs in through the
access portal and lands in the UI signed in. Locally (H2, 2026-12-15) the AWS jar started with only deployment values,
answered `/test-index`, refused Basic (401) and an IAM request for a non-STS host (401), and wrote the bootstrap and
refusal events as JSON lines.

**First deployment on AWS (2026-12-17, EC #16369, production, no `stackParameters`):** upload-jar 06:39-06:41 (local
time), deploy-stack 06:41-06:53 - `mhdg-rg-dev-single` CREATE_COMPLETE, no stopped tasks - check 200 from
`http://52.53.7.81:8080/test-index` at the first attempt. The synthetic run before it (EC #16368) was clean. The same
11 checks as locally, run from the deploying box against the task's address, passed 11 of 11: Basic refused (401) on
the management, user and Processor APIs, the sign-in page `{"providers":[],"passwordSignIn":false}` (nothing
bootstrapped), an IAM request for a non-STS host 401 `MH-AWS-IAM`, no credential 401. Still open for the acceptance: a
request signed with a mapped role (`ProcessorRoleArn`/`AdminRoleArn`) and a person's sign-in through the access
portal - a deployment with `stackParameters`.

**The signed-role check: `aws-check-mh-single-iam-1.0`** (`source-codes/`; step `iam-check` of
`mh.asset.aws-deploy-step`). On a running `-single` stack of 13: GET `http://<task public IP>:8080` + meta
`iam-check-path` (`/rest/v1/dispatcher/iam/mappings`) twice - without a credential (expected 401) and with
`Authorization: MH-AWS-IAM <base64 JSON>` of an STS `GetCallerIdentity` signed with the step's session, the deploy
role, `X-MH-Server-ID` = stack output `IamServerId` among the signed headers (expected 200) - the request MH's Processor
builds (`IamDispatcherCredentialProvider`), here with botocore's SigV4. The deploy role must be mapped: deploy with
`stackParameters = {"AdminRoleArn": "<deployRoleArn>"}` (company 1, `ROLE_MAIN_ADMIN` - the mapping path is the IAM
management API). Inputs: `region`, `deployment`, `deployRoleArn`, `cfnServiceRoleArn`, `production?`; changes nothing in
the account; synthetic signs and sends nothing (an accepted request makes MH record the role's external account). A
test rebuilds the SigV4 signature from the JSON as the Dispatcher forwards it (Host set by its HTTP client) and
compares it with the header's.

**Signed-role acceptance on AWS - passed (2026-12-17).** Redeploy with `stackParameters = {"AdminRoleArn":
"arn:aws:iam::100249572723:role/mh-deploy"}` (EC #16372; its first attempt rolled back on the `roles[]` gap below, the
flow's retry deployed the fixed template): UPDATE_COMPLETE, new task 54.215.59.237, `/test-index` 200. Then EC #16373
(`aws-check-mh-single-iam-1.0`, production; synthetic EC #16371 before it): as
`assumed-role/mh-deploy/mh-deploy-iam-check`, GET `/rest/v1/dispatcher/iam/mappings` unsigned 401, signed 200 with
`[{"id":1,"roleArn":"arn:aws:iam::100249572723:role/mh-deploy","companyUniqueId":1,"roles":"ROLE_MAIN_ADMIN"}]` - the
bootstrapped mapping, read through the API it authorizes. The 11 checks against the new task: 11 of 11. ⚠️ On this dev
stack the deploy role is MH's management admin; a deployment for anybody else maps its own admin role instead.

**No gap in `roles[]` (fixed 2026-12-17, doc-processing-angular 81ef5e3dc).** `AdminRoleArn` alone used to set
`roles[1]` with no `roles[0]`; Spring doesn't bind a list with a gap, so the Dispatcher failed at startup ('Failed to
bind properties under mh.3a.bootstrap.iam.roles') and the stack update rolled back (EC #16372). Now `AdminRoleArn` takes
`roles[0]` when `ProcessorRoleArn` is empty; checked by starting the AWS jar with each form.
Superseded the same day: the bootstrap's entries are named, not numbered (MH plan-079; template 13 sets
`..._IAM_ROLES_PROCESSOR_*`, `..._IAM_ROLES_ADMIN_*`, `..._GROUPS_ADMINS_*`), so any one may be left out.

**Identity Center stays off on this account (decision 2026-12-17).** An organization instance - the one a customer
managed SAML 2.0 application needs - requires an AWS Organization, and creating one upgrades a free-tier account to the
paid plan and ends its free-tier credits at once (AWS's enable page). The account stays on the free tier until it has
AWS credits; the person's sign-in through the access portal waits until then.

**Open for the first deployment.**
- `SpringProfiles` defaults to `dispatcher,postgresql,disable-check-frontend,internal-lm` (also in 12 since
  2026-12-17): MH's `LicenseSource` bean exists only under `internal-lm` or `aws-lm`, and without either the Dispatcher
  fails at startup (`No qualifying bean of type LicenseSource`) - the likely reason the MH task kept stopping in EC
  #16362. With `internal-lm` and no licence file the AWS jar starts and passes the local checks (11 of 11,
  2026-12-17). The Marketplace profile (`aws-lm`) needs the Marketplace account.
- A Processor on AWS signs with `authType: iam` in its dispatcher lookup; an asset manager entry of the lookup has no
  auth type yet, so Function downloads from the Dispatcher's asset endpoints would still need a password there.
- The `SameSite` question of section D.
- Whether `mh-cfn` may create the execution role's `ssm:GetParameters` statement (00-deploy-iam.yaml).
