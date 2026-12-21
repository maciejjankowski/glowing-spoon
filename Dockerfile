# The tool, the tests and the HTTP API in one image.
#   docker build -t loan-recon .
#   docker run --rm --entrypoint pytest loan-recon
FROM python:3.13-slim

WORKDIR /app
ENV PYTHONPATH=/app/src PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

# First only the packages: this layer is reused as long as requirements.txt stays the same.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Not root. /results holds the database and results.csv; compose.yaml puts a volume there.
RUN useradd --create-home recon && mkdir /results && chown recon /results
USER recon

ENTRYPOINT ["python", "-m", "recon", "--db", "/results/recon.db"]
CMD ["--help"]
