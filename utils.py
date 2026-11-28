from datetime import datetime, timedelta, timezone
from time import sleep
import os
import re
from flask import send_file
import requests
import subprocess
from xml.etree import ElementTree
from pathlib import Path
from random import seed, random
from config import edit_config, get_config
from proxy_http import request_with_proxies
import html
import json
import pendulum
from lxml import etree
from tinyurl import get_share_url
import json
from html import escape
from markdown import Markdown
from urllib.parse import quote, urlsplit
from werkzeug.exceptions import NotFound
from web_ui import page_end as _read_page_end, page_start as _read_page_start
from classify_news import get_category_context, get_news_assignment, get_news_category
from news_categories import UNCLASSIFIED

try:
    import bleach
except ImportError:
    bleach = None

def safe_content_url(value):
    """Allow web links and relative paths, rejecting executable URL schemes."""
    value = (value or "").strip()
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return ""
    try:
        scheme = urlsplit(value).scheme.lower()
    except ValueError:
        return ""
    return value if scheme in ("", "http", "https", "mailto") else ""


def sanitize_html(fragment):
    """Keep supported article formatting; escape everything without Bleach."""
    if bleach is None:
        return escape(fragment or "")
    # bleach.clean creates its own parser, so concurrent readers do not share it.
    return bleach.clean(
        fragment or "",
        tags={
            "a", "abbr", "b", "blockquote", "br", "code", "dd", "del", "div",
            "dl", "dt", "em", "figcaption", "figure", "h1", "h2", "h3", "h4",
            "h5", "h6", "hr", "i", "img", "li", "ol", "p", "pre", "s",
            "small", "span", "strong", "sub", "sup", "table", "tbody", "td",
            "th", "thead", "tr", "u", "ul",
        },
        attributes={
            "a": ["href", "title"],
            "abbr": ["title"],
            "img": ["src", "alt", "title", "width", "height"],
            "td": ["colspan", "rowspan"],
            "th": ["colspan", "rowspan"],
        },
        protocols={"http", "https", "mailto"},
        strip=True,
        strip_comments=True,
    )


def render_markdown(text):
    """Format a transcript while keeping source HTML literal and links safe."""
    if bleach is None:
        return "".join(f"<p>{escape(line)}</p>" for line in text.splitlines() if line.strip())
    # Each request gets its own parser and reference-link state.
    parser = Markdown(
        extensions=["fenced_code", "tables", "sane_lists", "nl2br"],
        output_format="html",
    )
    parser.preprocessors.deregister("html_block")
    parser.inlinePatterns.deregister("html")
    return sanitize_html(parser.convert(text))


def media_file_path(filename):
    """Resolve a download inside yt-video, including symlink containment."""
    root = Path("yt-video").resolve()
    try:
        path = (root / filename).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise NotFound()
    except (OSError, RuntimeError, ValueError):
        raise NotFound() from None
    return path


def clp_copy_button(text: str) -> str:
    payload = escape(json.dumps(text), quote=True)

    return f"""
<span class="copy-widget">
  <button type="button" data-text="{payload}">Share</button>
  <span role="status"></span>

  <script>
    (() => {{
      const widget = document.currentScript.parentElement;
      const button = widget.querySelector("button");
      const status = widget.querySelector('[role="status"]');

      button.addEventListener("click", async () => {{
        const text = JSON.parse(button.dataset.text);

        try {{
          if (window.isSecureContext && navigator.clipboard?.writeText) {{
            await navigator.clipboard.writeText(text);
          }} else {{
            const field = document.createElement("textarea");
            field.value = text;
            field.style.position = "fixed";
            field.style.left = "-9999px";
            document.body.appendChild(field);

            try {{
              field.focus();
              field.select();
              field.setSelectionRange(0, field.value.length);

              if (!document.execCommand("copy")) {{
                throw new Error("Cannot copy to clipboard");
              }}
            }} finally {{
              field.remove();
            }}
          }}

          status.textContent = "Copied to clipboard!";
        }} catch {{
          status.textContent = "Copying is not available.";
          window.prompt("Text to copy:", text);
        }}
      }});
    }})();
  </script>
</span>
"""

seed()

def clean_subtitles(text):
    """Remove SRT/VTT framing while retaining the actual caption words."""
    if not isinstance(text, str):
        raise TypeError("Subtitle text must be a string.")
    lines = text.lstrip("\ufeff").splitlines()
    output = []
    previous = None
    in_metadata = False
    for index, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            in_metadata = False
            continue
        if re.match(r"^(NOTE(?:\s|$)|STYLE$|REGION$)", line):
            in_metadata = True
            continue
        if in_metadata:
            continue
        if re.match(r"^(WEBVTT(?:\s|$)|Kind:\s|Language:\s)", line):
            continue
        if "-->" in line and re.match(r"^\d{1,2}:\d{2}", line):
            continue
        if line.isdecimal() and index + 1 < len(lines) and "-->" in lines[index + 1]:
            continue
        line = re.sub(r"<(?:/?(?:c(?:\.[\w-]+)*|v|lang|b|i|u|ruby|rt))(?:\s[^>]*)?>", "", line)
        line = re.sub(r"<\d{1,2}:\d{2}(?::\d{2})?[.,]\d+>", "", line)
        line = html.unescape(line).strip()
        if line and line != previous:
            output.append(line)
            previous = line
    return "\n".join(output)


def filter_subs(long_text, max_length=0):
    """Yield nonempty speech chunks, enforcing even an unbroken-line limit."""
    text = clean_subtitles(long_text)
    if not text:
        return
    if max_length <= 0:
        yield text
        return
    while len(text) > max_length:
        cut = max(text.rfind("\n", 0, max_length + 1),
                  text.rfind(" ", 0, max_length + 1))
        if cut <= 0:
            cut = max_length
        chunk = text[:cut].strip()
        if chunk:
            yield chunk
        text = text[cut:].lstrip()
    if text:
        yield text


def secure_wait():
    delay = 0.0
    n=8
    for i in range(n):
        delay += random()
    T = float(get_config().get("delay-between-fetches"))
    minT = 5.0
    delay = minT + delay *  (T-minT) * 2.0 / float(n)
    sleep(delay)

def convert_date_to_iso_with_pendulum(date):
    date_cp = date
    for tzcode, tzoffs in {
        "UT": "+0", "UTC": "+0", "GMT": "+0",
        "EST": "-5", "EDT": "-4",
        "CST": "-6", "CDT": "-5",
        "MST": "-7", "MDT": "-6",
        "PST": "-8", "PDT": "-7",
        "HST": "-10", "AKST": "-9", "AKDT": "-8",
        "CEDT": "+2", "CEST": "+2", "EET": "+2", "EEST": "+3",
        "CES": "+1", "CET": "+1", "MET": "+1"
    }.items():
        date_cp = re.sub(rf"\b{tzcode}\b", f"{int(tzoffs):+03d}00", date_cp)
    return pendulum.parse(date_cp, strict=False)


def parse_xml_response(response):
    return ElementTree.fromstring(response.content)

def remove_invalid_xml_characters(value):
    if value is None:
        return ""
    return re.sub(
        r"[^\x09\x0A\x0D\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]",
        "",
        value,
    )


def get_channel_description(description_path):
    """Return the RSS channel description from a .desc file, or None if absent."""
    if not os.path.exists(description_path):
        return None
    parser = etree.XMLParser(encoding="utf-8", recover=True,
                             resolve_entities=False, no_network=True)
    entry = etree.parse(description_path, parser)
    return entry.findtext("channel_description")


def update_names_dicts():
    channel_names_dict = {}
    playlist_names_dict = {}
    for description_path in Path("yt-video").glob("*.desc"):
            try:
                parser1 = etree.XMLParser(encoding="utf-8", recover=True)
                entry = etree.parse(description_path, parser1)
                channel_id_element = entry.find("yt:channelid")
                if channel_id_element is not None:
                    channel_name_element = entry.find("yt:channelname")
                    if channel_name_element is not None:
                        channel_names_dict[channel_id_element.text] = channel_name_element.text
                playlist_id_element = entry.find("yt:playlistid")
                if playlist_id_element is not None:
                    playlist_name_element = entry.find("yt:playlistname")
                    if playlist_name_element is not None:
                        playlist_names_dict[playlist_id_element.text] = playlist_name_element.text
            except Exception as e:
                continue
    with edit_config() as cfg:
        cfg["channel_names_dict"].update(channel_names_dict)
        cfg["playlist_names_dict"].update(playlist_names_dict)

def get_channel_name(channel_id):
    cfg = get_config()
    channel_names_dict = cfg["channel_names_dict"]
    if channel_id in channel_names_dict:
        return channel_names_dict[channel_id]
    sleep(1)  # To avoid hitting YouTube's rate limits
    try:
        response = request_with_proxies(
            "https://www.youtube.com/feeds/videos.xml?channel_id=" + channel_id,
            cfg.get("proxies-youtube"), headers=cfg["headers"], timeout=20,
        )
        if response.status_code == 200:
            channel_content = ElementTree.fromstring(response.text)
            channel_name = channel_content.find("{http://www.w3.org/2005/Atom}author/{http://www.w3.org/2005/Atom}name").text
            with edit_config() as cfg:
                cfg["channel_names_dict"][channel_id] = channel_name
            return channel_name
        else:
            return ""
    except Exception as e:
        return ""

def get_playlist_name(playlist_id):
    cfg = get_config()
    playlist_names_dict = cfg["playlist_names_dict"]
    if playlist_id in playlist_names_dict:
        return playlist_names_dict[playlist_id]
    sleep(1)  # To avoid hitting YouTube's rate limits
    try:
        response = request_with_proxies(
            "https://www.youtube.com/feeds/videos.xml?playlist_id=" + playlist_id,
            cfg.get("proxies-youtube"), headers=cfg["headers"], timeout=20,
        )
        if response.status_code == 200:
            playlist_content = ElementTree.fromstring(response.text)
            playlist_name = playlist_content.find("{http://www.w3.org/2005/Atom}title").text
            with edit_config() as cfg:
                cfg["playlist_names_dict"][playlist_id] = playlist_name
            return playlist_name
        else:
            return ""
    except Exception as e:
        return ""

def get_rss_name(link):
    cfg = get_config()
    rss_names_dict = cfg["rss_names_dict"]
    if link in rss_names_dict:
        return rss_names_dict[link]
    try:
        response = request_with_proxies(
            link, cfg.get("proxies-rss"), timeout=20, headers=cfg["headers"],
        )
        if response.status_code == 200:
            rss = parse_xml_response(response)
            if rss.tag == "{http://www.w3.org/2005/Atom}feed":
                title = rss.find("{http://www.w3.org/2005/Atom}title")
            else:
                title = rss.find("channel/title")
            source_name = "".join(title.itertext()).strip() if title is not None else ""
            if not source_name:
                return ""
            with edit_config() as cfg:
                cfg["rss_names_dict"][link] = source_name
            return source_name
        else:
            return ""
    except Exception as e:
        return ""

def probe_media(file_path):
    try:
        command = [
            "ffprobe", "-v", "error", "-show_entries",
            "format=format_name,format_long_name,duration", "-of", "json",
            "-i", os.fspath(file_path),
        ]
        result = subprocess.run(command, capture_output=True, timeout=60, check=True)
        data = json.loads(result.stdout)
        format_info = data.get("format", {})
        duration_value = format_info.get("duration")

        return {
            "duration": (
                round(float(duration_value))
                if duration_value is not None
                else None
            ),
            "format_names": format_info.get(
                "format_name", ""
            ).split(","),
            "format_long_name": format_info.get(
                "format_long_name"
            ),
            "streams": data.get("streams", []),
        }

    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        FileNotFoundError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
    ) as error:
        print(f"media probe error: {error}")
        return None

def detect_mimetype(media_info):
    formats = set(media_info["format_names"])

    if "webm" in formats:
        return "webm", "video/webm"

    if "mp4" in formats or "mov" in formats:
        return "mp4", "video/mp4" 

    if "mp3" in formats:
        return "mp3", "audio/mpeg"

    if "ogg" in formats:
        return "ogg", "audio/ogg"

    if "flac" in formats:
        return "flac", "audio/flac"

    if "wav" in formats:
        return "wav", "audio/wav"

    if "m4a" in formats:
        return "m4a", "audio/m4a"

    return "raw", "application/octet-stream"

def generate_categorized_opml(url_link):
    settings = get_config()
    base_url = url_link.rstrip("/")
    root = etree.Element("opml", version="2.0")
    head = etree.SubElement(root, "head")
    title = remove_invalid_xml_characters(settings["title"])
    etree.SubElement(head, "title").text = title
    body = etree.SubElement(root, "body")
    folder = etree.SubElement(body, "outline", text=title)
    category_feeds = list(enumerate(settings["categories"]))
    category_feeds.append((UNCLASSIFIED, UNCLASSIFIED))
    for category_id, name in category_feeds:
        label = remove_invalid_xml_characters(f"{settings['title']} - {name}")
        etree.SubElement(
            folder, "outline", type="rss", text=label, title=label,
            xmlUrl=f"{base_url}/feed/category/{category_id}",
            htmlUrl=f"{base_url}/read",
        )
    return etree.tostring(
        root, encoding="utf-8", xml_declaration=True, pretty_print=True,
    ).decode("utf-8")


def generate_atom_feed(url_link, is_public, category_id=None):
    settings = get_config()
    url_link = url_link.rstrip("/")
    category_name = None
    feed_path = "/feed"
    if category_id is not None:
        if category_id == UNCLASSIFIED:
            category_name = UNCLASSIFIED
        else:
            names = list(settings["categories"])
            if (isinstance(category_id, bool) or not isinstance(category_id, int)
                    or not 0 <= category_id < len(names)):
                raise NotFound("This category does not exist.")
            category_name = names[category_id]
        feed_path = f"/feed/category/{category_id}"
    feed_title = escape(remove_invalid_xml_characters(
        settings["title"] if category_name is None else f"{settings['title']} - {category_name}",
    ))
    feed_description = escape(remove_invalid_xml_characters(
        "feed generated by ytrss" if category_name is None
        else f"News in the category: {category_name}",
    ))
    feed_link = escape(url_link + "/read", quote=True)
    feed_self = escape(url_link + feed_path, quote=True)
    category_context = get_category_context(settings["topics"], settings["categories"])
    from lxml import etree
    from ytrss_transcribe import get_engine_map
    ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
    MEDIA_NS = "http://search.yahoo.com/mrss/"
    etree.register_namespace("itunes", ITUNES_NS)
    etree.register_namespace("media", MEDIA_NS)
    output=f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" 
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" 
     xmlns:media="http://search.yahoo.com/mrss/"
     xmlns:atom="http://www.w3.org/2005/Atom">
    
    <channel>
        <title>{feed_title}</title>
        <link>{feed_link}</link>
        <description>{feed_description}</description>
        <atom:link href="{feed_self}" rel="self" type="application/rss+xml" />"""

    for description_path in Path("yt-video").glob("*.desc"):
      try:
        transcription_path = str(description_path).replace(".desc", ".txt")
        log_path = str(description_path).replace(".desc", ".log")
        fn = os.path.basename(description_path).replace(".desc", "")
        
        parser1 = etree.XMLParser(encoding="utf-8", recover=True)
        input_entry = etree.parse(description_path, parser1)

        duplicate_element = input_entry.find("duplicate")
        if duplicate_element is not None and duplicate_element.text == "true":
            continue  # Skip duplicate entries
    
        title_element = input_entry.find("title")
        description_element = input_entry.find("summary")
        
        enclosure_element = input_entry.find("enclosure")
        if enclosure_element is not None:
            enclosure_element.set("url", enclosure_element.get("url").replace("__URL_LINK__", url_link))

        modified_time = datetime.fromtimestamp(os.path.getmtime(description_path), timezone.utc)
        age = datetime.now(timezone.utc) - modified_time
        if age > timedelta(days=settings["deliver_days"]):
            continue
        descr = sanitize_html(description_element.text or "")
        news_categories = get_news_category(fn, category_context) or [UNCLASSIFIED]
        if category_name is not None and category_name not in news_categories:
            continue
        description_element.text = ""

        if os.path.exists(log_path) and not os.path.exists(transcription_path) and not is_public:
            log_content = open(log_path, "r").read()
            description_element.text += "<p>[LOG]</p> <br/>" + escape(log_content) + "<br/>"
        auto_transcription = False
        auto_transcription_element = input_entry.find("auto_transcription")
        if auto_transcription_element is not None:
            auto_transcription = auto_transcription_element.text=="true"
        if os.path.exists(transcription_path):
                with open(transcription_path, "r", encoding="utf-8") as stream:
                    description_element.text += render_markdown(stream.read())
                if settings["re-transcription"]:
                    transcribe_link = f"<br/> <a>Get new text version</a> <a>|</a> "
                    for engine, engine_name in get_engine_map().items():
                        transcribe_link += f"<a href='{url_link}/transcribe/{engine}/{fn}'>{engine_name}</a> <a>|</a> "
                    description_element.text += f"<br/> {transcribe_link}<br/>"
                    description_element.text += f"<br/> <a href='{url_link}/remove_transcription/{fn}'>Remove this transcription</a><br/>"
        elif auto_transcription:
            if age < timedelta(hours=settings["auto_transcript_hours"]+1):
                continue # will wait for transcription and final deduplication
        else:
                if settings["re-transcription"]:
                    transcribe_link = f"<br/> <a>Transcript with</a> <a>|</a> "
                    for engine, engine_name in get_engine_map().items():
                        transcribe_link += f"<a href='{url_link}/transcribe/{engine}/{fn}'>{engine_name}</a> <a>|</a> "
                    description_element.text += transcribe_link
                description_element.text += descr
        description_element.set("type", "html")
        image_url = input_entry.find("image").get("href").replace("__URL_LINK__", url_link) if input_entry.find("image") is not None else ""
        input_duration_element = input_entry.find("duration")

        output_item = etree.Element("item")
        output_guid = etree.Element("guid")
        link_url = input_entry.find("link").get("href").replace("__URL_LINK__", url_link) if input_entry.find("link") is not None else ""
        output_guid.text = link_url
        output_item.append(output_guid)
        output_title = etree.Element("title")
        output_title.text = title_element.text
        output_item.append(output_title)
        output_link = etree.Element("link")
        output_link.text = f"{url_link}/read/{fn}/full"
        output_item.append(output_link)
        output_description = etree.Element("description")
        output_description.text = etree.CDATA(
            remove_invalid_xml_characters(sanitize_html(description_element.text or ""))
        )
        output_item.append(output_description)
        for name in news_categories:
            etree.SubElement(output_item, "category").text = remove_invalid_xml_characters(name)
        output_pubDate = etree.Element("pubDate")
        output_pubDate.text = modified_time.strftime("%a, %d %b %Y %H:%M:%S +0000")
        output_image = etree.Element(f"{{{ITUNES_NS}}}image", href=image_url)
        output_item.append(output_image)
        output_image2 = etree.Element(f"{{{MEDIA_NS}}}thumbnail", url=image_url)
        output_item.append(output_image2)
        output_item.append(output_pubDate)
        if input_duration_element is not None:
            output_duration_element = etree.Element(f"{{{ITUNES_NS}}}duration")
            output_duration_element.text = input_duration_element.text
            output_item.append(output_duration_element)
        
        if enclosure_element is not None:
            if url_link not in enclosure_element.get("url"):
                output_item.append(enclosure_element)
            else:
                file_path = "yt-video/"+fn
                if os.path.exists(file_path):
                    length = os.path.getsize(file_path)
                    ext,media_type = detect_mimetype(probe_media(file_path))
                    if ext != "raw":
                        url = f"{url_link}/file/{fn}.{ext}"
                        enclosure_element = etree.Element("enclosure", url=url, type=media_type, length=str(length))
                        output_item.append(enclosure_element)

        output += "\n    " + etree.tostring(output_item, encoding="utf-8", method="xml").decode("utf-8")
      except Exception as e:
          print(e)
          
    output += """
    </channel>
</rss>"""
    return output

def generate_transcriptions_list_page(url_link, category_request=None, search_request = None):
    settings = get_config()
    category_context = get_category_context(settings["topics"], settings["categories"])
    from lxml import etree
    refresh_interval = 300 if category_request is None and search_request is None else None
    page_start = _read_page_start(settings["title"], refresh_interval=refresh_interval)
    ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
    MEDIA_NS = "http://search.yahoo.com/mrss/"
    etree.register_namespace("itunes", ITUNES_NS)
    etree.register_namespace("media", MEDIA_NS)
    pubs = {}
    for description_path in Path("yt-video").glob("*.desc"):
        transcription_path = str(description_path).replace(".desc", ".txt")
        fn = os.path.basename(description_path).replace(".desc", "")
        parser1 = etree.XMLParser(encoding="utf-8", recover=True)
        try:
            with description_path.open("rb") as stream:
                modified_time = datetime.fromtimestamp(os.fstat(stream.fileno()).st_mtime, timezone.utc)
                entry = etree.parse(stream, parser1)
        except FileNotFoundError:
            continue

        duplicate_element = entry.find("duplicate")
        if duplicate_element is not None and duplicate_element.text == "true":
            continue  # Skip duplicate entries

        title_element = entry.find("title")
        if search_request is not None:
            description_element = entry.find("summary")
            if title_element is not None and search_request.lower() not in title_element.text.lower():
                if description_element is not None and (description_element.text is None or search_request.lower() not in description_element.text.lower()):
                    continue
        age = datetime.now(timezone.utc) - modified_time

        auto_transcription = False
        auto_transcription_element = entry.find("auto_transcription")
        if auto_transcription_element is not None:
            auto_transcription = auto_transcription_element.text=="true"
        if not os.path.exists(transcription_path) and auto_transcription:
            if age < timedelta(hours=settings["auto_transcript_hours"]+1):
                continue # will wait for transcription and final deduplication

        news_categories = get_news_category(fn, category_context) or [UNCLASSIFIED]
        if category_request is not None and category_request not in news_categories:
            continue
        category_badges = "".join(
            f'<span class="news-category">{escape(name)}</span>'
            for name in news_categories
        ) or '<span class="news-category">unclassified</span>'
        news_url = f"{url_link.rstrip('/')}/read/{quote(fn, safe='')}"
        image_element = entry.find("image")
        image_url = (
            (image_element.get("href") or "").replace("__URL_LINK__", url_link)
            if image_element is not None else ""
        )
        image_html = ""
        if image_url:
            image_html = (
                f'<img class="news-image" src="{escape(safe_content_url(image_url), quote=True)}"'
                ' alt="" loading="lazy" decoding="async">'
            )
        server_time = modified_time.astimezone()
        output = f"""<li class="news-card" id="{escape(fn, quote=True)}">
  <a class="news-link" href="{escape(news_url, quote=True)}">
    {image_html}
    <div class="news-content">
      <h2 class="news-title">{escape(title_element.text or "Untitled")}</h2>
      <div class="news-meta">
        <time class="news-time" datetime="{server_time.isoformat(timespec='seconds')}">
          {server_time.strftime("%d.%m.%Y, %H:%M (%Z, UTC%z)")}
        </time>
        {category_badges}
      </div>
    </div>
  </a>
</li>"""

        pubs[age] = (fn, title_element.text, output, modified_time)

    output = ""
    for age, (fn, title, content, modified_time) in {k: v for k, v in sorted(pubs.items(), key=lambda item: item[0])}.items():
        output += content
    if search_request is None:
       search = (
           f'<form class="news-search" method="post" action="{escape(url_link, quote=True)}/read/search">'
           '<input type="search" name="search_request" placeholder="Search news…" aria-label="Search news">'
           '<button type="submit">Search</button></form>'
       )
    else:
       search = (
           f'<h2>{escape(search_request)}</h2>'
           f'<form class="news-search" method="get" action="{escape(url_link, quote=True)}/read">'
           '<button type="submit">Back to list</button></form>'
       )
    category_names = list(settings["categories"]) + [UNCLASSIFIED]
    category_buttons = "".join(
        f'<button type="submit" name="category" value="{escape(name, quote=True)}"'
        f' aria-pressed="{str(name == category_request).lower()}">{escape(name)}</button>'
        for name in category_names
    )
    all_current = ' aria-current="page"' if category_request is None else ""
    categories = (
        f'<form class="news-categories" method="post" action="{escape(url_link.rstrip("/"), quote=True)}/read/category"'
        ' aria-label="News categories">'
        f'<a href="{escape(url_link.rstrip("/"), quote=True)}/read"{all_current}>All news</a>'
        + category_buttons
        + '</form>'
    )
    return (
        page_start
        + f'<h1>{escape(settings["title"])}</h1>'
        + categories
        + search
        + f'<ul class="news-grid">{output}</ul>'
        + _read_page_end()
    )

def _render_read_article(url_link, fn, entry, content, full=False, share_html=""):
    site_title = get_config("title")
    title = entry.find("title").text or "Untitled"
    base_url = url_link.rstrip('/')
    read_url = f"{base_url}/read/{quote(fn, safe='')}"
    back_url = f"{base_url}/read#{quote(fn, safe='')}"
    alternate_label = "Summary" if full else "Full text"
    alternate_url = read_url if full else f"{read_url}/full"
    group, categories = get_news_assignment(fn)
    category_badges = "".join(
        f'<span class="news-category">{escape(name)}</span>'
        for name in categories
    ) or '<span class="news-category">unclassified</span>'

    link_element = entry.find("link")
    listen_url = safe_content_url(
        (link_element.get("href") or "").replace("__URL_LINK__", url_link)
        if link_element is not None else ""
    )
    actions = ""
    if listen_url:
        actions = (
            f'<a target="_blank" rel="noopener noreferrer" href="{escape(listen_url, quote=True)}">'
            'View the original page</a>'
        )
    enclosure_element = entry.find("enclosure")
    enclosure_url = (
        (enclosure_element.get("url") or "").replace("__URL_LINK__", url_link)
        if enclosure_element is not None else ""
    )
    if enclosure_url:
        actions += (
            f'<a target="_blank" rel="noopener noreferrer" href="{escape(safe_content_url(enclosure_url), quote=True)}">'
            'enclosure</a>'
        )
    alternate_class = ' class="reader-summary"' if full else ' class="reader-full-text"'
    alternate_link = f'<a{alternate_class} href="{escape(alternate_url, quote=True)}">{alternate_label}</a>'
    back_link = f'<a class="reader-back" href="{escape(back_url, quote=True)}">Back to list</a>'
    actions = back_link + actions + alternate_link

    image_element = entry.find("image")
    image_url = (
        (image_element.get("href") or "").replace("__URL_LINK__", url_link)
        if image_element is not None else ""
    )
    image_html = (
        '<button type="button" class="image-toggle reader-image-toggle" data-image-toggle'
        ' aria-expanded="false" aria-label="Enlarge image" title="Enlarge image">'
        f'<img class="reader-image" src="{escape(safe_content_url(image_url), quote=True)}" alt="{escape(title, quote=True)}">'
        '</button>'
        if image_url else ""
    )
    share_section = f'<div class="reader-share">{share_html}</div>' if share_html else ""
    footer = back_link if full else back_link + alternate_link
    return _read_page_start(f"{site_title} - {title}", "reader-page") + f"""
<article class="reader-card">
  <header class="reader-header">
    {image_html}
    <div class="reader-heading">
      <p class="reader-site">{escape(site_title)}</p>
      <h1 class="reader-title">{escape(title)}</h1>
      <div class="reader-categories" aria-label="Article categories">
        <span class="reader-taxonomy-label">Category:</span>{category_badges}
      </div>
      <div class="reader-group" aria-label="Automatic group">
        <span class="reader-taxonomy-label">Automatic group:</span>
        <span class="news-group">{escape(group if group is not None else "unavailable")}</span>
      </div>
    </div>
  </header>
  <nav class="reader-actions" aria-label="Article actions">{actions}</nav>
  {share_section}
  <div class="reader-text">{content}</div>
  <nav class="reader-footer" aria-label="Article navigation">{footer}</nav>
</article>
""" + _read_page_end()


def generate_transcription_page(url_link, fn):
        from lxml import etree
        ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
        MEDIA_NS = "http://search.yahoo.com/mrss/"
        etree.register_namespace("itunes", ITUNES_NS)
        etree.register_namespace("media", MEDIA_NS)

        transcription_path = "yt-video/"+fn+".txt"
        description_path = "yt-video/"+fn+".desc"
        parser1 = etree.XMLParser(encoding="utf-8", recover=True)
        entry = etree.parse(description_path, parser1)

        title_element = entry.find("title")
        modified_time = datetime.fromtimestamp(os.path.getmtime(description_path), timezone.utc)
        age = datetime.now(timezone.utc) - modified_time
        share_html = ""
        if get_config()["tinyurl_key"]:
            short_url = get_share_url(fn)
            if short_url:
                share_html = clp_copy_button(f"{title_element.text}:\n{short_url}")
            else:
                share_url = f"{url_link.rstrip('/')}/read_ext/{quote(fn, safe='')}/share"
                share_html = f'<a href="{escape(share_url, quote=True)}">Get shareable link</a>'

        output = ""
        if os.path.exists(transcription_path):
            with open(transcription_path, "r", encoding="utf-8") as stream:
                output = render_markdown(stream.read())
        elif entry.find("summary") is not None and entry.find("summary").text is not None:
            output = sanitize_html(entry.find("summary").text)
        return _render_read_article(url_link, fn, entry, output, share_html=share_html)

def generate_full_transcription_page(url_link, fn):
        from lxml import etree
        ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
        MEDIA_NS = "http://search.yahoo.com/mrss/"
        etree.register_namespace("itunes", ITUNES_NS)
        etree.register_namespace("media", MEDIA_NS)

        srt_path = "yt-video/"+fn+".srt"
        description_path = "yt-video/"+fn+".desc"
        parser1 = etree.XMLParser(encoding="utf-8", recover=True)
        entry = etree.parse(description_path, parser1)

        title_element = entry.find("title")
        modified_time = datetime.fromtimestamp(os.path.getmtime(description_path), timezone.utc)
        age = datetime.now(timezone.utc) - modified_time
        output = ""
        if os.path.exists(srt_path):
            with open(srt_path, "r", encoding="utf-8") as stream:
                output = render_markdown(stream.read())
        elif entry.find("summary") is not None and entry.find("summary").text is not None:
            output = sanitize_html(entry.find("summary").text)
        return _render_read_article(url_link, fn, entry, output, full=True)


def return_file(filename, **options):
    return send_file(media_file_path(filename), **options)
