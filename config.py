import json
import os
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock

def normalize_proxy_list(value):
    """Keep ordered proxy lists and accept legacy single-proxy dictionaries."""
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list) and value:
        return value
    return [{}]


def default_config():
    return {
        "host" : "127.0.0.1",
        "port" : 5000,
        "url_link" : "http://127.0.0.1:5000",
        "max_days" : 30,
        "deliver_days" : 3,
        "auto_transcript_engine" : "srt",
        "auto_transcript_engine_rss": "gemini_s",
        "auto_transcript_hours" : 12,
        "wait_for_download_hours" : 3,
        "channel_subscriptions" : [],
        "playlist_subscriptions" : [],
        "rss_subscriptions": [],
        "sources_with_disabled_auto_transcription" : [],
        "sources_with_disabled_downloading" : [],
        "channel_names_dict": {},
        "playlist_names_dict": {},
        "rss_names_dict": {},
        "google_search_api_key": "",
        "thinking": {
            "gemini": {
                "api_key": "",
                "model": "gemini-3.8-flash",
                "thinking_level": "low",
            },
            "openai": {
                "api_key": "",
                "model": "gpt-5.6",
                "audio_model": "gpt-4o-transcribe-diarize",
                "effort": "none",
            },
            "claude": {
                "api_key": "",
                "model": "claude-opus-5",
                "type": "disabled",
                "effort": "low",
            },
        },
        "yt-dlp-enabled": True,
        "yt-dlp-options": "",
        "yt-dlp-options-rss-podcasts": "",
        "yt-dlp-formats": ["-S res:480", "-S res:360", "-S res:240", "-x"],
        "proxies-youtube": [{}],
        "proxies-rss": [{}],
        "delay-between-fetches": 10,
        "re-transcription": False,
        "transcription-prompts": {
            "en": [
                "Please make a text transcription with splitting the text into paragraphs and chapters.",
                "Please summarize.",
                "Start your response with the requested text without explainations how it was obtained.",
                "Please obtain the full text of the article available on this page."
            ],
            "uk": [
                "Будь ласка, зроби текстову транскрипцію з логічним розбиттям на абзаци та розділи.",
                "Напиши стислий переказ.",
                "Починай відповідь відразу з тексту без пояснень, як ти його отримав.",
                "Будь ласка, напиши повний текст статті доступної на цій сторінці."
            ]
        },
        "default_language": "en",
        "duplicate_detection_threshold": 100,
        "duplicate_detection_threshold_transcription": 100,
        "duplicate_max_age_difference_days": 1,
        "headers" : {
            "User-Agent": "ytrss/0.1 (+https://github.com/alexkernphysiker/ytrss)",
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*;q=0.8"
        },
        "title": "YTRSS feed",
        "temporary_block_yt_download": False,
        "summarize_min_length": 7168,
        "tinyurl_key": "",
        "grouping_stop_words": (
            "the and for that with from this have will are was were has had not but you your they their our "
            "its into about more than how why what when where who which also can could would should one two "
            "all some any other each these those been being through over under after before during between "
            "without within says said podcast episode video www http https youtube com watch subscribe link "
            "channel please part та що як про для від або при але вже ще він вона вони його її ми наш нас "
            "це цей ця ці того тому так щоб має може буде були було бути року років під над без між через "
            "після коли лише більш також саме тут дуже нам вам вас усе всіх всього далі тому свою свої "
            "своїх мати маєш собі себе тепер новий нова нове час свою яких який яка яке які хто чи цих цієї "
            "цю тож навіть знову всех для что как это его она они или уже еще при был было быть лет годы "
            "так чтобы этой этого этих тому нас podcastу подкаст подкасти подкасту випуск відео "
            "підписуйтесь підписатися підписка посилання дивіться слухайте підтримати підтримайте patreon "
            "buymeacoffee telegram instagram facebook spotify google apple youtubecom wszystkich oraz jest "
            "jak nie się czy dla przez tego jego jej ich jako tym ten ta te to był była było będą będzie "
            "może można więcej który która które kiedy gdzie dlaczego czym także tylko jeszcze już nas "
            "nasze was wasze rozmowa rozmowy rozmawiamy podcastu odcinek odcinku kanał kanale subskrybuj "
            "zapraszam zapraszamy tymczasem czyli albo oraz ale także mamy masz nasz mnie mnie są jest był "
            "być jestem jesteśmy wszystko wszyscy właśnie bardzo dziś więc ponieważ jeśli dlatego jeden dwa "
            "przy przed nad pod od do na się sobie siebie source summary description анотація основні тези "
            "розмови випуску матеріалі запис спершу явиться щодо зокрема statements main appearance his her "
            "him them may such both using used many most główne tezy mówca wyjaśnienie kolejności "
            "wystąpienia podsumowanie"
        ),
        "topics": {},
        "categories": {},
    }

class ConfigStore:
    """One shared configuration, with isolated reads and serialized edits."""

    def __init__(self, path="ytrss_config.json"):
        self.path = Path(path)
        self._lock = RLock()
        self._config = default_config()
        self._signature = None

    @staticmethod
    def _signature_for(stat):
        return stat.st_ino, stat.st_size, stat.st_mtime_ns

    @staticmethod
    def _normalize(settings):
        for key in ("proxies-youtube", "proxies-rss"):
            settings[key] = normalize_proxy_list(settings.get(key))

        try:
            delay = int(settings.get("delay-between-fetches", 10))
        except (TypeError, ValueError, OverflowError):
            delay = 10
        settings["delay-between-fetches"] = max(10, delay)

        try:
            duplicate_days = int(settings.get("duplicate_max_age_difference_days", 1))
        except (TypeError, ValueError, OverflowError):
            duplicate_days = 1
        settings["duplicate_max_age_difference_days"] = max(1, duplicate_days)

        thinking = settings.get("thinking")
        if not isinstance(thinking, dict):
            thinking = {}
        for engine, defaults in default_config()["thinking"].items():
            overrides = thinking.get(engine)
            if not isinstance(overrides, dict):
                overrides = {}
            thinking[engine] = {**defaults, **overrides}
        settings["thinking"] = thinking

    def _reload(self):
        # Keep support for edits made directly in the JSON file. Unchanged
        # settings are served from memory rather than parsed on every access.
        try:
            signature = self._signature_for(self.path.stat())
        except FileNotFoundError:
            self._signature = None
            return
        if signature != self._signature:
            with self.path.open(encoding="utf-8") as stream:
                signature = self._signature_for(os.fstat(stream.fileno()))
                settings = json.load(stream)
            self._config.update(settings)
            # Removing this optional block restores its defaults on reload.
            self._config["thinking"] = settings.get("thinking", {})
            self._normalize(self._config)
            self._signature = signature

    def _write(self, settings):
        temporary_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=f".{self.path.name}.", suffix=".tmp", delete=False,
            ) as stream:
                temporary_path = Path(stream.name)
                json.dump(settings, stream, indent=2, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
                signature = self._signature_for(os.fstat(stream.fileno()))
            os.replace(temporary_path, self.path)
            self._signature = signature
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def snapshot(self, key=None):
        with self._lock:
            self._reload()
            return deepcopy(self._config if key is None else self._config[key])

    @contextmanager
    def edit(self):
        """Commit a short read/modify/write transaction, or roll it back."""
        with self._lock:
            self._reload()
            settings = deepcopy(self._config)
            yield settings
            self._normalize(settings)
            if (settings != self._config
                    or any(list(settings[key]) != list(self._config[key])
                           for key in ("topics", "categories"))):
                self._write(settings)
                # Do not let a caller retain a mutable reference to our state.
                self._config = deepcopy(settings)

    def save(self):
        with self._lock:
            self._reload()
            self._write(self._config)


_store = ConfigStore()


def get_config(key=None):
    """Return an independent snapshot of all settings or one selected setting."""
    return _store.snapshot(key)


def edit_config():
    """Lock, edit and persist settings together, including nested containers."""
    return _store.edit()


def save_config():
    """Persist the shared settings (also creates the initial config file)."""
    _store.save()
