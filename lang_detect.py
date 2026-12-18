from dataclasses import dataclass
import os
import re
from pathlib import Path
from lxml import etree, html as lxml_html

from lingua import LanguageDetectorBuilder


@dataclass(frozen=True)
class LanguageProbability:
    language: str
    probability: float


_detector = LanguageDetectorBuilder.from_all_languages().build()


def detect_languages(
    text: str,
    *,
    limit: int = 2,
) -> list[LanguageProbability]:
    """
    Detect probable languages of the given text.

    Returns candidates ordered from the most to the least probable.
    Language codes are ISO 639-1 where available, e.g. "uk", "en", "de".
    """
    text = text.strip()

    if not text:
        return []

    confidences = _detector.compute_language_confidence_values(text)

    result: list[LanguageProbability] = []

    for confidence in confidences[:limit]:
        iso_code = confidence.language.iso_code_639_1

        if iso_code is None:
            continue

        result.append(
            LanguageProbability(
                language=iso_code.name.lower(),
                probability=confidence.value,
            )
        )

    return result


def prepare_text_for_detection(value: str | None) -> str:
    """Keep visible prose for language detection only. Never change the source."""
    if not value:
        return ""
    try:
        document = lxml_html.fragment_fromstring(value, create_parent="div")
        for node in document.xpath(".//script | .//style | .//noscript"):
            node.drop_tree()
        value = " ".join(document.itertext())
    except (ValueError, etree.ParserError):
        pass
    value = re.sub(r"(?i)\b(?:https?://|www\.|(?:[\w-]+\.)+[a-z]{2,}/)\S*", " ", value)
    value = re.sub(r"(?<![\w.])(?:[\w.+%-]+)?@[\w.-]+", " ", value)
    value = re.sub(r"(?<!\w)(?:\d{12,}|(?:\d{4}[ \t\u00a0-]){3}\d{4})(?!\w)", " ", value)
    return " ".join(value.split())


def _metadata_text(description_path):
    parser = etree.XMLParser(encoding="utf-8", recover=True)
    entry = etree.parse(description_path, parser)
    title = prepare_text_for_detection(entry.findtext("title"))
    description = (prepare_text_for_detection(entry.findtext("summary"))
                   or prepare_text_for_detection(entry.findtext("description")))
    return "\n".join((title, description)).strip()


def perform_test_language_detection():
    for description_path in Path("yt-video").glob("*.desc"):
        text = _metadata_text(description_path)
        detected_languages = detect_languages(text)
        print(f"Detected languages for '{text}':")
        for lang_prob in detected_languages:
            print(f"Language: {lang_prob.language}, Probability: {lang_prob.probability:.4f}")
        print()


def detect_language(description_path) -> str:
    if not os.path.exists(description_path):
        return ""
    return detect_language_from_text(_metadata_text(description_path))


def detect_language_from_text(text: str) -> str:
    detected_languages = detect_languages(text)
    if detected_languages and detected_languages[0].probability > 0.6:
        return detected_languages[0].language
    return ""


if __name__ == "__main__":
    perform_test_language_detection()
