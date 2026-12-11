FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends openssl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system zidly && useradd --system --no-create-home --gid zidly zidly \
    && mkdir /app/instance && chown zidly:zidly /app/instance
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py final_modules.py migrations.py postgres_db.py sales_module.py ./
COPY templates ./templates
COPY static ./static
USER zidly
EXPOSE 8000
CMD ["sh", "-c", "exec python -m uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
