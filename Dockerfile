# Same layout as the ai-agent image. The pharmacy app needs only Python's standard library;
# requirements.txt adds the one package the AI assistant uses. Python 3.13 here; 3.11 and newer work.
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt /app/
RUN pip install --upgrade pip
RUN pip install --no-cache-dir -r requirements.txt
COPY pharmacy /app/pharmacy

# The SQLite database is created (and filled with demo data) on first start, in /app/data.
# Mount a volume there to keep it when the container is replaced.
VOLUME /app/data
EXPOSE 8000

# 0.0.0.0 is needed inside a container. The port is published to localhost only (see README and ci-cd.yml).
CMD ["python", "-m", "pharmacy", "--host", "0.0.0.0", "--port", "8000"]
