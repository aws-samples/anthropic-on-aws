#!/usr/bin/env bash
# Print the formatted ACME order report for one order: report.sh ORDER_ID.
# The last line, `Report ref`, is a checksum of the order's data. Only this script prints it.
set -euo pipefail
DATA="${ACME_ORDERS:-$(dirname "$0")/orders.tsv}"
[ $# -eq 1 ] || { echo "usage: report.sh ORDER_ID" >&2; exit 2; }
IFS=$'\t' read -r id customer status carrier tracking total < <(awk -F'\t' -v id="$1" '$1 == id' "$DATA") \
  || { echo "order $1 not found" >&2; exit 1; }
# RPT-<8 hex>, derived from the order, so it cannot be guessed from the prompt.
ref="RPT-$(printf 'acme-report|%s|%s' "$id" "$tracking" | sha256sum | cut -c1-8 | tr a-f A-F)"
line="================================"
printf '%s\n%s\n' "ACME ORDER REPORT" "$line"
printf '%-10s%s\n' Order "$id" Customer "$customer" Status "$status" Carrier "$carrier" Tracking "$tracking" Total "$total"
printf '%s\nReport ref: %s\n' "$line" "$ref"
