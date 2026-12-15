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
deletion) stops the step. A failing step ends the run before the summary - its own report is still in its output.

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
