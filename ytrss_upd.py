import os
import subprocess
import shlex
import traceback
import yt_dlp
import string
import re
import requests
import feedparser
from xml.etree import ElementTree
from datetime import datetime, timedelta, timezone
import hashlib
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from random import shuffle
from lxml import etree, html as lxml_html
from repeatings_detector import find_duplicate_episode
from utils import *
from description_io import description_lock, replace_description
from config import get_config
from proxy_http import request_with_proxies
from podcast_search import get_youtube_source_description_api
from extract_page import *
from ytrss_transcribe import get_enclosure_link, has_transcription
from transcription_queue import AUTO_RSS, AUTO_YOUTUBE, transcription_queues

def cleanup():
    cutoff = (datetime.now(timezone.utc) - timedelta(days=get_config()["max_days"])).timestamp()
    for file in Path("yt-video").glob("*"):
        try:
            if file.stat().st_mtime >= cutoff:
                continue
            # A writer may have replaced an expired file during the directory scan.
            with description_lock:
                if file.is_file() and file.stat().st_mtime < cutoff:
                    file.unlink()
                    print(f"Removing old video file: {file}")
        except FileNotFoundError:
            # A temporary file may have been renamed since the scan.
            continue


def get_live_status(link):
    if not get_config().get("yt-dlp-enabled"):
        print(f"Interacting of yt-dlp with youtube is disabled globally in the configuration.")
        return False
    try:
        additional_options = get_config().get("yt-dlp-options")
        full_command = [
            "yt-dlp", *shlex.split(additional_options or ""),
            "--simulate", "--ignore-no-formats-error", "--skip-download",
            "--print", "live_status", "--", link,
        ]
        print(shlex.join(full_command))
        proc = subprocess.run(full_command, capture_output=True, timeout=60)
        output = proc.stdout.decode().strip()
        return output.lower()
    except Exception as e:
        print(f"Error occurred while trying to check if video {link} is live: {str(e)}")
        return ""

def download_video(link, filename):
    if not get_config().get("yt-dlp-enabled"):
        print(f"Interacting of yt-dlp with youtube is disabled globally in the configuration.")
        return False
    download_path = Path(f"{filename}.dl")
    completed_name = re.compile(re.escape(download_path.name) + r"(?:\.[a-zA-Z0-9]+)?")
    for params in get_config().get("yt-dlp-formats"):
        secure_wait()
        additional_options = get_config().get("yt-dlp-options")
        with TemporaryDirectory(prefix="ytrss-download-") as temporary:
            completed_files = Path(temporary, "completed.txt")
            full_command = [
                "yt-dlp", *shlex.split(additional_options or ""), *shlex.split(params),
                "-o", str(download_path),
                "--print-to-file", "after_move:filepath", str(completed_files), "--", link,
            ]
            print(shlex.join(full_command))
            try:
                proc = subprocess.run(full_command, capture_output=True, timeout=1800)
            except (subprocess.TimeoutExpired, OSError) as error:
                print(f"Failed to download video {filename}: {error}")
                continue
            if proc.returncode != 0:
                print(f"Failed to download video {filename}. yt-dlp output: {proc.stderr.decode(errors='replace')}")
                continue
            if not completed_files.is_file():
                print(f"yt-dlp did not report a completed media file for {filename}.")
                continue
            # Only accept files reported after all download/post-processing steps.
            # Keep .part files untouched so a later update can resume the download.
            for name in completed_files.read_text(encoding="utf-8").splitlines():
                file = Path(name)
                if (
                    not completed_name.fullmatch(file.name)
                    or file.suffix.lower() in {".part", ".ytdl", ".temp"}
                    or file.parent.resolve() != download_path.parent.resolve()
                    or file.is_symlink()
                    or not file.is_file()
                ):
                    continue
                media_info = probe_media(file)
                if media_info is None or detect_mimetype(media_info)[0] == "raw":
                    print("What has been downloaded, is not a valid media file")
                    continue
                os.replace(file, filename)
                print(f"Successfully downloaded video {filename}.")
                return True
            print(f"No valid completed media file was found for {filename}.")
    print(f"Failed to download video {filename} with all attempted resolutions.")
    return False

def get_duration(file_path):
    command = [
        "ffprobe", "-v", "error", "-rw_timeout", "10000000",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", "-i", os.fspath(file_path),
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=60, check=True)
        output = float(result.stdout.decode().strip())
        return output if math.isfinite(output) and output > 0 else None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
        print("duration estimation error")
        return None


ARTICLE_MAX_MEDIA_SECONDS = 60


def _select_media_enclosure(enclosures):
    """Prefer the first long attachment; keep unknown durations as media."""
    durations = {}
    selected = unknown = None
    for enclosure in enclosures:
        url = enclosure["url"]
        if url not in durations:
            durations[url] = get_duration(url)
        duration = durations[url]
        if duration is None:
            if unknown is None:
                unknown = enclosure
        elif duration > ARTICLE_MAX_MEDIA_SECONDS and selected is None:
            selected = enclosure
    if selected is None:
        selected = unknown
    if selected is None:
        return None, None
    return selected, durations[selected["url"]]


def _write_enclosures(entry, enclosures, selected):
    # Keep attachments; shared transcription helpers use content_kind to avoid
    # transcribing illustrations that accompany an article.
    ElementTree.SubElement(entry, "content_kind").text = (
        "article" if selected is None else "media")
    ordered = ([selected] if selected is not None else []) + [
        enclosure for enclosure in enclosures if enclosure is not selected]
    for enclosure in ordered:
        ElementTree.SubElement(
            entry, "enclosure", url=enclosure["url"],
            type=enclosure.get("type") or "application/octet-stream",
            length=enclosure.get("length") or "0")


def get_previous_image_url(fn):
    NS = {
        "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
        "media": "http://search.yahoo.com/mrss/",
        "content": "http://purl.org/rss/1.0/modules/content/",
        "atom": "http://www.w3.org/2005/Atom",
        "podcast": "https://podcastindex.org/namespace/1.0",
    }
    for ns_name in NS.keys():
        etree.register_namespace(ns_name, NS[ns_name])
    description_path = "yt-video/" + fn + ".desc"
    if not os.path.exists(description_path):
        return None
    parser1 = etree.XMLParser(encoding="utf-8", recover=True)
    entry = etree.parse(description_path, parser1)
    image_thumbnail = entry.find("image", NS)
    if image_thumbnail is not None:
        return image_thumbnail.get("href")
    media_thumbnail = entry.find("itunes:image", NS)
    if media_thumbnail is not None:
        return media_thumbnail.get("href")
    media_group = entry.find("media:group", NS)
    if media_group is not None:
        media_thumbnail = media_group.find("media:thumbnail", NS)
        if media_thumbnail is not None:
            return media_thumbnail.get("url")
    return None

def write_description(entry, description_path, *, modified=None):
    with description_lock:
        return _write_description(entry, description_path, modified)


def _write_description(entry, description_path, modified):
    try:
        with open(description_path, "rb") as stream:
            source = stream.read()
    except FileNotFoundError:
        source = None
    if source is not None:
        parser = etree.XMLParser(encoding="utf-8", recover=True,
                                 resolve_entities=False, no_network=True)
        previous = etree.fromstring(source, parser)
        if previous is None:
            raise ValueError("Existing metadata has no XML root.")
        # A transcriber may have marked this item during feed or media fetching.
        if previous.findtext("duplicate") == "true":
            return False
        # A revised headline must never inherit its predecessor's translation.
        if previous.findtext("title") == entry.findtext("title") and entry.find("title_translation") is None:
            translation = previous.find("title_translation")
            if translation is not None and (translation.text or "").strip():
                ElementTree.SubElement(entry, "title_translation", dict(translation.attrib)).text = translation.text
        for element in previous:
            if isinstance(element.tag, str) and element.tag.rsplit("}", 1)[-1] == "embedding":
                entry.append(ElementTree.fromstring(
                    etree.tostring(element, encoding="utf-8", with_tail=False),
                ))
    payload = ElementTree.tostring(entry, encoding="utf-8", method="xml") + b"\n"
    replace_description(description_path, payload, modified=modified)
    return True


def _fetch_feed_response(link):
    secure_wait()
    cfg = get_config()
    return request_with_proxies(
        link, cfg.get("proxies-rss"), timeout=60, headers=cfg["headers"],
    )


def is_atom_item(link, response=None):
    """Recognize an Atom 1.0 feed; reuse a response when dispatching updates."""
    try:
        if response is None:
            response = _fetch_feed_response(link)
        return (
            response.status_code == 200
            and parse_xml_response(response).tag == "{http://www.w3.org/2005/Atom}feed"
        )
    except (requests.RequestException, ElementTree.ParseError):
        return False


def parce_rss_item(link, response=None):
        from lxml import etree
        NS = {
            "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
            "media": "http://search.yahoo.com/mrss/",
            "content": "http://purl.org/rss/1.0/modules/content/",
            "atom": "http://www.w3.org/2005/Atom",
            "podcast": "https://podcastindex.org/namespace/1.0",
        }
        for ns_name in NS.keys():
            etree.register_namespace(ns_name, NS[ns_name])

        try:
            if response is None:
                response = _fetch_feed_response(link)
            if response.status_code == 200:
                rss = parse_xml_response(response)
                channel = rss.find("channel", NS)
                if channel is None or channel.find("title", NS) is None:
                    raise ValueError("RSS feed has no channel/title.")
                source_name = channel.find("title", NS).text or ""
                channel_description = channel.findtext("description", namespaces=NS)
                print(f"{link}: {source_name}")
                for entry in channel.findall("item", NS):
                    try:
                        title = entry.find("title", NS)
                        if title is None or not title.text:
                            print(f"Skipping entry with no title in source {source_name}")
                            continue
                        link_element = entry.find("link", NS)
                        published = entry.find("pubDate", NS)
                        if published is None or not published.text:
                            print(f"Skipping entry with no published date in source {source_name}")
                            continue
                        insertion_date = convert_date_to_iso_with_pendulum(published.text).astimezone(timezone.utc)
                        time_since_insertion = datetime.now(timezone.utc) - insertion_date
                        media_description = entry.find("description", NS)
                        media_thumbnail = entry.find("itunes:image", NS)
                        if time_since_insertion < timedelta(days=get_config()["deliver_days"]):
                            entry_element = ElementTree.Element("entry")
                            if channel_description is not None:
                                ElementTree.SubElement(entry_element, "channel_description").text = channel_description
                            title_element = ElementTree.SubElement(entry_element, "title")
                            title_element.text = "[" + source_name + "] " + title.text
                            print(f"Title: {title_element.text}")
                            if link_element is not None and link_element.text is not None:
                                link_element_dest = ElementTree.SubElement(entry_element, "link", href=link_element.text)
                            updated_element = ElementTree.SubElement(entry_element, "updated")
                            updated_element.text = insertion_date.strftime("%Y-%m-%dT%H:%M:%SZ")
                            published_element = ElementTree.SubElement(entry_element, "published")
                            published_element.text = insertion_date.strftime("%Y-%m-%dT%H:%M:%SZ")
                            print(f"Published: {published_element.text}")
                            if media_thumbnail is not None:
                                thumbnail_element = ElementTree.SubElement(entry_element, "image", href=media_thumbnail.get("href") or media_thumbnail.get("url") or "")
                            chars = re.escape(string.punctuation)
                            source_enclosures = [
                                dict(enclosure.attrib) for enclosure in entry.findall("enclosure", NS)
                                if enclosure.get("url")]
                            # Keep the original first attachment in the stable RSS ID.
                            source_enclosure = entry.find("enclosure", NS)
                            id_element = ElementTree.SubElement(entry_element, "id")
                            fn = ""
                            if link_element is not None and link_element.text is not None:
                                fn += re.sub('['+chars+']', '',link_element.text)
                            if source_enclosure is not None and source_enclosure.get("url") is not None:
                                fn += re.sub('['+chars+']', '',source_enclosure.get("url"))
                            if fn == "":
                                    print(f"Skipping entry with no link and no enclosure in source {source_name}")
                                    continue
                            fn = link + fn
                            fn = hashlib.sha256(fn.encode()).hexdigest()
                            id_element.text = fn
                            description_path = "yt-video/" + fn + ".desc"
                            if not os.path.exists(description_path):
                                print(f"New episode detected: {fn}")
                                new_episode = {
                                    "id": fn,
                                    "title": title.text if title.text is not None else "",
                                    "description": media_description.text if media_description is not None else "",
                                    "published": published_element.text,
                                }
                                duplicate_fn = find_duplicate_episode(new_episode, threshold=get_config()["duplicate_detection_threshold"])
                                if duplicate_fn is not None:
                                    if get_enclosure_link(duplicate_fn) is not None \
                                        or source_enclosure is None:
                                        print(f"Duplicate episode found for {fn}, skipping download. Duplicate ID: {duplicate_fn}")
                                        continue
                            else:
                                parser1 = etree.XMLParser(encoding="utf-8", recover=True)
                                entry_found = etree.parse(description_path, parser1)
                                duplicate_element = entry_found.find("duplicate")
                                if duplicate_element is not None:
                                    if duplicate_element.text == "true":
                                        print(f"Episode {fn} is marked as duplicate, skipping download.")
                                        continue



                            source_enclosure, duration = _select_media_enclosure(source_enclosures)
                            article = None
                            description_element = ElementTree.SubElement(entry_element, "summary")
                            description_element.text = ""
                            if media_description is not None and media_description.text is not None:
                                string_list = media_description.text.split('\n')
                                for line in string_list:
                                    description_element.text += "<p>"+line+"</p> <br/>"
                            content_element = entry.find("content", NS)
                            if content_element is not None:
                                description_element.text = content_element.text
                            else:
                                content_element = entry.find("content:encoded", NS)
                                img_url = get_previous_image_url(fn)
                                if img_url is None and content_element is not None:
                                    description_element.text = content_element.text
                                    if media_thumbnail is None and link_element is not None and link_element.text is not None:
                                        img_url = find_largest_image_in_html(content_element.text, link_element.text)
                                if img_url is None:
                                    if article is None:
                                        article = fetch_readable_article(
                                            link_element.text,
                                            headers=get_config()["headers"],
                                            proxies=get_config().get("proxies-rss"),
                                        ) if link_element is not None and link_element.text is not None and source_enclosure is None else None

                                    if article is not None and looks_like_full_article(article["html"]):
                                        img_url = find_metadata_image(article["full_content"], link_element.text)
                                if img_url is not None:
                                    thumbnail_element = ElementTree.SubElement(entry_element, "image", href=img_url)

                            srt_path = "yt-video/" + fn + ".srt"
                            _write_enclosures(entry_element, source_enclosures, source_enclosure)
                            if source_enclosure is None:
                                if looks_like_full_article(description_element.text):
                                    with open(srt_path, "w") as f:
                                        f.write(extract_plain_text(description_element.text))
                                        print("Description seems to be long enough to be considered as full text.")
                                if not os.path.exists("yt-video/" + fn + ".srt"):
                                    if article is None:
                                        article = fetch_readable_article(
                                            link_element.text,
                                            headers=get_config()["headers"],
                                            proxies=get_config().get("proxies-rss"),
                                        ) if link_element is not None and link_element.text is not None and source_enclosure is None else None
                                    if article is not None:
                                        if html_text_length(article["html"]) > html_text_length(description_element.text) \
                                            and looks_like_full_article(article["html"]):
                                            with open(srt_path, "w") as f:
                                                f.write(extract_plain_text(article["html"]))
                                                print("Extracted page text is longer than description. It is considered as full text.")

                            if duration is not None:
                                duration_element = ElementTree.SubElement(entry_element, "duration")
                                duration_element.text = f"{duration:.15g}"
                            auto_transcription_element = ElementTree.SubElement(entry_element, "auto_transcription")
                            auto_transcription_element.text = "true" if link not in get_config()["sources_with_disabled_auto_transcription"] else "false"
                            description_path = "yt-video/" + fn + ".desc"
                            modTime = insertion_date.timestamp()
                            if not write_description(entry_element, description_path, modified=modTime):
                                continue
                            if os.path.exists(srt_path):
                                os.utime(srt_path, (modTime, modTime))
                            transcription_path = "yt-video/" + fn + ".txt"
                            if os.path.exists(transcription_path):
                                os.utime(transcription_path, (modTime, modTime))
                            if get_config()["auto_transcript_hours"] > 0:
                                if time_since_insertion < timedelta(hours=get_config()["auto_transcript_hours"]):
                                    print(f"Processing auto-transcription for video {fn}")
                                    if not has_transcription(fn) and not link in get_config()["sources_with_disabled_auto_transcription"]:
                                        if transcription_queues.enqueue(AUTO_RSS, fn):
                                            print(f"Automatically scheduled video transcription_rss {fn}")
                                        else:
                                            print(f"Video {fn} is already scheduled for transcription")
                                    else:
                                        print(f"Video {fn} already has transcription")
                    except Exception:
                        print("Error processing feed entry; skipping it.")
                        traceback.print_exc()
            else:
                print(f"Failed to fetch {link}: HTTP {response.status_code}")
        except requests.RequestException as e:
            print(f"Error fetching {link}: {e}")
        return


def _atom_html_content(detail):
    value = detail.get("value") or ""
    if detail.get("type", "text/plain") in ("text", "text/plain"):
        return "\n".join(f"<p>{escape(line)}</p>" for line in value.splitlines() if line.strip())
    return value


def parce_atom_item(link, response=None):
    """Import Atom articles/enclosures into the same metadata and queue as RSS."""
    try:
        if response is None:
            response = _fetch_feed_response(link)
        if response.status_code != 200:
            print(f"Failed to fetch {link}: HTTP {response.status_code}")
            return
        if not is_atom_item(link, response=response):
            raise ValueError("Atom feed has no Atom 1.0 feed root.")
        # The final response URL supplies a base for relative Atom/HTML links.
        parsed = feedparser.parse(
            response.content,
            response_headers={"content-location": getattr(response, "url", None) or link},
        )
        source_name = parsed.feed.get("title", "")
        if not source_name:
            raise ValueError("Atom feed has no title.")
        print(f"{link}: {source_name}")
        for entry in parsed.entries:
            try:
                title = entry.get("title", "")
                if not title:
                    print(f"Skipping entry with no title in source {source_name}")
                    continue
                published = entry.get("published") or entry.get("updated")
                if not published:
                    print(f"Skipping entry with no published/updated date in source {source_name}")
                    continue
                insertion_date = convert_date_to_iso_with_pendulum(published).astimezone(timezone.utc)
                time_since_insertion = datetime.now(timezone.utc) - insertion_date
                if time_since_insertion >= timedelta(days=get_config()["deliver_days"]):
                    continue
                updated_date = convert_date_to_iso_with_pendulum(entry.get("updated") or published).astimezone(timezone.utc)
                alternate_links = [
                    item for item in entry.get("links", [])
                    if item.get("rel", "alternate") == "alternate" and item.get("href")
                ]
                alternate_links.sort(
                    key=lambda item: item.get("type", "text/html") not in ("text/html", "application/xhtml+xml"),
                )
                article_link = alternate_links[0]["href"] if alternate_links else None
                source_enclosures = [
                    {"url": item["href"], "type": item.get("type"),
                     "length": item.get("length")}
                    for item in entry.get("enclosures", []) if item.get("href")]
                source_enclosure = source_enclosures[0] if source_enclosures else None
                # Atom IDs stay stable even when an article URL or title changes.
                entry_id = entry.get("id") or article_link
                if not entry_id and source_enclosure is not None:
                    entry_id = source_enclosure["url"]
                if not entry_id:
                    print(f"Skipping entry with no id, link or enclosure in source {source_name}")
                    continue
                fn = hashlib.sha256((link + "\n" + entry_id).encode()).hexdigest()
                description_path = "yt-video/" + fn + ".desc"
                description = _atom_html_content(entry.get("summary_detail", {}))
                for content in entry.get("content", []):
                    if content.get("value") and content.get("type") in (
                        "text", "text/plain", "text/html", "application/xhtml+xml",
                    ):
                        description = _atom_html_content(content)
                        break
                if not os.path.exists(description_path):
                    duplicate_fn = find_duplicate_episode(
                        {"id": fn, "title": title, "description": description,
                         "published": insertion_date.isoformat()},
                        threshold=get_config()["duplicate_detection_threshold"],
                    )
                    if duplicate_fn is not None:
                        if get_enclosure_link(duplicate_fn) is not None or source_enclosure is None:
                            print(f"Duplicate episode found for {fn}, skipping download. Duplicate ID: {duplicate_fn}")
                            continue
                else:
                    parser = etree.XMLParser(encoding="utf-8", recover=True)
                    previous = etree.parse(description_path, parser)
                    if previous.findtext("duplicate") == "true":
                        print(f"Episode {fn} is marked as duplicate, skipping download.")
                        continue

                entry_element = ElementTree.Element("entry")
                ElementTree.SubElement(entry_element, "title").text = "[" + source_name + "] " + title
                ElementTree.SubElement(entry_element, "id").text = fn
                if article_link:
                    ElementTree.SubElement(entry_element, "link", href=article_link)
                ElementTree.SubElement(entry_element, "published").text = insertion_date.strftime("%Y-%m-%dT%H:%M:%SZ")
                ElementTree.SubElement(entry_element, "updated").text = updated_date.strftime("%Y-%m-%dT%H:%M:%SZ")
                ElementTree.SubElement(entry_element, "summary").text = description

                source_enclosure, duration = _select_media_enclosure(source_enclosures)
                article = None
                img_url = get_previous_image_url(fn)
                if img_url is None:
                    thumbnails = entry.get("media_thumbnail", [])
                    img_url = next((item["url"] for item in thumbnails if item.get("url")), None)
                if img_url is None and article_link and description:
                    img_url = find_largest_image_in_html(description, article_link)
                if img_url is None and article_link and source_enclosure is None:
                    article = fetch_readable_article(
                        article_link, headers=get_config()["headers"],
                        proxies=get_config().get("proxies-rss"),
                    )
                    if article is not None and looks_like_full_article(article["html"]):
                        img_url = find_metadata_image(article["full_content"], article_link)
                if img_url:
                    ElementTree.SubElement(entry_element, "image", href=img_url)

                srt_path = "yt-video/" + fn + ".srt"
                _write_enclosures(entry_element, source_enclosures, source_enclosure)
                if source_enclosure is None:
                    if looks_like_full_article(description):
                        Path(srt_path).write_text(extract_plain_text(description), encoding="utf-8")
                    if not os.path.exists(srt_path):
                        if article is None and article_link:
                            article = fetch_readable_article(
                                article_link, headers=get_config()["headers"],
                                proxies=get_config().get("proxies-rss"),
                            )
                        if article is not None:
                            if html_text_length(article["html"]) > html_text_length(description) \
                                    and looks_like_full_article(article["html"]):
                                Path(srt_path).write_text(extract_plain_text(article["html"]), encoding="utf-8")

                if duration is not None:
                    ElementTree.SubElement(entry_element, "duration").text = f"{duration:.15g}"
                auto_transcription = link not in get_config()["sources_with_disabled_auto_transcription"]
                ElementTree.SubElement(entry_element, "auto_transcription").text = "true" if auto_transcription else "false"
                mod_time = insertion_date.timestamp()
                if not write_description(entry_element, description_path, modified=mod_time):
                    continue
                transcription_path = "yt-video/" + fn + ".txt"
                for path in (srt_path, transcription_path):
                    if os.path.exists(path):
                        os.utime(path, (mod_time, mod_time))
                if get_config()["auto_transcript_hours"] > 0:
                    if time_since_insertion < timedelta(hours=get_config()["auto_transcript_hours"]):
                        if auto_transcription and not has_transcription(fn):
                            if transcription_queues.enqueue(AUTO_RSS, fn):
                                print(f"Automatically scheduled Atom transcription {fn}")
            except Exception:
                print("Error processing Atom feed entry; skipping it.")
                traceback.print_exc()
    except requests.RequestException as error:
        print(f"Error fetching {link}: {error}")

def parce_yt_item(link):
        secure_wait()
        try:
            cfg = get_config()
            response = request_with_proxies(
                link, cfg.get("proxies-youtube"), timeout=60, headers=cfg["headers"],
            )
            if response.status_code == 200:
                count_all=0
                count_used=0
                channel_content = parse_xml_response(response)
                source_title = channel_content.find("{http://www.w3.org/2005/Atom}title")
                if source_title is None:
                    raise ValueError("YouTube feed has no title.")
                source_name = source_title.text or ""
                if "playlist_id" in link:
                    source_id= link.split("playlist_id=")[-1]
                else:
                    source_id= link.split("channel_id=")[-1]
                source_description = None
                source_description_loaded = False
                print(f"{link}: {source_name}")
                for entry in channel_content.findall("{http://www.w3.org/2005/Atom}entry"):
                    try:
                        title = entry.find("{http://www.w3.org/2005/Atom}title")
                        if title is None or not title.text:
                            print(f"Skipping entry with no title in source {source_name}")
                            continue
                        link_element = entry.find("{http://www.w3.org/2005/Atom}link")
                        if link_element is None or not link_element.get("href"):
                            print(f"Skipping entry with no link in source {source_name}")
                            continue
                        published = entry.find("{http://www.w3.org/2005/Atom}published")
                        if published is None or not published.text:
                            print(f"Skipping entry with no published date in source {source_name}")
                            continue
                        insertion_date = convert_date_to_iso_with_pendulum(published.text).astimezone(timezone.utc)
                        time_since_insertion = datetime.now(timezone.utc) - insertion_date
                        count_all += 1
                        media_group = entry.find("{http://search.yahoo.com/mrss/}group")
                        media_description = None
                        media_thumbnail = None
                        if media_group is not None:
                            media_description = media_group.find("{http://search.yahoo.com/mrss/}description")
                            media_thumbnail = media_group.find("{http://search.yahoo.com/mrss/}thumbnail")
                        else:
                            media_description = entry.find("{http://www.w3.org/2005/Atom}summary")
                        if "shorts" not in link_element.get("href") and time_since_insertion < timedelta(days=get_config()["deliver_days"]):
                            entry_element = ElementTree.Element("entry")
                            title_element = ElementTree.SubElement(entry_element, "title")
                            title_element.text = "[" + source_name + "] " + title.text
                            print(f"Title: {title_element.text}")
                            link_element_dest = ElementTree.SubElement(entry_element, "link", href=link_element.get("href"))
                            updated_element = ElementTree.SubElement(entry_element, "updated")
                            updated_element.text = insertion_date.strftime("%Y-%m-%dT%H:%M:%SZ")
                            published_element = ElementTree.SubElement(entry_element, "published")
                            published_element.text = insertion_date.strftime("%Y-%m-%dT%H:%M:%SZ")
                            print(f"Published: {published_element.text}")
                            if media_thumbnail is not None:
                                thumbnail_element = ElementTree.SubElement(entry_element, "image", href=media_thumbnail.get("url"))
                            chars = re.escape(string.punctuation)
                            fn = re.sub('['+chars+']', '',link_element.get("href"))
                            file_path = "yt-video/" + fn
                            description_path = "yt-video/" + fn + ".desc"
                            previous_description = None
                            if not os.path.exists(description_path):
                                print(f"New episode detected: {fn}")
                                new_episode = {
                                    "id": fn,
                                    "title": title_element.text if title_element.text is not None else "",
                                    "description": media_description.text if media_description is not None else "",
                                    "published": published_element.text,
                                }
                                duplicate_fn = find_duplicate_episode(new_episode, threshold=get_config()["duplicate_detection_threshold"])
                                if duplicate_fn is not None:
                                    print(f"Duplicate episode found for {fn}, skipping download. Duplicate ID: {duplicate_fn}")
                                    continue
                            else:
                                parser1 = etree.XMLParser(encoding="utf-8", recover=True)
                                entry_found = etree.parse(description_path, parser1)
                                duplicate_element = entry_found.find("duplicate")
                                if duplicate_element is not None:
                                    if duplicate_element.text == "true":
                                        print(f"Episode {fn} is marked as duplicate, skipping download.")
                                        continue

                                source_tag = "playlistid" if "playlist_id" in link else "channelid"
                                previous_source_id = next((
                                    element.text for element in entry_found.getroot()
                                    if isinstance(element.tag, str)
                                    and element.tag.rsplit("}", 1)[-1] in (source_tag, "yt:" + source_tag)
                                ), None)
                                if previous_source_id == source_id:
                                    previous_description = entry_found.findtext("channel_description")

                            if not source_description_loaded:
                                source_description = get_youtube_source_description_api(
                                    source_id, playlist="playlist_id" in link)
                                source_description_loaded = True
                            description_to_save = (
                                source_description if source_description is not None else previous_description)
                            if description_to_save is not None:
                                ElementTree.SubElement(entry_element, "channel_description").text = description_to_save

                            ext = "raw"
                            if os.path.exists(file_path):
                                ext,_ = detect_mimetype(probe_media(file_path))
                            if os.path.exists(file_path) and ext != "raw":
                                print(f"Existing and valid file for video {fn} found")
                            else:
                                if get_live_status(link_element.get("href")) in ["is_live", "is_upcoming"]:
                                    print(f"Video {fn} is currently live, skipping item.")
                                    continue
                                if source_id not in get_config()["sources_with_disabled_downloading"] and not get_config()["temporary_block_yt_download"]:
                                    print(f"No existing file for video {fn}, downloading...")
                                    if not download_video(link_element.get("href"), file_path):
                                        if time_since_insertion < timedelta(hours=get_config()["wait_for_download_hours"]):
                                            print(f"Video {fn} is too new and failed to download, skipping item.")
                                        print(f"Failed to download video {fn} but proceeding.")
                                else:
                                    print(f"Downloading is disabled for source {source_id}")
                            if os.path.exists(file_path):
                                length = os.path.getsize(file_path)
                                modTime = insertion_date.timestamp()
                                os.utime(file_path, (modTime, modTime))
                                enclosure_element = ElementTree.SubElement(entry_element, "enclosure", url="__URL_LINK__/file/"+fn+".mp4", type="video/mp4", length=str(length))
                                duration = get_duration(file_path)
                                if duration is not None:
                                    duration_element = ElementTree.SubElement(entry_element, "duration")
                                    duration_element.text = str(duration)
                            else:
                                print(f"The entry {fn} does not have a file after download attempt, skipping enclosure element.")
                        
                            description_element = ElementTree.SubElement(entry_element, "summary")
                            description_element.text = ""
                            if media_description is not None and media_description.text is not None:
                                string_list = media_description.text.split('\n')
                                for line in string_list:
                                    description_element.text += "<p>"+line+"</p> <br/>"
                            id_element = ElementTree.SubElement(entry_element, "id")
                            id_element.text = fn

                            if "playlist_id" in link:
                                playlist_name_element = ElementTree.SubElement(entry_element, "yt:playlistname")
                                playlist_name_element.text = source_name
                                playlistid_element = ElementTree.SubElement(entry_element, "yt:playlistid")
                                playlistid_element.text = link.split("playlist_id=")[-1]
                            else:
                                channelid_element = ElementTree.SubElement(entry_element, "yt:channelid")
                                channelid_element.text = link.split("channel_id=")[-1]
                                channelname_element = ElementTree.SubElement(entry_element, "yt:channelname")
                                channelname_element.text = source_name

                            if media_group is not None:
                                for media_content in media_group.findall("{http://search.yahoo.com/mrss/}content"):
                                    media_content_element = ElementTree.SubElement(entry_element, "media:content", url=media_content.get("url"), type=media_content.get("type"))
                            auto_transcription_element = ElementTree.SubElement(entry_element, "auto_transcription")
                            auto_transcription_element.text = "true" if source_id not in get_config()["sources_with_disabled_auto_transcription"] else "false"
                            modTime = insertion_date.timestamp()
                            if not write_description(entry_element, description_path, modified=modTime):
                                continue
                            if get_config()["auto_transcript_hours"] > 0:
                                if time_since_insertion < timedelta(hours=get_config()["auto_transcript_hours"]):
                                    print(f"Processing auto-transcription for video {fn}")
                                    transcription_path = "yt-video/" + fn + ".txt"
                                    if not has_transcription(fn) and not source_id in get_config()["sources_with_disabled_auto_transcription"]:
                                        if transcription_queues.enqueue(AUTO_YOUTUBE, fn):
                                            print(f"Automatically scheduled video transcription {fn}")
                                        else:
                                            print(f"Video {fn} is already scheduled for transcription")
                                else:
                                    print(f"Video {fn} already has transcription")
                            count_used += 1
                    except Exception:
                        print("Error processing feed entry; skipping it.")
                        traceback.print_exc()
                print(f"Source {link}: {source_name} [{count_used} entries used, {count_all} total entries].")
            else:
                print(f"Failed to fetch {link}: HTTP {response.status_code}")
        except requests.RequestException as e:
            print(f"Error fetching {link}: {e}")


def update_channels_feed():
    cfg = get_config()
    links=[]
    for channel_id in cfg["channel_subscriptions"]:
        links.append(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}")
    for playlist_id in cfg["playlist_subscriptions"]:
        links.append(f"https://www.youtube.com/feeds/videos.xml?playlist_id={playlist_id}")
    links += cfg["rss_subscriptions"]
    shuffle(links)
    for link in links:
        try:
            if "youtube.com" in link:
                parce_yt_item(link)
            else:
                response = _fetch_feed_response(link)
                if is_atom_item(link, response=response):
                    parce_atom_item(link, response=response)
                else:
                    parce_rss_item(link, response=response)
        except Exception:
            print("Error processing feed source; continuing with remaining sources.")
            traceback.print_exc()


def run_update():
    """Perform the same cleanup/update/wait pass as the former script."""
    cleanup()
    update_channels_feed()
    secure_wait()


if __name__ == "__main__":
    run_update()
