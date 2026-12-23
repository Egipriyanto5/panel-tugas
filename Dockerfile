FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py engine.py ig.py dashboard.py ./
RUN mkdir -p data
CMD ["python", "bot.py"]
EXPOSE 18081
