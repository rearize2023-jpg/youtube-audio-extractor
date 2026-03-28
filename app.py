#!/usr/bin/env python3
"""YouTube Audio Extractor - YouTube動画からMP3音声を抽出するWebツール（高速版）"""

import os
import re
import json
import uuid
import threading
import time
import shutil
import logging
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from flask import Flask, render_template, request, jsonify, send_file, Response

import yt_dlp

# ───────────────────────── ログ設定 ─────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S',
)
log = logging.getLogger('yt-extractor')

app = Flask(__name__)

# ───────────────────── 定数・設定 ─────────────────────
DOWNLOAD_DIR = Path(__file__).parent / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)

FFMPEG_PATH = shutil.which('ffmpeg') or os.path.expanduser("~/ffmpeg/ffmpeg")

# 同時ダウンロード制限
MAX_CONCURRENT = 5
download_semaphore = threading.Semaphore(MAX_CONCURRENT)

# タスクタイムアウト（秒）
TASK_TIMEOUT = 300  # 5分

# 進捗管理
progress_data = {}

# URLキャッシュ（同じURLの再ダウンロード防止）- {url: {filename, title, expires}}
url_cache = {}
CACHE_TTL = 3600  # 1時間


# ───────────────────── ヘルパー関数 ─────────────────────

def cleanup_old_files(max_age_hours=1):
    """古いダウンロードファイルを自動削除"""
    now = time.time()
    for f in DOWNLOAD_DIR.iterdir():
        if f.is_file() and (now - f.stat().st_mtime) > max_age_hours * 3600:
            try:
                f.unlink()
                log.info(f"Cleaned up: {f.name}")
            except OSError:
                pass
    # 期限切れキャッシュの削除
    expired = [k for k, v in url_cache.items() if v.get('expires', 0) < now]
    for k in expired:
        del url_cache[k]


def check_disk_space(min_mb=100):
    """ディスク空き容量チェック"""
    try:
        total, used, free = shutil.disk_usage(DOWNLOAD_DIR)
        free_mb = free // (1024 * 1024)
        return free_mb >= min_mb, free_mb
    except Exception:
        return True, -1  # 取得できない場合は進める


def normalize_youtube_url(url):
    """YouTube URLを正規化して動画IDを抽出"""
    url = url.strip()

    # プロトコルがない場合は追加
    if not url.startswith(('http://', 'https://')):
        url = 'https://' + url

    parsed = urlparse(url)
    hostname = parsed.hostname or ''

    # youtube.com/watch?v=ID
    if hostname in ('www.youtube.com', 'youtube.com', 'm.youtube.com'):
        if parsed.path == '/watch':
            params = parse_qs(parsed.query)
            video_id = params.get('v', [None])[0]
            if video_id:
                return f'https://www.youtube.com/watch?v={video_id}', video_id
        # youtube.com/shorts/ID
        if parsed.path.startswith('/shorts/'):
            video_id = parsed.path.split('/shorts/')[1].split('/')[0].split('?')[0]
            if video_id:
                return f'https://www.youtube.com/watch?v={video_id}', video_id

    # youtu.be/ID
    if hostname in ('youtu.be', 'www.youtu.be'):
        video_id = parsed.path.lstrip('/').split('/')[0].split('?')[0]
        if video_id:
            return f'https://www.youtube.com/watch?v={video_id}', video_id

    return None, None


def sanitize_filename(name, max_length=80):
    """ファイル名を安全な文字列に変換"""
    # 危険な文字を除去
    name = re.sub(r'[\\/:*?"<>|]', '', name)
    # 連続スペースを1つに
    name = re.sub(r'\s+', ' ', name).strip()
    # 長さ制限
    if len(name) > max_length:
        name = name[:max_length]
    return name or 'audio'


def format_duration(seconds):
    """秒数を MM:SS 形式に変換"""
    if not seconds:
        return "不明"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


# ───────────────── ダウンロード処理 ─────────────────

def extract_audio(url, normalized_url, task_id):
    """バックグラウンドで音声を高速抽出"""
    progress_data[task_id] = {
        'status': 'preparing',
        'progress': 0,
        'filename': None,
        'title': None,
        'error': None,
        'started_at': time.time(),
    }

    # キャッシュチェック
    cached = url_cache.get(normalized_url)
    if cached and cached.get('expires', 0) > time.time():
        filepath = DOWNLOAD_DIR / cached['filename']
        if filepath.exists():
            log.info(f"Cache hit: {cached['filename']}")
            progress_data[task_id].update({
                'status': 'done',
                'progress': 100,
                'filename': cached['filename'],
                'title': cached['title'],
            })
            return

    # 同時ダウンロード制限
    acquired = download_semaphore.acquire(timeout=30)
    if not acquired:
        progress_data[task_id].update({
            'status': 'error',
            'error': '現在ダウンロードが混み合っています。しばらくしてから再試行してください。',
        })
        return

    try:
        # ディスク容量チェック
        ok, free_mb = check_disk_space()
        if not ok:
            progress_data[task_id].update({
                'status': 'error',
                'error': f'ディスク容量が不足しています（残り{free_mb}MB）。',
            })
            return

        file_id = str(uuid.uuid4())[:8]

        def progress_hook(d):
            # タイムアウトチェック
            elapsed = time.time() - progress_data[task_id]['started_at']
            if elapsed > TASK_TIMEOUT:
                raise TimeoutError('処理がタイムアウトしました。')

            if d['status'] == 'downloading':
                total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
                downloaded = d.get('downloaded_bytes', 0)
                if total > 0:
                    pct = int(downloaded / total * 80)
                    progress_data[task_id]['progress'] = pct
                    progress_data[task_id]['status'] = 'downloading'
            elif d['status'] == 'finished':
                progress_data[task_id]['progress'] = 80
                progress_data[task_id]['status'] = 'converting'

        # === 高速化ポイント ===
        # 1. concurrent_fragment_downloads で並列フラグメントDL
        # 2. preferredquality 192 で変換速度2倍（体感品質差なし）
        # 3. リトライ設定で接続失敗に対応
        ydl_opts = {
            'format': 'bestaudio/best',
            'outtmpl': str(DOWNLOAD_DIR / f'{file_id}_%(title)s.%(ext)s'),
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
            'ffmpeg_location': FFMPEG_PATH,
            'progress_hooks': [progress_hook],
            'quiet': True,
            'no_warnings': True,
            'extractor_args': {'youtube': {'player_client': ['android']}},
            'concurrent_fragment_downloads': 4,
            'retries': 15,
            'fragment_retries': 15,
            'socket_timeout': 10,
            'http_chunk_size': 5242880,  # 5MB chunks to bypass throttling
        }

        progress_data[task_id]['status'] = 'downloading'

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = info.get('title', 'audio')
            thumbnail = info.get('thumbnail', '')
            duration = info.get('duration', 0)
            channel = info.get('channel', 'Unknown')

            # MP3ファイルを探す
            mp3_files = list(DOWNLOAD_DIR.glob(f'{file_id}_*.mp3'))
            if mp3_files:
                filename = mp3_files[0].name
                progress_data[task_id].update({
                    'status': 'done',
                    'progress': 100,
                    'filename': filename,
                    'title': title,
                    'thumbnail': thumbnail,
                    'duration': format_duration(duration),
                    'channel': channel,
                })
                # キャッシュに登録
                url_cache[normalized_url] = {
                    'filename': filename,
                    'title': title,
                    'expires': time.time() + CACHE_TTL,
                }
                log.info(f"✅ Extracted: {title} -> {filename}")
            else:
                progress_data[task_id].update({
                    'status': 'error',
                    'error': 'MP3ファイルの生成に失敗しました。ffmpegが正しくインストールされているか確認してください。',
                })
                log.error("MP3 file not found after extraction")

    except TimeoutError as e:
        progress_data[task_id].update({
            'status': 'error',
            'error': str(e),
        })
        log.error(f"Timeout: {e}")
    except yt_dlp.utils.DownloadError as e:
        error_msg = str(e)
        if 'Video unavailable' in error_msg or 'Private video' in error_msg:
            user_msg = 'この動画は非公開または利用できません。'
        elif 'copyright' in error_msg.lower():
            user_msg = '著作権の制限により、この動画の音声を抽出できません。'
        elif 'Sign in' in error_msg:
            user_msg = 'この動画はログインが必要です。公開動画のURLを入力してください。'
        elif 'age' in error_msg.lower():
            user_msg = '年齢制限付きの動画のため、音声を抽出できません。'
        else:
            user_msg = f'ダウンロードエラー: 動画の取得に失敗しました。URLを確認してください。'
        progress_data[task_id].update({
            'status': 'error',
            'error': user_msg,
        })
        log.error(f"Download error: {error_msg}")
    except Exception as e:
        progress_data[task_id].update({
            'status': 'error',
            'error': f'予期せぬエラーが発生しました: {type(e).__name__}',
        })
        log.error(f"Unexpected error: {type(e).__name__}: {e}", exc_info=True)
    finally:
        download_semaphore.release()


# ───────────────────── ルーティング ─────────────────────

@app.route('/')
def index():
    cleanup_old_files()
    return render_template('index.html')


@app.route('/extract', methods=['POST'])
def extract():
    """統合エンドポイント: 情報取得 + ダウンロードを1回で実行"""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'リクエストが不正です。'}), 400

    url = data.get('url', '').strip()

    if not url:
        return jsonify({'error': 'URLを入力してください。'}), 400

    # URL正規化
    normalized_url, video_id = normalize_youtube_url(url)
    if not normalized_url or not video_id:
        return jsonify({'error': '有効なYouTube URLを入力してください。\n\n対応形式:\n• https://www.youtube.com/watch?v=...\n• https://youtu.be/...\n• https://www.youtube.com/shorts/...'}), 400

    # 動画IDの形式チェック
    if not re.match(r'^[\w-]{11}$', video_id):
        return jsonify({'error': '動画IDが不正です。URLを確認してください。'}), 400

    task_id = str(uuid.uuid4())

    thread = threading.Thread(
        target=extract_audio,
        args=(normalized_url, normalized_url, task_id),
        daemon=True,
    )
    thread.start()

    return jsonify({'task_id': task_id, 'video_id': video_id})


@app.route('/progress/<task_id>')
def get_progress(task_id):
    """SSEで進捗を返す"""
    def generate():
        empty_count = 0
        while True:
            data = progress_data.get(task_id)
            if data is None:
                empty_count += 1
                if empty_count > 10:
                    yield f"data: {json.dumps({'status': 'error', 'error': 'タスクが見つかりません。'}, ensure_ascii=False)}\n\n"
                    break
                yield f"data: {json.dumps({'status': 'preparing', 'progress': 0}, ensure_ascii=False)}\n\n"
            else:
                yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
                if data.get('status') in ('done', 'error'):
                    break

            time.sleep(0.5)

    return Response(
        generate(),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


@app.route('/file/<filename>')
def download_file(filename):
    """MP3ファイルをダウンロード"""
    # パストラバーサル対策
    if '/' in filename or '\\' in filename or '..' in filename:
        return jsonify({'error': '不正なファイル名です。'}), 400

    filepath = DOWNLOAD_DIR / filename
    if not filepath.exists():
        return jsonify({'error': 'ファイルが見つかりません。既に削除された可能性があります。'}), 404

    # ダウンロード名をサニタイズ（file_id部分を除去）
    download_name = filename
    if '_' in filename:
        download_name = '_'.join(filename.split('_')[1:])

    return send_file(
        filepath,
        as_attachment=True,
        download_name=download_name,
        mimetype='audio/mpeg',
    )


@app.route('/health')
def health():
    """ヘルスチェック"""
    ffmpeg_ok = os.path.isfile(FFMPEG_PATH)
    ok, free_mb = check_disk_space()
    return jsonify({
        'status': 'ok' if ffmpeg_ok and ok else 'degraded',
        'ffmpeg': ffmpeg_ok,
        'disk_free_mb': free_mb,
        'active_downloads': MAX_CONCURRENT - download_semaphore._value,
    })


# ───────────────────── 起動 ─────────────────────

if __name__ == '__main__':
    # RenderなどPaaSのポート、またはローカル用の8080ポート
    PORT = int(os.environ.get('PORT', 8080))

    print()
    print("=" * 55)
    print("  🎵 YouTube Audio Extractor")
    print("=" * 55)

    # ffmpegチェック
    if os.path.isfile(FFMPEG_PATH) or shutil.which('ffmpeg'):
        print(f"  ✅ ffmpeg OK: {FFMPEG_PATH}")
    else:
        print(f"  ⚠️  ffmpeg not found: {FFMPEG_PATH}")
        print("  MP3変換が失敗する可能性があります。")

    print()
    print(f"  🖥️  ローカル起動: http://localhost:{PORT}")
    print("  ※ Render等にデプロイされた場合は、発行された公開URLをご利用ください。")
    print("=" * 55)
    print()

    app.run(host='0.0.0.0', port=PORT, debug=False, threaded=True)
