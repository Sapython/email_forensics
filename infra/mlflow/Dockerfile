# Optional wrapper around the upstream MLflow image. The upstream image does not
# ship the PostgreSQL driver or the S3 client used by boto3.
FROM ghcr.io/mlflow/mlflow:v3.4.0

USER root
RUN pip install --no-cache-dir \
      "psycopg2-binary==2.9.10" \
      "boto3==1.40.0" \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin mlflow

USER 10001
ENV HOME=/home/mlflow
