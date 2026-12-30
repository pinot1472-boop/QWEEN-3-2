# 3.11-slim = la versión con la que se ha probado este repo localmente.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .

# Railway inyecta PORT (dashboard) y RAILWAY_VOLUME_MOUNT_PATH (persistencia);
# el bot los lee de config.py. Creado el Volumen en Railway, la DB y el caché
# sobreviven a los redepliegues.
CMD ["python", "main.py"]
