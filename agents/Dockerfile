FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY candiag ./candiag
COPY profiles ./profiles
RUN useradd --uid 10001 --no-create-home app
USER 10001
ENV AGENT_ROLE=orchestrator PROFILES_DIR=/app/profiles PORT=8080
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn candiag.${AGENT_ROLE}.app:app --host 0.0.0.0 --port ${PORT}"]
