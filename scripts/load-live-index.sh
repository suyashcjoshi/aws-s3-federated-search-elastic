#!/bin/bash
###############################################################################
# Load the "live" data into Elasticsearch: the web_logs index (last 7 days)
# and the known_bad_ips lookup index.
#
# Needs two environment variables:
#   ES_URL      Elasticsearch endpoint, e.g. https://my-deployment.es.<region>.aws.elastic.cloud
#   ES_API_KEY  An API key (Kibana > Stack Management > API keys)
#
# Uses the files shipped in data/live. Re-running this script recreates both indices.
###############################################################################
set -euo pipefail

: "${ES_URL:?Set ES_URL to your Elasticsearch endpoint}"
: "${ES_API_KEY:?Set ES_API_KEY to an Elasticsearch API key}"
ES_URL="${ES_URL%/}"
DIR="${1:-data/live}"
AUTH="Authorization: ApiKey ${ES_API_KEY}"

request() { # request <METHOD> <PATH> [curl args...]
  local method="$1" path="$2"; shift 2
  curl -sS --fail-with-body -X "$method" "$ES_URL$path" -H "$AUTH" "$@"
  echo ""
}

echo "Recreating index web_logs..."
curl -sS -o /dev/null -X DELETE "$ES_URL/web_logs" -H "$AUTH" || true
request PUT /web_logs -H "Content-Type: application/json" -d '{
  "mappings": {
    "properties": {
      "@timestamp":       { "type": "date" },
      "client_ip":        { "type": "keyword" },
      "method":           { "type": "keyword" },
      "url_path":         { "type": "keyword" },
      "status":           { "type": "long" },
      "bytes":            { "type": "long" },
      "response_time_ms": { "type": "long" }
    }
  }
}'

echo "Recreating lookup index known_bad_ips..."
curl -sS -o /dev/null -X DELETE "$ES_URL/known_bad_ips" -H "$AUTH" || true
request PUT /known_bad_ips -H "Content-Type: application/json" -d '{
  "settings": { "index.mode": "lookup" },
  "mappings": {
    "properties": {
      "client_ip":    { "type": "keyword" },
      "threat_label": { "type": "keyword" }
    }
  }
}'

echo "Loading web_logs..."
curl -sS --fail-with-body -X POST "$ES_URL/web_logs/_bulk?refresh=true&filter_path=errors,took" \
  -H "$AUTH" -H "Content-Type: application/x-ndjson" --data-binary "@$DIR/web_logs.bulk.ndjson"
echo ""

echo "Loading known_bad_ips..."
curl -sS --fail-with-body -X POST "$ES_URL/known_bad_ips/_bulk?refresh=true&filter_path=errors,took" \
  -H "$AUTH" -H "Content-Type: application/x-ndjson" --data-binary "@$DIR/known_bad_ips.bulk.ndjson"
echo ""

echo "Document counts:"
request GET "/web_logs/_count?filter_path=count"
request GET "/known_bad_ips/_count?filter_path=count"
