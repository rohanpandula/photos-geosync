FROM python:3.12-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends libimage-exiftool-perl && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

ENV DATA_DIR=/data
ENV PHOTOS_DIR=/photos
ENV PORT=8842
EXPOSE 8842

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8842"]
