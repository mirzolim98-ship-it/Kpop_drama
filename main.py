{% if has_video and not running %}<a href="{{ url_for('download') }}">MP4 faylini yuklab olish</a>{% endif %}
</main>
</html>
"""


@app.get("/health")
def health():
    return "OK"


@app.get("/")
def index():
    return render_template_string(
        PAGE, episode=load_state()["episode"], has_video=LATEST_VIDEO.is_file(), **STATUS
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
        return "Video topilmadi", 404
    return send_file(LATEST_VIDEO, as_attachment=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
