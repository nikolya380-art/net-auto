FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY engine.py gns3_client.py gns3_launcher.py lab_emulator.py ./
COPY template.yaml inventory.yaml ./
COPY profiles/ ./profiles/
COPY labs/ ./labs/
COPY tests/ ./tests/

ENTRYPOINT ["python3", "engine.py"]
CMD ["--mode", "lab"]
