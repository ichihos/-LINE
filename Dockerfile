FROM python:3.11-slim

# 作業ディレクトリ
WORKDIR /app

# 必要なパッケージをインストール
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN pip install --no-cache-dir gunicorn==21.2.0

# アプリケーションファイルをコピー
COPY line_calorie_bot.py .

# ポートを環境変数から取得(Cloud Runのデフォルトは8080)
ENV PORT=8080

# Gunicornでアプリを起動
CMD exec gunicorn --bind :$PORT --workers 1 --threads 8 --timeout 0 line_calorie_bot:app
