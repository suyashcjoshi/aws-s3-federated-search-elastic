# Query S3 data from Elasticsearch without ingesting it

A small demo of ES|QL Data Federation with Amazon S3.

Elasticsearch has the last 7 days of web logs in a normal index. The 12 months before that are Parquet files in S3 and were never ingested. With Data Federation, one ES|QL query can read both.

> ES|QL Data Federation is a technical preview in Elasticsearch 9.6 and needs an Enterprise subscription. It is not recommended for production.

## What's in this repo

| Path | What it is |
|---|---|
| `data/archive/` | 12 Parquet files, one per month, in `year=/month=` folders. These go to S3. |
| `data/live/` | The last 7 days of logs, ready to load into an Elasticsearch index. |
| `scripts/` | Create the bucket, upload the files, load the index, clean up. |
| `iam/` | Create the read-only IAM role (federated identity) or user (static keys). |
| `elastic/` | The data source and dataset requests, the three demo queries, and cleanup. |

## Sample data

The data is made up. It has about 1.17 million rows in S3 and 20,600 rows in the index, all with the same columns:

| @timestamp | client_ip | method | url_path | status | bytes | response_time_ms |
|---|---|---|---|---|---|---|
| 2026-03-01 00:00:04 | 198.19.27.18 | GET | /products/detail | 200 | 20433 | 138 |
| 2026-03-01 00:01:00 | 198.19.213.95 | POST | /login | 200 | 25277 | 64 |
| 2026-03-01 00:01:27 | 198.18.33.240 | GET | /static/app.js | 304 | 0 | 205 |
| 2026-03-02 01:23:06 | 203.0.113.42 | POST | /login | 401 | 330 | 70 |

One IP address, `203.0.113.42`, is planted in the data. It has a burst of 600 failed logins in the index, and a smaller number every month in S3 going back to March 2026. The demo queries find it.

All IP addresses are from ranges reserved for testing and documentation.

## What you need

- An Elastic Cloud Hosted deployment on version 9.6, with an Enterprise subscription
- An AWS account and the AWS CLI
- `curl`

Create the deployment and the bucket in the same AWS Region. It is faster and avoids data transfer charges.

## Steps

Run the commands from the repo folder.

### 1. Set your values

```bash
export BUCKET=<a-new-unique-bucket-name>
export REGION=<your-aws-region>
export ES_URL=<your-elasticsearch-endpoint>
export ES_API_KEY=<your-elasticsearch-api-key>
```

You choose the bucket name. It must be unique across all of AWS. Create the API key in Kibana under Stack Management > API keys.

### 2. Create the bucket and upload the files

```bash
bash scripts/create-s3-bucket.sh "$BUCKET" "$REGION"
bash scripts/upload-archive.sh "$BUCKET" "$REGION"
```

The bucket is private and encrypted. The files go to `s3://$BUCKET/web_logs_archive/`.

### 3. Load the last 7 days into Elasticsearch

```bash
bash scripts/load-live-index.sh
```

This creates the `web_logs` index. You should see `"errors":false` and a count of 20600.

### 4. Give Elasticsearch read access

**Option A: federated identity (Elastic Cloud Hosted).** No AWS keys are stored in Elastic.

1. In Kibana, go to **Data management > ES|QL Data Federation > Connect data source > Amazon S3**. Keep **Federated Identity**, choose **Manual**, and copy the issuer URL and the subject (`deployment:<id>`).
2. Create the role:

```bash
bash iam/setup-federated-identity.sh "$BUCKET" "<JWT_ISSUER_URL>" "deployment:<deployment-id>"
```

3. Paste the role ARN the script prints into the Kibana flyout, name the data source `s3_federation`, and click **Connect**. Or run [elastic/data-source-federated-identity.console](elastic/data-source-federated-identity.console) in Dev Tools.

**Option B: static credentials (self-managed, ECE, ECK).** Federated identity isn't available there.

```bash
bash iam/setup-static-credentials.sh "$BUCKET" web_logs_archive
aws iam create-access-key --user-name elasticsearch-s3-federation
```

Then run [elastic/data-source-static-credentials.console](elastic/data-source-static-credentials.console) in Dev Tools with the key pair.

Either way, the policy allows only `s3:GetObject` on `web_logs_archive/*` and `s3:ListBucket` on the bucket.

### 5. Register the files (dataset)

In Kibana Dev Tools, run [elastic/dataset.console](elastic/dataset.console) with your bucket name and Region:

```
PUT /_query/dataset/web_logs_archive
{
  "data_source": "s3_federation",
  "resource": "s3://<BUCKET>/web_logs_archive/**/*.parquet",
  "settings": {
    "partition_detection": "hive",
    "region": "<BUCKET_REGION>"
  }
}
```

`partition_detection: hive` turns the `year=` and `month=` folder names into columns. You don't define a mapping; the schema is read from the files.

### 6. Run the queries

Open Discover in ES|QL mode. The queries are also in [elastic/queries.esql](elastic/queries.esql).

**Query 1: read the S3 files like an index**

```esql
FROM web_logs_archive
| LIMIT 10
```

**Query 2: failed logins by IP since September**

```esql
FROM web_logs_archive
| WHERE year == 2026 AND month >= 9
| WHERE status == 401
| STATS failed_logins = COUNT(*) BY client_ip
| SORT failed_logins DESC
| LIMIT 10
```

Filtering on `year` and `month` first lets Elasticsearch skip the folders it doesn't need. `203.0.113.42` should be at the top.

**Query 3: the index and S3 in one query**

```esql
FROM web_logs, web_logs_archive
| WHERE client_ip == "203.0.113.42"
| STATS hits = COUNT(*) BY month = DATE_TRUNC(1 month, @timestamp)
| SORT month
```

Set the time picker to "Last 2 years" before this one. You should see nine months, from 15 hits in March to 664 in November.

### 7. Clean up

In Dev Tools, run [elastic/cleanup.console](elastic/cleanup.console). Then:

```bash
bash scripts/cleanup.sh "$BUCKET"
```

The script asks you to type the bucket name before it deletes anything.

## If something goes wrong

| Problem | Likely cause |
|---|---|
| `InvalidBucketName` | The dataset path still has a placeholder. Use the real bucket name, without angle brackets. |
| `unknown field [region]` | `region` must be inside `settings`. |
| `403 Access Denied` when you query | The dataset path and the IAM policy prefix don't match, or `s3:ListBucket` is missing. Check with `aws s3 ls "s3://$BUCKET/web_logs_archive/" --recursive`. |
| Federated identity fails | The audience (`sts.amazonaws.com`) and subject (`deployment:<id>`) must match exactly. |
| No results from Query 3 | The time picker is set to "Last 15 minutes". Widen it. |
| "Unknown data source" in the editor for a new index | Reload the Kibana page. |

Errors show up when you run a query, not when you create the data source or dataset. Add `?error_trace=true` to a request to see the full error.

## Not yet verified

Queries 1 and 3 have been run on a 9.6 hosted deployment. Still to check:

- Query 2, the folder filter (`year` and `month` are confirmed to be numbers)
- A `LOOKUP JOIN` from the dataset to a lookup index

## Costs

The S3 data is about 20 MB, so storage and request costs are a few cents. AWS charges for S3 requests on every federated query, and for data transfer if the deployment is not in the same Region as the bucket.

## Regenerate the data (optional)

The data files have fixed dates. To rebuild them ending at the current time:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python data/generate_logs.py
```

Then repeat steps 2 and 3.

## Links and credits

- [ES|QL Data Federation docs](https://www.elastic.co/docs/reference/query-languages/esql/esql-data-federation)
- [Limitations](https://www.elastic.co/docs/reference/query-languages/esql/esql-data-federation-querying#limitations)
- The bucket and cleanup scripts are adapted from [Udayel/s3-federation-elasticsearch](https://github.com/Udayel/s3-federation-elasticsearch) (MIT). See [NOTICE.md](NOTICE.md).
