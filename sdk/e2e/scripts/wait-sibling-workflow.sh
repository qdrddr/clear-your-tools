#!/usr/bin/env bash
# Wait until a release workflow run for CYT_RELEASE_VERSION has completed successfully.
# Usage: CYT_RELEASE_VERSION=x.y.z ./wait-sibling-workflow.sh publish-npm-sdk.yml
set -euo pipefail

WORKFLOW="${1:?workflow file name, e.g. publish-npm-sdk.yml}"
VERSION="${CYT_RELEASE_VERSION:?}"
TAG="v${VERSION}"
MAX="${WAIT_SIBLING_MAX_ATTEMPTS:-90}"
SLEEP="${WAIT_SIBLING_SLEEP_SECS:-20}"

latest_run() {
	# shellcheck disable=SC2016
	gh run list \
		--workflow="$WORKFLOW" \
		--limit 20 \
		--json databaseId,status,conclusion,headBranch,displayTitle,createdAt,event \
		--jq --arg tag "$TAG" '
			([.[] | select(.headBranch == $tag or (.displayTitle | test($tag)))]
			| sort_by(.createdAt) | reverse | .[0])
			// ([.[] | select(.event == "workflow_run")]
			| sort_by(.createdAt) | reverse | .[0])
			// empty
		'
}

for attempt in $(seq 1 "$MAX"); do
	run_json="$(latest_run || true)"
	if [[ -z "$run_json" || "$run_json" == "null" ]]; then
		echo "Waiting for ${WORKFLOW} (${TAG})... no matching run yet (${attempt}/${MAX})"
		sleep "$SLEEP"
		continue
	fi
	status="$(printf '%s' "$run_json" | jq -r '.status')"
	conclusion="$(printf '%s' "$run_json" | jq -r '.conclusion // empty')"
	run_id="$(printf '%s' "$run_json" | jq -r '.databaseId')"
	if [[ "$status" == "completed" && "$conclusion" == "success" ]]; then
		echo "${WORKFLOW} run ${run_id} succeeded for ${TAG} (attempt ${attempt})"
		exit 0
	fi
	if [[ "$status" == "completed" && -n "$conclusion" && "$conclusion" != "success" ]]; then
		echo "::error::${WORKFLOW} run ${run_id} for ${TAG} finished: ${conclusion}" >&2
		exit 1
	fi
	echo "Waiting for ${WORKFLOW} run ${run_id} (${status} ${conclusion:-}) (${attempt}/${MAX})"
	sleep "$SLEEP"
done

echo "::error::Timed out waiting for ${WORKFLOW} (${TAG}) to succeed" >&2
exit 1
