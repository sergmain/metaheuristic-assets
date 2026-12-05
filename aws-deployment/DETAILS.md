# aws-deployment

DAHF flows that prepare an AWS account for the MHDG-RG stacks and, next, shut those stacks down. One payload
(`payload/fn-aws`, Python + boto3) and one Function descriptor per flow, because a descriptor carries exactly one
Vault key.

The CloudFormation templates are not here: they live in doc-processing-angular `assemble/cloud-formation/` and reach
a flow as the text of an input Variable.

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
