import asyncio
import base64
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

GEMINI_SCRIPT_MODEL = os.getenv("GEMINI_SCRIPT_MODEL", "gemini-3.5-flash-lite")
POLLINATIONS_IMAGE_MODEL = os.getenv(
    "POLLINATIONS_IMAGE_MODEL", "google/gemini-3.1-flash-image"
)
POLLINATIONS_VIDEO_MODEL = os.getenv(
    "POLLINATIONS_VIDEO_MODEL", "alibaba/wan-2.2-fast"
)

gemini = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
openai_client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

DATA_DIR = Path(os.getenv("DATA_DIR", ".")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "episode_state.json"
LATEST_VIDEO = DATA_DIR / "latest_kpop_drama.mp4"

JOB_LOCK = threading.Lock()
STATUS = {"running": False, "message": ""}

CHARACTERS = (
    "Semi-realistic 3D Korean drama animation with cinematic lighting. "
    "Ji-hoon is a young Korean courier with messy dark brown hair, a dark grey "
    "bomber jacket with a teal collar, a white T-shirt, and a teal delivery backpack. "
    "Starting in episode 19, Ji-hoon has styled wavy hair and a tailored navy suit. "
    "Ha-na has long wavy brown hair, a cream blouse, a purple ribbon, and a plaid skirt. "
    "Tae-min has sharply parted black hair, a dark navy designer suit, and a watch."
)


@app.before_request
def require_login():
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
        "Username: admin. Password: Render’dagi APP_PASSWORD.",
        401,
        {"WWW-Authenticate": 'Basic realm="K-Pop Drama Studio"'},
    )


def load_state():
    if STATE_FILE.is_file():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))

    return {
        "episode": 1,
        "last_summary": (
            "Ji-hoon works as a courier to support Ha-na's dream of becoming a K-pop idol."
        ),
    }


def save_state(episode, summary):
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"episode": episode, "last_summary": summary}, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(temporary, STATE_FILE)


def story_arc(episode):
    if episode <= 10:
        return "Ji-hoon sacrifices everything to pay for Ha-na's idol training."
    if episode <= 18:
        return "Ha-na becomes famous and leaves Ji-hoon for Tae-min."
    if episode <= 28:
        return "Ji-hoon discovers his parents own a major entertainment empire."
    return "Ji-hoon's family buys the agency, and Ha-na finds out he is her new boss."


def parse_script(raw):
    script = json.loads(raw)
    if not isinstance(script, dict):
        raise ValueError("Ssenariy JSON obyekt bo‘lishi kerak.")

    for key in ("title", "summary"):
        value = script.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Ssenariyda {key} yetishmayapti.")

    scenes = script.get("scenes")
    if not isinstance(scenes, list) or len(scenes) != 8:
        raise ValueError("Ssenariyda aynan 8 ta sahna bo‘lishi kerak.")

    for scene in scenes:
        if not isinstance(scene, dict):
            raise ValueError("Sahna formati yaroqsiz.")
        for key in ("narration", "image_prompt", "motion_prompt"):
            value = scene.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Sahnada {key} yetishmayapti.")

    return script


def generate_script(episode, summary):
    prompt = (
        f"Write episode {episode} of a 40-part English K-pop vertical drama.\n"
        f"Current arc: {story_arc(episode)}\n"
        f"Previous summary: {summary}\n"
        f"Character guide: {CHARACTERS}\n"
        "Return only JSON with title, summary and exactly 8 scenes. "
        "Each scene must have narration, image_prompt and motion_prompt. "
        "Narration must be 8-12 English words. Image_prompt describes the first frame, "
        "including visible characters, location and pose. Motion_prompt describes "
        "one visible physical action a character performs during the next few seconds. "
        "Use actions like walking, turning, reaching or handing over an object. "
        "End with a cliffhanger."
    )

    if gemini:
        try:
            result = gemini.models.generate_content(
                model=GEMINI_SCRIPT_MODEL,
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            return parse_script(result.text)
        except Exception as exc:
            app.logger.warning("Gemini ssenariy xatosi: %s", type(exc).__name__)
            if not openai_client:
                raise

    if not openai_client:
        raise RuntimeError("GEMINI_API_KEY yoki OPENAI_API_KEY sozlanmagan.")

    result = openai_client.chat.completions.create(
        model=os.getenv("OPENAI_SCRIPT_MODEL", "gpt-4o-mini"),
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
    )
    return parse_script(result.choices[0].message.content)


def pollinations_headers():
    if not POLLINATIONS_API_KEY:
        raise RuntimeError("POLLINATIONS_API_KEY sozlanmagan.")
    if not POLLINATIONS_API_KEY.isascii():
        raise RuntimeError("POLLINATIONS_API_KEY qiymatiga ortiqcha belgi qo‘shilgan.")
    return {"Authorization": f"Bearer {POLLINATIONS_API_KEY}"}


def generate_image(scene, episode, output):
    prompt = (
        f"Episode {episode}. {scene['image_prompt']}. {CHARACTERS} "
        "Show only the characters present in this scene. Vertical 9:16. No text or logos."
    )
    with requests.get(
        f"https://gen.pollinations.ai/image/{quote(prompt, safe='')}",
        params={"model": POLLINATIONS_IMAGE_MODEL, "width": 720, "height": 1280},
        headers=pollinations_headers(),
        timeout=(10, 120),
    ) as response:
        if not response.ok:
            raise RuntimeError(f"Pollinations rasm xatosi HTTP {response.status_code}.")
        output.write_bytes(response.content)

    with Image.open(output) as image:
        first_frame = image.convert("RGB").resize((720, 1280))
    first_frame.save(output, format="JPEG", quality=88)


def animate_scene(scene, image, output):
    encoded_image = base64.b64encode(image.read_bytes()).decode("ascii")
    motion = (
        f"Animate this exact first frame. {scene['motion_prompt']} "
        "The character must visibly perform the action. Preserve faces, clothing "
        "and setting. Keep the camera mostly steady and the frame vertical. No text."
    )
    with requests.post(
        "https://gen.pollinations.ai/v1/chat/completions",
        headers=pollinations_headers(),
        json={
            "model": POLLINATIONS_VIDEO_MODEL,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": motion},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{encoded_image}"},
                        },
                    ],
                }
            ],
        },
        timeout=(10, 300),
    ) as response:
        if not response.ok:
            raise RuntimeError(f"Pollinations video xatosi HTTP {response.status_code}.")

        link = response.links.get("output", {}).get("url")
        if not link:
            content = response.json()["choices"][0]["message"]["content"]
            urls = re.findall(r"https://[^\s<>)\]]+", content or "")
            link = urls[-1] if urls else ""

    if not link.startswith("https://"):
        raise RuntimeError("Pollinations video havolasi qaytmadi.")

    with requests.get(link, stream=True, timeout=(10, 120)) as response:
        if not response.ok:
            raise RuntimeError(f"Pollinations video yuklash xatosi HTTP {response.status_code}.")
        with output.open("wb") as video:
            for chunk in response.iter_content(chunk_size=262144):
                video.write(chunk)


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


def make_captions(text, output):
    overlay = Image.new("RGBA", (720, 1280))
    draw = ImageDraw.Draw(overlay)

    try:
        font = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 40
        )
    except OSError:
        font = ImageFont.load_default()

    y = 930
    for line in textwrap.wrap(text.upper(), width=24):
        left, top, right, bottom = draw.textbbox((0, 0), line, font=font)
        width = right - left
        height = bottom - top
        x = (720 - width) / 2
        draw.rectangle(
            (x - 16, y - 8, x + width + 16, y + height + 12),
            fill=(0, 0, 0, 220),
        )
        draw.text((x - left, y - top), line, font=font, fill=(255, 225, 50, 255))
        y += height + 22

    overlay.save(output)


def media_duration(ffmpeg, path):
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
        raise RuntimeError(f"Media davomiyligi aniqlanmadi: {path.name}")

    hours, minutes, seconds = map(float, match.groups())
    return hours * 3600 + minutes * 60 + seconds


def render_episode(episode, script):
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    video_filter = (
        "[0:v]scale=720:1280:force_original_aspect_ratio=increase,"
        "crop=720:1280,setsar=1,fps=25,"
        "tpad=stop_mode=clone:stop_duration=30[base];"
        "[base][1:v]overlay[v]"
    )

    with tempfile.TemporaryDirectory(dir=DATA_DIR) as folder:
        work = Path(folder)
        clips = []

        for index, scene in enumerate(script["scenes"], start=1):
            image = work / f"image_{index}.jpg"
            motion = work / f"motion_{index}.mp4"
            caption = work / f"caption_{index}.png"
            audio = work / f"voice_{index}.mp3"
            clip = work / f"clip_{index}.mp4"

            STATUS["message"] = f"Sahna {index}/8: rasm yaratilmoqda..."
            generate_image(scene, episode, image)

            STATUS["message"] = f"Sahna {index}/8: qahramonlar harakatlantirilmoqda..."
            animate_scene(scene, image, motion)

            STATUS["message"] = f"Sahna {index}/8: ovoz va subtitr qo‘shilmoqda..."
            generate_speech(scene["narration"], audio)
            make_captions(scene["narration"], caption)
            duration = max(4.0, media_duration(ffmpeg, audio) + 0.15)
            duration = math.ceil(duration * 25) / 25

            subprocess.run(
                command + [
                    "-filter_complex_threads", "1",
                    "-i", motion, "-i", caption, "-i", audio,
                    "-filter_complex", video_filter,
                    "-map", "[v]", "-map", "2:a:0",
                    "-af", "apad", "-t", f"{duration:.2f}",
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-ar", "48000", "-ac", "1",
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
            command + [
                "-f", "concat", "-safe", "0", "-i", manifest,
                "-c", "copy", "-movflags", "+faststart", output,
            ],
            check=True,
        )
        os.replace(output, LATEST_VIDEO)


def upload_youtube(script, token):
    credentials = Credentials.from_authorized_user_info(
        json.loads(token),
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    body = {
        "snippet": {
            "title": script["title"][:100],
            "description": (
                f"{script['summary']}\n\nAI-generated animation and narration."
            )[:5000],
            "categoryId": "24",
        },
        "status": {"privacyStatus": os.getenv("YOUTUBE_PRIVACY", "private")},
    }
    media = MediaFileUpload(str(LATEST_VIDEO), mimetype="video/mp4", resumable=True)

    with build("youtube", "v3", credentials=credentials, cache_discovery=False) as youtube:
        result = youtube.videos().insert(
            part="snippet,status",
            body=body,
            media_body=media,
        ).execute(num_retries=2)

    return result["id"]


def episode_worker():
    try:
        state = load_state()
        episode = state["episode"]
        if episode > 40:
            STATUS["message"] = "40 ta qism tugagan."
            return

        pollinations_headers()
        STATUS["message"] = f"{episode}-qism ssenariysi yozilmoqda..."
        script = generate_script(episode, state["last_summary"])
        render_episode(episode, script)
        save_state(episode + 1, script["summary"])

        STATUS["message"] = f"{episode}-qism tayyor. MP4 faylini yuklab oling."
        token = os.getenv("YOUTUBE_TOKEN_JSON", "").strip()
        if token:
            STATUS["message"] = "MP4 tayyor. YouTube’ga yuklanmoqda..."
            try:
                video_id = upload_youtube(script, token)
                STATUS["message"] = f"YouTube’ga yuklandi: https://youtu.be/{video_id}"
            except Exception as exc:
                app.logger.error("YouTube xatosi: %s", type(exc).__name__)
                STATUS["message"] = "MP4 tayyor. YouTube’ga yuklashda xato yuz berdi."

    except Exception as exc:
        app.logger.error("Qism yaratish xatosi: %s", type(exc).__name__)
        if type(exc) is RuntimeError:
            STATUS["message"] = f"Qism yaratilmadi. {exc}"
        else:
            STATUS["message"] = (
                f"Qism yaratilmadi ({type(exc).__name__}). Render Logs’ni tekshiring."
            )
    finally:
        STATUS["running"] = False
        JOB_LOCK.release()


PAGE = (
    "<!doctype html><html lang='uz'><head>"
    "<meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
    "<title>K-Pop Drama Studio</title>"
    "{% if running %}<meta http-equiv='refresh' content='5'>{% endif %}"
    "<style>body{background:#12121a;color:white;font:18px sans-serif;padding:2rem}"
    "main{max-width:32rem;margin:auto}a{color:#8ee2f9}button{padding:.7rem 1rem}</style>"
    "</head><body><main><h1>K-Pop Drama Studio</h1>"
    "{% if episode <= 40 %}<p>Keyingi qism {{ episode }}/40</p>"
    "<form method='post' action='{{ url_for(\"generate\") }}'>"
    "<button type='submit' {% if running %}disabled{% endif %}>Qism yaratish</button>"
    "</form>{% else %}<p>40 ta qism tugagan.</p>{% endif %}"
    "{% if message %}<p>{{ message }}</p>{% endif %}"
    "{% if has_video and not running %}"
    "<a href='{{ url_for(\"download\") }}'>MP4 faylini yuklab olish</a>{% endif %}"
    "</main></body></html>"
)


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
            threading.Thread(target=episode_worker, daemon=True).start()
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
