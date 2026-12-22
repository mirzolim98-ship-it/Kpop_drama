import asyncio
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import edge_tts
import imageio_ffmpeg
from flask import Flask, Response, redirect, render_template_string, request, send_file
from google import genai
from google.genai import types
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from PIL import Image, ImageDraw, ImageFont, ImageOps


app = Flask(__name__)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR))).resolve()
STATE_FILE = DATA_DIR / "episode_state.json"

SCRIPT_MODEL = os.getenv("GEMINI_SCRIPT_MODEL", "gemini-3.5-flash-lite")
IMAGE_MODEL = os.getenv("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image")
YOUTUBE_SCOPE = ["https://www.googleapis.com/auth/youtube.upload"]

FPS = 25
WIDTH, HEIGHT = 720, 1280
SCENE_COUNT = 8
TOTAL_EPISODES = 40

LOCK = threading.Lock()
STATUS = {"running": False, "message": ""}

INITIAL_SUMMARY = (
    "Ji-hoon, an orphan working as a delivery rider, supports his "
    "girlfriend Ha-na's dream of becoming a K-pop idol."
)

CHARACTERS = (
    "Ji-hoon, episodes 1–18: Korean delivery rider, messy dark brown hair, "
    "dark gray jacket with a teal collar, white T-shirt and teal delivery backpack. "
    "Ji-hoon, episodes 19–40: the same man with styled dark hair and a tailored navy suit. "
    "Ha-na: Korean K-pop trainee, long wavy brown hair, cream blouse, purple bow, "
    "purple plaid skirt, white socks and sneakers. "
    "Tae-min: wealthy Korean agency heir, parted black hair, dark navy suit and luxury watch."
)


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"episode": 1, "last_summary": INITIAL_SUMMARY}


def save_state(state):
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temporary, STATE_FILE)


def latest_video_path(state):
    if state.get("video_name"):
        return DATA_DIR / state["video_name"]
    return DATA_DIR / "latest_kpop_drama.mp4"


def set_message(message):
    with LOCK:
        STATUS["message"] = message


def story_arc(episode):
    if episode <= 10:
        return "Ji-hoon sacrifices his time and money to support Ha-na's K-pop training."
    if episode <= 18:
        return "Ha-na becomes famous and leaves Ji-hoon for wealthy agency heir Tae-min."
    if episode <= 28:
        return "Ji-hoon discovers his biological parents own a major entertainment company."
    return "Ji-hoon's family buys Ha-na's agency, and she regrets betraying him."


def generate_script(client, episode, previous_summary):
    prompt = f"""
Write episode {episode} of a 40-episode English-language vertical K-pop drama.
Story arc: {story_arc(episode)}
Previous episode: {previous_summary}
Character designs: {CHARACTERS}

Write exactly eight scenes, each with one clear visual action and 8–12 words
of English narration. Start with a strong visual hook and end on a cliffhanger.
Return a JSON object with title, summary, and scenes.
Each object in scenes must have narration and image_prompt.
"""
    response = client.models.generate_content(
        model=SCRIPT_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    data = json.loads(response.text or "{}")

    if not isinstance(data, dict):
        raise ValueError("Ssenariy JSON obyekt bo‘lishi kerak")

    for key in ("title", "summary"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f"Ssenariyda {key} maydoni bo‘sh")

    scenes = data.get("scenes")
    if not isinstance(scenes, list) or len(scenes) != SCENE_COUNT:
        raise ValueError("Gemini aniq 8 ta sahna qaytarishi kerak")

    for scene in scenes:
        if not isinstance(scene, dict):
            raise ValueError("Sahna formati noto‘g‘ri")
        for key in ("narration", "image_prompt"):
            if not isinstance(scene.get(key), str) or not scene[key].strip():
                raise ValueError(f"Sahnada {key} maydoni bo‘sh")

    return data


def generate_image(client, episode, scene_prompt, output_path):
    prompt = (
        f"Episode {episode}. {CHARACTERS} "
        f"Scene: {scene_prompt}. "
        "One vertical 9:16 image, cinematic semi-realistic 3D Korean drama, "
        "natural proportions, no subtitles or logos."
    )
    response = client.models.generate_content(
        model=IMAGE_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_modalities=["IMAGE"],
            image_config=types.ImageConfig(aspect_ratio="9:16"),
        ),
    )
    for candidate in response.candidates or []:
        if candidate.content:
            for part in candidate.content.parts or []:
                if part.inline_data and part.inline_data.data:
                    output_path.write_bytes(part.inline_data.data)
                    return
    raise RuntimeError("Gemini sahna rasmini qaytarmadi")


def add_caption(source, destination, caption):
    with Image.open(source) as original:
        image = ImageOps.fit(
            original.convert("RGB"),
            (WIDTH, HEIGHT),
            method=Image.Resampling.LANCZOS,
        )

    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 38)
    except OSError:
        font = ImageFont.load_default()

    lines = []
    line = ""
    for word in caption.upper().split():
        candidate = f"{line} {word}".strip()
        if line and draw.textlength(candidate, font=font) > WIDTH - 90:
            lines.append(line)
            line = word
        else:
            line = candidate
    if line:
        lines.append(line)

    y = 1020 - len(lines) * 54
    for line in lines:
        width = draw.textlength(line, font=font)
        x = (WIDTH - width) / 2
        draw.rectangle((x - 14, y - 3, x + width + 14, y + 50), fill="black")
        draw.text((x, y), line, font=font, fill=(255, 225, 50))
        y += 54

    image.save(destination, "JPEG", quality=92)


async def generate_voice(text, path):
    voice = edge_tts.Communicate(text, "en-US-AvaNeural", rate="+8%")
    await asyncio.wait_for(voice.save(str(path)), timeout=90)


def audio_duration(ffmpeg, path):
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr)
    if not match:
        raise RuntimeError("Audio davomiyligi aniqlanmadi")
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def run_ffmpeg(ffmpeg, arguments):
    result = subprocess.run(
        [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *arguments],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode:
        raise RuntimeError(f"FFmpeg: {result.stderr.strip()}")


def make_clip(client, ffmpeg, episode, index, scene, directory):
    source = directory / f"source_{index}.img"
    image = directory / f"caption_{index}.jpg"
    audio = directory / f"voice_{index}.mp3"
    clip = directory / f"clip_{index}.mp4"

    narration = scene["narration"].strip()
    generate_image(client, episode, scene["image_prompt"], source)
    add_caption(source, image, narration)
    asyncio.run(generate_voice(narration, audio))

    frames = math.ceil(max(4.0, audio_duration(ffmpeg, audio)) * FPS)
    progress = f"on/{max(frames - 1, 1)}"
    zoom = f"1+0.12*{progress}" if index % 2 == 0 else f"1.12-0.12*{progress}"
    motion = (
        f"scale=1080:1920,zoompan=z='{zoom}':"
        "x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':"
        f"d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
    )

    run_ffmpeg(
        ffmpeg,
        [
            "-i", str(image), "-i", str(audio),
            "-vf", motion, "-af", "apad",
            "-t", str(frames / FPS),
            "-c:v", "libx264", "-preset", "veryfast",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "48000", "-ac", "2",
            str(clip),
        ],
    )
    return clip


def upload_to_youtube(video_path, title, episode):
    token_json = os.getenv("YOUTUBE_TOKEN_JSON", "").strip()
    if not token_json:
        raise RuntimeError("YOUTUBE_TOKEN_JSON sozlanmagan")

    credentials = Credentials.from_authorized_user_info(
        json.loads(token_json), scopes=YOUTUBE_SCOPE
    )
    privacy = os.getenv("YOUTUBE_PRIVACY", "private").strip().lower()
    if privacy not in {"private", "unlisted", "public"}:
        raise ValueError("YOUTUBE_PRIVACY qiymati noto‘g‘ri")

    safe_title = title.strip().replace("<", "").replace(">", "")
    with build("youtube", "v3", credentials=credentials, cache_discovery=False) as youtube:
        upload = youtube.videos().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": f"Episode {episode} | {safe_title}"[:100],
                    "description": "An original K-pop anime drama. #Shorts #KpopDrama",
                    "categoryId": "24",
                },
                "status": {"privacyStatus": privacy},
            },
            media_body=MediaFileUpload(
                str(video_path),
                mimetype="video/mp4",
                chunksize=4 * 1024 * 1024,
                resumable=True,
            ),
        )
        result = None
        while result is None:
            progress, result = upload.next_chunk(num_retries=3)
            if progress is not None:
                set_message(f"YouTube’ga yuklanmoqda: {progress.progress():.0%}")
        return result["id"]


def build_episode_worker():
    stage = "Video yaratish"
    try:
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            set_message("Render Environment bo‘limida GEMINI_API_KEY topilmadi.")
            return

        state = load_state()
        episode = int(state["episode"])
        if episode > TOTAL_EPISODES:
            set_message("40 ta qism yakunlangan.")
            return

        previous_summary = state["last_summary"]
        client = genai.Client(api_key=api_key)
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

        stage = "Ssenariy"
        set_message(f"{episode}-qism ssenariysi yozilmoqda…")
        script = generate_script(client, episode, previous_summary)
        video_path = DATA_DIR / f"episode_{episode:02d}.mp4"

        with tempfile.TemporaryDirectory(dir=DATA_DIR, prefix="render_") as folder:
            directory = Path(folder)
            clips = []

            for index, scene in enumerate(script["scenes"]):
                stage = f"{index + 1}-sahna"
                set_message(f"{episode}-qism: {index + 1}/{SCENE_COUNT} sahna…")
                clips.append(make_clip(client, ffmpeg, episode, index, scene, directory))

            stage = "MP4 yig‘ish"
            set_message("Sahnalar bitta MP4 faylga yig‘ilmoqda…")
            concat_path = directory / "clips.txt"
            concat_path.write_text(
                "".join(f"file '{clip.name}'\n" for clip in clips),
                encoding="utf-8",
            )
            finished = directory / "finished.mp4"
            run_ffmpeg(
                ffmpeg,
                [
                    "-f", "concat", "-safe", "1", "-i", str(concat_path),
                    "-c", "copy", "-movflags", "+faststart", str(finished),
                ],
            )
            os.replace(finished, video_path)

        state.update(
            episode=episode + 1,
            last_summary=script["summary"],
            video_name=video_path.name,
            latest_episode=episode,
            latest_title=script["title"].strip(),
            youtube_id="",
        )
        save_state(state)

        if not os.getenv("YOUTUBE_TOKEN_JSON", "").strip():
            set_message(f"{episode}-qism tayyor. YouTube ulanishi hali sozlanmagan.")
            return

        stage = "YouTube’ga yuklash"
        set_message(f"{episode}-qism YouTube’ga yuklanmoqda…")
        state["youtube_id"] = upload_to_youtube(video_path, state["latest_title"], episode)
        save_state(state)
        set_message(f"{episode}-qism YouTube’ga yuklandi.")

    except Exception:
        app.logger.exception("%s bosqichida xato", stage)
        if stage == "YouTube’ga yuklash":
            set_message(
                "MP4 tayyor. YouTube yuklash natijasini tasdiqlab bo‘lmadi. "
                "YouTube Studio va Render Logs’ni tekshiring."
            )
        else:
            set_message(f"{stage} bosqichida xato. Tafsilotlar Render Logs’da.")
    finally:
        with LOCK:
            STATUS["running"] = False


@app.before_request
def protect_app():
    password = os.getenv("APP_PASSWORD", "")
    auth = request.authorization
    if password and auth and auth.username == "admin":
        if secrets.compare_digest(
            (auth.password or "").encode("utf-8"), password.encode("utf-8")
        ):
            return None
    if not password:
        return "Render Environment bo‘limida APP_PASSWORD ni sozlang.", 503
    return Response(
        "Kirish uchun admin foydalanuvchisi va APP_PASSWORD kerak.",
        status=401,
        headers={"WWW-Authenticate": 'Basic realm="Drama Studio", charset="UTF-8"'},
    )


PAGE = """
<!doctype html>
<html lang="uz">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    {% if running %}<meta http-equiv="refresh" content="5">{% endif %}
    <title>K-Pop Drama Studio</title>
    <style>
        body { background:#151522; color:#fff; font:16px system-ui; padding:24px; }
        main { max-width:440px; margin:48px auto; padding:24px; background:#242438;
               border-radius:16px; }
        button, a { display:inline-block; margin:8px 10px 8px 0; }
        button { padding:10px 16px; border:0; border-radius:8px; cursor:pointer; }
        a { color:#a9dcff; }
    </style>
</head>
<body>
<main>
    <h1>K-Pop Drama Studio</h1>
    {% if episode <= 40 %}
        <p>Navbatdagi qism <strong>{{ episode }} / 40</strong></p>
        <form action="/generate" method="post">
            <button {% if running %}disabled{% endif %}>
                {% if running %}Tayyorlanmoqda…{% else %}Qism yaratish{% endif %}
            </button>
        </form>
    {% else %}
        <p>40 ta qism yakunlangan.</p>
    {% endif %}
    {% if message %}<p role="status">{{ message }}</p>{% endif %}
    {% if has_video %}<a href="/download">Oxirgi MP4 faylni olish</a>{% endif %}
    {% if youtube_id %}
        <a href="https://studio.youtube.com/video/{{ youtube_id }}/edit">
            YouTube Studio’da ochish
        </a>
    {% endif %}
</main>
</body>
</html>
"""


@app.get("/")
def index():
    state = load_state()
    with LOCK:
        status = STATUS.copy()
    return render_template_string(
        PAGE,
        episode=state["episode"],
        has_video=latest_video_path(state).is_file(),
        youtube_id=state.get("youtube_id"),
        **status,
    )


@app.post("/generate")
def generate():
    with LOCK:
        if STATUS["running"] or int(load_state()["episode"]) > TOTAL_EPISODES:
            return redirect("/")
        STATUS.update(running=True, message="Qism yaratish boshlandi…")

    try:
        threading.Thread(target=build_episode_worker, daemon=True).start()
    except RuntimeError:
        with LOCK:
            STATUS.update(running=False, message="Fon jarayoni ishga tushmadi.")
        app.logger.exception("Fon jarayoni ishga tushmadi")
    return redirect("/")


@app.get("/download")
def download():
    path = latest_video_path(load_state())
    if not path.is_file():
        return "Video topilmadi", 404
    return send_file(path, as_attachment=True)


def authorize_youtube():
    flow = InstalledAppFlow.from_client_secrets_file(
        "client_secrets.json", YOUTUBE_SCOPE
    )
    credentials = flow.run_local_server(port=0, prompt="consent")
    if not credentials.refresh_token:
        raise RuntimeError("Google refresh token bermadi")
    token_path = Path("youtube_token.json")
    with token_path.open("x", encoding="utf-8") as file:
        file.write(credentials.to_json())
    print("YouTube ruxsati youtube_token.json fayliga saqlandi.")


if __name__ == "__main__":
    if sys.argv[1:] == ["authorize-youtube"]:
        authorize_youtube()
    else:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
