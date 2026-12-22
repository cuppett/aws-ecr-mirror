# Mirror Images in/out of AWS using ECR & Batch

This repository builds on the work started in [aws-codebuild-podman]. Using the plumbing from that project, 
we can build containers with [skopeo] capable of running in [AWS Batch][batch] to mirror images in and out
of our ECR repositories.

Using the below technologies, we'll automate mirroring images into and out of the 
AWS cloud:

| AWS service          | Description                                                                                        |
|----------------------|----------------------------------------------------------------------------------------------------|
| [Batch][batch]       | Managed, batch environment. This is perfect for highly-parallel and/or long-running jobs.          |
| [ECR][ecr]           | Managed container image repository.                                                                |
| [DynamoDB][dynamodb] | Scalable NoSQL storage for easy key/value storage and retrieval across many AWS services and APIs. |

This repository provides the templates and descriptions needed to provision container image repositories
and the build jobs needed to use [skopeo] in AWS Batch.

## Capabilities

- [x] Create all required resources with [CloudFormation][cloudformation]
- [x] Mirror changed images into AWS periodically
- [x] Mirror changed images within AWS based on ECR CloudWatch Event Rule trigger
- [x] Mirror changed images to external repositories on push
- [x] Mirror to/from authenticated repositories
- [x] Expire mirroring via TTL (to coincide with support lifecycles)

> Note: For ECR<->ECR replication, you should use the built-in [ECR private replication][ecr-replication] functionality.


## Intended Design

![Repository Stack Example](images/arch.png)

1. A CloudWatch timer of the user's choosing invokes AWS Batch (controller.py)
2. -or- A CloudWatch event on ECR image changes invokes AWS Batch (controller.py)
3. The control batch job queries the DynamoDB table
   1. Identify if the SHAs still match from source/target
   2. If not, submit a copy/mirror job (mirror.py)
4. The mirror jobs run a `skopeo copy --all` from src->dest

### Mirror Table Definition

The core of the mirror table is a source and destination. Destination can be individual strings,
comma-separated strings or a string list.

| Source                               | Expires (TTL) | Destination                                                                                                        |
|--------------------------------------|---------------|--------------------------------------------------------------------------------------------------------------------|
| docker.io/library/golang:1.17        |               | 0123456789.dkr.ecr.us-east-1.amazonaws.com/golang:1.17<br>0123456789.dkr.ecr.us-east-1.amazonaws.com/golang:latest |
| docker.io/library/postgres:14        | 1656633600    | 0123456789.dkr.ecr.us-east-1.amazonaws.com/postgres:14,0123456789.dkr.ecr.us-east-1.amazonaws.com/postgres:latest  |
| registry.fedoraproject.org/fedora:35 |               | 0123456789.dkr.ecr.us-east-1.amazonaws.com/fedora:35                                                               |

### Observation State & Events

**Every row** — mirrored or observe-only — records three DynamoDB attributes
on each controller sweep (schemaless, no table change required):

| Attribute     | Meaning                                                     |
|---------------|-------------------------------------------------------------|
| `Digest`      | Last observed top-level manifest/index digest of `Source`    |
| `LastSeen`    | Timestamp of the last successful inspection (heartbeat)      |
| `LastChanged` | Timestamp of the most recent `Source` digest transition      |

A row with **no `Destination` attribute** is observe-only: it records state
and nothing else. Example — watch a remote image without mirroring it:

```
Source: registry.fedoraproject.org/fedora:42
```

### Events

All events use source `ecr-mirror` (the `aws.ecr` source is reserved for
AWS) and detail-type `Remote Image Updated` on the **default EventBridge
bus**, so a single rule can match every origin. The detail carries `source`
(the full `registry/repo:tag` ref), `digest`, `previous-digest` (when
known) and `origin`:

- **`origin: observation`** — emitted by the controller when a row's
  `Source` digest transitions. Event-first ordering: a failed `PutEvents`
  leaves the old digest in place and the transition retries on the next
  sweep (at-least-once delivery — duplicates are harmless for tag-based
  pipeline triggers). The first observation of a row seeds state silently,
  so adding rows never event-storms subscribed pipelines.
- **`origin: mirror-copy`** — emitted by `mirror.py` after each successful
  copy to a **non-ECR destination** (ghcr.io, quay.io, ...), with
  `detail.source` set to the **destination** reference. Private ECR already
  raises native `ECR Image Action` events on push, so ECR copies are skipped
  to avoid duplicates. This closes the gap where outbound mirrors raised no
  event at all.

Pipelines subscribe to either via the `PipelineRemoteTrigger` and
`RemoteImages` parameters of [aws-codebuild-podman]'s
`03_codepipeline_containers.yaml` — one pipeline can follow several refs
(a builder and a runtime image, or a ghcr.io destination it consumes) with
a single rule, matching full `registry/repo:tag` strings byte-for-byte.

## Pre-requisites

- [aws-codebuild-podman] tools & resources configured and available in your account

## Costs

AWS costs are charged by resource usage and time. These stacks will provide a best-effort
tear down of the resources consumed when stacks are deleted. To help identify items 
in your account which may lead to items on your bill, here is a helpful checklist
(in addition to those from [aws-codebuild-podman]:

- [DynamoDB pricing][dynamodb-pricing]

## Running a Mirror Job Ad-Hoc

The mirror.py has the following syntax:

```
python mirror.py src dest1 [dest2 [... destN]]
```

The ```dest``` parameters can be either space or comma-separated. 

Example:

```commandline
python mirror.py registry.fedoraproject.org/fedora:35 \
  0123456789.dkr.ecr.us-east-1.amazonaws.com/fedora:35,0123456789.dkr.ecr.us-east-1.amazonaws.com/fedora:latest \ 
  0123456789.dkr.ecr.us-east-2.amazonaws.com/fedora:35 0123456789.dkr.ecr.us-east-2.amazonaws.com/fedora:latest
```

The above will copy the public fedora:35 image to four separate location/tags. 

## Error Alerting

The `environment.yaml` stack takes an optional `ErrorAlarmSnsTopicArn` parameter.
When set, metric filters on the mirror and controller log groups count every log
line matching `ERROR`, `Error`, `Failure`, `Traceback`, `fatal`, or
`level=error` (the strings the job scripts and skopeo print on failure —
skopeo emits `level=fatal msg=...` on copy/push failures, a plain `Error: ...`
prefix on source/destination initialization failures, and `level=error msg=...`
for other errors), summed per 5 minutes into the `ECRMirror` namespace
(`MirrorJobErrors` / `ControllerJobErrors`). The `level=error` term is
deliberately quoted: a bare `error` term also matches AWS SDK response metadata
such as `x-amzn-errortype`, which appears in successful controller logs and
would make the controller alarm fire on normal job submissions. Alarms
`<stack>-mirror-job-errors` / `<stack>-controller-job-errors` fire to the topic
on any match. Deliberately no OK actions: a quiet 5-minute period is not
recovery — it only means no further errors were logged, and a real failure still
needs investigating regardless of what happens afterward.

A second mechanism covers jobs that die without logging a matching line —
timeout kills, Fargate Spot reclaims, out-of-memory: an EventBridge rule on
`Batch Job State Change` sends any `FAILED` job on the mirror or controller
queue to the same topic. Together the two cover every failure mode: errors the
scripts report, and failures the platform reports. (The issue also floated
notifying on *successful* jobs; that was deliberately not added — success is
the default state and notifying on it would only train everyone to ignore the
topic.) The topic policy must allow both `cloudwatch.amazonaws.com` and
`events.amazonaws.com` to publish; the one-time setup is below. Leave the
parameter empty to disable all of it.

One-time topic setup: CloudWatch **alarms** publish with the
`cloudwatch.amazonaws.com` service principal, which a stock SNS topic policy
does not allow (EventBridge's `events.amazonaws.com` grant is a different
service). Add to the topic's policy:

```json
{
  "Sid": "TrustCWAlarmToPublishEventsToMyTopic",
  "Effect": "Allow",
  "Principal": {"Service": "cloudwatch.amazonaws.com"},
  "Action": "sns:Publish",
  "Resource": "<topic arn>",
  "Condition": {"StringEquals": {"AWS:SourceAccount": "<account id>"}}
}
```

Without it the alarm still transitions to ALARM but the notification is
silently denied. Verify with a synthetic line
(`aws logs put-log-events` an `ERROR: ... test` message, then check
`cloudwatch get-metric-data` and the alarm state — expect one ALARM email
only; the alarm resets to OK silently after the clean period).

### Submitting to AWS Batch

Now that we have a job environment and queues for these things, we can easily submit jobs independently of the system
and have the cloud mirror in images on our behalf.

```commandline
aws batch --region us-east-1 submit-job \
  --job-name test \
  --job-queue MirrorQueue-4b9b16a4f56c734 \  
  --job-definition MirrorJob-6cc6ca701f705b0 \  
  --parameters source=registry.fedoraproject.org/fedora:35,dest=0123456789.dkr.ecr.us-east-1.amazonaws.com/fedora:35
{
    "jobArn": "arn:aws:batch:us-east-1:0123456789:job/28399b82-5a54-4650-a697-6666501a360a",
    "jobName": "test",
    "jobId": "28399b82-5a54-4650-a697-6666501a360a"
}
```

Using the JSON format of the [CLI command][cli-submit-job] will allow you to submit a comma-separated list of 
destinations.


[aws-codebuild-podman]: https://github.com/cuppett/aws-codebuild-podman
[cli-submit-job]: https://docs.aws.amazon.com/cli/latest/reference/batch/submit-job.html
[cloudformation]: https://aws.amazon.com/cloudformation/
[batch]: https://aws.amazon.com/batch/
[dynamodb]: https://aws.amazon.com/dynamodb/
[dynamodb-pricing]: https://aws.amazon.com/dynamodb/pricing/
[ecr]: https://aws.amazon.com/ecr/
[ecr-replication]: https://docs.aws.amazon.com/AmazonECR/latest/userguide/replication.html
[skopeo]: https://github.com/containers/skopeo
