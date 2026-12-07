FROM ghcr.io/mlflow/mlflow:v3.18.0
# Postgres driver + S3 client are not shipped in the base image
RUN pip install --no-cache-dir "psycopg[binary]" boto3
