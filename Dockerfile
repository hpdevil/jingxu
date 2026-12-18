FROM python:3.13-slim

WORKDIR /app

COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt

COPY backend backend
COPY frontend frontend
COPY run.py .

ENV JINGXU_HOST=0.0.0.0
ENV JINGXU_PORT=8900

EXPOSE 8900

CMD ["python", "run.py"]
