FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 MPLCONFIGDIR=/app/data/.matplotlib
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY tgstats ./tgstats
RUN mkdir -p /app/data
ENV DATA_DIR=/app/data
VOLUME /app/data
CMD ["python", "-m", "tgstats", "bot"]
