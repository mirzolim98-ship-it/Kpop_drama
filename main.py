import asyncio
import hmac
import json
import math
import os
import re
import subprocess
import tempfile
import textwrap
import threading
from pathlib import Path
from urllib.parse import quote

import edge_tts
import imageio_ffmpeg
import requests
from flask import Flask, Response, redirect, render_template_string, request, send_file, url_for
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from openai import OpenAI
from PIL import Image, ImageDraw, ImageFont


app = Flask(__name__)

APP_PASSWORD = os.getenv("APP_PASSWORD", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
POLLINATIONS_API_KEY = os.getenv("POLLINATIONS_API_KEY", "").strip()

gemini = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
openai_client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

DATA_DIR = Path(os.getenv("DATA_DIR", ".")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)

STATE_FILE = DATA_DIR / "episode_state.json"
LATEST_VIDEO = DATA_DIR / "latest_kpop_drama.mp4"
JOB_LOCK = threading.Lock()
STATUS = {"running": False, "message": ""}

CHARACTERS = (
    "High-end 3D semi-realistic Korean drama animation, cinematic lighting. "
    "Ji-hoon, the poor courier: young Korean man, messy dark brown hair, "
    "dark grey bomber jacket with a teal collar, white T-shirt, dark trousers, "
    "large teal delivery backpack. From episode 19 onward he is a rich heir "
    "with styled wavy hair and a tailored navy suit. "
    "Ha-na: young Korean woman, long wavy brown hair, cream puff-sleeve blouse, "
    "purple ribbon bow, purple-and-white plaid skirt, white socks and sneakers. "
    "Tae-min: young Korean man, sharply parted black hair, dark navy designer suit "
    "and luxury watch."
)

YOUTUBE_SCOPE = "https://www.googleapis.com/auth/youtube.upload"


@app.before_request
def check_auth():
    if request.endpoint == "health":
        return None

    if not APP_PASSWORD:
        return Response("Render Environment bo‘limida APP_PASSWORD ni sozlang.", 503)

    auth = request.authorization
    if (
        auth
        and auth.type == "basic"
        and auth.username == "admin"
        and hmac.compare_digest(
            (auth.password or "").encode("utf-8"),
            APP_PASSWORD.encode("utf-8"),
        )
    ):
        return None

    return Response(
        "Kirish uchun admin va APP_PASSWORD kerak.",
        401,
        {"WWW-Authenticate": 'Basic realm="K-Pop Drama Studio"'},
    )


def load_state():
    if STATE_FILE.is_file():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))

    return {
        "episode": 1,
        "last_summary": (
            "Ji-hoon is a poor orphan delivery rider who supports "
            "his girlfriend Ha-na's K-pop trainee dream."
        ),
    }


def save_state(episode, summary):
    pending = STATE_FILE.with_suffix(".tmp")
    pending.write_text(
        json.dumps(
            {"episode": episode, "last_summary": summary},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    os.replace(pending, STATE_FILE)


def get_story_arc(episode):
    if episode <= 10:
        return "Ji-hoon sacrifices everything to pay for Ha-na's training. She loves him."
    if episode <= 18:
        return "Ha-na debuts, becomes famous and leaves Ji-hoon for rich heir Tae-min."
    if episode <= 28:
        return "Ji-hoon discovers his parents own Korea's biggest entertainment empire."
    return "Ji-hoon's family buys the agency. Ha-na realizes Ji-hoon is her new boss."


def parse_script(raw):
    script = json.loads(raw)
    scenes = script["scenes"]

    if not isinstance(scenes, list) or len(scenes) != 8:
        raise ValueError("Ssenariyda 8 ta sahna bo‘lishi kerak.")

    for key in ("title", "summary"):
        if not isinstance(script.get(key), str) or not script[key].strip():
            raise ValueError(f"Ssenariyda {key} yetishmayapti.")

    for scene in scenes:
        for key in ("narration", "image_prompt"):
            if not isinstance(scene.get(key), str) or not scene[key].strip():
                raise ValueError(f"Sahnada {key} yetishmayapti.")

    return script


def generate_script(episode, last_summary):
    prompt = (
        f"Write episode {episode} of a 40-episode English K-pop vertical drama.\n"
        f"Current story arc: {get_story_arc(episode)}\n"
        f"Previous episode summary: {last_summary}\n"
        f"Character guide: {CHARACTERS}\n"
        "Create exactly 8 scenes, about 4 seconds each. End with a hook. "
        "Keep narration in English, 8 to 12 words per scene. "
        "Each image prompt must describe the visible character, action and location. "
        "Return only JSON with title, summary and scenes. "
        "Each scene must have narration and image_prompt."
    )

    if gemini:
        try:
            response = gemini.models.generate_content(
                model=os.getenv("GEMINI_SCRIPT_MODEL", "gemini-3.5-flash-lite"),
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            return parse_script(response.text)
        except Exception as exc:
            app.logger.warning("Gemini ssenariy xatosi: %s", type(exc).__name__)
            if not openai_client:
                raise

    if not openai_client:
        raise RuntimeError("GEMINI_API_KEY yoki OPENAI_API_KEY sozlanmagan.")

    response = openai_client.chat.completions.create(
        model=os.getenv("OPENAI_SCRIPT_MODEL", "gpt-4o-mini"),
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
    )
    return parse_script(response.choices[0].message.content)


def generate_speech(text, output):
    if openai_client:
        try:
            with openai_client.audio.speech.with_streaming_response.create(
                model=os.getenv("OPENAI_TTS_MODEL", "gpt-4o-mini-tts"),
                voice="coral",
                input=text,
                response_format="mp3",
            ) as response:
                response.stream_to_file(output)
            return
        except Exception as exc:
            app.logger.warning("OpenAI ovoz xatosi: %s", type(exc).__name__)

    voice = edge_tts.Communicate(text, "en-US-AvaNeural", rate="+8%")
    asyncio.run(voice.save(str(output)))


def generate_image(prompt, episode, output):
    if not POLLINATIONS_API_KEY:
        raise RuntimeError("POLLINATIONS_API_KEY sozlanmagan.")

    full_prompt = (
        f"Episode {episode}. {prompt}. {CHARACTERS} "
        "Show only characters described in this scene. "
        "Vertical 9:16 composition. No text, overlays or logos."
    )

    with requests.get(
        f"https://gen.pollinations.ai/image/{quote(full_prompt, safe='')}",
        params={
            "model": os.getenv(
                "POLLINATIONS_IMAGE_MODEL", "black-forest-labs/flux.1-schnell"
            ),
            "width": 720,
            "height": 1280,
        },
        headers={"Authorization": f"Bearer {POLLINATIONS_API_KEY}"},
        timeout=(10, 120),
    ) as response:
        if not response.ok:
            raise RuntimeError(f"Pollinations HTTP {response.status_code}")
        output.write_bytes(response.content)


def add_captions(path, text):
    with Image.open(path) as source:
        image = source.convert("RGB").resize((720, 1280))

    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 40
        )
    except OSError:
        font = ImageFont.load_default()

    y = 880
    for line in textwrap.wrap(text.upper(), width=24):
        left, top, right, bottom = draw.textbbox((0, 0), line, font=font)
        width = right - left
        height = bottom - top
        x = (720 - width) / 2
        draw.rectangle(
            (x - 16, y - 8, x + width + 16, y + height + 12),
            fill="black",
        )
        draw.text((x - left, y - top), line, font=font, fill=(255, 225, 50))
        y += height + 22

    image.save(path, "JPEG", quality=92)


def audio_duration(ffmpeg, path):
    result = subprocess.run(
        [ffmpeg, "-i", path],
        capture_output=True,
        text=True,
    )
    match = re.search(
        r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
        result.stderr,
    )
    if not match:
        raise RuntimeError("Ovoz davomiyligi aniqlanmadi.")

    hours, minutes, seconds = map(float, match.groups())
    return hours * 3600 + minutes * 60 + seconds


def motion_filter(index, frames):
    center_x = "iw/2-iw/zoom/2"
    center_y = "ih/2-ih/zoom/2"

    if index % 3 == 0:
        zoom = "min(zoom+0.0025,1.25)"
        x = center_x
    elif index % 3 == 1:
        zoom = "if(lte(zoom,1.0),1.25,max(1.001,zoom-0.0025))"
        x = center_x
    else:
        zoom = "1.18"
        x = f"(iw-iw/zoom)*(on/{frames})"

    return (
        f"scale=1080:1920,zoompan=z='{zoom}':d={frames}:"
        f"x='{x}':y='{center_y}':s=720x1280:fps=25"
    )


def render_episode(episode, script):
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    ffmpeg_cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]

    with tempfile.TemporaryDirectory(dir=DATA_DIR) as folder:
        work = Path(folder)
        clips = []

        for index, scene in enumerate(script["scenes"]):
            STATUS["message"] = f"Sahna {index + 1}/8 tayyorlanmoqda..."

            image = work / f"scene_{index}.jpg"
            audio = work / f"scene_{index}.mp3"
            clip = work / f"scene_{index}.mp4"

            generate_image(scene["image_prompt"], episode, image)
            add_captions(image, scene["narration"])
            generate_speech(scene["narration"], audio)

            duration = max(4.0, audio_duration(ffmpeg, audio) + 0.15)
            frames = math.ceil(duration * 25)

            subprocess.run(
                ffmpeg_cmd
                + [
                    "-i", image,
                    "-i", audio,
                    "-vf", motion_filter(index, frames),
                    "-af", "apad",
                    "-t", f"{frames / 25:.2f}",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac",
                    "-ar", "48000",
                    "-ac", "1",
                    clip,
                ],
                check=True,
            )
            clips.append(clip)

        STATUS["message"] = "Sahnalar bitta MP4 fayliga birlashtirilmoqda..."
        manifest = work / "clips.txt"
        manifest.write_text(
            "".join(f"file '{clip.name}'\n" for clip in clips),
            encoding="utf-8",
        )

        output = work / "episode.mp4"
        subprocess.run(
            ffmpeg_cmd
            + [
                "-f", "concat",
                "-safe", "0",
                "-i", manifest,
                "-c", "copy",
                "-movflags", "+faststart",
                output,
            ],
            check=True,
        )
        os.replace(output, LATEST_VIDEO)


def upload_to_youtube(script, token_json):
    credentials = Credentials.from_authorized_user_info(
        json.loads(token_json),
        scopes=[YOUTUBE_SCOPE],
    )
    media = MediaFileUpload(
        str(LATEST_VIDEO),
        mimetype="video/mp4",
        resumable=True,
    )
    with build("youtube", "v3", credentials=credentials, cache_discovery=False) as youtube:
        result = youtube.videos().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": script["title"][:100],
                    "description": (
                        f"{script['summary']}\n\nAI-generated imagery and narration."
                    )[:5000],
                    "categoryId": "24",
                },
                "status": {
                    "privacyStatus": os.getenv("YOUTUBE_PRIVACY", "private")
                },
            },
            media_body=media,
        ).execute(num_retries=2)

    return result["id"]


def build_episode_worker():
    try:
        state = load_state()
        episode = state["episode"]

        if episode > 40:
            STATUS["message"] = "40 ta qism tugagan."
            return

        if not POLLINATIONS_API_KEY:
            raise RuntimeError("POLLINATIONS_API_KEY sozlanmagan.")

        STATUS["message"] = f"{episode}-qism ssenariysi yozilmoqda..."
        script = generate_script(episode, state["last_summary"])

        render_episode(episode, script)
        save_state(episode + 1, script["summary"])
        STATUS["message"] = f"{episode}-qism tayyor. MP4 faylini yuklab olishingiz mumkin."

        token_json = os.getenv("YOUTUBE_TOKEN_JSON", "").strip()
        if token_json:
            STATUS["message"] = "Video tayyor. YouTube’ga yuklanmoqda..."
            try:
                video_id = upload_to_youtube(script, token_json)
                STATUS["message"] = f"YouTube’ga yuklandi: https://youtu.be/{video_id}"
            except Exception as exc:
                app.logger.error("YouTube yuklash xatosi: %s", type(exc).__name__)
                STATUS["message"] = "MP4 tayyor. YouTube’ga yuklashda xato yuz berdi."

    except Exception as exc:
        app.logger.error("Qism yaratish xatosi: %s", type(exc).__name__)
        message = str(exc)
        if type(exc) is RuntimeError and message.startswith(
            ("POLLINATIONS_API_KEY", "Pollinations HTTP", "GEMINI_API_KEY", "Ovoz davomiyligi")
        ):
            STATUS["message"] = f"Qism yaratilmadi. {message}"
        else:
            STATUS["message"] = "Qism yaratilmadi. Render Logs bo‘limini tekshiring."

    finally:
        STATUS["running"] = False
        JOB_LOCK.release()


PAGE = """
<!DOCTYPE html>
<html lang="uz">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>K-Pop Drama Studio</title>
{% if running %}<meta http-equiv="refresh" content="5">{% endif %}
<style>
body {background:#12121a;color:white;font:18px sans-serif;padding:2rem}
main {max-width:32rem;margin:auto}
button {padding:.7rem 1rem}
a {color:#8ee2f9}
</style>
</head>
<body>
<main>
  <h1>K-Pop Drama Studio</h1>
  {% if episode <= 40 %}
    <p>Keyingi qism {{ episode }}/40</p>
    <form method="post" action="{{ url_for('generate') }}">
      <button type="submit" {% if running %}disabled{% endif %}>Qism yaratish</button>
    </form>
  {% else %}
    <p>40 ta qism tugagan.</p>
  {% endif %}
  {% if message %}<p>{{ message }}</p>{% endif %}
  {% if has_video and not running %}
    <a href="{{ url_for('download') }}">MP4 faylini yuklab olish</a>
  {% endif %}
</main>
</body>
</html>
"""


@app.get("/health")
def health():
    return "OK"


@app.get("/")
def index():
    return render_template_string(
        PAGE,
        episode=load_state()["episode"],
        has_video=LATEST_VIDEO.is_file(),
        **STATUS,
    )


@app.post("/generate")
def generate():
    if JOB_LOCK.acquire(blocking=False):
        STATUS.update(running=True, message="Qism yaratish boshlandi...")
        try:
            threading.Thread(target=build_episode_worker, daemon=True).start()
        except RuntimeError:
            STATUS.update(running=False, message="Vazifani ishga tushirib bo‘lmadi.")
            JOB_LOCK.release()

    return redirect(url_for("index"))


@app.get("/download")
def download():
    if not LATEST_VIDEO.is_file():
        return "Video topilmadi.", 404
    return send_file(LATEST_VIDEO, as_attachment=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
