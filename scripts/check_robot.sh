#!/usr/bin/env bash
set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"

ROBOT_ID="${RUA_ROBOT:-3a5b6731-c72f-4524-bbf5-ad978ca9bc4e}"
ARM_NAME="${RUA_ARM:-host2-robot1-arm1}"
CAMERA_NAME="${RUA_CAMERA:-host2_arm23_wrist}"

command -v rua >/dev/null || { echo "error: rua CLI not found on PATH" >&2; exit 1; }
command -v jq >/dev/null || { echo "error: jq not found on PATH" >&2; exit 1; }

echo "==> Checking auth status..."
rua auth status | jq .

echo "==> Checking robot readiness..."
rua doctor | jq '{api_url, selected: .robots.selected, robot: (.robots.available[0] | {id, location_name, readiness, reservation, cameras})}'

echo "==> Reading arm state..."
STATE_JSON="$(rua state --robot "$ROBOT_ID")"
echo "$STATE_JSON" | jq '{robot, arm: .arms[0].arm, mode: .arms[0].mode, fault: .arms[0].fault, revision: .arms[0].revision, position_mm: .arms[0].tool.position_mm, gripper_opening: .arms[0].gripper_opening}'

MODE="$(echo "$STATE_JSON" | jq -r '.arms[0].mode')"
if [ "$MODE" = "faulted" ]; then
    FAULT="$(echo "$STATE_JSON" | jq -r '.arms[0].fault // "unknown fault"')"
    echo "warning: arm is currently faulted ($FAULT)" >&2
    exit 1
fi

echo "==> Checking cameras..."
rua camera list --robot "$ROBOT_ID" | jq .

echo "==> Running non-moving pose preview at current tool position..."
POS_VAL="$(echo "$STATE_JSON" | jq -c '.arms[0].tool.position_mm // empty')"
if [ -n "$POS_VAL" ] && [ "$POS_VAL" != "null" ]; then
    POS_JSON="$(echo "$STATE_JSON" | jq -c --arg arm "$ARM_NAME" '{arm: $arm, poses: [{pose: {position_mm: .arms[0].tool.position_mm}}]}')"
    echo "$POS_JSON" | rua preview-pose - --robot "$ROBOT_ID" | jq .
else
    echo "warning: tool position unavailable; skipping pose preview" >&2
fi

STUDIO_URL="${RUA_STUDIO_URL:-http://127.0.0.1:8795}"
if command -v curl >/dev/null && curl -fsS --max-time 2 "$STUDIO_URL/api/health" >/dev/null 2>&1; then
    echo "==> Checking RUA Studio health monitor ($STUDIO_URL)..."
    if [ "${1:-}" = "--fix" ]; then
        curl -fsS -X POST "$STUDIO_URL/api/robots/$ROBOT_ID/health/autofix" -H "Content-Type: application/json" -d '{}' | jq '{overall_status, summary, fixes_applied, issues, checks}'
    else
        curl -fsS -X POST "$STUDIO_URL/api/robots/$ROBOT_ID/health/check" -H "Content-Type: application/json" -d '{"auto_fix": false, "probe_camera": true}' | jq '{overall_status, summary, issues, checks}'
    fi
fi

if [ "${1:-}" = "--obs" ]; then
    OUT_DIR="${2:-./obs}"
    echo "==> Capturing observation to $OUT_DIR..."
    rua observation --robot "$ROBOT_ID" --arm "$ARM_NAME" --camera "$CAMERA_NAME" --output "$OUT_DIR" | jq '{status, cameras}'
fi
