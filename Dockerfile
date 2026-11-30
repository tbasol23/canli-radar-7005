FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Hugging Face Spaces varsayılan olarak 7860, Render ise PORT ortam değişkenini kullanır
ENV PORT=7860
ENV RADAR_HOST=0.0.0.0

EXPOSE 7860
CMD ["python", "app.py"]
