from boto3.dynamodb.conditions import Key
from botocore.config import Config
from operator import itemgetter

import boto3
import hashlib
import json
import subprocess
import sys
import traceback
from datetime import datetime, timezone

from helpers import seed_auth

session = boto3.session.Session()
region = session.region_name
account_id = session.client("sts").get_caller_identity()["Account"]


def get_ecr_image_digest(image_url: str) -> str:
    hostname, image = itemgetter(0, 1)(image_url.split("/", 1))
    ecr_account, ecr_region = itemgetter(0, 3)(hostname.split("."))
    image_name, ecr_tag = itemgetter(0, 1)(image.split(":"))

    ecr_config = Config(
        region_name=ecr_region
    )
    ecr_client = boto3.client('ecr', config=ecr_config)

    try:
        ecr_image = ecr_client.describe_images(
            registryId=ecr_account,
            repositoryName=image_name,
            imageIds=[
                {
                    'imageTag': ecr_tag
                },
            ]
        )
        print(ecr_image)
        if len(ecr_image['imageDetails']) > 0:
            return ecr_image['imageDetails'][0]['imageDigest'];
        else:
            return ""
    except ecr_client.exceptions.ImageNotFoundException:
        print("Image does not exist")
        return ""
    except ecr_client.exceptions.RepositoryNotFoundException:
        print("Repository does not exist: " + image_name)
        return ""


def get_image_digest(image_url: str) -> str:
    if "dkr.ecr" in image_url:
        return get_ecr_image_digest(image_url)
    else:
        result = subprocess.run(
            ["skopeo", "--command-timeout", "30s", "inspect", "--no-tags", "--authfile", "/tmp/auth.json", "--retry-times", "5", "--format", "'{{ .Digest }}'",
             "docker://" + image_url],
            capture_output=True
        )
        print(result)
        if result.returncode != 0:
            error_message = result.stderr.decode('UTF-8').strip()
            # A missing remote tag ("manifest unknown") is the expected state on
            # first sync: the destination does not exist yet, so it must be
            # mirrored. Log it as informational noise, not a pageable error.
            if "manifest unknown" in error_message:
                print("Destination does not exist yet: " + image_url)
                return ""
            print("ERROR: failed to inspect " + image_url + ": " + error_message)
            return ""
        result_digest = result.stdout.decode('UTF-8').strip().strip("'")
        return result_digest


def observe_row(table, row: dict, source_digest: str) -> None:
    """Record remote-image observation state and emit an event on transition.

    Observe-only rows (no Destination attribute) track a remote image's
    digest and last-seen time in the mirror table. On a digest change, an
    event is emitted to the default EventBridge bus BEFORE the digest is
    persisted: a failed PutEvents leaves the old digest in place, so the
    transition retries on the next sweep (at-least-once delivery). The
    first observation of a row seeds state silently — pipelines fire on
    their own schedule at creation, so no event storm on first sweep.
    """
    source = row["Source"]
    now = datetime.now(timezone.utc).isoformat()
    previous_digest = row.get("Digest", "")

    if source_digest == previous_digest:
        table.update_item(
            Key={"Source": source},
            UpdateExpression="SET LastSeen = :now",
            ExpressionAttributeValues={":now": now},
        )
        print("Observed " + source + " (unchanged).")
        return

    if not previous_digest:
        # First observation of a row seeds state silently: adding rows must
        # not event-storm the pipelines subscribed to them.
        table.update_item(
            Key={"Source": source},
            UpdateExpression="SET Digest = :digest, LastSeen = :now, LastChanged = :now",
            ExpressionAttributeValues={":digest": source_digest, ":now": now},
        )
        print("Observed " + source + " (first observation, seeded).")
        return

    events_client = boto3.client("events")
    try:
        events_client.put_events(
            Entries=[{
                "EventBusName": "default",
                "Source": "ecr-mirror",
                "DetailType": "Remote Image Updated",
                "Detail": json.dumps({
                    "source": source,
                    "digest": source_digest,
                    "previous-digest": previous_digest,
                    "last-seen": now,
                }),
            }]
        )
    except Exception:
        # Keep the old digest so the transition retries next sweep.
        print("ERROR: PutEvents failed for " + source)
        return

    table.update_item(
        Key={"Source": source},
        UpdateExpression="SET Digest = :digest, LastSeen = :now, LastChanged = :now",
        ExpressionAttributeValues={
            ":digest": source_digest,
            ":now": now,
        },
    )
    print("Observed " + source + " (" + ("new" if not previous_digest else "changed")
          + "), event emitted.")


def identify_targets(row: dict, source_digest: str) -> list:
    # Accumulate the destinations
    destinations = []
    if "Destination" in row:
        print(row["Destination"])
        # Accumulate the destinations
        if type(row["Destination"]) is set:
            for dest in row["Destination"]:
                destinations.append(dest)
        else:
            for dest in row["Destination"].split(","):
                destinations.append(dest)

    to_remove = []
    for dest in destinations:
        dest_digest = get_image_digest(dest)
        if dest_digest == source_digest:
            print("Unneeded " + dest)
            to_remove.append(dest)

    for remove in to_remove:
        destinations.remove(remove)

    return destinations


def submit_mirror_job(queue: str, definition: str, source: str, destinations: list):

    batch_client = boto3.client('batch')
    destination = ",".join(destinations)
    hashed_source = hashlib.sha1(source.encode()).hexdigest()
    resp = batch_client.submit_job(
        jobName=hashed_source,
        jobQueue=queue,
        jobDefinition=definition,
        parameters={
            'source': source,
            'dest': destination
        }
    )
    print("Submitted job for " + source + " to " + destination + ".")
    print(resp)


if __name__ == '__main__':
    if len(sys.argv) < 4 and len(sys.argv) != 6:
        print("Usage: controller.py mirror-table-name mirror_job_queue mirror_job_definition [repository tag]")
        exit(1)

    seed_auth()

    # Get the service resources/clients.
    dynamodb = boto3.resource('dynamodb')

    # Working it.
    table = dynamodb.Table(sys.argv[1])

    if len(sys.argv) == 6:
        repository = sys.argv[4]
        tag = sys.argv[5]
        key = account_id + ".dkr.ecr." + region + ".amazonaws.com/" + repository + ":" + tag
        print("Individual mirror request for: " + key)
        query_results = table.query(
            KeyConditionExpression=Key('Source').eq(key)
        )
        rows = query_results["Items"]
    else:
        scan_results = table.scan()
        rows = scan_results["Items"]

    # Iterate over the rows
    for item in rows:
        try:
            print("Evaluating mirror for: " + item["Source"])

            # Check the source once per row (observe + mirror share the digest).
            source_digest = get_image_digest(item["Source"])
            if len(source_digest) < 64:
                print("Unable to determine source digest for " + item["Source"] + "; skipping.")
                continue

            destination_list = identify_targets(item, source_digest)

            # Submit the required batch jobs
            if len(destination_list) > 0:
                submit_mirror_job(sys.argv[2], sys.argv[3], item["Source"], destination_list)
            elif "Destination" not in item:
                # Observe-only row: record state and emit an event on digest change.
                observe_row(table, item, source_digest)
            else:
                print("No mirroring required.")
        except:
            print("Insulating larger program. Exception occurred on this row.")
            print(traceback.format_exc())
            print(sys.exc_info()[2])

    exit(0)
