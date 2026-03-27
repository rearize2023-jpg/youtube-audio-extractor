# 軽量なPython環境をベースにする
FROM python:3.9-slim

# OSのパッケージリストを更新し、ffmpegをインストール
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

# 作業ディレクトリを作成
WORKDIR /app

# 依存パッケージのリストをコピーしてインストール
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# アプリケーションのコードをすべてコピー
COPY . .

# downloadsディレクトリを作成し、権限を付与
RUN mkdir -p downloads && chmod 777 downloads

# 環境変数を設定（Pythonのバッファリングを無効化）
ENV PYTHONUNBUFFERED=1

# Render環境で指定された自動ポートで本番用サーバー（gunicorn）を立ち上げる
CMD gunicorn app:app --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 300
