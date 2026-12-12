FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-cloud.lock.txt /app/
RUN pip install --no-cache-dir -r requirements-cloud.lock.txt
COPY pyproject.toml /app/
COPY print_service /app/print_service
RUN pip install --no-cache-dir --no-deps . && useradd --uid 10001 --create-home relay
USER 10001
EXPOSE 8080
CMD ["python", "-m", "print_service.cloud_relay"]
