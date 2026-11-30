FROM python:3.11-slim

WORKDIR /app

RUN useradd -m -u 1000 shop && apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py router.py ./

ENV PYTHONUNBUFFERED=1
USER shop
EXPOSE 8000

# The router uses the same image with "uvicorn router:app".
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
